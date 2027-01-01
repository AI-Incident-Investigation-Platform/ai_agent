import asyncio
import logging
from uuid import UUID

from pydantic import Field, field_validator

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


class KnowledgeQuery(ContractModel):
    project_id: str
    query: str = Field(min_length=1, max_length=240)

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        value = " ".join(value.split())
        if not safe_text(value):
            raise ValueError("Unsafe search query")
        return value

    def check_scope(self, context: InvestigationContext) -> None:
        if self.project_id != str(context.project_id):
            raise ValueError("Wrong project")
        if (
            self.query.casefold()
            == " ".join(context.alert_summary[:1000].split()).casefold()
        ):
            raise ValueError("Repeated initial query")


def available_searches(state: InvestigationState) -> set[str]:
    observations = state["observations"]
    history = state.get("hypothesis_history", [])
    if not (
        history
        and history[-1]["outcome"] != "pending"
        and observations
        and observations[-1]["tool_name"] not in KNOWLEDGE_TOOLS
        and observations[-1]["status"] == "ok"
        and observations[-1].get("progress", True)
        and state["evidence"]
        and state["tool_calls_count"] + 1 < state["budget"].max_tool_calls
        and state["step"] + 1 < state["budget"].max_steps
    ):
        return set()
    return KNOWLEDGE_TOOLS.keys() - {o["tool_name"] for o in observations}


class KnowledgeSearch:
    def __init__(
        self,
        settings: Settings,
        context: InvestigationContext,
        mcp: ToolTransport,
        available: set[str],
    ):
        self.context = context
        self.mcp = mcp
        self.local = None
        if settings.rag_enabled and settings.rag_source != "mcp":
            available = set()
            if settings.rag_path and settings.rag_access:
                try:
                    from ai_agent.mcp.knowledge_tools import KnowledgeTools
                except ModuleNotFoundError as exc:
                    if exc.name != "qdrant_client":
                        raise
                else:
                    self.local = KnowledgeTools(settings, context)
                    available = {t.name for t in self.local.descriptors()}
        self.min_score = settings.rag_min_score
        self.hints: list[dict] = []
        self.schemas = {
            name: KnowledgeQuery
            for name, grant in KNOWLEDGE_TOOLS.items()
            if settings.rag_enabled
            and context.service_ids
            and name in available
            and grant in settings.rag_access
        }

    async def execute(self, name: str, arguments: dict) -> dict:
        args = KnowledgeQuery.model_validate(arguments)
        args.check_scope(self.context)
        if name not in self.schemas:
            raise ValueError("Knowledge search outside investigation scope")
        status = await self._lookup(name, args.query)
        return {"status": status, "items": [], "source_refs": [], "truncated": False}

    async def _lookup(self, name: str, query: str) -> str:
        args = {"project_id": str(self.context.project_id), "query": query, "limit": 1}
        try:
            with timed_event(logger, "rag.mcp", tool_name=name) as event:
                async with asyncio.timeout(4):
                    if self.local is None:
                        result = await self.mcp.call(name, args)
                    else:
                        response = await self.local.call(name, args)
                        result = ToolResult.model_validate(response.structured_content)
                hint = _hint(name, result, self.context, self.min_score)
                if hint:
                    for prior in self.hints:
                        if prior.get("type") == "skill":
                            continue
                        if prior["source_id"] == hint["source_id"] or (
                            " ".join(prior["text"].casefold().split())
                            == " ".join(hint["text"].casefold().split())
                        ):
                            event["outcome"] = "duplicate"
                            return "empty"
                    self.hints.append(hint)
                    return "ok"
                event["outcome"] = "empty" if result.status == "empty" else "rejected"
                return "empty" if result.status == "empty" else "error"
        except MCPClientError, TimeoutError, ValueError:
            return "error"
