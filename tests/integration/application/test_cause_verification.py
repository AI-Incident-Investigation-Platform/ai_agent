import json
import os

import pytest
from terminal_demo import demo_request, run_terminal_demo, tool_result

from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.safe_tools import SCHEMAS

AT = "2026-10-19T14:35:08Z"


class Model:
    def __init__(self, query):
        self.query = query

    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[-1].content)
        if "scope" not in data:
            answer = {
                "symptom_evidence_ids": [e["id"] for e in data["evidence"]],
                "root_cause_hypothesis_id": next(
                    (h["id"] for h in data["hypotheses"] if h["status"] == "supported"),
                    None,
                ),
            }
        elif not data["observations"]:
            answer = {
                "kind": "action",
                "name": "search_logs",
                "arguments": {"query": "error", "limit": 10},
            }
        elif len(data["observations"]) == 1:
            answer = {
                "kind": "action",
                "name": "query_prometheus",
                "arguments": {
                    "query_id": self.query,
                    "step_seconds": 60,
                    "max_series": 1,
                },
            }
        else:
            answer = {"kind": "finish", "reason": "Sources checked"}
        return ChatCompletion(json.dumps(answer))


def investigate(alert, message, query, value, *, live=False):
    request = demo_request().model_copy(update={"alert_summary": alert})
    calls = []

    async def call_tool(_context, params):
        args = SCHEMAS[params.name].model_validate(params.arguments)
        calls.append(args)
        if params.name == "search_logs":
            return tool_result(
                "loki",
                "log-a",
                message,
                [
                    {
                        "log_id": "log-a",
                        "timestamp": AT,
                        "service_name": "orders",
                        "level": "error",
                        "message": message,
                    }
                ],
                observed_at=AT,
            )
        points = [
            {"at": "2026-10-19T14:34:08Z", "value": 0},
            {"at": AT, "value": value if args.query_id == query else 0},
        ]
        return tool_result(
            "prometheus",
            args.query_id,
            args.query_id,
            [
                {
                    "labels": {
                        "project_id": args.project_id,
                        "environment_id": args.environment_id,
                        "service_id": args.service_ids[0],
                    },
                    "points": points,
                }
            ],
            observed_at=AT,
        )

    return run_terminal_demo(
        request,
        tool_names=["search_logs", "query_prometheus"],
        call_tool=call_tool,
        calls=calls,
        model_factory=None if live else lambda _: Model(query),
    )


POOL = (
    "orders HTTP 500 spike",
    "HTTP 500: PostgreSQL connection pool timeout",
    "db_pool_timeouts",
)


@pytest.mark.parametrize(
    "case", [POOL, ("orders restarting", "OOMKilled", "pod_restarts")]
)
@pytest.mark.parametrize("value", [0, 1])
def test_worker_checks_the_cause_against_telemetry(case, value):
    result = investigate(*case, value)
    if value:
        assert result.status == "completed"
        assert set(result.hypotheses[0].evidence_ids) == {e.id for e in result.evidence}
        assert "утечк" not in result.report.root_cause.lower()
    else:
        assert result.status == "inconclusive"
        assert result.report.root_cause is None


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_CAUSE") != "1", reason="Requires local Qwen"
)
def test_live_worker_verification():
    result = investigate(
        "orders HTTP 500 spike. Check logs and db_pool_timeouts.",
        *POOL[1:],
        2,
        live=True,
    )
    assert result.status == "completed"
