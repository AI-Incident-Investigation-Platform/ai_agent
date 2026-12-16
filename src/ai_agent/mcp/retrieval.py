import asyncio
import logging
from collections.abc import Callable
from uuid import UUID

from pydantic import Field

from ai_agent.agent.state import InvestigationState
from ai_agent.core.config import Settings
from ai_agent.core.logging import timed_event
from ai_agent.domain.models import ContractModel, InvestigationContext
from ai_agent.mcp.client import KNOWLEDGE_TOOLS, MCPClientError, ToolResult
from ai_agent.mcp.safe_tools import ToolTransport
from ai_agent.rag.corpus import safe_text

logger = logging.getLogger(__name__)


class _Reference(ContractModel):
    path: str = Field(max_length=240, pattern=r"^[\w.-]+(/[\w.-]+)*$")
    version: int = Field(strict=True, gt=0)
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, gt=0)
    review_id: UUID | None = None
    investigation_id: UUID | None = None


def _hint(
    name: str, result: ToolResult, context: InvestigationContext, min_score: float
) -> dict | None:
    if (
        result.status != "ok"
        or result.error
        or len(result.items) != 1
        or len(result.source_refs) != 1
    ):
        return None
    ref = result.source_refs[0]
    item = result.items[0]
    if not ref.source_id:
        return None
    source_id = UUID(ref.source_id)
    meta = _Reference.model_validate(ref.metadata)
    if name == "search_docs":
        if ref.source_type != "docs_rag" or item.get("path") != meta.path:
            return None
        text = item.get("excerpt")
    else:
        if (
            ref.source_type != "incident_memory"
            or item.get("incident_id") != str(source_id)
            or source_id == context.incident_id
            or meta.investigation_id == context.investigation_id
        ):
            return None
        text = item.get("summary")
    score = item.get("score")
    if (
        type(score) not in (float, int)
        or not min_score <= score <= 1.00001
        or not isinstance(text, str)
        or len(text) > 480
        or meta.end - meta.start != len(text)
        or not safe_text(text)
        or not safe_text(meta.path)
        or ".." in meta.path.split("/")
    ):
        return None
    return {
        "type": ref.source_type,
        "source_id": str(source_id),
        **meta.model_dump(mode="json", exclude_none=True),
        "text": text,
    }


async def retrieve_hints(
    settings: Settings,
    state: InvestigationState,
    mcp: ToolTransport,
    available: set[str],
    *,
    canceled: Callable[[], bool] = lambda: False,
) -> list[dict]:
    context = state["context"]
    query = context.alert_summary[:1000]
    if (
        not settings.rag_enabled
        or settings.rag_source != "mcp"
        or not context.service_ids
        or not safe_text(query)
    ):
        return []
    hints = []
    for name, access in KNOWLEDGE_TOOLS.items():
        if name not in available or access not in settings.rag_access:
            continue
        if (
            canceled()
            or state["tool_calls_count"] >= state["budget"].max_tool_calls - 1
        ):
            break
        state["tool_calls_count"] += 1
        try:
            with timed_event(logger, "rag.mcp", tool_name=name) as event:
                async with asyncio.timeout(4):
                    result = await mcp.call(
                        name,
                        {
                            "project_id": str(context.project_id),
                            "query": query,
                            "limit": 1,
                        },
                    )
                hint = _hint(name, result, context, settings.rag_min_score)
                if hint:
                    hints.append(hint)
                else:
                    event["outcome"] = (
                        "empty" if result.status == "empty" else "rejected"
                    )
        except MCPClientError, TimeoutError, ValueError:
            continue
    return hints
