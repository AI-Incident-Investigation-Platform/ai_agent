import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid5

from psycopg.types.json import Jsonb

from ai_agent.agent.state import Observation
from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.skills import SkillSnapshot
from ai_agent.core.config import Settings
from ai_agent.core.logging import log_event
from ai_agent.persistence.checkpoints import connect_storage
from ai_agent.persistence.outbox import enqueue_event, enqueue_result, migrate_outbox

_ADMISSION_LOCK = 72465311
_WORKER_LOCK = 72465312
_DELIVERY_LOCK = 72465313
logger = logging.getLogger(__name__)


class RunBusy(Exception):
    pass


class RunConflict(Exception):
    pass


async def migrate_runs(settings: Settings) -> None:
    async with connect_storage(settings) as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADMISSION_LOCK,))
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_runs (
                id uuid PRIMARY KEY,
                request_key text UNIQUE NOT NULL,
                request_hash text NOT NULL,
                request jsonb NOT NULL,
                status text NOT NULL CHECK (status IN (
                    'pending', 'running', 'completed', 'inconclusive',
                    'failed', 'canceled', 'timed_out'
                )),
                accepted_at timestamptz NOT NULL,
                deadline_at timestamptz NOT NULL,
                started_at timestamptz,
                cancel_requested boolean NOT NULL DEFAULT false,
                finished_at timestamptz,
                result jsonb,
                next_delivery_at timestamptz,
                delivery_attempts integer NOT NULL DEFAULT 0,
                delivered_at timestamptz
            )
        """)
        await conn.execute(
            "ALTER TABLE ai_runs ADD COLUMN IF NOT EXISTS skill_snapshot jsonb"
        )
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ai_runs_single_active
            ON ai_runs ((true)) WHERE status IN ('pending', 'running')
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS ai_runs_delivery
            ON ai_runs (next_delivery_at) WHERE delivered_at IS NULL
                AND next_delivery_at IS NOT NULL
        """)

        await migrate_outbox(conn)


