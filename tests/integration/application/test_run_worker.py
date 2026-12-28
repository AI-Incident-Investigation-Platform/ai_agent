import asyncio
import json
import multiprocessing
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from ai_agent.api.app import create_app
from ai_agent.application.contracts import InvestigationEvent, StartAIRequest
from ai_agent.application.delivery import DeliveryOutcome
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.core.config import Settings
from ai_agent.core.logging import JsonFormatter
from ai_agent.llm.errors import LLMTransportError
from ai_agent.llm.types import ChatCompletion, ToolCall
from ai_agent.mcp.client import ToolResult
from ai_agent.persistence.checkpoints import connect_storage, migrate_checkpoints
from ai_agent.persistence.runs import migrate_runs

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)
PATH = "/internal/v1/investigations"


class DemoModel:
    async def chat(self, messages, *, tools=None):
        payload = json.loads(messages[-1].content)
        if tools is None:
            return ChatCompletion(
                json.dumps({"symptom_evidence_ids": [payload["evidence"][0]["id"]]})
            )
        if payload["observations"]:
            return ChatCompletion(
                json.dumps({"kind": "finish", "reason": "Evidence collected"})
            )
        scope = payload["scope"]
        return ChatCompletion(
            None,
            (
                ToolCall(
                    "demo-logs",
                    "search_logs",
                    {
                        "project_id": scope["project_id"],
                        "environment_id": scope["environment_id"],
                        "service_ids": scope["service_ids"],
                        **scope["window"],
                        "query": "HTTP 500",
                        "limit": 10,
                    },
                ),
            ),
        )


class DemoMCP:
    calls = 0

    async def discover(self):
        return [SimpleNamespace(name="search_logs")]

    async def call(self, name, arguments):
        self.calls += 1
        return ToolResult.model_validate(
            {
                "status": "ok",
                "summary": "Synthetic log",
                "source_refs": [
                    {
                        "source_type": "loki",
                        "source_id": "demo-log",
                        "observed_at": "2026-10-19T14:35:08Z",
                    },
                ],
                "items": [
                    {
                        "log_id": "demo-log",
                        "timestamp": "2026-10-19T14:35:08Z",
                        "service_name": "payment",
                        "level": "error",
                        "message": "Synthetic HTTP 500 password=private-test-marker",
                    }
                ],
                "truncated": False,
            }
        )


def crash_during_tool(settings):
    class InterruptedMCP(DemoMCP):
        async def call(self, name, arguments):
            assert name == "search_logs"
            os._exit(73)

    @asynccontextmanager
    async def connect(_):
        yield InterruptedMCP()

    asyncio.run(RunWorker(settings, model=DemoModel(), open_mcp=connect).run_once())


async def verify_process_restart(settings):
    run = StartAIRequest.model_validate_json(EXAMPLE.read_bytes()).model_copy(
        update={"investigation_id": uuid4()}
    )
    mcp = DemoMCP()

    @asynccontextmanager
    async def connect(_):
        yield mcp

    class ResumeModel(DemoModel):
        async def chat(self, messages, *, tools=None):
            if tools:
                assert json.loads(messages[-1].content)["observations"], (
                    "Repeated decision"
                )
            return await super().chat(messages, tools=tools)

    worker = RunWorker(settings, model=ResumeModel(), open_mcp=connect)
    registry = worker.registry
    await registry.register(run, str(run.investigation_id))
    child = multiprocessing.get_context("spawn").Process(
        target=crash_during_tool, args=(settings,)
    )
    child.start()
    try:
        await asyncio.to_thread(child.join, 15)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.kill()
            child.join()
    before = await registry.read(run.investigation_id)
    assert before["status"] == "running"
    assert await worker.run_once()
    after = await registry.read(run.investigation_id)
    assert after["status"] == "inconclusive"
    assert len(after["result"]["evidence"]) == 1
    assert after["started_at"] == before["started_at"]
    assert after["deadline_at"] == before["deadline_at"]
    assert mcp.calls == 1
    assert not await worker.run_once()
    async with connect_storage(settings) as db:
        cursor = await db.execute(
            """SELECT event_key FROM ai_callback_outbox
                   WHERE run_id = %s ORDER BY sequence""",
            (run.investigation_id,),
        )
        assert [r["event_key"] for r in await cursor.fetchall()] == [
            "pending",
            "started",
            "tool:1:started",
            "tool:1:finished",
            "progress:1",
            f"evidence:{after['result']['evidence'][0]['id']}",
            "terminal",
            "result",
        ]


