import json
import os
import runpy
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from mcp import types
from terminal_demo import demo_request, run_terminal_demo

from ai_agent.agent.verification import verify_cause
from ai_agent.mcp.safe_tools import SCHEMAS

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_GRAFANA") != "1", reason="Requires local Qwen"
)
@pytest.mark.parametrize(
    "scenario", ["plain", "structured", "stack", "conflict", "redis"]
)
def test_live_grafana_alert(scenario):
    catalog = json.loads((ROOT / "docs/contracts/mcp/tool-catalog.json").read_text())[
        "tools"
    ]
    demo = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    cases = json.loads((ROOT / "tests/fixtures/investigation_cases.json").read_text())
    case = next(c for c in cases if c["id"] == "redis-verified")
    case["log"] = json.dumps(
        {
            "exception.type": "StackExchange.Redis.RedisConnectionException",
            "message": "No connection is active/available to service this operation",
            "http.response.status_code": 500,
        }
    )
    case["trace_id"] = "af09dc589e744ed183bbc4306a49b57f"
    case["spans"][0]["operation"] = "Redis CONNECT"
    expected = "Ошибка подключения к Redis"
    if scenario != "redis":
        suffix = uuid4().hex[:8]
        if scenario == "plain":
            expected = f"ZONE_{suffix}"
            operation = "Routing.Resolve"
            case["log"] = "Could not route parcel, destination outside delivery zone"
        elif scenario == "stack":
            expected = f"Billing.Rate{suffix}Exception"
            operation = "Invoice.Calculate"
            case["log"] = (
                f"ERROR {expected}: no exchange rate for EUR\n at {operation}()"
            )
        else:
            expected = f"SCHEMA_{suffix}"
            operation = "Events.Decode"
            case["log"] = json.dumps(
                {
                    "error": {"code": expected},
                    "msg": "Envelope lacks required schema version",
                    "TraceId": case["trace_id"],
                }
            )
        case["source"] = f"event-{suffix}"
        case["spans"][0]["operation"] = operation
        failure = {
            "span_id": "span-1",
            "status": "ERROR",
            "http.response.status_code": 500,
            "error.code" if scenario != "stack" else "exception.type": "OTHER"
            if scenario == "conflict"
            else expected,
        }
        print("Сценарий", scenario, expected, flush=True)
    telemetry = demo["FixtureTelemetry"](case)
    alert = "[FIRING:1] High5xxRate (service=demo) 8% of requests failed"
    print("Grafana (учебный алерт)", alert, flush=True)
    request = demo_request().model_copy(update={"alert_summary": alert})
    calls = []

    async def dispatch(_context, params):
        calls.append(SCHEMAS[params.name].model_validate(params.arguments))
        result = await telemetry.call(params.name, params.arguments)
        if scenario != "redis" and params.name == "get_trace" and result.source_refs:
            result.source_refs[0].metadata.update(failure)
        if scenario == "plain" and params.name == "search_logs":
            entry = result.items[0]
            entry["message"] = json.dumps(
                {"message": entry["message"], "span_id": "span-1", "status_code": 500}
            )
            ref = result.source_refs[0]
            for i in range(3):
                key = f"row-{i}"
                extra = dict(entry, log_id=key)
                if i == 2:
                    extra.update(message="ProbeError: old probe", trace_id="other-1234")
                result.items.append(extra)
                result.source_refs.append(ref.model_copy(update={"source_id": key}))
        print(
            "MCP",
            params.name,
            params.arguments.get("query_id", ""),
            result.status,
            flush=True,
        )
        payload = result.model_dump(mode="json", exclude_none=True)
        Draft202012Validator(catalog[params.name]["outputSchema"]).validate(payload)
        return types.CallToolResult(content=[], structuredContent=payload)

    result = run_terminal_demo(
        request,
        tool_names=[
            "search_logs",
            "query_prometheus",
            "get_trace",
            "get_recent_deployments",
        ],
        call_tool=dispatch,
        calls=calls,
        verify_hypothesis=verify_cause,
    )
    if scenario == "conflict":
        assert result.status == "inconclusive"
        assert result.report.root_cause is None
    else:
        assert result.status == "completed"
        assert expected in result.report.root_cause
        if scenario != "redis":
            assert operation in result.report.root_cause
    assert {e.source.source_type for e in result.evidence} == {
        "loki",
        "tempo",
        "prometheus",
    }
