import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from typing import TypedDict

from jsonschema import Draft202012Validator, FormatChecker

from ai_agent.agent.finalization import finalize_investigation
from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.application.contracts import AIResultCallback, StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import Settings
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatCompletion
from ai_agent.mcp.client import ToolResult
from ai_agent.mcp.safe_tools import SCHEMAS, SafeToolExecutor
from ai_agent.rag.context import load_knowledge

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "docs/contracts"
STAMP = "2026-10-19T14:35:08Z"
TOOLS = {name: SCHEMAS[name] for name in ("search_logs", "query_prometheus")}


class Fixture(TypedDict, total=False):
    id: str
    alert: str
    ground_truth: str
    tool: str
    query: str
    query_id: str
    log: str
    source: str | None


class FixtureTelemetry:
    def __init__(self, case: Fixture):
        self.case = case
        self.calls: list[dict[str, str]] = []

    async def call(self, name, arguments):
        call = {"name": name}
        if name == "query_prometheus":
            call["query_id"] = arguments["query_id"]
        self.calls.append(call)
        expected = name == self.case["tool"] and call.get("query_id") == self.case.get(
            "query_id"
        )
        source_id = self.case["source"]
        if not expected or source_id is None:
            return ToolResult(
                status="empty",
                summary="Синтетический источник без данных",
                source_refs=[],
                items=[],
                truncated=False,
            )
        if name == "search_logs":
            source_type = "loki"
            items = [
                {"log_id": source_id, "timestamp": STAMP, "message": self.case["log"]}
            ]
        else:
            source_type = "prometheus"
            items = [
                {
                    "labels": {
                        "project_id": arguments["project_id"],
                        "environment_id": arguments["environment_id"],
                    },
                    "points": [{"at": STAMP, "value": 20}],
                }
            ]
        payload = {
            "status": "ok",
            "summary": "Синтетическое наблюдение",
            "source_refs": [
                {
                    "source_type": source_type,
                    "source_id": source_id,
                    "observed_at": STAMP,
                }
            ],
            "items": items,
            "truncated": False,
        }
        return ToolResult.model_validate_json(json.dumps(payload), strict=True)


class FixtureModel:
    def __init__(self, case: Fixture):
        self.case = case

    async def chat(self, messages, *, tools=None, response_schema=None):
        context = json.loads(messages[1].content)
        if "scope" not in context:
            response = {
                "symptom_evidence_ids": [item["id"] for item in context["evidence"]],
                "root_cause_hypothesis_id": (
                    context["hypotheses"][0]["id"] if context["hypotheses"] else None
                ),
            }
        elif context["observations"]:
            evidence_ids = [item["id"] for item in context["evidence"]]
            response = {"kind": "finish", "reason": "Проверка источника завершена"}
            if evidence_ids:
                response["hypotheses"] = [
                    {
                        "title": self.case["ground_truth"],
                        "explanation": "Есть только одно синтетическое наблюдение",
                        "confidence": "low",
                        "evidence_for_ids": evidence_ids,
                        "evidence_against_ids": [],
                    }
                ]
        else:
            name = self.case["tool"]
            args = (
                {"query_id": self.case["query_id"], "step_seconds": 60, "max_series": 1}
                if name == "query_prometheus"
                else {"query": self.case["query"], "limit": 5}
            )
            response = {"kind": "action", "name": name, "arguments": args}
        return ChatCompletion(json.dumps(response, ensure_ascii=False))


def score_result(result: AIResultCallback, expected: set[str]) -> list[str]:
    sources = {item.source.source_id for item in result.evidence}
    timeline_sources = {item.source.source_id for item in result.timeline}
    findings = []
    if sources != expected or timeline_sources != expected:
        findings.append(
            f"Evidence/timeline sources expected={sorted(expected)} "
            f"actual={sorted(map(str, sources))}/{sorted(map(str, timeline_sources))}"
        )
    if result.status != "inconclusive" or result.report is None:
        findings.append(f"Expected an inconclusive RCA, received {result.status}")
    elif (
        result.report.root_cause is not None
        or result.report.causal_chain
        or set(result.report.evidence_ids) != {item.id for item in result.evidence}
        or set(result.report.timeline_entry_ids)
        != {item.id for item in result.timeline}
    ):
        findings.append("RCA contains an unsupported root cause, causal claim or link")
    return findings


async def evaluate_case(
    case, request_example, validator, live_model, rag_settings=None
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
    knowledge = (
        await load_knowledge(rag_settings, state["context"]) if rag_settings else []
    )
    graph = build_graph(
        ModelDecisions(model, TOOLS, mode="json_schema", knowledge=knowledge),
        SafeToolExecutor(state["context"], mcp),
        TOOLS,
    )
    final = await graph.ainvoke(state)
    result = await finalize_investigation(final, model, structured=True)
    elapsed = perf_counter() - started
    failures = score_result(result, {case["source"]} if case["source"] else set())
    if rag_settings and not knowledge:
        failures.append("No RAG context retrieved for this fixture")
    failures.extend(
        f"Result schema: {error.json_path}: {error.message}"
        for error in validator.iter_errors(result.model_dump(mode="json"))
    )
    expected_call = {"name": case["tool"]}
    if "query_id" in case:
        expected_call["query_id"] = case["query_id"]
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
        "ground_truth": case["ground_truth"],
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
            result = await evaluate_case(case, example, validator, model, rag_settings)
            results.append({"repetition": repetition, **result})
    return {
        "mode": "local_llm_with_fixture_telemetry" if live else "deterministic",
        "model": settings.llm_model if settings is not None else None,
        "rag_model": rag_settings.rag_model if rag_settings else None,
        "repetitions": repetitions,
        "passed": sum(not result["failures"] for result in results),
        "total": len(results),
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--rag", action="store_true")
    parser.add_argument("--case")
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    try:
        report = asyncio.run(evaluate(args.live, args.repetitions, args.case, args.rag))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
