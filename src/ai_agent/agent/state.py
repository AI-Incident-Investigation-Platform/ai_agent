from typing import Literal, NotRequired, TypedDict

from ai_agent.agent.replanning import Review
from ai_agent.domain.models import ExecutionBudget, InvestigationContext


class Observation(TypedDict):
    tool_call_id: str
    tool_name: str
    status: Literal["ok", "empty", "partial", "error"]
    summary: str
    source_refs: list[dict[str, object]]
    truncated: bool
    error_code: str | None
    progress: NotRequired[bool]
    diagnostic: NotRequired[dict]
    duration_ms: NotRequired[int]
    step: NotRequired[int]
    tool_calls_count: NotRequired[int]


class InvestigationState(TypedDict):
    investigation_id: str
    context: NotRequired[InvestigationContext]
    budget: NotRequired[ExecutionBudget]
    deadline_at: NotRequired[float]
    step: NotRequired[int]
    tool_calls_count: NotRequired[int]
    action_history: NotRequired[list[str]]
    hypothesis_history: NotRequired[list[Review]]
    observations: NotRequired[list[Observation]]
    evidence: NotRequired[list[dict[str, object]]]
    hypotheses: NotRequired[list[dict[str, object]]]
    hypothesis_relations: NotRequired[dict[str, dict[str, list[str]]]]
    event_summaries: NotRequired[list[str]]
    pending_action: NotRequired[dict[str, object] | None]
    validated_action: NotRequired[dict[str, object] | None]
    terminal_status: NotRequired[
        Literal[
            "ready_for_finalization", "inconclusive", "failed", "timed_out", "canceled"
        ]
        | None
    ]
    terminal_reason: NotRequired[str | None]
    result_callback: NotRequired[dict[str, object]]


class LLMProbeState(TypedDict):
    prompt: str
    response: NotRequired[str]
