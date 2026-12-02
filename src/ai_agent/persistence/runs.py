import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from ai_agent.application.contracts import AIResultCallback, StartAIRequest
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

    async def register(self, request: StartAIRequest, key: str) -> dict:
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
                   (id, request_key, request_hash, request, status,
                    accepted_at, deadline_at)
                   VALUES (%s, %s, %s, %s, 'pending', now(),
                           now() + %s) RETURNING *""",
                (
                    request.investigation_id,
                    key,
                    digest,
                    Jsonb(body),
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

    async def record_progress(self, conn, request: StartAIRequest, count: int) -> None:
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
            for step in range(
                row["count"] + 1, min(count, request.budget.max_steps) + 1
            ):
                await enqueue_event(
                    conn,
                    request.investigation_id,
                    request.incident_id,
                    key=f"progress:{step}",
                    kind="investigation.progress",
                    data={
                        "step": step,
                        "tool_calls_count": step,
                        "summary": "Результат диагностического вызова обработан",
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
