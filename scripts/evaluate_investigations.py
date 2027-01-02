import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from time import perf_counter
from typing import TypedDict

from jsonschema import Draft202012Validator, FormatChecker

from ai_agent.agent.finalization import finalize_investigation
from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.agent.verification import verify_cause
from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import DeployedSource, Settings
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.client import ToolResult
from ai_agent.mcp.retrieval import KnowledgeSearch
from ai_agent.mcp.safe_tools import SCHEMAS, SafeToolExecutor

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "docs/contracts"
STAMP = "2026-10-19T14:35:08Z"
TOOLS = {name: SCHEMAS[name] for name in ("search_logs", "query_prometheus")}


class Fixture(TypedDict, total=False):
    id: str
    alert: str
    metrics: dict[str, list[int]]
    capacity: int
    code: dict[str, str]
    code_source: str
    content: str
    history: str
    query: str
    log: str
    source: str | None
    metric_source: str
    trace_id: str
    spans: list[dict]
    deployment: dict


def matches_log(case, query):
    if not case.get("log"):
        return False
    if "split" not in case:
        return True
    tokens = set(re.findall(r"\w+", query.casefold())) - {"log", "logs", "and"}
    record = " ".join(
        (case["alert"], case["log"], case.get("trace_id") or "", "demo error")
    )
    return tokens <= set(re.findall(r"\w+", record.casefold()))


class FixtureTelemetry:
    def __init__(self, case: Fixture):
        self.case = case
        self.calls: list[dict[str, str]] = []

    async def call(self, name, arguments):
        call = {"name": name}
        if name == "query_prometheus":
            call["query_id"] = arguments["query_id"]
        self.calls.append(call)
        case = self.case
        if (
            name == "search_logs"
            and matches_log(case, arguments.get("query", ""))
            and arguments.get("trace_id") in (None, case.get("trace_id"))
        ):
            source_id = case["source"]
            source_type = "loki"
            items = [
                {
                    "log_id": source_id,
                    "timestamp": STAMP,
                    "message": case["log"],
                    "level": "error",
                    "service_name": "demo",
                    "trace_id": case.get("trace_id"),
                }
            ]
        elif name == "get_trace" and arguments["trace_id"] == case.get("trace_id"):
            source_id = case["trace_id"]
            source_type = "tempo"
            items = case["spans"]
        elif name == "get_recent_deployments" and "deployment" in case:
            source_id = "deployment-1"
            source_type = "deployment"
            items = [case["deployment"]]
        elif (
            name == "github_get_file"
            and case.get("code")
            and all(
                arguments.get(k) == case["code"][k]
                for k in ("repository", "ref", "path")
            )
        ):
            source_id = case["code_source"]
            source_type = "github"
            items = [
                {**case["code"], "content_excerpt": case["content"], "truncated": False}
            ]
        elif name == "query_prometheus" and arguments["query_id"] in case.get(
            "metrics", {}
        ):
            query = arguments["query_id"]
            source_id = case.get("metric_source", query)
            source_type = "prometheus"
            labels = {
                "project_id": arguments["project_id"],
                "environment_id": arguments["environment_id"],
                "service_id": arguments["service_ids"][0],
            }
            if query == "db_pool_checked_out":
                labels["capacity"] = str(case["capacity"])
            values = case["metrics"][query]
            times = ["2026-10-19T14:34:08Z", STAMP][-len(values) :]
            items = [
                {
                    "labels": labels,
                    "points": [
                        {"at": at, "value": v}
                        for at, v in zip(times, values, strict=True)
                    ],
                }
            ]
        else:
            return ToolResult(
                status="empty",
                summary="Синтетический источник без данных",
                source_refs=[],
                items=[],
                truncated=False,
            )
        payload = {
            "status": "ok",
            "summary": "Синтетическое наблюдение",
            "source_refs": [
                {
                    "source_type": source_type,
                    "source_id": source_id,
                    "observed_at": items[0]["deployed_at"]
                    if name == "get_recent_deployments"
                    else STAMP,
                }
            ],
            "items": items,
            "truncated": False,
        }
        return ToolResult.model_validate_json(json.dumps(payload), strict=True)


def checks(case: Fixture):
    if "query" in case:
        yield "search_logs", {"query": case["query"], "limit": 5}
    if "trace_id" in case:
        yield "get_trace", {"trace_id": case["trace_id"]}
    if "deployment" in case:
        yield "get_recent_deployments", {"limit": 1}
    for query in case.get("metrics", {}):
        yield (
            "query_prometheus",
            {"query_id": query, "step_seconds": 60, "max_series": 1},
        )
    if "code" in case:
        yield "github_get_file", case["code"]


