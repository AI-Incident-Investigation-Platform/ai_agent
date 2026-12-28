import asyncio
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
investigation_id: ContextVar[str | None] = ContextVar("investigation_id", default=None)
_FIELDS = (
    "path",
    "method",
    "status_code",
    "investigation_id",
    "outcome",
    "error_type",
    "duration_ms",
    "operation",
    "node",
    "step",
    "max_steps",
    "tool_calls_count",
    "max_tool_calls",
    "tool_name",
    "tool_call_id",
    "response_bytes",
    "prompt_tokens",
    "context_compacted",
    "event_id",
    "sequence",
    "attempt",
    "callback_kind",
    "terminal_reason",
    "evidence_count",
    "pending_runs",
    "recovered",
)


def log_event(
    logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: object
) -> None:
    fields.setdefault("investigation_id", investigation_id.get())
    fields.setdefault("request_id", request_id.get())
    logger.log(level, event, extra=fields)


@contextmanager
def timed_event(
    logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: object
) -> Iterator[dict[str, object]]:
    start = perf_counter()
    fields.setdefault("outcome", "ok")
    try:
        yield fields
    except asyncio.CancelledError:
        fields["outcome"] = "canceled"
        raise
    except Exception as exc:
        fields.update(outcome="error", error_type=type(exc).__name__)
        level = max(level, logging.WARNING)
        raise
    finally:
        fields["duration_ms"] = round((perf_counter() - start) * 1000, 3)
        log_event(logger, event, level=level, **fields)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", request_id.get()),
        }
        payload.update(
            (field, value)
            for field in _FIELDS
            if isinstance(
                value := getattr(record, field, None), (str, bool, int, float)
            )
        )
        if record.exc_info and record.exc_info[0] is not None:
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str) -> None:
    logger = logging.getLogger("ai_agent")
    logger.setLevel(level.upper())
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
