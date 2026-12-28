import asyncio
from pathlib import Path
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import Settings
from ai_agent.rag.context import load_knowledge

pytest.importorskip("qdrant_client")

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/contracts/examples/ai-start.request.json"
)


@pytest.fixture
def investigation(tmp_path, monkeypatch):
    context = to_graph_state(StartAIRequest.model_validate_json(EXAMPLE.read_bytes()))[
        "context"
    ]
    settings = Settings(
        _env_file=None,
        rag_enabled=True,
        rag_source="backend",
        rag_project_id=context.project_id,
        rag_environment_id=context.environment_id,
        rag_path=tmp_path,
        rag_access={"docs", "incidents"},
        auth_url="http://auth.test",
        auth_client_secret="fixture",
        content_url="http://content.test",
        incidents_url="http://incidents.test",
    )
    common = dict(
        project_id=str(context.project_id),
        environment_id=str(context.environment_id),
        service_ids=[str(context.service_ids[0])],
        version=1,
    )
    doc = dict(
        common,
        id=str(uuid4()),
        title="Pool",
        body="Check connections",
        rag_enabled=True,
    )
    past = dict(
        common,
        incident_id=str(uuid4()),
        investigation_id=str(uuid4()),
        review_id=str(uuid4()),
        decision="corrected",
        symptom="payment",
        root_cause="obsolete",
        corrected_root_cause="pool leak",
    )
    responses = {"content": [doc], "incidents": [past]}
    inputs = []

    def respond(request):
        if request.url.host == "auth.test":
            form = parse_qs(request.content.decode())
            audience = form["audience"][0]
            assert form["grant_type"] == ["client_credentials"]
            assert form["scope"] == [f"{audience}.rag.read"]
            return httpx.Response(200, json={"access_token": audience})
        if request.url.path == "/v1/embeddings":
            inputs.append(request.read())
            return httpx.Response(
                200, json={"model": "bge-m3", "data": [{"embedding": [1, 0]}]}
            )
        owner = request.url.host.split(".")[0]
        assert request.headers["authorization"] == "Bearer " + owner
        assert request.url.params["environment_id"] == str(context.environment_id)
        route = "runbooks" if owner == "content" else "reviewed-incidents"
        assert request.url.path == f"/internal/v1/projects/{context.project_id}/{route}"
        rows = responses[owner]
        if callable(rows):
            rows = rows(request.url.params.get("cursor"))
        if rows is None or request.url.params.get("cursor") == "broken":
            return httpx.Response(503)
        if isinstance(rows, dict):
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json={"items": rows, "next_cursor": None})

    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )

    def lookup(ctx=context):
        return asyncio.run(load_knowledge(settings, ctx))

    return lookup, context, responses, inputs


def test_refresh_is_scoped_and_honors_review_changes(investigation):
    lookup, ctx, rows, inputs = investigation
    hints = lookup()
    assert [hint["type"] for hint in hints] == ["docs_rag", "incident_memory"]
    assert "pool leak" in hints[1]["text"]
    assert not any(b"obsolete" in v for v in inputs)
    assert lookup(ctx.model_copy(update={"service_ids": [uuid4()]})) == []
    assert lookup(ctx.model_copy(update={"service_ids": []})) == []
    assert sum(b"Check connections" in v for v in inputs) == 1
    rows["content"][0].update(version=2, body="Check pool limit")
    rows["incidents"][0].update(decision="rejected", version=2)
    assert [h["version"] for h in lookup()] == [2]
    rows["content"][0]["rag_enabled"] = False
    assert lookup() == []


def test_incomplete_feed_never_serves_cached_hints(investigation):
    lookup, ctx, rows, _ = investigation
    assert len(lookup()) == 2
    doc = rows["content"][0]
    rows["content"] = {"items": [doc], "next_cursor": "broken"}
    assert [h["type"] for h in lookup()] == ["incident_memory"]
    rows["incidents"] = None
    assert lookup() == []
    rows["content"] = [dict(doc, project_id=str(uuid4()))]
    assert lookup() == []
    rows["content"] = [doc]
    assert [h["type"] for h in lookup()] == ["docs_rag"]
    rows["content"] = []
    assert lookup() == []


