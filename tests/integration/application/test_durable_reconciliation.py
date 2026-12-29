import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from psycopg import Connection, sql

from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.core.config import Settings
from ai_agent.core.service_auth import CallbackDelivery
from ai_agent.llm.types import ChatCompletion
from ai_agent.persistence.checkpoints import (
    connect_storage,
    migrate_checkpoints,
)
from ai_agent.persistence.runs import migrate_runs

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)


@pytest.fixture
def persisted_settings():
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set AI_AGENT_TEST_POSTGRES_DSN to a dedicated test database")
    settings = Settings(
        checkpoint_dsn=dsn,
        checkpoint_schema=f"ai_test_{uuid4().hex}",
        _env_file=None,
    )
    schema = sql.Identifier(settings.checkpoint_schema)

    async def migrate() -> None:
        await migrate_checkpoints(settings)
        await migrate_runs(settings)

    with Connection.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            asyncio.run(migrate())
            yield settings
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def test_retry_after_lost_callback_ack_keeps_one_receiver_result(
    persisted_settings, monkeypatch
):
    settings = persisted_settings
    run = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    received_events = []
    accepted_results = {}
    result_attempts = []
    scopes = []

    def receiver(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        if request.url.host == "auth.test":
            assert request.url.path == "/internal/v1/oauth/token"
            assert request.headers["Authorization"].startswith("Basic ")
            form = parse_qs(request.content.decode())
            assert form["audience"] == ["main-ai-sink"]
            scopes.extend(form["scope"])
            return httpx.Response(200, json={"access_token": "fixture-token"})
        assert request.url.host == "receiver.test"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        body = json.loads(request.content)
        if request.url.path == "/internal/v1/ai/events":
            received_events.append(body)
            if len(received_events) == 1:
                return httpx.Response(503)
            return httpx.Response(202, json={"accepted": True})
        assert request.url.path == "/internal/v1/ai/results"
        result_attempts.append(request.content)
        event_id = body["event_id"]
        if event_id not in accepted_results:
            accepted_results[event_id] = body
            raise httpx.ReadTimeout("The receiver saved the result; its ACK was lost")
        return httpx.Response(202, json={"accepted": False, "deduplicated": True})

    transport = httpx.MockTransport(receiver)
    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **options: http_client(transport=transport, **options),
    )

    def worker() -> RunWorker:
        return RunWorker(
            settings,
            deliver=CallbackDelivery(
                "http://auth.test", "http://receiver.test", "fixture-secret"
            ),
        )

    async def retry_now(sequence: int) -> None:
        async with connect_storage(settings) as db:
            await db.execute(
                """UPDATE ai_callback_outbox SET next_attempt_at = now()
                   WHERE run_id = %s AND sequence = %s""",
                (run.investigation_id, sequence),
            )

    async def verify() -> None:
        initial = worker()
        await initial.registry.register(run, str(run.investigation_id))
        await initial.registry.request_cancel(run.investigation_id)
        assert await initial.run_once()
        stored = (await initial.registry.read(run.investigation_id))["result"]
        assert stored["status"] == "canceled"

        assert await initial.deliver_once()
        await retry_now(1)
        assert await initial.deliver_once()
        assert await initial.deliver_once()
        assert [event["sequence"] for event in received_events] == [1, 1, 2]
        assert received_events[0] == received_events[1]

        assert await initial.deliver_once()
        assert accepted_results == {stored["event_id"]: stored}
        async with connect_storage(settings) as db:
            cursor = await db.execute(
                """SELECT attempts, delivered_at, failure_reason FROM ai_callback_outbox
                   WHERE run_id = %s AND kind = 'result'""",
                (run.investigation_id,),
            )
            assert await cursor.fetchone() == {
                "attempts": 1,
                "delivered_at": None,
                "failure_reason": None,
            }

        restarted = worker()
        assert (await restarted.registry.read(run.investigation_id))["result"] == stored
        await retry_now(3)
        assert await restarted.deliver_once()
        assert not await restarted.deliver_once()
        assert result_attempts == [result_attempts[0]] * 2
        assert accepted_results == {stored["event_id"]: stored}
        assert scopes == ["incidents.ai.events"] * 3 + ["incidents.ai.results"] * 2

        async with connect_storage(settings) as db:
            cursor = await db.execute(
                """SELECT sequence, attempts, delivered_at IS NOT NULL AS delivered
                   FROM ai_callback_outbox WHERE run_id = %s ORDER BY sequence""",
                (run.investigation_id,),
            )
            assert await cursor.fetchall() == [
                {"sequence": 1, "attempts": 2, "delivered": True},
                {"sequence": 2, "attempts": 1, "delivered": True},
                {"sequence": 3, "attempts": 2, "delivered": True},
            ]

    asyncio.run(verify())


