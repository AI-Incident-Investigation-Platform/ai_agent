from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg.types.json import Jsonb

from ai_agent.application.contracts import AIResultCallback, InvestigationEvent
from ai_agent.application.delivery import DeliveryOutcome

_MAX_ATTEMPTS = 8


async def migrate_outbox(conn) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS ai_callback_outbox (
            event_id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES ai_runs(id),
            sequence integer NOT NULL CHECK (sequence >= 1),
            event_key text NOT NULL,
            kind text NOT NULL CHECK (kind IN ('event', 'result')),
            payload jsonb NOT NULL,
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            attempts integer NOT NULL DEFAULT 0,
            delivered_at timestamptz,
            failure_reason text,
            UNIQUE (run_id, sequence),
            UNIQUE (run_id, event_key)
        )
    """)
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS ai_callback_outbox_due
        ON ai_callback_outbox (next_attempt_at)
        WHERE delivered_at IS NULL AND failure_reason IS NULL
    """)
    await conn.execute("""
        INSERT INTO ai_callback_outbox
            (event_id, run_id, sequence, event_key, kind, payload,
             next_attempt_at, attempts, delivered_at, failure_reason)
        SELECT (result->>'event_id')::uuid, id, 1, 'result', 'result', result,
               COALESCE(next_delivery_at, now()), LEAST(delivery_attempts, 8),
               delivered_at,
               CASE WHEN delivery_attempts >= 8 AND delivered_at IS NULL
                    THEN 'attempts_exhausted' END
        FROM ai_runs WHERE result IS NOT NULL
        ON CONFLICT DO NOTHING
    """)


async def next_sequence(conn, run_id: UUID) -> int:
    row = await (
        await conn.execute(
            """SELECT COALESCE(max(sequence), 0) + 1 AS sequence
               FROM ai_callback_outbox WHERE run_id = %s""",
            (run_id,),
        )
    ).fetchone()
    return row["sequence"]


async def enqueue_event(
    conn,
    run_id: UUID,
    incident_id: UUID,
    *,
    key: str,
    kind: str,
    data: dict,
    occurred_at: datetime | None = None,
) -> None:
    event = InvestigationEvent(
        schema_version="1.0",
        event_id=uuid5(NAMESPACE_URL, f"{run_id}:event:{key}"),
        investigation_id=run_id,
        incident_id=incident_id,
        sequence=await next_sequence(conn, run_id),
        type=kind,
        occurred_at=(occurred_at or datetime.now(UTC)).astimezone(UTC),
        data=data,
    )
    await conn.execute(
        """INSERT INTO ai_callback_outbox
           (event_id, run_id, sequence, event_key, kind, payload)
           VALUES (%s, %s, %s, %s, 'event', %s)
           ON CONFLICT (run_id, event_key) DO NOTHING""",
        (
            event.event_id,
            run_id,
            event.sequence,
            key,
            Jsonb(event.model_dump(mode="json")),
        ),
    )


async def enqueue_result(conn, result: AIResultCallback) -> None:
    run_id = result.investigation_id
    await conn.execute(
        """INSERT INTO ai_callback_outbox
           (event_id, run_id, sequence, event_key, kind, payload)
           VALUES (%s, %s, %s, 'result', 'result', %s)""",
        (
            result.event_id,
            run_id,
            await next_sequence(conn, run_id),
            Jsonb(result.model_dump(mode="json")),
        ),
    )


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(300, 2 ** (attempts - 1)))


async def claim_callback(conn) -> dict | None:
    async with conn.transaction():
        await conn.execute(
            """UPDATE ai_callback_outbox SET failure_reason = 'attempts_exhausted'
               WHERE delivered_at IS NULL AND failure_reason IS NULL
                 AND attempts >= %s AND next_attempt_at <= now()""",
            (_MAX_ATTEMPTS,),
        )
        cursor = await conn.execute("""
            SELECT queued.event_id, queued.run_id, queued.sequence,
                   queued.kind, queued.payload, queued.attempts
            FROM ai_callback_outbox queued
            WHERE queued.delivered_at IS NULL AND queued.failure_reason IS NULL
              AND queued.next_attempt_at <= now()
              AND NOT EXISTS (
                  SELECT 1 FROM ai_callback_outbox earlier
                  WHERE earlier.run_id = queued.run_id
                    AND earlier.sequence < queued.sequence
                    AND earlier.delivered_at IS NULL AND earlier.failure_reason IS NULL
              )
            ORDER BY queued.next_attempt_at, queued.event_id
            LIMIT 1
        """)
        row = await cursor.fetchone()
        if row is None:
            return None
        row["attempts"] += 1
        await conn.execute(
            """UPDATE ai_callback_outbox
               SET attempts = %s, next_attempt_at = now() + %s
               WHERE event_id = %s""",
            (row["attempts"], _retry_delay(row["attempts"]), row["event_id"]),
        )
        return row


async def record_outcome(conn, row: dict, outcome: DeliveryOutcome) -> str:
    attempts = row["attempts"]
    delivered = outcome == DeliveryOutcome.ACKNOWLEDGED
    failure = None
    if outcome == DeliveryOutcome.REJECTED:
        failure = "callback_rejected"
    elif not delivered and attempts >= _MAX_ATTEMPTS:
        failure = "attempts_exhausted"
    await conn.execute(
        """UPDATE ai_callback_outbox
           SET delivered_at = CASE WHEN %s THEN now() END,
               failure_reason = %s, next_attempt_at = now() + %s
           WHERE event_id = %s""",
        (delivered, failure, _retry_delay(attempts), row["event_id"]),
    )
    return failure or outcome.value
