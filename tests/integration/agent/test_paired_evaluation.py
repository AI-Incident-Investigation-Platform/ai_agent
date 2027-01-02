import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from ai_agent.core.config import Settings
from ai_agent.llm.types import ChatCompletion

pytest.importorskip("qdrant_client")

from scripts import paired_evaluation as evaluation
from tests.integration.application.terminal_demo import demo_request

DATA = Path(__file__).parents[2] / "fixtures/blind"


def test_holdout_rejects_another_version_of_a_development_incident():
    cases = json.loads((DATA / "cases.json").read_text())
    assert len(evaluation.split_cases(cases)) == 6
    cases[-1]["group"] = cases[0]["group"]
    with pytest.raises(ValueError, match="both splits"):
        evaluation.split_cases(cases)


def test_exclude_copies_rewrites_and_future_documents_before_indexing():
    doc, guide = json.loads((DATA / "knowledge.json").read_text())
    current = dict(doc, group="e101", body="Hidden incident report")
    copy = dict(doc, id=str(uuid4()), body=" HIDDEN   incident report ")
    rewrite = dict(current, id=str(uuid4()), body="Same outcome in other words")
    future = dict(doc, id=str(uuid4()), published_at="2026-10-19T14:35:01Z")
    snapshot = evaluation.snapshot_for(
        demo_request(), [copy, rewrite, guide, future, current], {"e101"}
    )
    assert [str(d.id) for d in snapshot.documents] == [guide["id"]]


class Model:
    def __init__(self):
        self.prompts = []

    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[-1].content)
        self.prompts.append(data)
        if "scope" not in data:
            supported = next(
                (h for h in data["hypotheses"] if h["status"] == "supported"), None
            )
            choice = {
                "symptom_evidence_ids": [data["evidence"][0]["id"]],
                "root_cause_hypothesis_id": supported["id"] if supported else None,
            }
        elif not data["observations"]:
            choice = {
                "kind": "action",
                "name": "search_logs",
                "arguments": {"query": "error", "limit": 5},
            }
        elif any(
            choice["properties"].get("name", {}).get("const")
            == "search_similar_incidents"
            for choice in response_schema["oneOf"]
        ):
            choice = {
                "kind": "action",
                "name": "search_similar_incidents",
                "arguments": {"query": "checkout errors"},
            }
        elif data.get("unverified_source"):
            choice = {"kind": "action", **data["unverified_source"]}
        elif not any(
            o["tool_name"] == "query_prometheus" for o in data["observations"]
        ):
            choice = {
                "kind": "action",
                "name": "query_prometheus",
                "arguments": {
                    "query_id": "http_5xx_rate",
                    "step_seconds": 60,
                    "max_series": 1,
                },
            }
        else:
            choice = {"kind": "finish", "reason": "Checked telemetry"}
        return ChatCompletion(json.dumps(choice))


def test_pairs_use_isolated_indexes_and_grade_only_linked_facts(monkeypatch, tmp_path):
    monkeypatch.setattr(
        evaluation.LocalModels, "embed", lambda self, text, **kw: [1.0, 0.0]
    )
    for name in ("cases", "knowledge", "expectations"):
        path = DATA / f"{name}.json"
        data = json.loads(path.read_text())
        if name == "expectations":
            data["01"]["review"] = "PRIVATE_REFERENCE"
            data["02"]["sources"]["loki:row-b2"]["diagnostic_fact"] = "wrong"
        if name == "knowledge":
            data.append(
                dict(data[0], id=str(uuid4()), group="e101", body="PRIVATE_REWRITE")
            )
        (tmp_path / path.name).write_text(json.dumps(data))
    model = Model()
    report = asyncio.run(evaluation.paired(tmp_path, Settings(_env_file=None), model))
    assert "PRIVATE_" not in json.dumps(model.prompts)
    assert "PRIVATE_" not in json.dumps(report)
    for mode, summary in report["summary"].items():
        assert summary["total"] == 6
        assert summary["technical_failures"] == 0
        assert summary["correct_confirmations"] == 2
        assert summary["false_confirmations"] == summary["misses"] == 1
        assert summary["justified_inconclusive"] == 3
        assert summary["precision"] == summary["recall"] == 2 / 3
        a, b, c, *_ = [pair[mode] for pair in report["pairs"]]
        assert a["status"] == "completed" and not a["issues"]
        assert b["issues"] == ["Не совпадают факты loki:row-b2"]
        assert c["status"] == "inconclusive"
        assert a["actions"][0]["name"] == "search_logs"
        tools = [call["name"] for call in a["actions"]]
        assert tools.count("search_similar_incidents") == int(mode == "with_rag")
        assert "search_docs" not in tools
        assert "query_prometheus" in tools and "get_trace" in tools
        assert bool(a["index"]) == (mode == "with_rag")
        assert not any(
            e["source"]["source_type"] == "incident_memory" for e in a["evidence"]
        )
    assert "Previous incident" in json.dumps(model.prompts)


