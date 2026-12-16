import json
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ai_agent.agent.state import InvestigationState
from ai_agent.mcp.client import KNOWLEDGE_TOOLS


class ActionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["action"]
    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, object]

    def normalized_arguments(self, schema: type[BaseModel]) -> dict[str, object]:
        return schema.model_validate_json(
            json.dumps(self.arguments), strict=True
        ).model_dump(mode="json", by_alias=True)

    def signature(self, arguments: dict[str, object]) -> str:
        if self.name in KNOWLEDGE_TOOLS:
            arguments = {**arguments, "query": str(arguments["query"]).casefold()}
        return json.dumps([self.name, arguments], sort_keys=True)


class FinishDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["finish"]
    reason: str = Field(min_length=1, max_length=500)
    hypotheses: list[dict[str, object]] = Field(default_factory=list, max_length=3)


class DecisionProvider(Protocol):
    async def decide(self, state: InvestigationState) -> object: ...


class ToolExecutor(Protocol):
    async def execute(self, name: str, arguments: dict[str, object]) -> object: ...
