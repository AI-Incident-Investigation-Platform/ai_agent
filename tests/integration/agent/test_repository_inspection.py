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
from ai_agent.mcp.client import ToolResult
from ai_agent.mcp.safe_tools import SafeToolExecutor, ToolRejected

ROOT = Path(__file__).resolve().parents[3]
REQUEST = StartAIRequest.model_validate_json(
    (ROOT / "docs/contracts/examples/ai-start.request.json").read_bytes()
)
BINDING = dict(
    project_id=REQUEST.project_id,
    environment_id=REQUEST.environment_id,
    service_id=REQUEST.service_ids[0],
    repository="shop/api",
    ref="f" * 40,
)
PROJECT = {"project_id": str(REQUEST.project_id)}
FILE = {**PROJECT, "repository": "shop/api", "ref": "f" * 40}


def test_investigate_missing_setting(tmp_path):
    demo = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    cases = json.loads((ROOT / "tests/fixtures/investigation_cases.json").read_text())
    case = next(c for c in cases if c["id"] == "release-verified")
    state = to_graph_state(REQUEST.model_copy(update={"alert_summary": case["alert"]}))
    (tmp_path / ".env").write_text("API_TOKEN=private_fixture_value\nDB_PORT=\n")
    (tmp_path / ".env.example").write_text("DB_HOST=localhost\nDB_PORT=5432\n")
    (tmp_path / "Startup.cs").write_text(
        'var h = Environment.GetEnvironmentVariable("DB_HOST") ?? throw err;'
    )
    source = DeployedSource(**BINDING, workspace=tmp_path)
    files = {
        ".env.example": "DB_HOST=localhost",
        ".env": "API_TOKEN=private_fixture_value",
        "src/index.ts": "import {db} from './config';",
        "src/config.ts": "export const db = process.env.DB_HOST;",
    }

    class Transport(demo["FixtureTelemetry"]):
        async def call(self, name, args):
            if name == "github_search_code":
                items = [
                    {
                        "repository": "shop/api",
                        "path": "src/index.ts",
                        "snippet": "private_fixture_value",
                    },
                    {"repository": "other/api", "path": "other.ts"},
                    {"repository": "shop/api", "path": "stale.ts", "ref": "a" * 40},
                    {"repository": "shop/api", "path": "../outside"},
                ]
            elif name == "github_get_file":
                items = [
                    {**args, "content_excerpt": files[args["path"]], "truncated": False}
                ]
            else:
                return await super().call(name, args)
            return ToolResult(
                status="ok",
                items=items,
                truncated=False,
                summary="private_fixture_value",
                source_refs=[],
            )

    actions = iter(
        [
            *demo["checks"](case),
            ("github_search_code", {"query": "DB_HOST"}),
            ("github_get_file", {**FILE, "path": "src/index.ts"}),
        ]
    )

    class Model(demo["FixtureModel"]):
        async def chat(self, messages, **kwargs):
            assert "private_fixture_value" not in str(messages)
            payload = json.loads(messages[1].content)
            if "scope" not in payload:
                return await super().chat(messages, **kwargs)
            action = next(actions, None)
            if action is None and payload.get("unread_imports"):
                assert payload["unread_imports"] == ["src/config.ts"]
                action = (
                    "github_get_file",
                    {**FILE, "path": payload["unread_imports"][0]},
                )
            if action is None:
                return ChatCompletion('{"kind":"finish","reason":"checked"}')
            name, args = action
            if name in {
                "get_recent_deployments",
                "query_prometheus",
                "github_search_code",
            }:
                assert payload["unverified_source"]["name"] == name
                assert payload["unverified_source"]["arguments"] == args
            if args.get("path") == "src/index.ts":
                assert payload["unread_matches"] == ["src/index.ts"]
            return ChatCompletion(
                json.dumps(
                    {
                        "kind": "action",
                        "name": name,
                        "arguments": {
                            k: v for k, v in args.items() if k != "project_id"
                        },
                    }
                )
            )

    model = Model(case)
    executor = SafeToolExecutor(state["context"], Transport(case), source)
    graph = build_graph(
        ModelDecisions(model, executor.schemas, mode="json_schema"),
        executor,
        executor.schemas,
        verify_hypothesis=verify_cause,
    )
    final = asyncio.run(graph.ainvoke(state))
    assert "private_fixture_value" not in str(final)
    diagnostics = [o["diagnostic"] for o in final["observations"] if "diagnostic" in o]
    assert diagnostics[0]["comparisons"] == [
        {"path": ".env", "missing_in_env": ["DB_HOST"], "empty": ["DB_PORT"]}
    ]
    assert [d["path"] for d in diagnostics if "path" in d] == list(files)
    assert {"matches": ["src/index.ts"]} in diagnostics
    result = asyncio.run(finalize_investigation(final, model, structured=True))
    assert result.status == "completed"
    assert "private_fixture_value" not in result.model_dump_json()
    assert "Startup.cs" in result.report.remediation[0]
    assert "src/config.ts" in result.report.remediation[0]
    assert {e.source.source_type for e in result.evidence} == {
        "loki",
        "deployment",
        "prometheus",
    }
    print([o["tool_name"] for o in final["observations"]])
    print(result.status, result.report.root_cause, result.report.remediation)


