import asyncio

import httpx
from mcp import types
from pydantic import ValidationError

from ai_agent.core.config import Settings
from ai_agent.domain.models import InvestigationContext
from ai_agent.mcp.client import KNOWLEDGE_TOOLS
from ai_agent.rag.context import search_knowledge
from ai_agent.rag.corpus import safe_text
from ai_agent.rag.index import Scope, Search
from ai_agent.rag.models import LocalModels


class KnowledgeTools:
    def __init__(self, settings: Settings, context: InvestigationContext):
        self.settings = settings
        self.context = context
        backend = settings.rag_source == "backend"
        permitted = (
            settings.rag_enabled
            and settings.rag_path
            and context.service_ids
            and (
                backend
                or (
                    settings.rag_source == "local"
                    and settings.rag_project_id == context.project_id
                    and settings.rag_environment_id == context.environment_id
                )
            )
        )
        self.scope = Scope(
            context.project_id,
            context.environment_id,
            settings.rag_access if permitted else frozenset(),
            context.incident_id,
            tuple(context.service_ids),
            include_unscoped=not backend,
        )

    def descriptors(self) -> list[types.Tool]:
        return [
            types.Tool(name=name, inputSchema=Search.model_json_schema())
            for name, access in KNOWLEDGE_TOOLS.items()
            if access in self.scope.access
        ]

    async def call(self, name: str, arguments: dict) -> types.CallToolResult:
        try:
            search = Search.model_validate(arguments)
            if (
                KNOWLEDGE_TOOLS.get(name) not in self.scope.access
                or search.project_id != self.scope.project_id
                or not safe_text(search.query)
            ):
                raise ValueError
            async with asyncio.timeout(4):
                result = await asyncio.to_thread(self._search, name, search)
            return types.CallToolResult(
                content=[],
                structuredContent=result.model_dump(mode="json", exclude_none=True),
            )
        except (
            ValidationError,
            ValueError,
            RuntimeError,
            OSError,
            httpx.HTTPError,
            KeyError,
            TypeError,
        ):
            return types.CallToolResult(
                isError=True,
                content=[
                    types.TextContent(type="text", text="Knowledge query unavailable")
                ],
            )

    def _search(self, name: str, search: Search):
        settings = self.settings
        with httpx.Client(timeout=1, trust_env=False) as http:
            models = LocalModels(
                http, settings.rag_model, settings.rag_port, settings.rag_rerank_port
            )
            return search_knowledge(
                settings,
                self.context,
                self.scope,
                http,
                models,
                name,
                search.model_dump(mode="json"),
            )
