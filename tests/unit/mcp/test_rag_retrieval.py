import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import Settings
from ai_agent.mcp.client import MCPToolError, ToolResult
from ai_agent.mcp.retrieval import KnowledgeSearch

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)


@pytest.fixture
def state():
    return to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_bytes()))


class Tools:
    def __init__(self):
        self.calls = []
        self.past = str(uuid4())

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == "search_docs":
            raise MCPToolError
        return ToolResult(
            status="ok",
            summary="match",
            truncated=False,
            items=[{"incident_id": self.past, "summary": "pool leak", "score": 0.9}],
            source_refs=[
                {
                    "source_type": "incident_memory",
                    "source_id": self.past,
                    "metadata": {
                        "path": "history/db.md",
                        "version": 2,
                        "start": 0,
                        "end": 9,
                    },
                }
            ],
        )


def lookup(state, tools, **options):
    settings = Settings(
        _env_file=None,
        rag_source="mcp",
        rag_enabled=True,
        rag_access={"docs", "incidents"},
        **options,
    )
    search = KnowledgeSearch(
        settings, state["context"], tools, {"search_docs", "search_similar_incidents"}
    )
    return search


def test_on_demand_lookup_after_failure_keeps_memory_separate(state):
    tools = Tools()
    search = lookup(state, tools)
    assert not tools.calls and not search.hints
    args = {"project_id": str(state["context"].project_id), "query": "pool timeout"}
    assert asyncio.run(search.execute("search_docs", args))["status"] == "error"
    response = asyncio.run(search.execute("search_similar_incidents", args))
    assert response == {
        "status": "ok",
        "items": [],
        "source_refs": [],
        "truncated": False,
    }
    assert [h["source_id"] for h in search.hints] == [tools.past]
    assert tools.calls[0][1] == args | {"limit": 1}
    assert state["evidence"] == []


def test_current_incident_cannot_supply_history(state):
    tools = Tools()
    tools.past = str(state["context"].incident_id)
    search = lookup(state, tools)
    args = {"project_id": str(state["context"].project_id), "query": "pool timeout"}
    asyncio.run(search.execute("search_similar_incidents", args))
    assert not search.hints


@pytest.mark.parametrize("same_id", [True, False])
def test_duplicate_document_or_text_is_not_added_twice(state, same_id):
    tools = Tools()
    search = lookup(state, tools)
    search.hints.append(
        {
            "source_id": tools.past if same_id else str(uuid4()),
            "type": "docs_rag",
            "text": "old" if same_id else "POOL   leak",
        }
    )
    args = {
        "project_id": str(state["context"].project_id),
        "query": "unreleased connection",
    }
    result = asyncio.run(search.execute("search_similar_incidents", args))
    assert result["status"] == "empty"
    assert len(search.hints) == 1


def test_server_binds_search_to_authorized_context(state, tmp_path, monkeypatch):
    pytest.importorskip("qdrant_client")
    from ai_agent.mcp.knowledge_tools import KnowledgeTools

    context = state["context"]
    settings = Settings(
        _env_file=None,
        rag_enabled=True,
        rag_source="local",
        rag_path=tmp_path,
        rag_access={"docs"},
        rag_project_id=context.project_id,
        rag_environment_id=context.environment_id,
    )
    server = KnowledgeTools(settings, context)
    assert [tool.name for tool in server.descriptors()] == ["search_docs"]
    monkeypatch.setattr(
        server, "_search", lambda *_: pytest.fail("Unauthorized search")
    )
    args = {"project_id": str(context.project_id), "query": "pool timeout"}
    for name, changes in (
        ("search_similar_incidents", {}),
        ("search_docs", {"project_id": str(uuid4())}),
        ("search_docs", {"environment_id": str(uuid4())}),
    ):
        result = asyncio.run(server.call(name, args | changes))
        assert result.is_error
        assert not result.structured_content
    other = context.model_copy(update={"environment_id": uuid4()})
    assert KnowledgeTools(settings, other).descriptors() == []


def test_search_rejects_ungranted_source_scope_override_and_secrets(state):
    tools = Tools()
    context = state["context"]
    settings = Settings(
        _env_file=None, rag_enabled=True, rag_source="mcp", rag_access={"docs"}
    )
    search = KnowledgeSearch(
        settings, context, tools, {"search_docs", "search_similar_incidents"}
    )
    assert set(search.schemas) == {"search_docs"}
    args = {"project_id": str(context.project_id), "query": "pool timeout"}
    for name, changes in (
        ("search_similar_incidents", {}),
        ("search_docs", {"project_id": str(uuid4())}),
        ("search_docs", {"query": "token=example"}),
        ("search_docs", {"query": " "}),
        ("search_docs", {"query": "a" * 241}),
        ("search_docs", {"limit": 10}),
    ):
        with pytest.raises(ValueError):
            asyncio.run(search.execute(name, args | changes))
    assert not tools.calls


def test_refinement_needs_new_evidence_and_reserves_diagnostic_budget(state):
    from ai_agent.mcp.retrieval import available_searches

    assert not available_searches(state)
    check = {"tool_name": "search_logs", "status": "ok"}
    lookup = {"tool_name": "search_docs", "status": "ok"}
    state.update(
        observations=[check],
        evidence=[{"id": "log"}],
        hypothesis_history=[{"outcome": "pending"}],
    )
    assert not available_searches(state)
    state["hypothesis_history"][-1]["outcome"] = "observed"
    assert available_searches(state)
    state["observations"].append(lookup)
    assert not available_searches(state)
    state["observations"].append(check)
    assert available_searches(state) == {"search_similar_incidents"}
    state["observations"][-1] = {**check, "progress": False}
    assert not available_searches(state)
    state["observations"][-1] = check
    state["tool_calls_count"] = state["budget"].max_tool_calls - 1
    assert not available_searches(state)
    state["tool_calls_count"] = 4
    state["observations"].extend(
        [{"tool_name": "search_similar_incidents", "status": "ok"}, check]
    )
    assert not available_searches(state)


def test_local_search_is_lazy_and_bound_to_environment(state, tmp_path, monkeypatch):
    pytest.importorskip("qdrant_client")
    from ai_agent.mcp.knowledge_tools import KnowledgeTools

    context = state["context"]
    settings = Settings(
        _env_file=None,
        rag_enabled=True,
        rag_source="local",
        rag_path=tmp_path,
        rag_access={"incidents"},
        rag_project_id=context.project_id,
        rag_environment_id=context.environment_id,
    )
    calls = []
    transport = Tools()
    original = asyncio.run(transport.call("search_similar_incidents", {}))
    transport.calls.clear()

    def search(self, name, params):
        calls.append((name, params.query))
        return original

    monkeypatch.setattr(KnowledgeTools, "_search", search)
    lookup = KnowledgeSearch(settings, context, transport, set())
    assert not calls
    assert set(lookup.schemas) == {"search_similar_incidents"}
    asyncio.run(
        lookup.execute(
            "search_similar_incidents",
            {"project_id": str(context.project_id), "query": "pool timeout"},
        )
    )
    assert calls == [("search_similar_incidents", "pool timeout")]
    assert lookup.hints[0]["source_id"] == transport.past
    assert not transport.calls
    other = context.model_copy(update={"environment_id": uuid4()})
    assert not KnowledgeSearch(settings, other, transport, set()).schemas