async def verify_tool_failure(settings, *, interrupted: bool):
    class BrokenMCP(DemoMCP):
        async def call(self, name, arguments):
            raise RuntimeError("private-test-marker")

    @asynccontextmanager
    async def connect(_):
        yield BrokenMCP()

    worker = RunWorker(settings, model=DemoModel(), open_mcp=connect)
    run = StartAIRequest.model_validate_json(EXAMPLE.read_bytes()).model_copy(
        update={"investigation_id": uuid4()}
    )
    await worker.registry.register(run, str(run.investigation_id))
    if interrupted:
        async with worker.registry.worker_session() as db:
            await worker.registry.claim(db)
            await worker.registry.tool_started(db, run, 1, "search_logs")
        await worker.registry.request_cancel(run.investigation_id)
    assert await worker.run_once()
    async with connect_storage(settings) as db:
        cursor = await db.execute(
            """SELECT payload FROM ai_callback_outbox
               WHERE run_id = %s AND event_key LIKE 'tool:%%' ORDER BY sequence""",
            (run.investigation_id,),
        )
        events = [row["payload"] for row in await cursor.fetchall()]
    assert [event["type"] for event in events] == ["tool.started", "tool.failed"]
    assert events[0]["data"]["tool_call_id"] == events[1]["data"]["tool_call_id"]
    assert events[1]["data"]["error_code"] == (
        "tool_interrupted" if interrupted else "tool_error"
    )
    assert "private-test-marker" not in repr(events)


