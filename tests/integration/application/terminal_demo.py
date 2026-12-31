import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi import HTTPException
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from psycopg import AsyncConnection, sql
from starlette.applications import Starlette
from starlette.routing import Mount

from ai_agent.api.app import create_app
from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.services.run_worker import RunWorker
from ai_agent.core.config import Settings
from ai_agent.mcp.safe_tools import SCHEMAS, CodeSearchArgs, source_schema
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


def demo_request() -> StartAIRequest:
    request = StartAIRequest.model_validate_json(EXAMPLE.read_text())
    if os.getenv("AI_AGENT_TEST_RETAINED_SCHEMA"):
        request = request.model_copy(update={"investigation_id": uuid4()})
    return request


@asynccontextmanager
async def serve_mcp(list_tools, dispatch):
    mcp = Server("ai-agent-demo", on_list_tools=list_tools, on_call_tool=dispatch)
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
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if server_task.done():
                        server_task.result()
                        pytest.fail("The local MCP server failed to start")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await server_task


def run_terminal_demo(
    request: StartAIRequest,
    *,
    tool_names,
    call_tool,
    calls,
    model_factory=None,
    verify_hypothesis=None,
    knowledge_tools=None,
    deployed_source=None,
) -> AIResultCallback:
    dsn = os.getenv("AI_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a dedicated PostgreSQL test database")
    retained_schema = os.getenv("AI_AGENT_TEST_RETAINED_SCHEMA")

    async def run():
        rag_calls = []
        schemas = dict(SCHEMAS)
        if deployed_source:
            schemas["github_search_code"] = CodeSearchArgs
            schemas["github_get_file"] = source_schema(deployed_source)

        wire_schemas = {
            name: schema.model_json_schema() for name, schema in schemas.items()
        }
        if "github_compare_commits" in tool_names:
            catalog = json.loads(
                (EXAMPLE.parents[1] / "mcp/tool-catalog.json").read_text()
            )
            wire_schemas["github_compare_commits"] = catalog["tools"][
                "github_compare_commits"
            ]["inputSchema"]

        async def list_tools(_context, _params):
            return types.ListToolsResult(
                tools=[
                    types.Tool(name=name, inputSchema=wire_schemas[name])
                    for name in tool_names
                ]
                + (knowledge_tools.descriptors() if knowledge_tools else [])
            )

        async def dispatch(context, params):
            if knowledge_tools and params.name in {
                "search_docs",
                "search_similar_incidents",
            }:
                response = await knowledge_tools.call(params.name, params.arguments)
                payload = response.structured_content
                if not payload or payload["status"] != "ok":
                    rag_calls.append(None)
                    print(f"MCP {params.name} → нет доступных подсказок")
                    return response
                item = payload["items"][0]
                ref = payload["source_refs"][0]
                rag_calls.append(ref["source_id"])
                print(
                    f"MCP {params.name} → {ref['metadata']['path']} "
                    f"· версия {ref['metadata']['version']} "
                    f"· сходство {item['score']:.3f}\n"
                    f"  {item.get('excerpt') or item.get('summary')}",
                    flush=True,
                )
                return response
            return await call_tool(context, params)

        async with serve_mcp(list_tools, dispatch) as url:
            settings = Settings(
                checkpoint_dsn=dsn,
                deployed_source=deployed_source,
                checkpoint_schema=retained_schema or f"ai_live_{uuid4().hex}",
                llm_action_mode="json_schema",
                mcp_url=url,
                mcp_token=None,
                auth_url=None,
                incidents_url=None,
            )
            if knowledge_tools:
                settings = settings.model_copy(
                    update={
                        "rag_enabled": True,
                        "rag_source": "mcp",
                        "rag_access": frozenset({"docs", "incidents"}),
                        "rag_path": None,
                    }
                )
            return await verify_run(settings, rag_calls)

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

    async def verify_run(settings, rag_calls):
        async def authorize_demo(authorization, _action):
            if authorization != "Bearer local-demo":
                raise HTTPException(401, "Demo token required")

        app = create_app(settings, authorize=authorize_demo)
        async with demo_schema(settings):
            await migrate_checkpoints(settings)
            await migrate_runs(settings)
            worker = RunWorker(
                settings,
                model=model_factory(settings) if model_factory else None,
                verify_hypothesis=verify_hypothesis,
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
                started = perf_counter()
                assert await worker.run_once()
                elapsed = perf_counter() - started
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
            for review in saved.checkpoint["channel_values"].get(
                "hypothesis_history", []
            ):
                if review["outcome"] == "rejected":
                    print(f"Отклонено · {review['check']} · {review['reason']}")
                    if review["question"]:
                        print(f"Вопрос на шаге {review['step']} · {review['question']}")
            if knowledge_tools:
                assert 2 <= len(rag_calls) <= 4
                assert saved.checkpoint["channel_values"]["tool_calls_count"] == len(
                    calls
                ) + len(rag_calls)
                assert not set(rag_calls).intersection(
                    e.source.source_id for e in result.evidence
                )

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
                    "causal_chain": result.report.causal_chain,
                    "limitations": result.report.limitations,
                    "remediation": result.report.remediation,
                    "prevention": result.report.prevention,
                    "mcp_calls": len(calls) + len(rag_calls),
                    "worker_seconds": round(elapsed, 2),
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

        assert set(result.report.evidence_ids) == {item.id for item in result.evidence}
        assert result.timeline
        assert terminal_reason == "agent_finished", terminal_reason
        assert result.report.symptoms
        return result

    return asyncio.run(run())


def tool_result(source_type, source_id, summary, items, *, observed_at, url=None):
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
                        "observed_at": observed_at,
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