class RunRegistry:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def register(
        self, request: StartAIRequest, key: str, *, skill: SkillSnapshot | None = None
    ) -> dict:
        snapshot = skill.model_dump(mode="json") if skill else None
        body = request.model_dump(mode="json", by_alias=True)
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        async with connect_storage(self.settings) as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADMISSION_LOCK,))
            cursor = await conn.execute(
                "SELECT * FROM ai_runs WHERE id = %s OR request_key = %s",
                (request.investigation_id, key),
            )
            matches = await cursor.fetchall()
            if matches:
                row = matches[0]
                if (
                    len(matches) != 1
                    or row["id"] != request.investigation_id
                    or row["request_hash"] != digest
                    or row["skill_snapshot"] != snapshot
                    or row["request_key"] != key
                ):
                    raise RunConflict
                return row
            cursor = await conn.execute(
                "SELECT 1 FROM ai_runs WHERE status IN ('pending', 'running')"
            )
            if await cursor.fetchone():
                raise RunBusy
            cursor = await conn.execute(
                """INSERT INTO ai_runs
                   (id, request_key, request_hash, request, skill_snapshot, status,
                    accepted_at, deadline_at)
                   VALUES (%s, %s, %s, %s, %s, 'pending', now(),
                           now() + %s) RETURNING *""",
                (
                    request.investigation_id,
                    key,
                    digest,
                    Jsonb(body),
                    Jsonb(snapshot) if snapshot else None,
                    timedelta(seconds=request.budget.timeout_seconds),
                ),
            )
            row = await cursor.fetchone()
            await enqueue_event(
                conn,
                request.investigation_id,
                request.incident_id,
                key="pending",
                kind="investigation.pending",
                data={"reason": "Запуск принят"},
                occurred_at=row["accepted_at"],
            )
        log_event(
            logger,
            "investigation.queued",
            investigation_id=str(request.investigation_id),
            pending_runs=1,
        )
        return row

    async def read(self, run_id: UUID) -> dict | None:
        async with connect_storage(self.settings) as conn:
            cursor = await conn.execute(
                "SELECT * FROM ai_runs WHERE id = %s", (run_id,)
            )
            return await cursor.fetchone()

    async def request_cancel(self, run_id: UUID) -> dict | None:
        async with connect_storage(self.settings) as conn:
            cursor = await conn.execute(
                """UPDATE ai_runs
                   SET cancel_requested = cancel_requested
                       OR status IN ('pending', 'running')
                   WHERE id = %s RETURNING *""",
                (run_id,),
            )
            return await cursor.fetchone()

    @asynccontextmanager
    async def worker_session(
        self, *, delivery: bool = False
    ) -> AsyncIterator[object | None]:
        async with connect_storage(self.settings) as conn:
            cursor = await conn.execute(
                "SELECT pg_try_advisory_lock(%s) AS acquired",
                (_DELIVERY_LOCK if delivery else _WORKER_LOCK,),
            )
            row = await cursor.fetchone()
            yield conn if row["acquired"] else None

    async def claim(self, conn) -> tuple[dict | None, bool]:
        async with conn.transaction():
            cursor = await conn.execute(
                """SELECT * FROM ai_runs WHERE status IN ('pending', 'running')
                   FOR UPDATE"""
            )
            row = await cursor.fetchone()
            if row is None or row["status"] == "running":
                return row, row is not None
            cursor = await conn.execute(
                """UPDATE ai_runs SET status = 'running', started_at = now()
                   WHERE id = %s RETURNING *""",
                (row["id"],),
            )
            row = await cursor.fetchone()
            if not row["cancel_requested"] and row["started_at"] < row["deadline_at"]:
                await enqueue_event(
                    conn,
                    row["id"],
                    UUID(row["request"]["incident_id"]),
                    key="started",
                    kind="investigation.started",
                    data={"model": "llama.cpp", "budget": row["request"]["budget"]},
                    occurred_at=row["started_at"],
                )
            return row, False

    async def tool_started(
        self, conn, request: StartAIRequest, index: int, name: str
    ) -> None:
        await enqueue_event(
            conn,
            request.investigation_id,
            request.incident_id,
            key=f"tool:{index}:started",
            kind="tool.started",
            data={
                "tool_call_id": str(uuid5(request.investigation_id, f"tool:{index}")),
                "tool_name": name,
                "input_summary": "Параметры проверены в пределах расследования",
            },
        )

    async def record_progress(
        self, conn, request: StartAIRequest, observations: list[Observation]
    ) -> None:
        async with conn.transaction():
            await conn.execute(
                "SELECT id FROM ai_runs WHERE id = %s FOR UPDATE",
                (request.investigation_id,),
            )
            row = await (
                await conn.execute(
                    """SELECT count(*) AS count FROM ai_callback_outbox
                       WHERE run_id = %s AND event_key LIKE 'progress:%%'""",
                    (request.investigation_id,),
                )
            ).fetchone()
            for index, item in enumerate(observations, 1):
                if index <= row["count"]:
                    continue
                failed = item["status"] == "error"
                if "duration_ms" in item:
                    details = (
                        {
                            "error_code": "tool_error",
                            "message": "Не удалось получить данные",
                        }
                        if failed
                        else {
                            "duration_ms": item["duration_ms"],
                            "output_summary": item["summary"],
                        }
                    )
                    await enqueue_event(
                        conn,
                        request.investigation_id,
                        request.incident_id,
                        key=f"tool:{index}:finished",
                        kind="tool.failed" if failed else "tool.completed",
                        data={
                            "tool_call_id": str(
                                uuid5(request.investigation_id, f"tool:{index}")
                            ),
                            "tool_name": item["tool_name"],
                            **details,
                        },
                    )
                await enqueue_event(
                    conn,
                    request.investigation_id,
                    request.incident_id,
                    key=f"progress:{index}",
                    kind="investigation.progress",
                    data={
                        "step": item.get("step", index),
                        "tool_calls_count": item.get("tool_calls_count", index),
                        "summary": item["summary"],
                    },
                )

    async def finish(self, conn, result: AIResultCallback) -> bool:
        async with conn.transaction():
            cursor = await conn.execute(
                """UPDATE ai_runs SET status = %s, finished_at = %s, result = %s
                   WHERE id = %s AND status = 'running'
                     AND (NOT cancel_requested OR %s = 'canceled')
                   RETURNING request""",
                (
                    result.status,
                    result.finished_at,
                    Jsonb(result.model_dump(mode="json")),
                    result.investigation_id,
                    result.status,
                ),
            )
            row = await cursor.fetchone()
            if row is None:
                return False
            last = await (
                await conn.execute(
                    """SELECT payload FROM ai_callback_outbox
                       WHERE run_id = %s ORDER BY sequence DESC LIMIT 1""",
                    (result.investigation_id,),
                )
            ).fetchone()
            if last and last["payload"].get("type") == "tool.started":
                call = last["payload"]["data"]
                await enqueue_event(
                    conn,
                    result.investigation_id,
                    result.incident_id,
                    key="tool:interrupted",
                    kind="tool.failed",
                    data={
                        "tool_call_id": call["tool_call_id"],
                        "tool_name": call["tool_name"],
                        "error_code": "tool_interrupted",
                        "message": "Расследование остановлено до обработки результата",
                    },
                    occurred_at=result.finished_at,
                )
            for evidence in result.evidence:
                await enqueue_event(
                    conn,
                    result.investigation_id,
                    result.incident_id,
                    key=f"evidence:{evidence.id}",
                    kind="evidence.added",
                    occurred_at=result.finished_at,
                    data={"evidence": evidence.model_dump(mode="json")},
                )
            for hypothesis in result.hypotheses:
                await enqueue_event(
                    conn,
                    result.investigation_id,
                    result.incident_id,
                    key=f"hypothesis:{hypothesis.id}",
                    kind="hypothesis.updated",
                    occurred_at=result.finished_at,
                    data={"hypothesis": hypothesis.model_dump(mode="json")},
                )
            event_data = {
                "completed": {"result_event_id": str(result.event_id)},
                "inconclusive": {
                    "reason": "Причина не подтверждена",
                    "result_event_id": str(result.event_id),
                },
                "failed": {
                    "error_code": "investigation_failed",
                    "message": "Расследование завершилось с ошибкой",
                },
                "timed_out": {
                    "limit_seconds": row["request"]["budget"]["timeout_seconds"]
                },
                "canceled": {},
            }
            await enqueue_event(
                conn,
                result.investigation_id,
                result.incident_id,
                key="terminal",
                kind=f"investigation.{result.status}",
                data=event_data[result.status],
                occurred_at=result.finished_at,
            )
            await enqueue_result(conn, result)
            return True
