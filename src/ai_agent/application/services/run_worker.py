import asyncio
import logging
from datetime import UTC, datetime
from time import perf_counter

from ai_agent.agent.evidence import HypothesisVerifier
from ai_agent.agent.finalization import finalize_investigation
from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.agent.verification import verify_cause
from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.delivery import Delivery
from ai_agent.application.mappers import to_graph_state
from ai_agent.application.skills import SkillSnapshot
from ai_agent.core.config import Settings
from ai_agent.core.logging import investigation_id, log_event, timed_event
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatProvider
from ai_agent.mcp.client import connect_mcp
from ai_agent.mcp.retrieval import KnowledgeSearch
from ai_agent.mcp.safe_tools import SafeToolExecutor
from ai_agent.persistence.checkpoints import (
    CheckpointStorageError,
    connect_checkpointer,
    investigation_checkpoint_config,
)
from ai_agent.persistence.outbox import claim_callback, record_outcome
from ai_agent.persistence.runs import RunRegistry
from ai_agent.rag.context import load_knowledge

logger = logging.getLogger(__name__)


class RunWorker:
    def __init__(
        self,
        settings: Settings,
        *,
        deliver: Delivery | None = None,
        model: ChatProvider | None = None,
        open_mcp=connect_mcp,
        verify_hypothesis: HypothesisVerifier | None = None,
    ):
        self.settings = settings
        self.registry = RunRegistry(settings)
        self.deliver = deliver
        self.model = model or LlamaCppProvider(settings)
        self.open_mcp = open_mcp
        self.verify_hypothesis = verify_hypothesis or verify_cause

    async def run_once(self) -> bool:
        async with self.registry.worker_session() as conn:
            if conn is None:
                return False
            row, abandoned = await self.registry.claim(conn)
            if row is None:
                return False
            run_id = str(row["id"])
            token = investigation_id.set(run_id)
            try:
                started = perf_counter()
                log_event(
                    logger, "investigation.started", recovered=abandoned, pending_runs=0
                )
                result = await self._run(conn, row, abandoned)
                log_event(
                    logger,
                    "investigation.finished",
                    duration_ms=round((perf_counter() - started) * 1000, 3),
                    **result,
                )
            except asyncio.CancelledError:
                log_event(logger, "investigation.interrupted")
                raise
            except Exception as exc:
                log_event(
                    logger,
                    "investigation.execution_error",
                    level=logging.WARNING,
                    error_type=type(exc).__name__,
                )
                raise
            finally:
                investigation_id.reset(token)
            return True

    async def deliver_once(self) -> bool:
        if self.deliver is None:
            return False
        async with self.registry.worker_session(delivery=True) as conn:
            if conn is None or (callback := await claim_callback(conn)) is None:
                return False
            with timed_event(
                logger,
                "callback.delivery",
                investigation_id=str(callback["run_id"]),
                event_id=str(callback["event_id"]),
                sequence=callback["sequence"],
                attempt=callback["attempts"],
                callback_kind=callback["kind"],
            ) as event:
                outcome = await self.deliver(callback["kind"], callback["payload"])
                event["outcome"] = await record_outcome(conn, callback, outcome)
            return True

    async def _run(self, conn, row: dict, abandoned: bool) -> dict[str, object]:
        request = StartAIRequest.model_validate(row["request"])
        run_id = request.investigation_id
        config = investigation_checkpoint_config(run_id)
        state = to_graph_state(request)
        state["deadline_at"] = row["deadline_at"].timestamp()
        cancel_requested = row["cancel_requested"]
        finished = asyncio.Event()
        stop = None

        async def monitor() -> None:
            nonlocal cancel_requested
            while not finished.is_set():
                cursor = await conn.execute(
                    "SELECT cancel_requested FROM ai_runs WHERE id = %s", (run_id,)
                )
                current = await cursor.fetchone()
                cancel_requested = current["cancel_requested"]
                try:
                    await asyncio.wait_for(finished.wait(), timeout=0.25)
                except TimeoutError:
                    pass

        async def tool_started(index: int, name: str) -> None:
            await self.registry.tool_started(conn, request, index, name)

        async def investigate(saver, *, resume: bool):
            async with asyncio.timeout(
                max(0, state["deadline_at"] - datetime.now(UTC).timestamp())
            ):
                async with self.open_mcp(self.settings) as mcp:
                    tools = {item.name for item in await mcp.discover()}
                    tools.add("inspect_workspace")
                    executor = SafeToolExecutor(
                        state["context"], mcp, self.settings.deployed_source
                    )
                    schemas = {
                        name: schema
                        for name, schema in executor.schemas.items()
                        if name in tools
                    }
                    search = None
                    if self.settings.rag_source == "mcp":
                        search = KnowledgeSearch(
                            self.settings, state["context"], mcp, tools
                        )
                        if not resume:
                            await search.preload(
                                state, canceled=lambda: cancel_requested
                            )
                        knowledge = search.hints
                        schemas.update(search.schemas)
                    else:
                        knowledge = await load_knowledge(
                            self.settings, state["context"]
                        )
                    if row["skill_snapshot"] is not None:
                        skill = SkillSnapshot.model_validate(row["skill_snapshot"])
                        knowledge.insert(0, skill.hint())
                    graph = build_graph(
                        ModelDecisions(
                            self.model,
                            schemas,
                            mode=self.settings.llm_action_mode,
                            knowledge=knowledge,
                        ),
                        executor,
                        schemas,
                        knowledge_search=search,
                        checkpointer=saver,
                        on_tool_start=tool_started,
                        is_cancel_requested=lambda _: cancel_requested,
                        verify_hypothesis=self.verify_hypothesis,
                    )
                    current = state
                    published = 0
                    async for current in graph.astream(
                        None if resume else state,
                        config,
                        durability="sync",
                        stream_mode="values",
                    ):
                        if len(current.get("observations", [])) <= published:
                            continue
                        saved = await saver.aget_tuple(config)
                        if saved is not None:
                            observations = saved.checkpoint["channel_values"].get(
                                "observations", []
                            )
                            await self.registry.record_progress(
                                conn, request, observations
                            )
                            published = len(observations)
                    return current

        async with connect_checkpointer(self.settings) as saver:
            saved = await saver.aget_tuple(config) if abandoned else None
            if saved is not None:
                values = saved.checkpoint["channel_values"]
                if any(
                    values.get(key, state[key]) != state[key]
                    for key in ("investigation_id", "context", "deadline_at", "budget")
                ):
                    stop = "failed"
                else:
                    state.update(values)
            if cancel_requested:
                stop = "canceled"
            elif datetime.now(UTC).timestamp() >= state["deadline_at"]:
                stop = "timed_out"
            if stop is None and not state.get("terminal_status"):
                if saved is not None:
                    log_event(
                        logger,
                        "investigation.resuming",
                        step=state["step"],
                        tool_calls_count=state["tool_calls_count"],
                    )
                async with asyncio.TaskGroup() as group:
                    group.create_task(monitor())
                    try:
                        state = await investigate(saver, resume=saved is not None)
                    except TimeoutError:
                        stop = "timed_out"
                    except CheckpointStorageError:
                        raise
                    except Exception as exc:
                        log_event(
                            logger,
                            "investigation.execution_error",
                            level=logging.WARNING,
                            error_type=type(exc).__name__,
                        )
                        stop = "failed"
                    finally:
                        finished.set()
                if stop:
                    saved = await saver.aget_tuple(config)
                    if saved is not None:
                        state.update(saved.checkpoint["channel_values"])
            if stop:
                state["terminal_status"] = stop
            await self.registry.record_progress(
                conn, request, state.get("observations", [])
            )
            result = await finalize_investigation(
                state,
                self.model,
                is_cancel_requested=lambda _: cancel_requested,
                structured=self.settings.llm_action_mode == "json_schema",
            )
            if not await self.registry.finish(conn, result):
                stop = "canceled"
                state["terminal_status"] = "canceled"
                state.pop("result_callback", None)
                result = await finalize_investigation(state, self.model)
                if not await self.registry.finish(conn, result):
                    raise CheckpointStorageError("Could not persist terminal result")
        return {
            "outcome": result.status,
            "terminal_reason": stop or state.get("terminal_reason"),
            "step": state["step"],
            "max_steps": request.budget.max_steps,
            "tool_calls_count": state["tool_calls_count"],
            "max_tool_calls": request.budget.max_tool_calls,
            "evidence_count": len(result.evidence),
        }

    async def run_forever(self) -> None:
        async def loop(operation) -> None:
            while True:
                try:
                    worked = await operation()
                except Exception as exc:
                    log_event(
                        logger,
                        "worker.iteration_error",
                        level=logging.WARNING,
                        operation=operation.__name__,
                        error_type=type(exc).__name__,
                    )
                    worked = False
                if not worked:
                    await asyncio.sleep(1)

        async with asyncio.TaskGroup() as group:
            group.create_task(loop(self.run_once))
            if self.deliver is not None:
                group.create_task(loop(self.deliver_once))
