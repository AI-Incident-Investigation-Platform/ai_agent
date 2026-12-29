import asyncio
import json
import runpy
import sys
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("qdrant_client")

from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import Settings
from ai_agent.mcp.knowledge_tools import KnowledgeTools
from ai_agent.rag.context import load_knowledge
from ai_agent.rag.models import LocalModels
from ai_agent.rag.sources import LocalSnapshot

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests/fixtures/rag/reviews.json"


def test_reopen_reviewed_memory_from_cli_and_mcp(tmp_path, monkeypatch, capsys):
    data = json.loads(FIXTURE.read_bytes())
    review = data["reviews"][0]
    start = ROOT / "docs/contracts/examples/ai-start.request.json"
    context = to_graph_state(StartAIRequest.model_validate_json(start.read_bytes()))[
        "context"
    ]
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "PATH": str(tmp_path / "index"),
        "SOURCE": "local",
        "ENABLED": "true",
        "PROJECT_ID": data["project_id"],
        "ENVIRONMENT_ID": data["environment_id"],
        "ACCESS": '["incidents"]',
    }.items():
        monkeypatch.setenv("AI_AGENT_RAG_" + name, value)
    settings = Settings()
    monkeypatch.setattr(LocalModels, "embed", lambda *a, **kw: [1.0, 0.0])

    def cli(*args):
        path = str(ROOT / "scripts/rag.py")
        monkeypatch.setattr(sys, "argv", [path, *args])
        runpy.run_path(path, run_name="__main__")
        return json.loads(capsys.readouterr().out)

    def sync():
        snapshot = tmp_path / "reviews.json"
        snapshot.write_text(json.dumps(data))
        return cli("sync", str(snapshot))

    def lookup(ctx=context):
        return asyncio.run(load_knowledge(settings, ctx))

    def search(ctx):
        result = asyncio.run(
            KnowledgeTools(settings, ctx).call(
                "search_similar_incidents",
                {"project_id": data["project_id"], "query": review["symptom"]},
            )
        )
        return result.structured_content["items"]

    assert sync()["indexed"] == 1
    assert sync()["indexed"] == 0
    args = ("search", review["symptom"], "--incidents")
    assert cli(*args)["items"] == []
    assert cli(*args, "--service-id", review["service_ids"][0])["items"] == search(
        context
    )
    assert lookup()[0]["review_id"] == review["review_id"]
    for change in [
        {"service_ids": [uuid4()]},
        {"incident_id": review["incident_id"]},
    ]:
        other = context.model_copy(update=change)
        assert not lookup(other)
        assert not search(other)

    review.update(decision="corrected", corrected_root_cause="pool leak", version=2)
    assert sync() == {"indexed": 1, "removed": 1, "total": 1}
    assert search(context)[0]["summary"] == review["symptom"] + "\npool leak"
    review.update(decision="rejected", version=3)
    assert sync()["removed"] == 1
    assert not lookup()
    review.update(decision="confirmed", version=4)
    assert sync()["indexed"] == 1
    data["reviews"].clear()
    assert sync()["removed"] == 1
    assert not search(context)


def test_incomplete_or_conflicting_reviews_cannot_replace_memory():
    snapshot = LocalSnapshot.model_validate_json(FIXTURE.read_bytes())
    row = snapshot.reviews[0]
    for reviews in [
        [row, row.model_copy(update={"decision": "rejected"})],
        [row.model_copy(update={"environment_id": uuid4()})],
        [row.model_copy(update={"decision": "corrected"})],
    ]:
        with pytest.raises(ValueError):
            snapshot.model_copy(update={"reviews": reviews}).snapshot()