def test_cancel_after_result_preparation_writes_one_terminal_outcome(
    persisted_settings, monkeypatch
):
    run = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    attempted_statuses = []

    class Model:
        async def chat(self, messages, *, tools=None):
            return ChatCompletion('{"kind":"finish","reason":"No sources available"}')

    class EmptyMCP:
        async def discover(self):
            return ()

    @asynccontextmanager
    async def local_mcp(_settings):
        yield EmptyMCP()

    worker = RunWorker(persisted_settings, model=Model(), open_mcp=local_mcp)
    persist = worker.registry.finish

    async def cancel_before_first_commit(conn, result):
        attempted_statuses.append(result.status)
        if len(attempted_statuses) == 1:
            row = await worker.registry.request_cancel(run.investigation_id)
            assert row["status"] == "running"
        return await persist(conn, result)

    monkeypatch.setattr(worker.registry, "finish", cancel_before_first_commit)

    async def verify() -> None:
        await worker.registry.register(run, str(run.investigation_id))
        assert await worker.run_once()
        assert attempted_statuses == ["inconclusive", "canceled"]
        row = await worker.registry.read(run.investigation_id)
        assert row["status"] == row["result"]["status"] == "canceled"

        async with connect_storage(persisted_settings) as db:
            cursor = await db.execute(
                """SELECT event_key, payload FROM ai_callback_outbox
                   WHERE run_id = %s AND event_key IN ('terminal', 'result')
                   ORDER BY sequence""",
                (run.investigation_id,),
            )
            terminal, result = await cursor.fetchall()
            assert terminal["event_key"] == "terminal"
            assert terminal["payload"]["type"] == "investigation.canceled"
            assert result == {"event_key": "result", "payload": row["result"]}

    asyncio.run(verify())


@pytest.mark.parametrize("outcome", ["inconclusive", "canceled", "timed_out"])
def test_restart_before_first_checkpoint(persisted_settings, outcome):
    run = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    opened = []

    class Model:
        async def chat(self, messages, *, tools=None):
            return ChatCompletion('{"kind":"finish","reason":"No sources available"}')

    class EmptyMCP:
        async def discover(self):
            return ()

    @asynccontextmanager
    async def connect(_):
        opened.append(True)
        yield EmptyMCP()

    async def verify():
        worker = RunWorker(persisted_settings, model=Model(), open_mcp=connect)
        registry = worker.registry
        run_id = run.investigation_id
        await registry.register(run, str(run_id))
        async with registry.worker_session() as conn:
            first, abandoned = await registry.claim(conn)
            assert not abandoned
            if outcome == "timed_out":
                await conn.execute(
                    "UPDATE ai_runs SET deadline_at = now() WHERE id = %s", (run_id,)
                )
        if outcome == "canceled":
            await registry.request_cancel(run_id)
        assert await worker.run_once()
        row = await registry.read(run_id)
        assert row["started_at"] == first["started_at"]
        assert row["status"] == outcome
        assert len(opened) == (1 if outcome == "inconclusive" else 0)

    asyncio.run(verify())
