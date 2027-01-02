import asyncio
import hashlib
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from statistics import median
from time import perf_counter, time
from uuid import NAMESPACE_URL, uuid5

import httpx
from mcp import types

from ai_agent.agent.finalization import finalize_investigation
from ai_agent.agent.graph import build_graph
from ai_agent.agent.model_decisions import ModelDecisions
from ai_agent.agent.verification import verify_cause
from ai_agent.application.contracts import StartAIRequest
from ai_agent.application.mappers import to_graph_state
from ai_agent.core.config import DeployedSource
from ai_agent.llm.errors import LLMError
from ai_agent.mcp.client import KNOWLEDGE_TOOLS, MCPClientError, connect_mcp
from ai_agent.mcp.knowledge_tools import KnowledgeTools
from ai_agent.mcp.retrieval import KnowledgeSearch
from ai_agent.mcp.safe_tools import SafeToolExecutor, _clean
from ai_agent.rag.corpus import Snapshot, safe_text
from ai_agent.rag.index import KnowledgeIndex
from ai_agent.rag.models import LocalModels
from scripts.evaluate_investigations import CONTRACTS, FixtureTelemetry
from tests.integration.application.terminal_demo import serve_mcp

BUDGET = {"max_steps": 8, "max_tool_calls": 10, "timeout_seconds": 180}
TOOLS = ("search_logs", "get_trace", "query_prometheus")
INVALID_DECISIONS = {
    "invalid_decision",
    "invalid_hypothesis",
    "invalid_or_out_of_scope_action",
    "unavailable_tool",
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def split_cases(cases):
    groups = {}
    seen = set()
    origin = {}
    for case in cases:
        key, group, split = case["id"], case["group"], case["split"]
        if not group or split not in {"development", "holdout"} or key in seen:
            raise ValueError("Invalid case, split or group")
        if any(
            not safe_text(case[k]) for k in ("alert", "log", "content") if k in case
        ):
            raise ValueError("Anonymize case data before replay")
        if groups.setdefault(group, split) != split:
            raise ValueError("Incident appears in both splits")
        for field in ("source", "trace_id"):
            value = case.get(field)
            if value and origin.setdefault((field, value), group) != group:
                raise ValueError("Shared event identifiers require the same group")
        seen.add(key)
    selected = [c for c in cases if c["split"] == "holdout"]
    if not selected:
        raise ValueError("No holdout cases")
    return selected


def snapshot_for(request, rows, excluded):
    def fingerprint(row):
        return " ".join(row["body"].casefold().split())

    blocked = set()
    for row in rows:
        date = datetime.fromisoformat(row["published_at"])
        if (
            not row["group"]
            or row["group"] in excluded
            or date >= request.detected_at
            or not row["approved"]
            or row["id"] == str(request.incident_id)
            or row.get("investigation_id") == str(request.investigation_id)
        ):
            blocked.add(fingerprint(row))
    return Snapshot(
        project_id=request.project_id,
        environment_id=request.environment_id,
        documents=[
            {k: v for k, v in row.items() if k not in {"published_at", "group"}}
            for row in rows
            if fingerprint(row) not in blocked
        ],
    )


def index_snapshot(settings, snapshot):
    with httpx.Client(timeout=10, trust_env=False) as http:
        models = LocalModels(http, settings.rag_model, settings.rag_port)
        with KnowledgeIndex(settings.rag_path, models) as index:
            stats = index.sync(snapshot)
    return {
        "snapshot": digest(snapshot.model_dump(mode="json")),
        "chunks": stats["total"],
        "model": models.name,
        "min_score": settings.rag_min_score,
    }


async def investigate(case, request, settings, model, calls):
    state = to_graph_state(request)
    context = state["context"]
    source = None
    names = list(TOOLS)
    if "code" in case:
        source = DeployedSource(
            project_id=context.project_id,
            environment_id=context.environment_id,
            service_id=context.service_ids[0],
            **{key: case["code"][key] for key in ("repository", "ref", "path")},
        )
        names.append("github_get_file")
    if "deployment" in case:
        names.append("get_recent_deployments")
    telemetry = FixtureTelemetry(case)
    schemas = SafeToolExecutor(context, telemetry, source).schemas
    knowledge = KnowledgeTools(settings, context) if settings.rag_enabled else None

    async def list_tools(_ctx, _params):
        tools = [
            types.Tool(name=n, inputSchema=schemas[n].model_json_schema())
            for n in names
        ]
        return types.ListToolsResult(
            tools=tools + (knowledge.descriptors() if knowledge else [])
        )

    async def dispatch(_ctx, params):
        name, args = params.name, params.arguments
        action = {
            "name": name,
            "arguments": {
                k: _clean(v) if isinstance(v, str) else v for k, v in args.items()
            },
        }
        calls.append(action)
        if name in KNOWLEDGE_TOOLS and knowledge:
            response = await knowledge.call(name, args)
        else:
            result = await telemetry.call(name, args)
            response = types.CallToolResult(
                content=[],
                structuredContent=result.model_dump(mode="json", exclude_none=True),
            )
        payload = response.structured_content or {}
        action["status"] = payload.get("status", "error")
        action["sources"] = [ref["source_id"] for ref in payload.get("source_refs", [])]
        return response

    async with serve_mcp(list_tools, dispatch) as url:
        client = settings.model_copy(
            update={"mcp_url": url, "rag_source": "mcp", "mcp_token": None}
        )
        async with connect_mcp(client) as mcp:
            available = {tool.name for tool in await mcp.discover()}
            search = KnowledgeSearch(client, context, mcp, available)
            state["deadline_at"] = time() + context.budget.timeout_seconds
            executor = SafeToolExecutor(context, mcp, source)
            selected = {name: schemas[name] for name in names if name in available}
            selected.update(search.schemas)
            graph = build_graph(
                ModelDecisions(
                    model, selected, mode="json_schema", knowledge=search.hints
                ),
                executor,
                selected,
                knowledge_search=search,
                verify_hypothesis=verify_cause,
            )
            final = await graph.ainvoke(state)
            result = await finalize_investigation(final, model, structured=True)
            facts = {e["id"]: e["source"]["metadata"] for e in final["evidence"]}
            return result, final["terminal_reason"], facts


def source_key(item):
    return f"{item.source.source_type}:{item.source.source_id}"


def grade(result, target, metadata):
    report = result.report
    issues = []
    expected = target["cause"]
    if result.status == "completed":
        supported = [h for h in result.hypotheses if h.status == "supported"]
        if not expected:
            issues.append("Подтверждение при недостатке данных")
        elif len(supported) != 1 or supported[0].id != uuid5(
            result.investigation_id, expected
        ):
            issues.append("Подтверждена другая гипотеза")
        links = {key for h in supported for key in h.evidence_ids}
    else:
        links = set(report.evidence_ids) if report else set()
        if expected:
            issues.append("Причина не подтверждена")
    timeline = {
        source_key(t)
        for t in result.timeline
        if report and t.id in report.timeline_entry_ids
    }
    facts = {
        source_key(e): metadata[str(e.id)]
        for e in result.evidence
        if e.id in links and report and e.id in report.evidence_ids
    }
    for ref, required in target["sources"].items():
        if ref not in facts or ref not in timeline:
            issues.append(f"Нет ссылки на {ref}")
        elif any(facts[ref].get(k) != v for k, v in required.items()):
            issues.append(f"Не совпадают факты {ref}")
    return issues


async def run_one(case, request, settings, model, snapshot):
    calls = []
    index = None
    start = perf_counter()
    try:
        if settings.rag_enabled:
            index = index_snapshot(settings, snapshot)
            start = perf_counter()
        async with asyncio.timeout(request.budget.timeout_seconds):
            result, reason, metadata = await investigate(
                case, request, settings, model, calls
            )
    except (TimeoutError, OSError, httpx.HTTPError, MCPClientError, LLMError) as exc:
        result, reason, metadata = None, type(exc).__name__, {}
    return result, {
        "status": result.status if result else "failed",
        "terminal_reason": reason,
        "index": index,
        "facts": metadata,
        "actions": calls,
        "mcp_calls": len(calls),
        "elapsed_seconds": round(perf_counter() - start, 2),
    }


def assess(result, target, row):
    row["answerable"] = bool(target["cause"])
    row["root_cause"] = result.report.root_cause if result and result.report else None
    row["limitations"] = result.report.limitations if result and result.report else []
    row["evidence"] = (
        [e.model_dump(mode="json") for e in result.evidence] if result else []
    )
    row["issues"] = grade(result, target, row["facts"]) if result else []
    row["correct_confirmation"] = row["status"] == "completed" and not row["issues"]
    if any(
        c.get("status", "error") == "error"
        for c in row["actions"]
        if c["name"] in KNOWLEDGE_TOOLS
    ):
        row["issues"].append("Поиск по базе знаний недоступен")
        row["outcome"] = "technical"
    elif row["status"] not in {"completed", "inconclusive"} or row[
        "terminal_reason"
    ] in INVALID_DECISIONS | {"decision_error", "context_limit"}:
        row["issues"].append(row["terminal_reason"])
        row["outcome"] = "technical"
    elif row["issues"]:
        row["outcome"] = "review"
    else:
        row["outcome"] = "correct" if row["status"] == "completed" else "justified"


def summarize(rows):
    correct = sum(r["correct_confirmation"] for r in rows)
    confirmed = sum(r["status"] == "completed" for r in rows)
    possible = sum(r["answerable"] for r in rows)
    return {
        "total": len(rows),
        "median_seconds": median(r["elapsed_seconds"] for r in rows),
        "invalid_decisions": sum(
            r["terminal_reason"] in INVALID_DECISIONS for r in rows
        ),
        "timeouts": sum(
            r["status"] == "timed_out"
            or r["terminal_reason"]
            in {"TimeoutError", "LLMTimeoutError", "deadline_exceeded"}
            for r in rows
        ),
        "answerable": possible,
        "correct_confirmations": correct,
        "false_confirmations": confirmed - correct,
        "misses": possible - correct,
        "justified_inconclusive": sum(r["outcome"] == "justified" for r in rows),
        "needs_review": sum(r["outcome"] == "review" for r in rows),
        "technical_failures": sum(r["outcome"] == "technical" for r in rows),
        "precision": correct / confirmed if confirmed else None,
        "recall": correct / possible if possible else None,
        "mcp_calls": sum(len(r["actions"]) for r in rows),
        "elapsed_seconds": round(sum(r["elapsed_seconds"] for r in rows), 2),
    }


async def paired(folder: Path, settings, model, repetitions: int = 1):
    if repetitions < 1:
        raise ValueError("Expected at least one repetition")
    cases, documents, targets = [
        json.loads((folder / f"{f}.json").read_text())
        for f in ("cases", "knowledge", "expectations")
    ]
    selected = split_cases(cases)
    if {case["id"] for case in selected} != targets.keys():
        raise ValueError("Holdout cases need separate expectations")
    example = json.loads((CONTRACTS / "examples/ai-start.request.json").read_text())
    pairs = []
    modes = ["without_rag", "with_rag"]
    excluded = {c["group"] for c in selected}
    for i in range(len(selected) * repetitions):
        run, position = divmod(i, len(selected))
        case = selected[position]
        request = StartAIRequest.model_validate(
            {
                **example,
                "alert_summary": case["alert"],
                "budget": BUDGET,
                "incident_id": uuid5(NAMESPACE_URL, case["group"]),
                "investigation_id": uuid5(NAMESPACE_URL, case["id"]),
            }
        )
        pair = {"id": case["id"], "repetition": run + 1}
        snapshot = snapshot_for(request, documents, excluded)
        for mode in reversed(modes) if (run + position) % 2 else modes:
            rag = mode == "with_rag"
            with tempfile.TemporaryDirectory() as tmp:
                config = settings.model_copy(
                    update={
                        "rag_enabled": rag,
                        "rag_source": "local",
                        "rag_path": Path(tmp),
                        "rag_project_id": request.project_id,
                        "rag_environment_id": request.environment_id,
                        "rag_access": frozenset({"docs", "incidents"})
                        if rag
                        else frozenset(),
                        "rag_rerank": False,
                    }
                )
                result, row = await run_one(case, request, config, model, snapshot)
            target = targets[case["id"]]
            assess(result, target, row)
            row["retrieved_ids"] = sorted(
                {
                    source
                    for call in row["actions"]
                    if call["name"] in KNOWLEDGE_TOOLS
                    for source in call.get("sources", [])
                }
            )
            pair[mode] = row
            print(
                run + 1,
                case["id"],
                mode,
                row["status"],
                row["outcome"],
                row["elapsed_seconds"],
                [a["name"] for a in row["actions"]],
                row["issues"],
                file=sys.stderr,
                flush=True,
            )
        pair["decision_changed"] = any(
            pair["without_rag"][k] != pair["with_rag"][k]
            for k in ("status", "root_cause")
        )
        pair["changed"] = any(
            pair[modes[0]][k] != pair[modes[1]][k]
            for k in ("status", "root_cause", "outcome")
        )
        pair["delta_seconds"] = round(
            pair["with_rag"]["elapsed_seconds"]
            - pair["without_rag"]["elapsed_seconds"],
            2,
        )
        pairs.append(pair)
    return {
        "dataset_sha256": digest([cases, documents, targets]),
        "mode": "paired_mcp_replay",
        "repetitions": repetitions,
        "review_queue": [
            {
                "id": pair["id"],
                "repetition": pair["repetition"],
                "mode": mode,
                "issues": pair[mode]["issues"],
            }
            for pair in pairs
            for mode in modes
            if pair[mode]["issues"]
        ],
        "model": settings.llm_model,
        "temperature": settings.llm_temperature,
        "context_tokens": settings.llm_context_tokens,
        "max_tokens": settings.llm_max_tokens,
        "budget": BUDGET,
        "summary": {mode: summarize([p[mode] for p in pairs]) for mode in modes},
        "pairs": pairs,
    }
