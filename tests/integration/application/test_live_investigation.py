import json
import os
from functools import partial
from pathlib import Path

import pytest
from payment_demo import (
    BASELINE,
    CODE,
    CODE_ID,
    CODE_URL,
    DEMO_TIME,
    FILE,
    LOG_ID,
    LOG_MESSAGE,
    METRICS,
    REPO,
    REVISION,
    ROOT_CAUSE,
    CompletedDemoModel,
    DemoMetricsArgs,
    PaymentDemoQwen,
    code_record,
    metric_points,
    payment_log,
)
from terminal_demo import demo_request, run_terminal_demo
from terminal_demo import tool_result as format_tool_result

from ai_agent.application.contracts import AIResultCallback
from ai_agent.core.config import DeployedSource
from ai_agent.mcp.safe_tools import (
    SCHEMAS,
    QueryPrometheusArgs,
    SearchLogsArgs,
    source_schema,
)


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_LLM") != "1", reason="Requires local llama-server"
)
def test_live_model_collects_mcp_evidence_and_writes_rca():
    run_investigation_demo(completed=False)


def test_verified_demo_writes_completed_rca(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True)
    assert "payments/repository.py:42" in result.report.summary
    assert "раннем возврате" in result.report.root_cause
    code = next(item for item in result.evidence if item.source.source_type == "github")
    assert str(code.source.url).endswith("/payments/repository.py#L42")
    assert "return existing_payment" in code.excerpt
    assert code.id in result.hypotheses[0].evidence_ids
    assert len(result.report.causal_chain) == 4
    assert result.report.causal_chain[0] == code.summary
    assert "finally" in result.report.remediation[0]
    assert any(
        "payments/repository.py:42" in action for action in result.report.remediation
    )


def test_missing_code_leaves_payment_investigation_inconclusive(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True, serve_code=False)
    assert result.report.root_cause is None
    assert {item.source.source_type for item in result.evidence} == {
        "loki",
        "prometheus",
    }


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_CODE") != "1", reason="Requires local llama-server"
)
def test_live_model_investigates_payment_code(monkeypatch):
    enable_payment_code_tool(monkeypatch)
    result = run_investigation_demo(completed=True, live_code=True)
    (action,) = result.report.remediation
    assert "payments/repository.py" in action and "42" in action
    assert "```" not in action
    (regression_test,) = result.report.prevention
    assert "повтор" in regression_test.casefold()


def enable_payment_code_tool(monkeypatch):
    monkeypatch.setitem(SCHEMAS, "query_prometheus", DemoMetricsArgs)


def run_investigation_demo(
    *,
    completed: bool,
    live_code: bool = False,
    serve_code: bool = True,
    knowledge_tools=None,
    rag_model=None,
    request=None,
) -> AIResultCallback:
    request = request or demo_request()
    deployed = DeployedSource(
        project_id=request.project_id,
        environment_id=request.environment_id,
        service_id=request.service_ids[0],
        repository=REPO,
        path=FILE,
        ref=REVISION,
    )
    calls = []
    tool_result = partial(format_tool_result, observed_at=DEMO_TIME)

    async def call_tool(_context, params):
        if completed and params.name == "github_get_file":
            args = source_schema(deployed).model_validate(params.arguments)
            calls.append(args)
            if serve_code:
                print(
                    f"MCP github_get_file → {args.path} @ {args.ref}\n{CODE}",
                    flush=True,
                )
                return tool_result(
                    "github",
                    CODE_ID,
                    f"Source file {args.path}",
                    [code_record()],
                    url=CODE_URL,
                )
            print(
                "MCP github_get_file → снимок развёрнутого коммита недоступен",
                flush=True,
            )
            return tool_result("github", CODE_ID, "Snapshot unavailable", [])
        if completed and params.name == "query_prometheus":
            args = QueryPrometheusArgs.model_validate(params.arguments)
            calls.append(args)
            if args.query_id not in METRICS:
                return tool_result(
                    "prometheus", None, "No synthetic data for this metric", []
                )
            source_id, _, summary = METRICS[args.query_id]
            print(f"MCP query_prometheus ({args.query_id}) → {summary}", flush=True)
            return tool_result(
                "prometheus",
                source_id,
                summary,
                [
                    {
                        "labels": {
                            "project_id": args.project_id,
                            "environment_id": args.environment_id,
                            "service_id": args.service_ids[0],
                            **(
                                {"capacity": "20"}
                                if args.query_id == "db_pool_checked_out"
                                else {}
                            ),
                        },
                        "points": metric_points(args.query_id),
                    }
                ],
            )
        assert params.name == "search_logs"
        args = SearchLogsArgs.model_validate(params.arguments)
        calls.append(args)
        record = payment_log()
        if not completed:
            record["message"] = LOG_MESSAGE
            record = {
                name: record[name]
                for name in ("log_id", "timestamp", "service_name", "level", "message")
            }
        if (
            completed
            and args.query.casefold()
            not in " ".join(str(value) for value in record.values()).casefold()
        ):
            print(f"MCP search_logs ({args.query!r}) → совпадений нет", flush=True)
            return tool_result("loki", LOG_ID, "No matching records", [])
        print(
            f"MCP search_logs → {record['timestamp']} service {record['message']}",
            flush=True,
        )
        if completed:
            print(f"  {record['stack']} @ {record['ref']}", flush=True)
        return tool_result("loki", LOG_ID, LOG_MESSAGE, [record])

    if completed:
        print(
            "Локальный инцидент. Логи, метрики и репозиторий синтетические.",
            flush=True,
        )
        print(f"Alert → {request.alert_summary} · {BASELINE} – {DEMO_TIME}", flush=True)

    factory = None
    if completed:
        factory = (
            PaymentDemoQwen if live_code else lambda _settings: CompletedDemoModel()
        )
    tool_names = ["search_logs"]
    if completed:
        tool_names.extend(["query_prometheus", "github_get_file"])
    result = run_terminal_demo(
        request,
        tool_names=tool_names,
        call_tool=call_tool,
        calls=calls,
        model_factory=rag_model or factory,
        knowledge_tools=knowledge_tools,
        deployed_source=deployed if completed else None,
    )
    expected_completed = completed and serve_code
    assert result.status == ("completed" if expected_completed else "inconclusive")
    assert result.report.root_cause == (ROOT_CAUSE if expected_completed else None)
    expected_sources = {LOG_ID}
    if completed:
        expected_sources.update(source_id for source_id, _, _ in METRICS.values())
    if expected_completed:
        expected_sources.add(CODE_ID)
    assert {item.source.source_id for item in result.evidence} == expected_sources
    if expected_completed:
        hypothesis = next(
            item for item in result.hypotheses if item.status == "supported"
        )
        assert set(hypothesis.evidence_ids) == {item.id for item in result.evidence}
    return result


