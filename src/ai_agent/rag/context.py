import asyncio
import logging
from time import monotonic
from typing import TYPE_CHECKING, Literal

import httpx

from ai_agent.core.config import Settings
from ai_agent.core.logging import timed_event
from ai_agent.domain.models import InvestigationContext
from ai_agent.rag.models import LocalModels

if TYPE_CHECKING:
    from ai_agent.rag.index import Scope

logger = logging.getLogger(__name__)


def _source_hint(
    settings: Settings,
    context: InvestigationContext,
    scope: Scope,
    http: httpx.Client,
    models: LocalModels,
    source: Literal["docs", "incidents"],
    name: str,
) -> dict | None:
    from ai_agent.rag.index import KnowledgeIndex
    from ai_agent.rag.sources import fetch_snapshot

    query = context.alert_summary[:1000]
    path = settings.rag_path
    backend = settings.rag_source == "backend"
    deadline = monotonic() + 3
    if backend:
        snapshot = fetch_snapshot(http, settings, context, source, deadline)
        path = path / "backend" / source
    with KnowledgeIndex(path, models) as index:
        if backend:
            index.sync(snapshot, deadline=deadline)
        result = index.call(
            scope,
            name,
            {
                "project_id": str(scope.project_id),
                "query": query,
                "limit": 5 if settings.rag_rerank else 1,
            },
            min_score=settings.rag_min_score,
        )
    if not result.items:
        return None
    texts = [str(i.get("excerpt") or i.get("summary")) for i in result.items]
    best = models.rerank(query, texts)[0] if len(texts) > 1 else 0
    ref = result.source_refs[best]
    return {
        "type": ref.source_type,
        "source_id": ref.source_id,
        **ref.metadata,
        "text": texts[best],
    }


def _lookup(settings: Settings, context: InvestigationContext) -> list[dict]:
    from ai_agent.rag.index import Scope

    backend = settings.rag_source == "backend"
    scope = Scope(
        context.project_id,
        context.environment_id,
        settings.rag_access,
        context.incident_id,
        tuple(context.service_ids) if backend else None,
    )
    hints = []
    with httpx.Client(timeout=1, trust_env=False) as http:
        models = LocalModels(
            http, settings.rag_model, settings.rag_port, settings.rag_rerank_port
        )
        for source, name in (
            ("docs", "search_docs"),
            ("incidents", "search_similar_incidents"),
        ):
            if source not in scope.access:
                continue
            try:
                with timed_event(logger, "rag.source", operation=name):
                    hint = _source_hint(
                        settings, context, scope, http, models, source, name
                    )
                    if hint:
                        hints.append(hint)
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