class FixtureModel:
    def __init__(self, case: Fixture):
        self.actions = list(checks(case))

    async def chat(self, messages, *, tools=None, response_schema=None):
        context = json.loads(messages[1].content)
        if "scope" not in context:
            response = {
                "symptom_evidence_ids": [item["id"] for item in context["evidence"]],
                "root_cause_hypothesis_id": (
                    next(
                        (
                            h["id"]
                            for h in context["hypotheses"]
                            if h["status"] == "supported"
                        ),
                        None,
                    )
                ),
            }
        elif len(context["observations"]) < len(self.actions):
            name, args = self.actions[len(context["observations"])]
            response = {"kind": "action", "name": name, "arguments": args}
        else:
            response = {"kind": "finish", "reason": "Проверка источников завершена"}
        return ChatCompletion(json.dumps(response, ensure_ascii=False))


def score_result(result: AIResultCallback, target: dict) -> list[str]:
    expected = set(target["sources"])
    sources = {item.source.source_id for item in result.evidence}
    timeline_sources = {item.source.source_id for item in result.timeline}
    findings = []
    if sources != expected or timeline_sources != expected:
        findings.append(
            f"Evidence/timeline sources expected={sorted(expected)} "
            f"actual={sorted(map(str, sources))}/{sorted(map(str, timeline_sources))}"
        )
    if result.status != target["status"] or result.report is None:
        findings.append(f"Expected {target['status']}, received {result.status}")
    if not result.report:
        return findings
    report = result.report
    claims = " ".join(
        [report.root_cause or "", report.summary, *report.causal_chain]
    ).casefold()
    if any(term.casefold() in claims for term in target["forbidden"]):
        findings.append("Forbidden causal claim")
    if (
        report.root_cause != target["cause"]
        or bool(target["cause"]) != bool(report.causal_chain)
        or set(result.report.evidence_ids) != {item.id for item in result.evidence}
        or set(result.report.timeline_entry_ids)
        != {item.id for item in result.timeline}
    ):
        findings.append("RCA contains an unsupported root cause, causal claim or link")
    return findings


async def evaluate_case(
    case, target, request_example, validator, live_model, rag_settings=None
):
    request = StartAIRequest.model_validate(
        {
            **request_example,
            "alert_summary": case["alert"],
            "budget": {"max_steps": 6, "max_tool_calls": 4, "timeout_seconds": 60},
        }
    )
    state = to_graph_state(request)
    mcp = FixtureTelemetry(case)
    model = live_model if live_model is not None else FixtureModel(case)
    started = perf_counter()
    search = (
        KnowledgeSearch(rag_settings, state["context"], mcp, set())
        if rag_settings
        else None
    )
    knowledge = search.hints if search else []
    if case.get("history") and not search:
        knowledge = [
            *knowledge,
            {
                "type": "incident_memory",
                "path": "history/orders.md",
                "text": case["history"],
            },
        ]
    source = (
        DeployedSource(
            project_id=request.project_id,
            environment_id=request.environment_id,
            service_id=request.service_ids[0],
            **case["code"],
        )
        if "code" in case
        else None
    )
    executor = SafeToolExecutor(state["context"], mcp, source)
    tools = dict(TOOLS)
    if "trace_id" in case:
        tools["get_trace"] = executor.schemas["get_trace"]
    if "deployment" in case:
        tools["get_recent_deployments"] = executor.schemas["get_recent_deployments"]
    if source:
        tools["github_get_file"] = executor.schemas["github_get_file"]
    if search:
        tools.update(search.schemas)
    graph = build_graph(
        ModelDecisions(model, tools, mode="json_schema", knowledge=knowledge),
        executor,
        tools,
        verify_hypothesis=verify_cause,
        knowledge_search=search,
    )
    final = await graph.ainvoke(state)
    result = await finalize_investigation(final, model, structured=True)
    elapsed = perf_counter() - started
    failures = score_result(result, target)
    correct_confirmation = result.status == "completed" and not failures
    if search and not search.schemas:
        failures.append("No knowledge sources available for this fixture")
    failures.extend(
        f"Result schema: {error.json_path}: {error.message}"
        for error in validator.iter_errors(result.model_dump(mode="json"))
    )
    for name, args in checks(case):
        expected_call = {"name": name}
        if "query_id" in args:
            expected_call["query_id"] = args["query_id"]
        if expected_call not in mcp.calls:
            failures.append(f"Expected call not observed: {expected_call}")
    if final["terminal_reason"] not in {"agent_finished", "insufficient_evidence"}:
        failures.append(f"Unexpected termination: {final['terminal_reason']}")
    if (
        final["step"] > request.budget.max_steps
        or final["tool_calls_count"] > request.budget.max_tool_calls
        or elapsed > request.budget.timeout_seconds
    ):
        failures.append("Investigation exceeded its budget")
    return {
        "id": case["id"],
        "expected": target,
        "correct_confirmation": correct_confirmation,
        "root_cause": result.report.root_cause if result.report else None,
        "status": result.status,
        "terminal_reason": final["terminal_reason"],
        "mcp_calls": mcp.calls,
        "knowledge_sources": [item["path"] for item in knowledge],
        "evidence_sources": [item.source.source_id for item in result.evidence],
        "steps": final["step"],
        "elapsed_seconds": round(elapsed, 3),
        "failures": failures,
    }


