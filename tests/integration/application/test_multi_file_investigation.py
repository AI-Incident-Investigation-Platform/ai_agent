import os
from datetime import datetime
from functools import partial

import pytest
from multi_file_demo import (
    SYNTHETIC_TELEMETRY,
    MultiFileArgs,
    MultiFileMetricsArgs,
    MultiFileQwen,
    MultiFileReplay,
    MultiFileTools,
    TelemetrySnapshot,
    collect_multi_file_evidence,
    verify_multi_file_cause,
)
from terminal_demo import demo_request, run_terminal_demo

from ai_agent.agent import graph
from ai_agent.domain.models import TimeWindow
from ai_agent.mcp.safe_tools import SCHEMAS


@pytest.mark.parametrize(
    "live_model",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                os.getenv("AI_AGENT_RUN_LIVE_MULTI_FILE") != "1",
                reason="Requires local llama-server",
            ),
        ),
    ],
    ids=["replay", "qwen"],
)
def test_multi_file_investigation_follows_the_timeout_to_its_config(
    monkeypatch, live_model
):
    result = run_multi_file_demo(monkeypatch, live_model=live_model)
    assert result.status == "completed"
    assert "payments/config/database.py:" in result.report.root_cause
    assert "0,25 мс" in result.report.summary and "250 мс" in result.report.summary
    (remediation,) = result.report.remediation
    assert "делить миллисекунды на 1_000" in remediation
    assert "0,25 секунды" in remediation
    code_paths = [
        item.title for item in result.evidence if item.source.source_type == "github"
    ]
    expected = [
        "payments/api/router.py",
        "payments/services/payment.py",
        "payments/db/repository.py",
        "payments/config/database.py",
    ]
    assert code_paths[0] == expected[0]
    assert set(expected) <= set(code_paths)
    if os.getenv("AI_AGENT_MULTI_FILE_TELEMETRY"):
        assert any(item.source.source_type == "loki" for item in result.evidence)
    else:
        assert {
            item.source.url.host for item in result.evidence if item.source.url
        } >= {
            "kibana.example",
            "grafana.example",
        }


def test_multi_file_investigation_preserves_evidence_when_config_is_missing(
    monkeypatch,
):
    result = run_multi_file_demo(monkeypatch, serve_config=False)
    assert result.status == "inconclusive"
    assert result.report.root_cause is None
    assert [
        item.title for item in result.evidence if item.source.source_type == "github"
    ] == [
        "payments/api/router.py",
        "payments/services/payment.py",
        "payments/db/repository.py",
    ]


def run_multi_file_demo(monkeypatch, *, live_model=False, serve_config=True):
    observed = os.getenv("AI_AGENT_MULTI_FILE_TELEMETRY")
    telemetry = (
        TelemetrySnapshot.model_validate_json(observed)
        if observed
        else SYNTHETIC_TELEMETRY
    )
    monkeypatch.setitem(SCHEMAS, "github_get_file", MultiFileArgs)
    monkeypatch.setitem(SCHEMAS, "query_prometheus", MultiFileMetricsArgs)
    monkeypatch.setattr(
        graph,
        "collect_evidence",
        partial(collect_multi_file_evidence, telemetry=telemetry),
    )
    request = demo_request().model_copy(
        update={
            "alert_summary": "payment-service: POST /payments returns HTTP 500",
        }
    )
    if observed:
        request = request.model_copy(
            update={
                "window": TimeWindow(from_=telemetry.start, to=telemetry.end),
                "detected_at": datetime.fromisoformat(telemetry.log["timestamp"]),
            }
        )
    print(
        "Алерт → POST /payments возвращает HTTP 500. "
        + (
            "Логи из Loki, метрики из Prometheus."
            if observed
            else "Синтетические данные."
        ),
        flush=True,
    )
    tools = MultiFileTools(telemetry, serve_config=serve_config)
    return run_terminal_demo(
        request,
        tool_names=("search_logs", "query_prometheus", "github_get_file"),
        call_tool=tools.call,
        calls=tools.calls,
        model_factory=partial(MultiFileQwen, telemetry=telemetry)
        if live_model
        else lambda _: MultiFileReplay(),
        verify_hypothesis=partial(verify_multi_file_cause, telemetry=telemetry),
    )