def test_incidents_protocol_and_durable_worker(caplog):
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set AI_AGENT_TEST_POSTGRES_DSN to a dedicated test database")
    schema = f"ai_test_{uuid4().hex}"
    settings = Settings(
        checkpoint_dsn=dsn,
        checkpoint_schema=schema,
        log_level="INFO",
        _env_file=None,
    )

    async def scenario():
        async with await AsyncConnection.connect(dsn, autocommit=True) as admin:
            await admin.execute(
                sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema))
            )
            try:
                await migrate_checkpoints(settings)
                await migrate_runs(settings)
                await verify_run()
                await verify_process_restart(settings)
                await verify_tool_failure(settings, interrupted=False)
                await verify_tool_failure(settings, interrupted=True)
                await verify_legacy_result()
            finally:
                await admin.execute(
                    sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
                )

    async def verify_legacy_result():
        run_id, event_id = uuid4(), uuid4()
        legacy = json.loads((EXAMPLE.parent / "ai-result.callback.json").read_text())
        legacy.update(investigation_id=str(run_id), event_id=str(event_id))
        legacy["report"]["investigation_id"] = str(run_id)
        for record in legacy["hypotheses"] + legacy["evidence"]:
            record["investigation_id"] = str(run_id)
        async with connect_storage(settings) as db:
            await db.execute(
                """INSERT INTO ai_runs
                   (id, request_key, request_hash, request, status, accepted_at,
                    deadline_at, result, next_delivery_at, delivery_attempts)
                   VALUES (%s, %s, 'legacy', '{}', 'completed', now(),
                           now(), %s, now(), 3)""",
                (run_id, str(run_id), Jsonb(legacy)),
            )
        await migrate_runs(settings)
        await migrate_runs(settings)
        async with connect_storage(settings) as db:
            cursor = await db.execute(
                """SELECT kind, sequence, payload, attempts, delivered_at
                   FROM ai_callback_outbox WHERE run_id = %s""",
                (run_id,),
            )
            assert await cursor.fetchall() == [
                {
                    "kind": "result",
                    "sequence": 1,
                    "payload": legacy,
                    "attempts": 3,
                    "delivered_at": None,
                }
            ]

    async def verify_run():
        authorized = []
        deliveries = []
        mcp = DemoMCP()

        async def verifier(authorization, action):
            assert authorization == "Bearer test-service-token"
            authorized.append(action)

        async def deliver(kind, payload):
            deliveries.append((kind, payload))
            if kind == "result":
                return DeliveryOutcome.ACKNOWLEDGED
            event = InvestigationEvent.model_validate(payload)
            if event.sequence == 1 and len(deliveries) == 1:
                return DeliveryOutcome.RETRY
            if event.type == "investigation.progress":
                return DeliveryOutcome.REJECTED
            return DeliveryOutcome.ACKNOWLEDGED

        @asynccontextmanager
        async def connect(_):
            yield mcp

        app = create_app(settings, authorize=verifier)

        def worker():
            return RunWorker(
                settings, model=DemoModel(), open_mcp=connect, deliver=deliver
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://ai-backend",
            headers={"Authorization": "Bearer test-service-token"},
        ) as client:
            body = json.loads(EXAMPLE.read_text())
            first_id = body["investigation_id"]
            headers = {"Idempotency-Key": first_id, "X-Request-ID": "demo-start"}
            response = await client.post(PATH, json=body, headers=headers)
            assert response.status_code == 202
            assert response.json()["investigation_id"] == first_id
            print(f"POST Start → {response.status_code} {response.json()['status']}")
            duplicate = await client.post(PATH, json=body, headers=headers)
            assert duplicate.json() == response.json()
            print(f"Повтор Start → {duplicate.status_code}, тот же запуск")
            conflict = await client.post(
                PATH, json={**body, "alert_summary": "Different"}, headers=headers
            )
            assert conflict.status_code == 409

            second_id = str(uuid4())
            second = {**body, "investigation_id": second_id}
            second_headers = {"Idempotency-Key": second_id}
            busy = await client.post(PATH, json=second, headers=second_headers)
            assert busy.status_code == 429
            assert busy.headers["Retry-After"] == "5"
            print(f"Второй запуск → {busy.status_code}, Retry-After: 5")

            status = await client.get(f"{PATH}/{first_id}")
            assert status.json()["id"] == first_id
            assert status.json()["status"] == "pending"

            assert sorted(
                await asyncio.gather(worker().run_once(), worker().run_once())
            ) == [False, True]
            assert mcp.calls == 1
            result = await client.get(f"{PATH}/{first_id}/result")
            stored = result.json()
            assert deliveries == []
            await migrate_runs(settings)
            interrupted_deliveries = []

            async def interrupt_delivery(kind, payload):
                interrupted_deliveries.append((kind, payload))
                raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                await RunWorker(settings, deliver=interrupt_delivery).deliver_once()

            async with connect_storage(settings) as db:
                attempt = await (
                    await db.execute(
                        """SELECT attempts, next_attempt_at > now() AS delayed
                           FROM ai_callback_outbox
                           WHERE run_id = %s AND sequence = 1""",
                        (first_id,),
                    )
                ).fetchone()
            assert attempt == {"attempts": 1, "delayed": True}
            assert not await worker().deliver_once()
            async with connect_storage(settings) as db:
                await db.execute(
                    """UPDATE ai_callback_outbox SET next_attempt_at = now()
                       WHERE run_id = %s AND sequence = 1""",
                    (first_id,),
                )
            assert await worker().deliver_once()
            async with connect_storage(settings) as db:
                await db.execute(
                    """UPDATE ai_callback_outbox SET next_attempt_at = now()
                       WHERE run_id = %s AND sequence = 1""",
                    (first_id,),
                )
            for _ in range(8):
                assert await worker().deliver_once()
            assert interrupted_deliveries[0] == deliveries[0] == deliveries[1]
            assert deliveries[-1] == ("result", stored)
            assert "private-test-marker" not in repr(deliveries)
            events = [payload for kind, payload in deliveries[1:] if kind == "event"]
            assert [event["sequence"] for event in events] == list(range(1, 8))
            assert [event["type"] for event in events] == [
                "investigation.pending",
                "investigation.started",
                "tool.started",
                "tool.completed",
                "investigation.progress",
                "evidence.added",
                "investigation.inconclusive",
            ]
            assert len({event["event_id"] for event in events}) == 7
            assert (
                events[2]["data"]["tool_call_id"] == events[3]["data"]["tool_call_id"]
            )
            assert events[2]["data"]["tool_name"] == "search_logs"
            assert events[3]["data"]["duration_ms"] >= 0
            assert events[5]["data"]["evidence"] == stored["evidence"][0]
            async with connect_storage(settings) as db:
                rejected = await (
                    await db.execute(
                        """SELECT attempts, failure_reason FROM ai_callback_outbox
                           WHERE run_id = %s AND sequence = 5""",
                        (first_id,),
                    )
                ).fetchone()
            assert rejected == {"attempts": 1, "failure_reason": "callback_rejected"}
            assert not await worker().deliver_once()
            print(
                "Доставка → повтор с тем же ID, отказ без повтора, итог после событий"
            )
            assert stored["status"] == "inconclusive"
            assert stored["evidence"][0]["source"]["source_type"] == "loki"
            assert len(stored["timeline"]) == 1
            print(
                "Воркеры → 1 вызов MCP, итог inconclusive, Evidence: 1, хронология: 1"
            )

            admitted = await client.post(PATH, json=second, headers=second_headers)
            assert admitted.status_code == 202
            async with connect_storage(settings) as db:
                await db.execute(
                    """UPDATE ai_callback_outbox SET attempts = 7
                       WHERE run_id = %s AND sequence = 1""",
                    (second_id,),
                )
            with pytest.raises(asyncio.CancelledError):
                await RunWorker(settings, deliver=interrupt_delivery).deliver_once()
            assert (await client.post(f"{PATH}/{second_id}/cancel")).status_code == 202
            assert await worker().run_once()
            assert not await worker().deliver_once()
            async with connect_storage(settings) as db:
                await db.execute(
                    """UPDATE ai_callback_outbox SET next_attempt_at = now()
                       WHERE run_id = %s AND sequence = 1""",
                    (second_id,),
                )
            assert await worker().deliver_once()
            assert deliveries[-1][1]["type"] == "investigation.canceled"
            async with connect_storage(settings) as db:
                exhausted = await (
                    await db.execute(
                        """SELECT attempts, failure_reason FROM ai_callback_outbox
                           WHERE run_id = %s AND sequence = 1""",
                        (second_id,),
                    )
                ).fetchone()
            assert exhausted == {"attempts": 8, "failure_reason": "attempts_exhausted"}
            canceled = await client.get(f"{PATH}/{second_id}/result")
            assert canceled.json()["status"] == "canceled"
            assert mcp.calls == 1
            print("Отмена до выполнения → canceled, дополнительных MCP-вызовов нет")

            abandoned_id = str(uuid4())
            abandoned = {**body, "investigation_id": abandoned_id}
            assert (
                await client.post(
                    PATH, json=abandoned, headers={"Idempotency-Key": abandoned_id}
                )
            ).status_code == 202
            reached_checkpoint = asyncio.Event()
            release_model = asyncio.Event()

            class PausedModel(DemoModel):
                async def chat(self, messages, *, tools=None):
                    if tools and json.loads(messages[-1].content)["observations"]:
                        reached_checkpoint.set()
                        await release_model.wait()
                    return await super().chat(messages, tools=tools)

            interrupted = RunWorker(settings, model=PausedModel(), open_mcp=connect)
            running = asyncio.create_task(interrupted.run_once())
            try:
                await asyncio.wait_for(reached_checkpoint.wait(), 5)
                async with connect_storage(settings) as db:
                    progress = await (
                        await db.execute(
                            """SELECT payload FROM ai_callback_outbox
                               WHERE run_id = %s AND event_key = 'progress:1'""",
                            (abandoned_id,),
                        )
                    ).fetchone()
                assert progress["payload"]["type"] == "investigation.progress"
                assert not await worker().run_once()
            finally:
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
            assert await worker().run_once()
            recovered = await client.get(f"{PATH}/{abandoned_id}/result")
            assert recovered.json()["status"] == "inconclusive"
            assert len(recovered.json()["evidence"]) == 1
            assert mcp.calls == 2
            print("Воркер продолжил расследование без повторного вызова MCP")

            active_id = str(uuid4())
            active = {**body, "investigation_id": active_id}
            response = await client.post(
                PATH, json=active, headers={"Idempotency-Key": active_id}
            )
            assert response.status_code == 202
            reached_checkpoint.clear()
            running = asyncio.create_task(interrupted.run_once())
            try:
                await asyncio.wait_for(reached_checkpoint.wait(), 5)
                assert (
                    await client.post(f"{PATH}/{active_id}/cancel")
                ).status_code == 202
            finally:
                release_model.set()
                await asyncio.wait_for(running, 5)
            active_result = (await client.get(f"{PATH}/{active_id}/result")).json()
            assert active_result["status"] == "canceled"
            assert len(active_result["evidence"]) == 1
            assert mcp.calls == 3
            print("Отмена в процессе → canceled, сохранено частичное Evidence")

            class UnavailableModel(DemoModel):
                async def chat(self, messages, *, tools=None):
                    raise LLMTransportError("Local model unavailable")

            missing_mcp = RunWorker(
                settings.model_copy(update={"mcp_url": None}), model=DemoModel()
            )
            unavailable_model = RunWorker(
                settings, model=UnavailableModel(), open_mcp=connect
            )
            for unavailable_worker in (missing_mcp, unavailable_model):
                failed_id = str(uuid4())
                failed = {**body, "investigation_id": failed_id}
                response = await client.post(
                    PATH, json=failed, headers={"Idempotency-Key": failed_id}
                )
                assert response.status_code == 202
                assert await unavailable_worker.run_once()
                failed_result = (await client.get(f"{PATH}/{failed_id}/result")).json()
                assert failed_result["status"] == "failed"
                assert failed_result["report"] is None
                assert failed_result["evidence"] == []
            assert mcp.calls == 3
            print(
                "MCP не настроен или LLM недоступна → failed, без выдуманного Evidence"
            )
            assert set(authorized) == {"start", "cancel", "readback"}

    asyncio.run(scenario())
    first_id = json.loads(EXAMPLE.read_text())["investigation_id"]
    records = [
        item
        for item in caplog.records
        if getattr(item, "investigation_id", None) == first_id
    ]
    queued = [item for item in records if item.message == "investigation.queued"]
    assert len(queued) == 1
    assert queued[0].request_id == "demo-start"
    assert queued[0].pending_runs == 1
    assert any(
        item.message == "investigation.finished" and item.outcome == "inconclusive"
        for item in records
    )
    assert any(
        item.message == "mcp.call" and item.tool_name == "search_logs"
        for item in records
    )
    assert any(
        item.message == "callback.delivery"
        and item.outcome == "retry"
        and item.sequence == 1
        for item in records
    )
    formatter = JsonFormatter()
    logs = "\n".join(
        formatter.format(record)
        for record in caplog.records
        if record.name.startswith("ai_agent.")
    )
    assert "private-test-marker" not in logs
    assert "test-service-token" not in logs
