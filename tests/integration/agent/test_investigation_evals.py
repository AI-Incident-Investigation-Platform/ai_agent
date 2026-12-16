import asyncio
import json
import runpy
import subprocess
import sys
from pathlib import Path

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
    assert report["passed"] == report["total"] == 14
    assert report["false_confirmations"] == report["misses"] == 0
    cases = {case["id"]: case for case in report["cases"]}
    assert {key for key, case in cases.items() if case["status"] == "completed"} == {
        "pool-leak",
        "memory-growth",
        "misleading-rca",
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