def test_latest_review_and_scope(investigation):
    lookup, context, rows, _ = investigation
    rows["content"] = []
    review = rows["incidents"][0]
    review.update(decision="confirmed", root_cause="initial cause")
    (first,) = lookup()
    assert first["text"].endswith("initial cause")
    assert first["review_id"] == review["review_id"]
    review.update(decision="corrected", corrected_root_cause=None, version=2)
    assert lookup() == []
    review.update(corrected_root_cause="fixed", version=3)
    assert lookup()[0]["text"].endswith("fixed")
    review.update(incident_id=str(context.incident_id))
    assert lookup() == []
    review.update(incident_id=str(uuid4()), environment_id=str(uuid4()))
    assert lookup() == []


def test_pagination_filters_before_ranking_and_rejects_repeated_cursor(investigation):
    lookup, _, rows, _ = investigation
    doc = rows["content"][0]
    other = dict(doc, id=str(uuid4()), service_ids=[str(uuid4())])
    rows["incidents"] = []

    def page(cursor):
        if cursor is None:
            return {"items": [other], "next_cursor": "second"}
        assert cursor == "second"
        return {"items": [doc], "next_cursor": None}

    rows["content"] = page
    assert [h["source_id"] for h in lookup()] == [doc["id"]]
    rows["content"] = {"items": [], "next_cursor": "loop"}
    assert lookup() == []


def test_foreign_and_current_incidents_never_reach_encoder_or_disk(
    investigation, tmp_path
):
    from ai_agent.rag.index import KnowledgeIndex
    from ai_agent.rag.models import LocalModels

    lookup, ctx, rows, inputs = investigation
    rows["content"] = []
    review = rows["incidents"][0]
    for fields in [
        {"service_ids": [str(uuid4())]},
        {"incident_id": str(ctx.incident_id)},
        {"investigation_id": str(ctx.investigation_id)},
    ]:
        other = dict(
            review,
            incident_id=str(uuid4()),
            corrected_root_cause="out-of-scope",
        )
        rows["incidents"].append(other | fields)
    assert lookup()[0]["source_id"] == review["incident_id"]
    assert not any(b"out-of-scope" in text for text in inputs)
    with (
        httpx.Client() as http,
        KnowledgeIndex(
            tmp_path / "backend/incidents", LocalModels(http, "bge-m3")
        ) as index,
    ):
        assert index.client.count("knowledge_v1").count == 1


def test_revoke_before_embedding_failure_then_recover(
    investigation, tmp_path, monkeypatch
):
    from ai_agent.rag.index import KnowledgeIndex
    from ai_agent.rag.models import LocalModels

    lookup, _, rows, _ = investigation
    rows["content"] = []
    review = rows["incidents"][0]
    assert lookup()[0]["version"] == 1
    review.update(decision="rejected", version=2)
    replacement = dict(
        review, incident_id=str(uuid4()), decision="confirmed", root_cause="new"
    )
    rows["incidents"].append(replacement)

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(LocalModels, "embed", unavailable)
        assert lookup() == []
    with (
        httpx.Client() as http,
        KnowledgeIndex(
            tmp_path / "backend/incidents", LocalModels(http, "bge-m3")
        ) as index,
    ):
        assert index.client.count("knowledge_v1").count == 0
    assert lookup()[0]["source_id"] == replacement["incident_id"]
    rows["incidents"] = []
    assert lookup() == []


def test_pinned_scope_is_checked_before_token_request(investigation, monkeypatch):
    lookup, ctx, _, _ = investigation

    def unexpected(*args, **kwargs):
        pytest.fail("No token should be requested outside the configured scope")

    monkeypatch.setattr(httpx.MockTransport, "handle_request", unexpected)
    for field in ("project_id", "environment_id"):
        assert not lookup(ctx.model_copy(update={field: uuid4()}))