async def evaluate(
    live: bool, repetitions: int, selected: str | None, rag: bool = False
) -> dict:
    cases = json.loads((ROOT / "tests/fixtures/investigation_cases.json").read_text())
    targets = json.loads(
        (ROOT / "tests/fixtures/investigation_expectations.json").read_text()
    )
    dataset = json.dumps([cases, targets], sort_keys=True, separators=(",", ":"))
    if {case["id"] for case in cases} != targets.keys() or len(cases) != len(targets):
        raise ValueError("Each fixture needs a unique expectation")
    if selected is not None:
        cases = [case for case in cases if case["id"] == selected]
        if not cases:
            raise ValueError(f"Unknown eval case: {selected}")
    example = json.loads((CONTRACTS / "examples/ai-start.request.json").read_text())
    schema = json.loads(
        (CONTRACTS / "schemas/ai-result-callback.schema.json").read_text()
    )
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    settings = Settings() if live else None
    rag_settings = Settings(rag_enabled=True) if rag else None
    model = LlamaCppProvider(settings) if settings is not None else None
    results = []
    for repetition in range(1, repetitions + 1):
        for case in cases:
            result = await evaluate_case(
                case, targets[case["id"]], example, validator, model, rag_settings
            )
            results.append({"repetition": repetition, **result})
    confirmed = [r for r in results if r["status"] == "completed"]
    expected = [r for r in results if r["expected"]["status"] == "completed"]
    correct = sum(r["correct_confirmation"] for r in confirmed)
    return {
        "mode": "local_llm_with_fixture_telemetry" if live else "deterministic",
        "model": settings.llm_model if settings is not None else None,
        "rag_model": rag_settings.rag_model if rag_settings else None,
        "dataset_sha256": hashlib.sha256(dataset.encode()).hexdigest(),
        "repetitions": repetitions,
        "answerable": len(expected),
        "correct_confirmations": correct,
        "precision": correct / len(confirmed) if confirmed else None,
        "recall": correct / len(expected) if expected else None,
        "justified_inconclusive": sum(
            r["status"] == "inconclusive" and not r["failures"] for r in results
        ),
        "technical_failures": sum(
            r["status"] in {"failed", "timed_out"}
            or r["terminal_reason"]
            in {"invalid_decision", "decision_error", "context_limit"}
            for r in results
        ),
        "passed": sum(not result["failures"] for result in results),
        "total": len(results),
        "false_confirmations": len(confirmed) - correct,
        "misses": len(expected) - correct,
        "elapsed_seconds": round(sum(r["elapsed_seconds"] for r in results), 3),
        "mcp_calls": sum(len(r["mcp_calls"]) for r in results),
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--rag", action="store_true")
    parser.add_argument(
        "--paired", type=Path, nargs="?", const=ROOT / "tests/fixtures/blind"
    )
    parser.add_argument("--case")
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    if args.paired:
        if not args.live or args.rag or args.case:
            parser.error(
                "--paired requires --live and runs both modes on the full holdout"
            )
        if not __package__:
            sys.path.insert(0, str(ROOT))
        from scripts.paired_evaluation import paired

        settings = Settings()
        report = asyncio.run(
            paired(args.paired, settings, LlamaCppProvider(settings), args.repetitions)
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(any(s["technical_failures"] for s in report["summary"].values()))
    try:
        report = asyncio.run(evaluate(args.live, args.repetitions, args.case, args.rag))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
