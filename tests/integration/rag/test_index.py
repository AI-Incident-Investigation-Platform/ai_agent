import json
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

pytest.importorskip("qdrant_client")

from ai_agent.rag.corpus import Document, Snapshot
from ai_agent.rag.index import KnowledgeIndex, Scope

CATALOG = json.loads(
    (
        Path(__file__).resolve().parents[3] / "docs/contracts/mcp/tool-catalog.json"
    ).read_text()
)["tools"]


class Encoder:
    name = "test"
    calls = 0

    def embed(self, text, *, query=False):
        self.calls += 1
        return [1.0, 0.0] if "pool" in text else [0.0, 1.0]


def document(**changes):
    return Document.model_validate(
        {
            "id": uuid4(),
            "kind": "runbook",
            "version": 1,
            "path": "docs/db.md",
            "body": "# Pool\nпроверить pool",
            "url": "https://docs.example.org/db",
            "approved": True,
        }
        | changes
    )


@pytest.fixture
def scope():
    return Scope(uuid4(), uuid4(), frozenset({"docs", "incidents"}))


def sync(index, scope, *docs):
    return index.sync(
        Snapshot(
            project_id=scope.project_id,
            environment_id=scope.environment_id,
            documents=list(docs),
        )
    )


def search(index, scope, name="search_docs", **kwargs):
    args = {"project_id": str(scope.project_id), "query": "pool"} | kwargs
    result = index.call(scope, name, args)
    Draft202012Validator(
        CATALOG[name]["outputSchema"], format_checker=FormatChecker()
    ).validate(result.model_dump(mode="json", exclude_none=True))
    return result


def test_reindex_preserves_original_span_and_removes_old_versions(tmp_path, scope):
    encoder = Encoder()
    doc = document(
        body="# Начало\n" + "очень длинная строка " * 90 + "\n# DB\npool timeout"
    )
    with KnowledgeIndex(tmp_path, encoder) as index:
        sync(index, scope, doc)
        assert encoder.calls > 1
        calls = encoder.calls
        sync(index, scope, doc)
        assert encoder.calls == calls
    with KnowledgeIndex(tmp_path, encoder) as index:
        result = search(index, scope)
        ref = result.source_refs[0]
        assert ref.source_id == str(doc.id)
        assert str(ref.url) == str(doc.url)
        start, end = ref.metadata["start"], ref.metadata["end"]
        assert doc.body[start:end] == result.items[0]["excerpt"]
        assert "pool timeout" in result.items[0]["excerpt"]
        assert ref.metadata["version"] == 1
        sync(index, scope, document(id=doc.id, version=2, body="pool new"))
        result = search(index, scope)
        assert [x["excerpt"] for x in result.items] == ["pool new"]
        assert result.source_refs[0].metadata["version"] == 2
        sync(index, scope)
        assert search(index, scope).status == "empty"


def test_scope_and_permissions_precede_top_k_and_rca_is_separate(tmp_path, scope):
    doc, past = document(), document(kind="rca")
    other = Scope(uuid4(), scope.environment_id, scope.access)
    staging = Scope(scope.project_id, uuid4(), scope.access)
    with KnowledgeIndex(tmp_path, Encoder()) as index:
        for foreign in [other, staging]:
            sync(index, foreign, document(body="pool hidden"))
        sync(index, scope, doc, past, document(approved=False))
        assert [r.source_id for r in search(index, scope, limit=1).source_refs] == [
            str(doc.id)
        ]
        rca = search(index, scope, "search_similar_incidents")
        assert rca.items == [
            {"incident_id": str(past.id), "summary": past.body, "score": 1.0}
        ]
        assert rca.source_refs[0].source_type == "incident_memory"
        no_access = Scope(scope.project_id, scope.environment_id, frozenset())
        for empty in [
            search(index, no_access),
            search(index, scope, project_id=str(other.project_id)),
            search(index, no_access, "search_similar_incidents"),
            search(index, scope, query="unrelated"),
        ]:
            assert empty.status == "empty" and not empty.items and not empty.source_refs
        with pytest.raises(ValidationError):
            search(index, scope, environment_id=str(staging.environment_id))
        sync(index, scope, document(id=doc.id, approved=False))
        assert not search(index, scope).items
        assert search(index, other).items


@pytest.mark.parametrize(
    "changes",
    [
        {"body": "password=unsafe"},
        {"body": "person@example.org"},
        {"path": "../.env"},
        {"kind": "logs"},
        {"url": "https://example.org/doc?token=x"},
        {"body": "-----BEGIN PRIVATE KEY-----"},
        {"body": "  "},
    ],
)
def test_unfit_sources_are_rejected(changes):
    with pytest.raises(ValidationError):
        document(**changes)


def test_expiry_current_incident_and_encoder_drift_are_filtered(
    tmp_path, scope, monkeypatch
):
    from ai_agent.rag import index as module

    monkeypatch.setattr(module, "time", lambda: 100)
    doc = document(expires_at="1970-01-01T00:02:00Z")
    past = document(kind="rca")
    encoder = Encoder()
    with KnowledgeIndex(tmp_path, encoder) as index:
        sync(index, scope, doc, past)
        current = Scope(scope.project_id, scope.environment_id, scope.access, past.id)
        assert not search(index, current, "search_similar_incidents").items
        assert search(index, scope).items
        encoder.name = "new-model"
        assert not search(index, scope).items
        sync(index, scope, doc, past)
        assert search(index, scope).items
        monkeypatch.setattr(module, "time", lambda: 120)
        assert not search(index, scope).items
        assert sync(index, scope, doc, past)["removed"] == 1


def test_replaying_older_version_does_not_replace_newer_content(tmp_path, scope):
    doc = document(version=2, body="pool new")
    with KnowledgeIndex(tmp_path, Encoder()) as index:
        sync(index, scope, doc)
        with pytest.raises(ValueError, match="older"):
            sync(index, scope, document(id=doc.id, version=1))
        assert search(index, scope).items[0]["excerpt"] == "pool new"
