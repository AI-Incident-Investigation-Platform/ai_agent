import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi import HTTPException
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from payment_demo import (
    BASELINE,
    CODE,
    CODE_ID,
    CODE_URL,
    DEMO_TIME,
    LOG_ID,
    LOG_MESSAGE,
    METRICS,
    ROOT_CAUSE,
    CompletedDemoModel,
    DemoCodeArgs,
    DemoMetricsArgs,
    PaymentDemoQwen,
    code_record,
    collect_demo_evidence,
    metric_points,
    payment_log,
    verify_demo_cause,
)
from psycopg import AsyncConnection, sql
from starlette.applications import Starlette
from starlette.routing import Mount

from ai_agent.agent import graph
from ai_agent.api.app import create_app
from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.core.config import Settings
from ai_agent.mcp.safe_tools import SCHEMAS, QueryPrometheusArgs, SearchLogsArgs
from ai_agent.persistence.checkpoints import (
    connect_checkpointer,
    investigation_checkpoint_config,
    migrate_checkpoints,
)
from ai_agent.persistence.runs import migrate_runs

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)
INVESTIGATIONS = "/internal/v1/investigations"


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_LLM") != "1", reason="Requires local llama-server"
)
def test_live_model_collects_mcp_evidence_and_writes_rca():
    run_investigation_demo(completed=False)


def test_verified_demo_writes_completed_rca(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True)
    assert "payments/repository.py:42" in result.report.summary
    assert "идемпотентного повтора" in result.report.root_cause
    code = next(item for item in result.evidence if item.source.source_type == "github")
    assert str(code.source.url).endswith("/payments/repository.py#L42")
    assert "return existing_payment" in code.excerpt
    assert code.id in result.hypotheses[0].evidence_ids
    assert any(
        "payments/repository.py:42" in action for action in result.report.remediation
    )


def test_missing_code_leaves_payment_investigation_inconclusive(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True, serve_code=False)
    assert result.report.root_cause is None
    assert {item.source.source_type for item in result.evidence} == {
        "loki",
        "prometheus",
    }


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_CODE") != "1", reason="Requires local llama-server"
)
def test_live_model_investigates_payment_code(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True, live_code=True)
    (action,) = result.report.remediation
    assert "payments/repository.py" in action and "42" in action
    assert "```" not in action
    (regression_test,) = result.report.prevention
    assert "повтор" in regression_test.casefold()


def enable_payment_code_tool(monkeypatch):
    monkeypatch.setitem(SCHEMAS, "github_get_file", DemoCodeArgs)
    monkeypatch.setitem(SCHEMAS, "query_prometheus", DemoMetricsArgs)
    monkeypatch.setattr(graph, "collect_evidence", collect_demo_evidence)