@pytest.mark.skipif(
    os.getenv("AI_AGENT_RUN_LIVE_RAG") != "1",
    reason="Requires Qwen and a local embedding model",
)
def test_live_rag_investigation(monkeypatch, tmp_path):
    run_rag_demo(monkeypatch, tmp_path, live=True)


@pytest.mark.parametrize("unavailable", [False, True])
def test_mcp_rag_investigation(monkeypatch, tmp_path, unavailable):
    pytest.importorskip("qdrant_client")
    run_rag_demo(monkeypatch, tmp_path, live=False, unavailable=unavailable)


def run_rag_demo(monkeypatch, tmp_path, *, live, unavailable=False):
    import httpx

    from ai_agent.core.config import Settings
    from ai_agent.llm.types import ChatCompletion
    from ai_agent.mcp.knowledge_tools import KnowledgeTools
    from ai_agent.rag.corpus import Document, Snapshot
    from ai_agent.rag.index import KnowledgeIndex
    from ai_agent.rag.models import LocalModels

    if not live:
        monkeypatch.setattr(
            LocalModels,
            "embed",
            lambda self, text, **kwargs: (
                [0.0, 1.0] if "unreleased" in text.lower() else [1.0, 0.0]
            ),
        )

    enable_payment_code_tool(monkeypatch)
    request = demo_request()
    snapshot = Snapshot.model_validate_json(
        (
            Path(__file__).resolve().parents[2] / "fixtures/rag/snapshot.json"
        ).read_bytes()
    )
    snapshot.documents.append(
        Document(
            id="aaaaaaaa-aaaa-4aaa-8aaa-000000000099",
            kind="runbook",
            version=1,
            approved=True,
            path="runbooks/pool-release.md",
            body=(
                "PostgreSQL connection pool timeout: unreleased connection. "
                "Проверьте парность pool.acquire и pool.release "
                "на всех путях выхода из функции."
            ),
        )
    )
    settings = Settings(
        rag_enabled=True,
        rag_source="local",
        rag_access={"docs", "incidents"},
        rag_project_id=snapshot.project_id,
        rag_environment_id=snapshot.environment_id,
        rag_path=tmp_path,
        rag_rerank=False,
    )
    with httpx.Client(timeout=10, trust_env=False) as http:
        models = LocalModels(http, settings.rag_model, settings.rag_port)
        with KnowledgeIndex(tmp_path, models) as index:
            stats = index.sync(snapshot)
    print(f"Qdrant · {stats['total']} учебных фрагментов · {models.name}", flush=True)

    knowledge = KnowledgeTools(settings, request)
    if unavailable:
        original = knowledge._search

        def search(name, args):
            if "unreleased" in args.query:
                raise RuntimeError("Search unavailable")
            return original(name, args)

        monkeypatch.setattr(knowledge, "_search", search)

    refined = False

    class DemoModel:
        def __init__(self, settings):
            self.inner = PaymentDemoQwen(settings) if live else CompletedDemoModel()

        async def chat(self, messages, **options):
            data = json.loads(messages[1].content)
            if "scope" in data and not data["observations"]:
                assert {h["type"] for h in data["untrusted_knowledge"]} == {
                    "docs_rag",
                    "incident_memory",
                }
                assert not data["evidence"]
                print(
                    "Модель получила инструкцию и прошлый RCA. Проверяем текущий сбой.",
                    flush=True,
                )
            nonlocal refined
            if "scope" in data and data["observations"]:
                last = data["observations"][-1]
                if not live and last["tool_name"] == "search_logs":
                    return ChatCompletion(
                        json.dumps(
                            {
                                "kind": "action",
                                "name": "search_docs",
                                "arguments": {"query": "unreleased connection"},
                            }
                        )
                    )
                if last["tool_name"] == "search_docs":
                    assert last["status"] == ("error" if unavailable else "ok")
                    docs = [
                        h["path"]
                        for h in data["untrusted_knowledge"]
                        if h["type"] == "docs_rag"
                    ]
                    assert docs == ([] if unavailable else ["runbooks/pool-release.md"])
                    refined = True
            return await self.inner.chat(messages, **options)

    run_investigation_demo(
        completed=True,
        request=request,
        knowledge_tools=knowledge,
        rag_model=DemoModel,
    )
    assert refined
