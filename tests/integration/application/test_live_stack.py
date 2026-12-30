import json
import os
import runpy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp import types
from pydantic import BaseModel
from terminal_demo import demo_request, run_terminal_demo

from ai_agent.core.config import DeployedSource
from ai_agent.mcp.safe_tools import SafeToolExecutor

ROOT = Path(__file__).resolve().parents[3]
BASE, HEAD = "a" * 40, "b" * 40
REPO = "shop/billing"
FILES = {
    "src/api.ts": """import { calculate } from './invoice';
export function handle() {
  try { return calculate(); } catch (e) { throw e; }
}""",
    "src/invoice.ts": """import { lookup as rate } from './rates';
import { lookup as legacy } from './legacy';
export function calculate() { return rate(); }""",
    "src/rates.ts": """import { calculate } from './invoice';
export function lookup() {
  throw new MissingRateError("fixture-only");
}""",
    "src/legacy.ts": "export function lookup() { return 1; }",
}


class CompareRequest(BaseModel):
    project_id: str
    repository: str
    base: str
    head: str
    max_files: int


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_STACK") != "1", reason="Requires local Qwen"
)
@pytest.mark.parametrize("with_diff", [True, False], ids=["diff", "unavailable"])
def test_live_stack(with_diff):
    print("Сравнение ревизий", "доступно" if with_diff else "недоступно", flush=True)
    request = demo_request().model_copy(
        update={"alert_summary": "[FIRING] High5xxRate (service=demo)"}
    )
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository=REPO,
        ref=HEAD,
        previous_ref=BASE,
    )
    demo = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    telemetry = demo["FixtureTelemetry"](
        dict(
            source="invoice-log",
            trace_id="invoice-trace-123",
            log=(
                "MissingRateError: conversion failed\n"
                "    at lookup (src/rates.ts:3:3)\n"
                "    at calculate (src/invoice.ts:3:38)\n"
                "    at handle (src/api.ts:3:16)"
            ),
            spans=[
                dict(
                    span_id="invoice-span",
                    service_name="demo",
                    operation="Invoice.Calculate",
                    started_at="2026-10-19T14:35:07.980Z",
                    duration_ms=20,
                )
            ],
            metrics={"http_5xx_rate": [0, 8]},
        )
    )
    schemas = SafeToolExecutor(request, telemetry, source).schemas
    catalog = json.loads((ROOT / "docs/contracts/mcp/tool-catalog.json").read_text())[
        "tools"
    ]
    calls = []
    opened = []

    async def dispatch(_ctx, params):
        name, args = params.name, params.arguments
        print("MCP", name, args.get("path") or args.get("query_id") or "", flush=True)
        Draft202012Validator(catalog[name]["inputSchema"]).validate(args)
        result = {
            "status": "ok",
            "truncated": False,
            "summary": "fixture",
            "source_refs": [],
        }
        if name == "github_compare_commits":
            assert (
                args["base"] == BASE
                and args["head"] == HEAD
                and args["repository"] == REPO
            )
            calls.append(CompareRequest.model_validate(args))
            result["items"] = [
                dict(
                    repository=REPO,
                    base=BASE,
                    head=HEAD,
                    file_path="src/rates.ts",
                    patch_excerpt=(
                        "@@ -3 +3 @@\n-  return 1;\n"
                        '+  throw new MissingRateError("fixture-only");'
                    ),
                )
            ]
            result["source_refs"] = [
                dict(source_type="github", source_id=f"{REPO}/{BASE}...{HEAD}")
            ]
        else:
            calls.append(schemas[name].model_validate(args))
            if name == "github_get_file":
                path = args["path"]
                opened.append(path)
                result["items"] = [
                    dict(
                        repository=REPO,
                        ref=HEAD,
                        path=path,
                        content_excerpt=FILES[path],
                        truncated=False,
                    )
                ]
                result["source_refs"] = [
                    dict(source_type="github", source_id=f"{REPO}/{HEAD}/{path}#L3")
                ]
            else:
                response = await telemetry.call(name, args)
                if name == "get_trace" and response.source_refs:
                    response.source_refs[0].metadata.update(
                        {
                            "span_id": "invoice-span",
                            "status": "ERROR",
                            "exception.type": "MissingRateError",
                            "http.response.status_code": 500,
                        }
                    )
                result = response.model_dump(mode="json", exclude_none=True)
        Draft202012Validator(catalog[name]["outputSchema"]).validate(result)
        return types.CallToolResult(content=[], structuredContent=result)

    result = run_terminal_demo(
        request,
        tool_names=[
            "query_prometheus",
            "search_logs",
            "get_trace",
            "github_get_file",
            *(["github_compare_commits"] if with_diff else []),
        ],
        call_tool=dispatch,
        calls=calls,
        deployed_source=source,
    )
    assert result.status == "completed"
    assert set(opened) == set(FILES) - {"src/legacy.ts"} and len(opened) == 3
    assert "fixture-only" not in result.model_dump_json()
    assert "src/rates.ts:3" in str(result.report.remediation)
    assert all(f"{path}:3" in str(result.report.causal_chain) for path in opened)
    assert (BASE in str(result.report.causal_chain)) == with_diff
    assert any(
        h.status == "rejected" and "src/api.ts" in h.title for h in result.hypotheses
    )
    if not with_diff:
        assert "Нет точного diff" in str(result.report.limitations)
