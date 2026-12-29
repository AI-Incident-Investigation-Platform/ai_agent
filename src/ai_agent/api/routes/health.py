from anyio import fail_after
from fastapi import APIRouter, HTTPException, Request

from ai_agent.core.config import Settings
from ai_agent.persistence.checkpoints import CheckpointStorageError, connect_storage

router = APIRouter()
_READY_TIMEOUT_SECONDS = 2.0
_REQUIRED_TABLES = (
    "ai_runs",
    "ai_callback_outbox",
    "checkpoint_migrations",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
)


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
async def readiness(request: Request) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    if settings.checkpoint_dsn is None or settings.checkpoint_schema is None:
        raise HTTPException(503, "storage_unconfigured")

    try:
        # Keep the deadline active while the database driver handles cancellation.
        with fail_after(_READY_TIMEOUT_SECONDS):
            async with connect_storage(settings) as db:
                cursor = await db.execute(
                    """SELECT count(*) = %s AND EXISTS (
                           SELECT 1 FROM information_schema.columns
                           WHERE table_schema = %s AND table_name = 'ai_runs'
                             AND column_name = 'skill_snapshot'
                       ) AS ready
                       FROM pg_catalog.pg_tables
                       WHERE schemaname = %s AND tablename = ANY(%s::name[])""",
                    (
                        len(_REQUIRED_TABLES),
                        settings.checkpoint_schema,
                        settings.checkpoint_schema,
                        list(_REQUIRED_TABLES),
                    ),
                )
                row = await cursor.fetchone()
    except CheckpointStorageError, TimeoutError:
        raise HTTPException(503, "storage_unavailable") from None

    if row is None or not row["ready"]:
        raise HTTPException(503, "storage_unmigrated")
    return {"status": "ready"}
