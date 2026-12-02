import asyncio
import os
import socket
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from psycopg import AsyncConnection, sql
from starlette.applications import Starlette
from starlette.routing import Mount

from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.core.config import Settings
from ai_agent.mcp.safe_tools import SearchLogsArgs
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

pytestmark = pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_LLM") != "1", reason="Requires local llama-server"
)


def test_live_model_collects_mcp_evidence_and_writes_rca():
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a dedicated PostgreSQL test database")
    request = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    calls = []

    async def list_tools(_context, _params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="search_logs", inputSchema=SearchLogsArgs.model_json_schema()
                )
            ]
        )

    async def call_tool(_context, params):
        assert params.name == "search_logs"
        args = SearchLogsArgs.model_validate(params.arguments)
        calls.append(args)
        return types.CallToolResult(
            content=[],
            structuredContent={
                "status": "ok",
                "summary": "Synthetic PostgreSQL connection acquisition timeout",
                "source_refs": [
                    {
                        "source_type": "loki",
                        "source_id": "demo-payment-log-1",
                        "observed_at": "2026-10-19T14:35:08Z",
                    }
                ],
                "items": [
                    {
                        "log_id": "demo-payment-log-1",
                        "timestamp": "2026-10-19T14:35:08Z",
                        "service_name": "payment-service",
                        "level": "error",
                        "message": "HTTP 500: PostgreSQL connection pool timeout",
                    }
                ],
                "truncated": False,
            },
        )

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
                checkpoint_schema=f"ai_live_{uuid4().hex}",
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
                await verify_run(settings)
            finally:
                server.should_exit = True
                await server_task

    async def verify_run(settings):
        async with await AsyncConnection.connect(dsn, autocommit=True) as db:
            schema = sql.Identifier(settings.checkpoint_schema)
            await db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            try:
                await migrate_checkpoints(settings)
                await migrate_runs(settings)
                worker = RunWorker(settings)
                await worker.registry.register(request, str(request.investigation_id))
                assert await worker.run_once()
                row = await worker.registry.read(request.investigation_id)
                result = AIResultCallback.model_validate(row["result"])
                async with connect_checkpointer(settings) as saver:
                    saved = await saver.aget_tuple(
                        investigation_checkpoint_config(request.investigation_id)
                    )
                terminal_reason = saved.checkpoint["channel_values"]["terminal_reason"]
            finally:
                await db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        assert calls, f"Model did not call MCP; status={result.status}"
        assert all(args.project_id == str(request.project_id) for args in calls)
        assert len({args.model_dump_json() for args in calls}) == len(calls)
        assert result.status == "inconclusive"
        assert result.report is not None
        assert result.report.root_cause is None
        assert result.evidence
        assert {item.source.source_id for item in result.evidence} == {
            "demo-payment-log-1"
        }
        assert set(result.report.evidence_ids) == {item.id for item in result.evidence}
        assert result.timeline
        assert terminal_reason == "agent_finished"
        assert result.report.symptoms
        print(
            f"Qwen → MCP Streamable HTTP: {len(calls)}; "
            f"Evidence: {len(result.evidence)}; RCA: {result.status}; "
            f"source: {result.evidence[0].source.source_id}"
        )

    asyncio.run(run())