def test_replay_search_filters_unrelated_query():
    case = json.loads((DATA / "cases.json").read_text())[0]
    telemetry = evaluation.FixtureTelemetry(case)
    match = asyncio.run(telemetry.call("search_logs", {"query": "error /checkout"}))
    assert match.status == "ok"
    miss = asyncio.run(telemetry.call("search_logs", {"query": "kafka rebalance"}))
    assert miss.status == "empty" and not miss.source_refs


def test_replay_checks_identity_and_links_not_wording():
    case = json.loads((DATA / "cases.json").read_text())[0]
    target = json.loads((DATA / "expectations.json").read_text())["01"]
    request = demo_request().model_copy(update={"alert_summary": case["alert"]})
    settings = Settings(_env_file=None)
    result, _, facts = asyncio.run(
        evaluation.investigate(case, request, settings, Model(), [])
    )
    assert result.status == "completed"
    result.report.root_cause = "Истекло время ожидания ответа от внешнего сервиса"
    assert not evaluation.grade(result, target, facts)
    assert evaluation.grade(result, dict(target, cause="redis"), facts) == [
        "Подтверждена другая гипотеза"
    ]
    result.report.timeline_entry_ids.clear()
    assert len(evaluation.grade(result, target, facts)) == 3


def test_unavailable_embedding_is_a_technical_failure(monkeypatch, tmp_path):
    def unavailable(*args):
        raise OSError("private detail")

    monkeypatch.setattr(evaluation, "index_snapshot", unavailable)
    settings = Settings(rag_enabled=True, rag_path=tmp_path, _env_file=None)
    result, row = asyncio.run(
        evaluation.run_one({}, demo_request(), settings, Model(), None)
    )
    evaluation.assess(result, {"cause": None}, row)
    summary = evaluation.summarize([row])
    assert summary["technical_failures"] == 1
    assert summary["justified_inconclusive"] == 0
    assert summary["precision"] is summary["recall"] is None
    assert "private detail" not in repr(row)


def test_same_trace_cannot_have_two_group_labels():
    cases = json.loads((DATA / "cases.json").read_text())
    cases[-1]["trace_id"] = cases[0]["trace_id"]
    with pytest.raises(ValueError, match="Shared event"):
        evaluation.split_cases(cases)


def test_repeated_pairs_preserve_failures_and_alternate_order(monkeypatch):
    order = []

    async def simulate(case, request, settings, model, snapshot):
        order.append(settings.rag_enabled)
        reason = "invalid_decision" if len(order) == 1 else "TimeoutError"
        return None, {
            "status": "failed",
            "terminal_reason": reason,
            "elapsed_seconds": len(order),
            "facts": {},
            "actions": [],
        }

    monkeypatch.setattr(evaluation, "run_one", simulate)
    report = asyncio.run(evaluation.paired(DATA, Settings(_env_file=None), Model(), 2))
    assert order[:6] == [False, True, True, False, False, True]
    assert order[6:12] == [not mode for mode in order[:6]]
    assert len(report["pairs"]) == 12
    assert len(report["review_queue"]) == 24
    assert {item["repetition"] for item in report["review_queue"]} == {1, 2}
    summary = report["summary"]["without_rag"]
    assert summary["technical_failures"] == 12
    assert summary["invalid_decisions"] == 1
    assert summary["timeouts"] == 11
    assert summary["median_seconds"] == 13


def test_model_timeout_is_recorded_without_exposing_response(monkeypatch):
    from ai_agent.llm.errors import LLMTimeoutError

    async def timeout(*args):
        raise LLMTimeoutError("private response")

    monkeypatch.setattr(evaluation, "investigate", timeout)
    settings = Settings(_env_file=None, rag_enabled=False)
    result, row = asyncio.run(
        evaluation.run_one({}, demo_request(), settings, Model(), None)
    )
    evaluation.assess(result, {"cause": None}, row)
    assert row["outcome"] == "technical"
    assert evaluation.summarize([row])["timeouts"] == 1
    assert "private response" not in repr(row)


@pytest.mark.parametrize("reason", sorted(evaluation.INVALID_DECISIONS))
def test_rejected_action_cannot_score_as_justified(reason):
    row = {
        "status": "inconclusive",
        "terminal_reason": reason,
        "actions": [],
        "elapsed_seconds": 1,
    }
    evaluation.assess(None, {"cause": None}, row)
    summary = evaluation.summarize([row])
    assert summary["invalid_decisions"] == summary["technical_failures"] == 1
    assert summary["justified_inconclusive"] == 0
