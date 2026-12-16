import json
import os

import pytest
from terminal_demo import demo_request, run_terminal_demo, tool_result

from ai_agent.core.config import DeployedSource
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.safe_tools import SCHEMAS, source_schema

AT = "2026-10-19T14:35:08Z"
BASE = "2026-10-19T14:34:08Z"
REVISION = "ab" * 20


class AdaptiveModel:
    def __init__(self, source):
        self.source = source

    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[-1].content)
        if "scope" not in data:
            supported = next(
                (h for h in data["hypotheses"] if h["status"] == "supported"), None
            )
            return ChatCompletion(
                json.dumps(
                    {
                        "root_cause_hypothesis_id": supported["id"]
                        if supported
                        else None,
                        "symptom_evidence_ids": [data["evidence"][0]["id"]],
                    }
                )
            )
        history = data.get("recent_checks", [])
        if history and history[-1]["outcome"] == "pending":
            assert not data["unread_imports"]
            return ChatCompletion('{"kind":"finish","reason":"File unavailable"}')
        if not history or data.get("open_questions"):
            path = self.source.path
            if history:
                assert history[-1]["outcome"] == "rejected"
                (path,) = [
                    p
                    for p in self.source.related_paths
                    if p in data["open_questions"][0]
                ]
            name = "github_get_file"
            args = {
                "repository": self.source.repository,
                "ref": self.source.ref,
                "path": path,
            }
        elif not any(r["check"] == "search_logs" for r in history):
            name, args = "search_logs", {"query": "timeout", "limit": 5}
        else:
            missing = [
                key
                for key in ("db_pool_checked_out", "http_5xx_rate")
                if not any(key in e["summary"] for e in data["evidence"])
            ]
            if not missing:
                return ChatCompletion('{"kind":"finish","reason":"Checked sources"}')
            name = "query_prometheus"
            args = {"query_id": missing[0], "step_seconds": 60, "max_series": 1}
        return ChatCompletion(
            json.dumps({"kind": "action", "name": name, "arguments": args})
        )


def run_case(entry, target, offset, *, live=False, missing=False):
    request = demo_request().model_copy(
        update={
            "alert_summary": f"Orders HTTP 500 at {entry}:3. "
            "Check whether this "
            "function acquires the connection directly. "
            "Follow its import if it delegates. "
            "Check logs, http_5xx_rate and db_pool_checked_out."
        }
    )
    source = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository="demo/checkout",
        ref=REVISION,
        path=entry,
        related_paths=("orders/cache.py", target),
    )
    schemas = {**SCHEMAS, "github_get_file": source_schema(source)}
    module = target[:-3].replace("/", ".")
    wrapper = (
        f"from {module} import persist\n"
        "async def submit(db):\n    return await persist(db)"
    )
    impl = (
        "\n" * offset
        + """async def persist(pool):
    conn = await pool.acquire()
    found = await lookup(conn)
    if found:
        return found
    await pool.release(conn)
"""
    )
    line = offset + 5
    calls = []
    print(f"Демо · синтетический инцидент · {request.alert_summary}", flush=True)

    async def call_tool(_ctx, params):
        args = schemas[params.name].model_validate(params.arguments)
        calls.append(args)
        if params.name == "github_get_file":
            print(f"MCP → {args.path}", flush=True)
            if args.path == "orders/cache.py" or (args.path == target and missing):
                return tool_result(
                    "github", None, "No matching code", [], observed_at=AT
                )
            number, content = (3, wrapper) if args.path == entry else (line, impl)
            print(content.strip(), flush=True)
            return tool_result(
                "github",
                f"{source.repository}/{REVISION}/{args.path}#L{number}",
                args.path,
                [
                    {
                        "repository": source.repository,
                        "ref": REVISION,
                        "path": args.path,
                        "content_excerpt": content,
                        "truncated": False,
                    }
                ],
                observed_at=AT,
            )
        if params.name == "search_logs":
            message = (
                "HTTP 500: PostgreSQL connection pool timeout "
                f"[unreleased at {target}:{line} ref={REVISION}]"
            )
            print(f"MCP → {message}", flush=True)
            return tool_result(
                "loki",
                "order-error",
                message,
                [
                    {
                        "log_id": "order-error",
                        "level": "error",
                        "timestamp": AT,
                        "message": message,
                        "service_name": "orders",
                    }
                ],
                observed_at=AT,
            )
        metric = args.query_id
        print(f"MCP → {metric}", flush=True)
        if metric not in {"http_5xx_rate", "db_pool_checked_out"}:
            return tool_result("prometheus", None, "No series", [], observed_at=AT)
        value = 12 if metric == "http_5xx_rate" else 24
        return tool_result(
            "prometheus",
            metric,
            metric,
            [
                {
                    "labels": {
                        "service_id": args.service_ids[0],
                        "project_id": args.project_id,
                        "environment_id": args.environment_id,
                        "capacity": "24",
                    },
                    "points": [{"at": BASE, "value": 0}, {"at": AT, "value": value}],
                }
            ],
            observed_at=AT,
        )

    result = run_terminal_demo(
        request,
        tool_names=["github_get_file", "search_logs", "query_prometheus"],
        call_tool=call_tool,
        calls=calls,
        deployed_source=source,
        model_factory=None if live else lambda _: AdaptiveModel(source),
    )
    files = [c.path for c in calls if hasattr(c, "path")]
    assert files.index(entry) < files.index(target)
    (rejected,) = [h for h in result.hypotheses if h.status == "rejected"]
    assert entry in rejected.title and target in rejected.explanation
    if missing:
        assert result.status == "inconclusive"
        assert result.report.root_cause is None
        assert any(target in gap for gap in result.report.limitations)
        assert files == [entry, target]
        return
    assert result.status == "completed"
    assert f"{target}:{line}" in result.report.root_cause
    (supported,) = [h for h in result.hypotheses if h.status == "supported"]
    assert not set(rejected.evidence_ids).intersection(supported.evidence_ids)


@pytest.mark.parametrize(
    "entry,target,offset",
    [
        ("orders/api.py", "orders/store.py", 0),
        ("billing/handler.py", "billing/adapters/database.py", 12),
    ],
)
def test_replan_from_import(entry, target, offset):
    run_case(entry, target, offset)


def test_missing_dependency_preserves_gap_and_rejected_hypothesis():
    run_case("orders/api.py", "orders/store.py", 0, missing=True)


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_REPLAN") != "1", reason="Requires Qwen"
)
def test_live_replan():
    run_case("orders/api.py", "orders/store.py", 7, live=True)
