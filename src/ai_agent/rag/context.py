import asyncio
import logging

import httpx

from ai_agent.core.config import Settings
from ai_agent.core.logging import timed_event
from ai_agent.domain.models import InvestigationContext
from ai_agent.rag.models import LocalModels

logger = logging.getLogger(__name__)


def _lookup(settings: Settings, context: InvestigationContext) -> list[dict]:
    from ai_agent.rag.index import KnowledgeIndex, Scope

    scope = Scope(
        context.project_id,
        context.environment_id,
        settings.rag_access,
        context.incident_id,
    )
    hints = []
    query = context.alert_summary[:1000]
    with httpx.Client(timeout=1, trust_env=False) as http:
        models = LocalModels(
            http, settings.rag_model, settings.rag_port, settings.rag_rerank_port
        )
        with KnowledgeIndex(settings.rag_path, models) as index:
            for name in ("search_docs", "search_similar_incidents"):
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
                    continue
                texts = [
                    str(i.get("excerpt") or i.get("summary")) for i in result.items
                ]
                best = models.rerank(query, texts)[0] if len(texts) > 1 else 0
                ref = result.source_refs[best]
                hints.append(
                    {
                        "type": ref.source_type,
                        "source_id": ref.source_id,
                        **ref.metadata,
                        "text": texts[best],
                    }
                )
    return hints


async def load_knowledge(
    settings: Settings, context: InvestigationContext
) -> list[dict]:
    if (
        not settings.rag_enabled
        or not settings.rag_access
        or not settings.rag_path
        or settings.rag_project_id != context.project_id
        or settings.rag_environment_id != context.environment_id
        or not context.alert_summary.strip()
    ):
        return []
    try:
        with timed_event(logger, "rag.lookup") as event:
            async with asyncio.timeout(2):
                result = await asyncio.to_thread(_lookup, settings, context)
            event["outcome"] = "ok" if result else "empty"
            return result
    except Exception:
        return []