def run_investigation_demo(
    *, completed: bool, live_code: bool = False, serve_code: bool = True
) -> AIResultCallback:
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a dedicated PostgreSQL test database")
    request = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    retained_schema = os.getenv("AI_AGENT_TEST_RETAINED_SCHEMA")
    if retained_schema:
        request = request.model_copy(update={"investigation_id": uuid4()})
    calls = []

    async def list_tools(_context, _params):
        names = ["search_logs"]
        if completed:
            names.extend(["query_prometheus", "github_get_file"])
        return types.ListToolsResult(
            tools=[
                types.Tool(name=name, inputSchema=SCHEMAS[name].model_json_schema())
                for name in names
            ]
        )

    async def call_tool(_context, params):
        if completed and params.name == "github_get_file":
            args = DemoCodeArgs.model_validate(params.arguments)
            calls.append(args)
            if serve_code:
                print(
                    f"MCP github_get_file → {args.path} @ {args.ref}\n{CODE}",
                    flush=True,
                )
                return tool_result(
                    "github",
                    CODE_ID,
                    f"Source file {args.path}",
                    [code_record()],
                    url=CODE_URL,
                )
            print(
                "MCP github_get_file → снимок развёрнутого коммита недоступен",
                flush=True,
            )
            return tool_result("github", CODE_ID, "Snapshot unavailable", [])
        if completed and params.name == "query_prometheus":
            args = QueryPrometheusArgs.model_validate(params.arguments)
            calls.append(args)
            if args.query_id not in METRICS:
                return tool_result(
                    "prometheus", None, "No synthetic data for this metric", []
                )
            source_id, _, summary = METRICS[args.query_id]
            print(f"MCP query_prometheus ({args.query_id}) → {summary}", flush=True)
            return tool_result(
                "prometheus",
                source_id,
                summary,
                [
                    {
                        "labels": {
                            "project_id": args.project_id,
                            "environment_id": args.environment_id,
                        },
                        "points": metric_points(args.query_id),
                    }
                ],
            )
        assert params.name == "search_logs"
        args = SearchLogsArgs.model_validate(params.arguments)
        calls.append(args)
        record = payment_log()
        if not completed:
            record = {
                name: record[name]
                for name in ("log_id", "timestamp", "service_name", "level", "message")
            }
        if (
            completed
            and args.query.casefold()
            not in " ".join(str(value) for value in record.values()).casefold()
        ):
            print(f"MCP search_logs ({args.query!r}) → совпадений нет", flush=True)
            return tool_result("loki", LOG_ID, "No matching records", [])
        print(
            f"MCP search_logs → {record['timestamp']} payment-service {LOG_MESSAGE}",
            flush=True,
        )
        if completed:
            print(f"  {record['stack']} @ {record['ref']}", flush=True)
        return tool_result("loki", LOG_ID, LOG_MESSAGE, [record])

    if completed:
        print(
            "Локальный инцидент. Логи, метрики и репозиторий синтетические.",
            flush=True,
        )
        print(f"Alert → {request.alert_summary} · {BASELINE} – {DEMO_TIME}", flush=True)

    async def run():
        mcp = Server("ai-agent-demo", on_list_tools=list_tools, on_call_tool=call_tool)
        sessions = StreamableHTTPSessionManager(mcp, json_response=True, stateless=True)
        app = Starlette(
            routes=[Mount("/", app=sessions.handle_request)],
            lifespan=lambda _: sessions.run(),
        )
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            sock.setblocking(False)
            settings = Settings(
                checkpoint_dsn=dsn,
                checkpoint_schema=retained_schema or f"ai_live_{uuid4().hex}",
                llm_action_mode="json_schema",
                mcp_url=f"http://127.0.0.1:{sock.getsockname()[1]}/mcp",
                mcp_token=None,
                auth_url=None,
                incidents_url=None,
            )
            server_task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if server_task.done():
                            server_task.result()
                            pytest.fail("The local MCP server failed to start")
                        await asyncio.sleep(0.01)
                return await verify_run(settings)
            finally:
                server.should_exit = True
                await server_task

    @asynccontextmanager
    async def demo_schema(settings):
        if retained_schema:
            yield
            return
        async with await AsyncConnection.connect(dsn, autocommit=True) as db:
            schema = sql.Identifier(settings.checkpoint_schema)
            await db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            try:
                yield
            finally:
                await db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

    async def verify_run(settings):
        async def authorize_demo(authorization, _action):
            if authorization != "Bearer local-demo":
                raise HTTPException(401, "Demo token required")

        app = create_app(settings, authorize=authorize_demo)
        async with demo_schema(settings):
            await migrate_checkpoints(settings)
            await migrate_runs(settings)
            model = None
            if completed:
                model = PaymentDemoQwen(settings) if live_code else CompletedDemoModel()
            worker = RunWorker(
                settings,
                model=model,
                verify_hypothesis=verify_demo_cause if completed else None,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://ai-demo",
                headers={"Authorization": "Bearer local-demo"},
            ) as client:
                health = await client.get("/health")
                ready = await client.get("/ready")
                assert health.status_code == ready.status_code == 200
                print("AI API → /health 200, /ready 200", flush=True)
                start = await client.post(
                    INVESTIGATIONS,
                    json=request.model_dump(mode="json", by_alias=True),
                    headers={
                        "Idempotency-Key": str(request.investigation_id),
                        "X-Request-ID": "terminal-demo",
                    },
                )
                assert start.status_code == 202
                assert start.json()["status"] == "pending"
                print(
                    f"Start → 202 pending · {start.json()['investigation_id']}",
                    flush=True,
                )
                assert await worker.run_once()
                stored = await client.get(
                    f"{INVESTIGATIONS}/{request.investigation_id}/result"
                )
                assert stored.status_code == 200
                result = AIResultCallback.model_validate(stored.json())
            async with connect_checkpointer(settings) as saver:
                saved = await saver.aget_tuple(
                    investigation_checkpoint_config(request.investigation_id)
                )
            terminal_reason = saved.checkpoint["channel_values"]["terminal_reason"]

        assert calls, f"Model did not call MCP; status={result.status}"
        assert all(args.project_id == str(request.project_id) for args in calls)
        assert len({args.model_dump_json() for args in calls}) == len(calls)
        assert result.report is not None
        print("RCA из PostgreSQL → GET /result 200")
        print(
            json.dumps(
                {
                    "investigation_id": str(result.investigation_id),
                    "status": result.status,
                    "summary": result.report.summary,
                    "root_cause": result.report.root_cause,
                    "remediation": result.report.remediation,
                    "prevention": result.report.prevention,
                    "mcp_calls": len(calls),
                    "evidence": [
                        {
                            **item.source.model_dump(
                                mode="json",
                                include={
                                    "source_type",
                                    "source_id",
                                    "observed_at",
                                    "url",
                                },
                                exclude_none=True,
                            ),
                            "summary": item.summary,
                        }
                        for item in result.evidence
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )

        expected_completed = completed and serve_code
        assert result.status == ("completed" if expected_completed else "inconclusive")
        assert result.report.root_cause == (ROOT_CAUSE if expected_completed else None)
        expected_sources = {LOG_ID}
        if completed:
            expected_sources.update(source_id for source_id, _, _ in METRICS.values())
        if expected_completed:
            expected_sources.add(CODE_ID)
        assert {item.source.source_id for item in result.evidence} == expected_sources
        if expected_completed:
            hypothesis = next(
                item for item in result.hypotheses if item.status == "supported"
            )
            assert set(hypothesis.evidence_ids) == {item.id for item in result.evidence}
        assert set(result.report.evidence_ids) == {item.id for item in result.evidence}
        assert result.timeline
        assert terminal_reason == "agent_finished"
        assert result.report.symptoms
        return result

    return asyncio.run(run())


def tool_result(source_type, source_id, summary, items, *, url=None):
    return types.CallToolResult(
        content=[],
        structuredContent={
            "status": "ok" if items else "empty",
            "summary": summary,
            "source_refs": (
                [
                    {
                        "source_type": source_type,
                        "source_id": source_id,
                        "observed_at": DEMO_TIME,
                        "url": url,
                    }
                ]
                if items
                else []
            ),
            "items": items,
            "truncated": False,
        },
    )
