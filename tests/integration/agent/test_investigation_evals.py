import asyncio
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def test_offline_evals_run_without_services_and_return_machine_readable_outcomes():
    process = subprocess.run(
        [sys.executable, "scripts/evaluate_investigations.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr or process.stdout
    report = json.loads(process.stdout)
    assert report["mode"] == "deterministic"
    assert report["passed"] == report["total"] == 18
    assert report["false_confirmations"] == report["misses"] == 0
    cases = {case["id"]: case for case in report["cases"]}
    assert {key for key, case in cases.items() if case["status"] == "completed"} == {
        "pool-leak",
        "memory-growth",
        "misleading-rca",
        "redis-verified",
        "sql-verified",
        "api-verified",
        "release-verified",
    }
    assert cases["misleading-rca"]["knowledge_sources"] == ["history/orders.md"]
    assert "PostgreSQL" in cases["misleading-rca"]["root_cause"]
    assert cases["insufficient-data"]["status"] == "inconclusive"
    assert cases["pool-leak"]["root_cause"].endswith("payments/store.py:5")
    assert report["mcp_calls"] == sum(len(c["mcp_calls"]) for c in cases.values())
    assert report["elapsed_seconds"] > 0
    for case in cases.values():
        assert case["expected"]["facts"] and case["expected"]["forbidden"]
    assert any(not case["evidence_sources"] for case in report["cases"])
    assert any(case["evidence_sources"] for case in report["cases"])


def test_incorrect_reference_counts_false_confirmation_and_miss(monkeypatch):
    evaluate = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))[
        "evaluate"
    ]
    original = Path.read_text

    def change_expected(self, *args, **kwargs):
        raw = original(self, *args, **kwargs)
        if self.name != "investigation_expectations.json":
            return raw
        targets = json.loads(raw)
        targets["memory-growth"]["cause"] = "Unrelated cause"
        return json.dumps(targets)

    monkeypatch.setattr(Path, "read_text", change_expected)
    report = asyncio.run(evaluate(False, 1, "memory-growth"))
    assert report["false_confirmations"] == report["misses"] == 1
    assert report["passed"] == 0
    assert (
        report["cases"][0]["root_cause"]
        == "Перезапуск после завершения контейнера по OOM"
    )


@pytest.mark.parametrize(
    "case,tool,change",
    [
        ("redis", "get_trace", {"service_name": "other"}),
        ("redis", "search_logs", {"trace_id": "different-id"}),
        ("redis", "get_trace", {"operation": "http.client.request"}),
        ("redis", "get_trace", {"started_at": "2026-10-19T14:32:00Z"}),
        (
            "sql",
            "get_trace",
            {"duration_ms": 50, "started_at": "2026-10-19T14:35:07.950Z"},
        ),
        ("sql", "get_trace", {"duration_ms": -1}),
        ("api", "get_trace", {"span_id": ""}),
        ("api", "get_trace", "partial"),
        ("api", "get_trace", "ambiguous"),
        ("sql", "query_prometheus", "late"),
        ("api", "query_prometheus", "flat"),
        ("release", "get_recent_deployments", {"version": "v11"}),
        ("release", "get_recent_deployments", {"status": "success"}),
        ("release", "get_recent_deployments", {"service_name": "other"}),
        ("release", "get_recent_deployments", "partial"),
        ("release", "get_recent_deployments", "stale"),
        ("release", "query_prometheus", "flat"),
    ],
)
def test_incomplete_or_conflicting_sources_cannot_confirm_cause(
    monkeypatch, case, tool, change
):
    module = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    transport = module["FixtureTelemetry"]
    original = transport.call

    async def altered(self, name, args):
        result = await original(self, name, args)
        if name == tool:
            if change == "partial":
                return result.model_copy(update={"truncated": True})
            if change == "ambiguous":
                result.items.append({**result.items[0], "span_id": "other"})
            elif change in ("late", "stale"):
                if change == "late":
                    result.items[0]["points"][-1]["at"] = "2026-10-19T14:36:09Z"
                else:
                    result.items[0]["deployed_at"] = "2026-10-19T14:29:00Z"
                ref = result.source_refs[0].model_copy(update={"observed_at": None})
                result = result.model_copy(update={"source_refs": [ref]})
            elif change == "flat":
                points = result.items[0]["points"]
                points[-1]["value"] = points[0]["value"]
            else:
                result.items[0].update(change)
        return result

    monkeypatch.setattr(transport, "call", altered)
    report = asyncio.run(module["evaluate"](False, 1, case + "-verified"))
    outcome = report["cases"][0]
    assert outcome["terminal_reason"] == "agent_finished"
    assert outcome["status"] == "inconclusive"
    assert outcome["root_cause"] is None
    assert report["misses"] == 1
