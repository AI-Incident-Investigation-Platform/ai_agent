import asyncio
import json
import runpy
from pathlib import Path

import pytest

from ai_agent.agent.finalization import finalize_investigation
from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.agent.verification import verify_cause
from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import DeployedSource
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.client import MCPToolError, ToolResult
from ai_agent.mcp.safe_tools import SafeToolExecutor

ROOT = Path(__file__).resolve().parents[3]
REF = "a" * 40
FILES = {
    "app/api.py": "from .invoice import calculate\ndef handle(): return calculate()",
    "app/invoice.py": "from .rates import lookup\ndef calculate(): return lookup()",
    "app/rates.py": "def lookup():\n    raise MissingRateError('private_fixture')",
}


@pytest.mark.parametrize(
    "change",
    [
        "matching",
        "other_revision",
        "comment",
        "missing",
        "other_line",
        "diff_failure",
        "diff_other_text",
        "diff_exact",
    ],
)
def test_stack_location_requires_deployed_raise(change):
    demo = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    request = StartAIRequest.model_validate_json(
        (ROOT / "docs/contracts/examples/ai-start.request.json").read_text()
    ).model_copy(update={"alert_summary": "High5xxRate"})
    state = to_graph_state(request)
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository="shop/api",
        ref=REF,
        previous_ref="c" * 40 if change.startswith("diff_") else None,
    )
    stack = "\n".join(f'  File "{path}", line 2' for path in FILES)
    case = dict(
        query="error",
        source="log-1",
        trace_id="trace-1234",
        log=f"{stack}\nMissingRateError: conversion failed",
        metrics={"http_5xx_rate": [0, 8]},
        spans=[
            dict(
                span_id="span-1",
                operation="Invoice.Calculate",
                service_name="demo",
                started_at="2026-10-19T14:35:07.980Z",
                duration_ms=20,
            )
        ],
    )
    opened = []
    comparisons = []

    class Transport(demo["FixtureTelemetry"]):
        async def call(self, name, args):
            if name == "github_compare_commits":
                comparisons.append(args)
                if change == "diff_failure":
                    raise MCPToolError("Unavailable")
                line = (
                    FILES["app/rates.py"].splitlines()[1]
                    if change == "diff_exact"
                    else "    return other"
                )
                return ToolResult(
                    status="ok",
                    items=[
                        {
                            "base": args["base"],
                            "head": REF,
                            "repository": "shop/api",
                            "file_path": "app/rates.py",
                            "patch_excerpt": f"@@ -2 +2 @@\n-    return 1\n+{line}",
                        }
                    ],
                    source_refs=[{"source_type": "github", "source_id": "comparison"}],
                    summary="comparison",
                    truncated=False,
                )
            if name != "github_get_file":
                result = await super().call(name, args)
                if name == "get_trace":
                    result.source_refs[0].metadata.update(
                        {
                            "span_id": "span-1",
                            "status": "ERROR",
                            "exception.type": "MissingRateError",
                            "http.response.status_code": 500,
                        }
                    )
                return result
            path = args["path"]
            opened.append(path)
            text = FILES[path]
            if path == "app/rates.py":
                if change == "missing":
                    return ToolResult(
                        status="empty",
                        items=[],
                        source_refs=[],
                        summary="",
                        truncated=False,
                    )
                if change == "comment":
                    text = "def lookup():\n    pass # raise MissingRateError()"
            ref = "b" * 40 if change == "other_revision" else REF
            line = 1 if change == "other_line" else 2
            return ToolResult(
                status="ok",
                items=[
                    {**args, "ref": ref, "content_excerpt": text, "truncated": False}
                ],
                source_refs=[
                    {
                        "source_type": "github",
                        "source_id": f"shop/api/{ref}/{path}#L{line}",
                    }
                ],
                summary="source",
                truncated=False,
            )

    class Model(demo["FixtureModel"]):
        async def chat(self, messages, **options):
            data = json.loads(messages[1].content)
            hint = data.get("unverified_source", {})
            if hint.get("name") == "github_compare_commits":
                return ChatCompletion(json.dumps({"kind": "action", **hint}))
            if (
                "scope" in data
                and len(data["observations"]) >= 3
                and data.get("unread_imports")
            ):
                path = data["unread_imports"][0]
                return ChatCompletion(
                    json.dumps(
                        {
                            "kind": "action",
                            "name": "github_get_file",
                            "arguments": {
                                "repository": "shop/api",
                                "ref": REF,
                                "path": path,
                            },
                        }
                    )
                )
            return await super().chat(messages, **options)

    executor = SafeToolExecutor(state["context"], Transport(case), source)
    model = Model(case)
    graph = build_graph(
        ModelDecisions(model, executor.schemas, mode="json_schema"),
        executor,
        executor.schemas,
        verify_hypothesis=verify_cause,
    )
    final = asyncio.run(graph.ainvoke(state))
    result = asyncio.run(finalize_investigation(final, model, structured=True))
    assert opened == list(FILES)
    assert result.status == "completed"
    assert "MissingRateError" in result.report.root_cause
    assert "private_fixture" not in result.model_dump_json()
    assert len(comparisons) == int(change.startswith("diff_"))
    assert ("c" * 40 in str(result.report.causal_chain)) == (change == "diff_exact")
    if change == "matching" or change.startswith("diff_"):
        assert "app/rates.py:2" in str(result.report.remediation)
        assert REF in str(result.report.causal_chain)
        assert "релиз" in str(result.report.limitations)
        assert any(
            h.status == "rejected" and "app/api.py" in h.title
            for h in result.hypotheses
        )
    else:
        assert "app/rates.py:2" not in str(result.report.causal_chain)
        assert "не подтверждено" in str(result.report.limitations)
