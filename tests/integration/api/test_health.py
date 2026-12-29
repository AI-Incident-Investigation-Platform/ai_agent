import asyncio
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import Connection, sql

from ai_agent.api.app import create_app
from ai_agent.api.routes import health
from ai_agent.core.config import Settings
from ai_agent.persistence.checkpoints import CheckpointStorageError, migrate_checkpoints
from ai_agent.persistence.runs import migrate_runs


def test_health_returns_json_and_correlation_id():
    with TestClient(create_app(Settings(_env_file=None))) as client:
        response = client.get("/health", headers={"X-Request-ID": "test-123"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"] == "test-123"


def test_readiness_requires_storage_configuration():
    settings = Settings(checkpoint_dsn=None, checkpoint_schema=None, _env_file=None)
    with TestClient(create_app(settings)) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "storage_unconfigured"}


def test_readiness_hides_database_error_while_liveness_stays_ok(monkeypatch):
    @asynccontextmanager
    async def unavailable_storage(settings):
        raise CheckpointStorageError("private database credentials")
        yield

    monkeypatch.setattr(health, "connect_storage", unavailable_storage)
    settings = Settings(
        checkpoint_dsn="private-dsn", checkpoint_schema="ai_test", _env_file=None
    )
    with TestClient(create_app(settings)) as client:
        readiness = client.get("/ready", headers={"X-Request-ID": "ready-test"})
        liveness = client.get("/health")

    assert readiness.status_code == 503
    assert readiness.json() == {"detail": "storage_unavailable"}
    assert readiness.headers["X-Request-ID"] == "ready-test"
    assert liveness.status_code == 200
    assert liveness.json() == {"status": "ok"}


def test_readiness_deadline_also_bounds_database_cancellation(monkeypatch):
    @asynccontextmanager
    async def stalled_storage(settings):
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.1)
            raise AssertionError("Database cancellation exceeded the deadline")
        yield

    monkeypatch.setattr(health, "connect_storage", stalled_storage)
    monkeypatch.setattr(health, "_READY_TIMEOUT_SECONDS", 0.01)
    settings = Settings(
        checkpoint_dsn="unused-dsn", checkpoint_schema="ai_test", _env_file=None
    )
    with TestClient(create_app(settings)) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "storage_unavailable"}


def test_readiness_requires_run_registry_outbox_and_checkpoint_tables():
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set AI_AGENT_TEST_POSTGRES_DSN to a dedicated test database")
    schema_name = f"ai_test_{uuid4().hex}"
    schema = sql.Identifier(schema_name)
    settings = Settings(
        checkpoint_dsn=dsn, checkpoint_schema=schema_name, _env_file=None
    )

    with Connection.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            with TestClient(create_app(settings)) as client:
                response = client.get("/ready")
                assert response.status_code == 503
                assert response.json() == {"detail": "storage_unmigrated"}

                asyncio.run(migrate_checkpoints(settings))
                assert client.get("/ready").status_code == 503

                asyncio.run(migrate_runs(settings))
                response = client.get("/ready")
                assert response.status_code == 200
                assert response.json() == {"status": "ready"}

                db.execute(
                    sql.SQL("ALTER TABLE {}.ai_runs DROP COLUMN skill_snapshot").format(
                        schema
                    )
                )
                assert client.get("/ready").status_code == 503
                asyncio.run(migrate_runs(settings))
                assert client.get("/ready").status_code == 200

                for table in ("ai_callback_outbox", "checkpoint_writes"):
                    db.execute(
                        sql.SQL(
                            "ALTER TABLE {}.{} RENAME TO hidden_for_readiness"
                        ).format(schema, sql.Identifier(table))
                    )
                    assert client.get("/ready").status_code == 503
                    db.execute(
                        sql.SQL(
                            "ALTER TABLE {}.hidden_for_readiness RENAME TO {}"
                        ).format(schema, sql.Identifier(table))
                    )
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
