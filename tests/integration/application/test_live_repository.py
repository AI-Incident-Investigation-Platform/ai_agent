import json
import os
import runpy
from pathlib import Path

import pytest
from mcp import types
from terminal_demo import demo_request, run_terminal_demo

from ai_agent.agent.verification import verify_cause
from ai_agent.core.config import DeployedSource
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.mcp.safe_tools import SafeToolExecutor

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_REPOSITORY") != "1", reason="Requires local Qwen"
)
def test_live_repository(tmp_path):
    demo = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    cases = json.loads((ROOT / "tests/fixtures/investigation_cases.json").read_text())
    case = next(c for c in cases if c["id"] == "release-verified")
    request = demo_request().model_copy(update={"alert_summary": case["alert"]})
    files = {
        ".env.example": "DB_HOST=localhost",
        ".env": "API_TOKEN=private_fixture_value",
        "src/index.ts": "import {db} from './config'; start(db, 'DB_HOST');",
        "src/config.ts": "export const db = process.env.DB_HOST;",
    }
    (tmp_path / ".env").write_text(files[".env"] + "\nDB_PORT=\n")
    (tmp_path / ".env.example").write_text(files[".env.example"] + "\nDB_PORT=5432\n")
    (tmp_path / "Startup.cs").write_text(
        'var h = Environment.GetEnvironmentVariable("DB_HOST") ?? throw err;'
    )
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository="shop/api",
        ref="f" * 40,
        workspace=tmp_path,
    )
    telemetry = demo["FixtureTelemetry"](case)
    schemas = SafeToolExecutor(request, telemetry, source).schemas
    calls = []
    opened = []

    class LiveModel(LlamaCppProvider):
        async def chat(self, messages, **options):
            assert "private_fixture_value" not in str(messages)
            return await super().chat(messages, **options)

    async def dispatch(_context, params):
        name, args = params.name, params.arguments
        calls.append(schemas[name].model_validate(args))
        print("MCP", name, args.get("path") or args.get("query_id") or "", flush=True)
        if name == "github_search_code":
            items = [
                {
                    "repository": source.repository,
                    "path": path,
                    "snippet": "matched",
                    "ref": source.ref,
                }
                for path, content in files.items()
                if path.endswith(".ts")
                and args["query"].lower() in (path + " " + content).lower()
            ][:1]
        elif name == "github_get_file":
            path = args["path"]
            opened.append(path)
            items = (
                [
                    {
                        "repository": source.repository,
                        "ref": source.ref,
                        "path": path,
                        "content_excerpt": files[path],
                        "truncated": False,
                    }
                ]
                if path in files
                else []
            )
        else:
            result = await telemetry.call(name, args)
            return types.CallToolResult(
                content=[],
                structuredContent=result.model_dump(mode="json", exclude_none=True),
            )
        return types.CallToolResult(
            content=[],
            structuredContent={
                "status": "ok" if items else "empty",
                "items": items,
                "truncated": False,
                "summary": "fixture",
                "source_refs": [],
            },
        )

    result = run_terminal_demo(
        request,
        tool_names=[
            "search_logs",
            "get_recent_deployments",
            "query_prometheus",
            "github_search_code",
            "github_get_file",
        ],
        call_tool=dispatch,
        calls=calls,
        model_factory=LiveModel,
        verify_hypothesis=verify_cause,
        deployed_source=source,
    )
    assert result.status == "completed" and "DB_HOST" in result.report.root_cause
    assert "private_fixture_value" not in result.model_dump_json()
    assert {e.source.source_type for e in result.evidence} == {
        "loki",
        "deployment",
        "prometheus",
    }
    assert "src/config.ts" in str(result.report.remediation)
    assert {".env", ".env.example"} <= set(opened)
    assert opened.index("src/index.ts") < opened.index("src/config.ts")
