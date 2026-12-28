import asyncio
import logging
from time import monotonic
from typing import TYPE_CHECKING

import httpx

from ai_agent.core.config import Settings
from ai_agent.core.logging import timed_event
from ai_agent.domain.models import InvestigationContext
from ai_agent.mcp.client import KNOWLEDGE_TOOLS, ToolResult
from ai_agent.rag.models import LocalModels

if TYPE_CHECKING:
    from ai_agent.rag.index import Scope

logger = logging.getLogger(__name__)


def search_knowledge(
    settings: Settings,
    context: InvestigationContext,
    scope: Scope,
    http: httpx.Client,
    models: LocalModels,
    name: str,
    arguments: dict,
) -> ToolResult:
    from ai_agent.rag.index import KnowledgeIndex
    from ai_agent.rag.sources import fetch_snapshot

    source = KNOWLEDGE_TOOLS[name]
    query = arguments["query"]
    limit = arguments.get("limit", 3)
    path = settings.rag_path
    backend = settings.rag_source == "backend"
    deadline = monotonic() + 3
    if backend:
        snapshot = fetch_snapshot(http, settings, context, source, deadline)
        path = path / "backend" / source
    with KnowledgeIndex(path, models) as index:
        if backend:
            index.sync(snapshot, deadline=deadline)
            if monotonic() >= deadline:
                raise TimeoutError
        result = index.call(
            scope,
            name,
            {**arguments, "limit": max(5, limit) if settings.rag_rerank else limit},
            min_score=settings.rag_min_score,
        )
    if settings.rag_rerank and len(result.items) > 1:
        texts = [str(i.get("excerpt") or i.get("summary")) for i in result.items]
        order = models.rerank(query, texts)
        result.truncated |= len(order) > limit
        result.items = [result.items[i] for i in order[:limit]]
        result.source_refs = [result.source_refs[i] for i in order[:limit]]
        result.summary = f"Найдено фрагментов: {len(result.items)}"
    return result


def first_hint(result: ToolResult) -> dict:
    ref = result.source_refs[0]
    item = result.items[0]
    return {
        "type": ref.source_type,
        "source_id": ref.source_id,
        **ref.metadata,
        "text": item.get("excerpt") or item.get("summary"),
    }


def _lookup(settings: Settings, context: InvestigationContext) -> list[dict]:
    from ai_agent.rag.index import Scope

    backend = settings.rag_source == "backend"
    scope = Scope(
        context.project_id,
        context.environment_id,
        settings.rag_access,
        context.incident_id,
        tuple(context.service_ids),
        include_unscoped=not backend,
    )
    hints = []
    with httpx.Client(timeout=1, trust_env=False) as http:
        models = LocalModels(
            http, settings.rag_model, settings.rag_port, settings.rag_rerank_port
        )
        for name, source in KNOWLEDGE_TOOLS.items():
            if source not in scope.access:
                continue
            try:
                with timed_event(logger, "rag.source", operation=name):
                    result = search_knowledge(
                        settings,
                        context,
                        scope,
                        http,
                        models,
                        name,
                        {
                            "project_id": str(context.project_id),
                            "query": context.alert_summary[:1000],
                            "limit": 1,
                        },
                    )
                    if result.items:
                        hints.append(first_hint(result))
            except (
                ValueError,
                RuntimeError,
                httpx.HTTPError,
                OSError,
                KeyError,
                TypeError,
            ):
                continue
    return hints


async def load_knowledge(
    settings: Settings, context: InvestigationContext
) -> list[dict]:
    if (
        not settings.rag_enabled
        or settings.rag_source == "mcp"
        or not settings.rag_access
        or not settings.rag_path
        or (
            settings.rag_source == "local"
            and (
                settings.rag_project_id != context.project_id
                or settings.rag_environment_id != context.environment_id
            )
        )
        or (settings.rag_source == "backend" and not context.service_ids)
        or not context.alert_summary.strip()
    ):
        return []
    try:
        with timed_event(logger, "rag.lookup") as event:
            async with asyncio.timeout(8 if settings.rag_source == "backend" else 2):
                result = await asyncio.to_thread(_lookup, settings, context)
            event["outcome"] = "ok" if result else "empty"
            return result
    except Exception:
        return []
