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
    assert report["correct_confirmations"] == report["answerable"] == 7
    assert report["justified_inconclusive"] == 11
    assert report["precision"] == report["recall"] == 1
    assert report["technical_failures"] == 0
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
    assert report["precision"] == report["recall"] == 0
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


@pytest.mark.parametrize(
    ("case", "alert", "data"),
    [
        ("redis", "High5xxRate", {"db.system": "redis", "error.code": "ECONNREFUSED"}),
        ("sql", "OrdersP95Latency", {"exception.type": "java.sql.SQLTimeoutException"}),
        ("api", "Shipping5xxRate", {"error.type": "httpx.ReadTimeout"}),
        (
            "release",
            "CheckoutServiceDown",
            {
                "error.type": "MissingEnvironmentVariable",
                "setting": "DB_HOST",
                "version": "v12",
            },
        ),
    ],
)
def test_alert_without_instructions_and_structured_error(
    monkeypatch, case, alert, data
):
    module = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    original = Path.read_text

    def change_log(self, *args, **kwargs):
        raw = original(self, *args, **kwargs)
        if self.name != "investigation_cases.json":
            return raw
        cases = json.loads(raw)
        row = next(item for item in cases if item["id"] == case + "-verified")
        row["alert"] = f"[FIRING:1] {alert}"
        row["log"] = json.dumps(
            {**data, "message": "Ошибка обработки запроса"}, ensure_ascii=False
        )
        return json.dumps(cases)

    monkeypatch.setattr(Path, "read_text", change_log)
    report = asyncio.run(module["evaluate"](False, 1, case + "-verified"))
    assert report["passed"] == 1, report


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"span_id": "other-span"},
        {"status": "OK"},
        {"service_name": "elsewhere"},
        {"trace_id": "foreign-id"},
        {"http.response.status_code": 200},
        {"error.code": "DIFFERENT"},
        {"started_at": "2026-10-19T14:30:08Z"},
        {"operation": ""},
    ],
)
def test_unknown_error_needs_independent_matching_failure(monkeypatch, change):
    module = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    transport = module["FixtureTelemetry"]
    original = transport.call

    async def altered(self, name, args):
        result = await original(self, name, args)
        if name == "search_logs":
            result.items[0]["message"] = '{"error.code":"VENDOR_846"}'
        elif name == "get_trace":
            result.items[0]["operation"] = "Invoice.Render"
            for key in ("trace_id", "service_name", "started_at", "operation"):
                if key in change:
                    result.items[0][key] = change[key]
            result.source_refs[0].metadata.update(
                {
                    "span_id": "span-1",
                    "status": "ERROR",
                    "http.response.status_code": 500,
                    "error.code": "VENDOR_846",
                    **change,
                }
            )
        return result

    monkeypatch.setattr(transport, "call", altered)
    outcome = asyncio.run(module["evaluate"](False, 1, "redis-verified"))["cases"][0]
    assert outcome["terminal_reason"] == "agent_finished"
    if change:
        assert outcome["status"] == "inconclusive"
        assert outcome["root_cause"] is None
    else:
        assert outcome["status"] == "completed"
        assert "VENDOR_846" in outcome["root_cause"]
        assert "Invoice.Render" in outcome["root_cause"]


@pytest.mark.parametrize(
    ("case_id", "tool", "wrong"),
    [
        ("redis-verified", "get_trace", {"trace_id": "unrelated-trace"}),
        ("redis-verified", "search_logs", {"trace_id": "unrelated-trace"}),
        ("pool-leak", "github_get_file", {"path": "other.py"}),
        ("pool-leak", "github_get_file", {"repository": "other/repo"}),
        ("pool-leak", "github_get_file", {"ref": "b" * 40}),
    ],
)
def test_replay_does_not_return_unrelated_sources(case_id, tool, wrong):
    module = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))
    cases = json.loads((ROOT / "tests/fixtures/investigation_cases.json").read_text())
    case = next(row for row in cases if row["id"] == case_id)
    telemetry = module["FixtureTelemetry"](case)
    args = dict(module["checks"](case))[tool]
    assert asyncio.run(telemetry.call(tool, args)).status == "ok"
    response = asyncio.run(telemetry.call(tool, args | wrong))
    assert response.status == "empty"
    assert not response.items and not response.source_refs


def test_eval_no_confirmations_and_no_answerable_cases():
    evaluate = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))[
        "evaluate"
    ]
    report = asyncio.run(evaluate(False, 1, "insufficient-data"))
    assert report["precision"] is None
    assert report["recall"] is None
    assert report["justified_inconclusive"] == 1
    assert report["technical_failures"] == 0


def test_model_failure_is_not_a_justified_inconclusive(monkeypatch):
    module = runpy.run_path(str(ROOT / "scripts/evaluate_investigations.py"))

    async def invalid_decision(self, *args, **kwargs):
        return module["ChatCompletion"]("{}")

    monkeypatch.setattr(module["FixtureModel"], "chat", invalid_decision)
    report = asyncio.run(module["evaluate"](False, 1, "insufficient-data"))
    assert report["technical_failures"] == 1
    assert report["justified_inconclusive"] == 0
    assert report["passed"] == 0
