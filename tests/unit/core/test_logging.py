import json
import logging
import sys

from ai_agent.core.logging import JsonFormatter, request_id


def test_json_log_contains_request_id():
    token = request_id.set("request-123")
    try:
        line = JsonFormatter().format(
            logging.LogRecord(
                "ai_agent.test", logging.INFO, __file__, 1, "done", (), None
            )
        )
    finally:
        request_id.reset(token)

    assert json.loads(line)["request_id"] == "request-123"


def test_json_log_keeps_safe_fields_without_exception_text():
    try:
        raise ValueError("postgres://user:private-auth-token@host/db")
    except ValueError:
        record = logging.LogRecord(
            "ai_agent.test",
            logging.ERROR,
            __file__,
            1,
            "storage failed",
            (),
            sys.exc_info(),
        )
    record.sequence = 2
    record.duration_ms = 9.0
    record.payload = {"authorization": "private-auth-token"}
    line = JsonFormatter().format(record)
    parsed = json.loads(line)
    assert parsed["error_type"] == "ValueError"
    assert parsed["sequence"] == 2
    assert parsed["duration_ms"] == 9.0
    assert "private-auth-token" not in line