def test_local_source_cannot_escape_or_read_links(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / ".env"
    outside.write_text("FOREIGN_KEY=example")
    (root / ".env").symlink_to(outside)
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "linked").hardlink_to(outside)
    (root / "binary").write_bytes(b"\x00")
    executor = SafeToolExecutor(
        to_graph_state(REQUEST)["context"],
        None,
        DeployedSource(**BINDING, workspace=root),
    )
    report = asyncio.run(executor.execute("inspect_workspace", PROJECT))
    assert report["status"] == "empty"
    assert "FOREIGN_KEY" not in str(report)
    with pytest.raises(OSError):
        asyncio.run(
            executor.execute("inspect_workspace", PROJECT | {"path": "link/.env"})
        )
    for path in ["../.env", "/etc/passwd", "%2e%2e/out", ".git/config", "a//b", "a\\b"]:
        with pytest.raises(ToolRejected):
            asyncio.run(executor.execute("github_get_file", FILE | {"path": path}))


def test_config_comparison_is_not_causal_proof(tmp_path):
    (tmp_path / ".env.example").write_text("DB_HOST=localhost")
    (tmp_path / ".env").write_text("OTHER=x")
    state = to_graph_state(REQUEST)
    executor = SafeToolExecutor(
        state["context"], None, DeployedSource(**BINDING, workspace=tmp_path)
    )

    class Model:
        async def chat(self, messages, **kwargs):
            return ChatCompletion('{"kind":"finish","reason":"checked"}')

    tools = {"inspect_workspace": executor.schemas["inspect_workspace"]}
    graph = build_graph(
        ModelDecisions(Model(), tools), executor, tools, verify_hypothesis=verify_cause
    )
    final = asyncio.run(graph.ainvoke(state))
    assert not final["evidence"]
    assert final["terminal_status"] == "inconclusive"


def test_workspace_only_does_not_require_a_fake_github_revision(tmp_path):
    scope = {k: v for k, v in BINDING.items() if k not in ("repository", "ref")}
    source = DeployedSource(**scope, workspace=tmp_path)
    executor = SafeToolExecutor(to_graph_state(REQUEST)["context"], None, source)
    assert "inspect_workspace" in executor.schemas
    assert "github_get_file" not in executor.schemas
    assert "github_search_code" not in executor.schemas
    (tmp_path / "Dockerfile").write_text("ENV SERVICE=${PAYMENT_HOST}")
    result = asyncio.run(executor.execute("inspect_workspace", PROJECT))
    assert result["diagnostic"]["files"]["Dockerfile"]["references"] == ["PAYMENT_HOST"]
    with pytest.raises(ValueError):
        DeployedSource(**scope, repository="shop/api")
    with pytest.raises(ValueError):
        DeployedSource(**scope, workspace="/")
