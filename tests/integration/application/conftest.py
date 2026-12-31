import asyncio
import os
from uuid import uuid4

import pytest
from psycopg import Connection, sql

from ai_agent.core.config import Settings
from ai_agent.persistence.checkpoints import migrate_checkpoints
from ai_agent.persistence.runs import migrate_runs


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
