import json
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
    assert report["passed"] == report["total"] == 6
    assert {case["status"] for case in report["cases"]} == {"inconclusive"}
    assert any(not case["evidence_sources"] for case in report["cases"])
    assert any(case["evidence_sources"] for case in report["cases"])
