import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from ai_agent.core.config import DeployedSource
from ai_agent.domain.models import InvestigationContext
from ai_agent.mcp.client import MCPClientError, ToolResult


class ToolRejected(ValueError):
    pass


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class IncidentContextArgs(_Args):
    incident_id: str
    investigation_id: str


class SearchLogsArgs(_Args):
    project_id: str
    environment_id: str
    service_ids: list[str]
    from_: datetime = Field(alias="from")
    to: datetime
    query: str = Field(min_length=1, max_length=1500)
    limit: int = Field(ge=1, le=100, strict=True)
    trace_id: str | None = None


class QueryPrometheusArgs(_Args):
    project_id: str
    environment_id: str
    service_ids: list[str] = Field(min_length=1, max_length=20)
    query_id: Literal[
        "http_5xx_rate",
        "http_p95_latency",
        "http_request_rate",
        "db_pool_checked_out",
        "db_pool_timeouts",
        "pod_restarts",
        "service_up",
    ]
    from_: datetime = Field(alias="from")
    to: datetime
    step_seconds: int = Field(ge=10, le=3600, strict=True)
    max_series: int = Field(ge=1, le=50, strict=True)


class RecentDeploymentsArgs(_Args):
    project_id: str
    environment_id: str
    service_id: str
    from_: datetime = Field(alias="from")
    to: datetime
    limit: int = Field(default=1, ge=1, le=50, strict=True)


class GetTraceArgs(_Args):
    project_id: str
    environment_id: str
    trace_id: str = Field(min_length=8, max_length=128)


SCHEMAS: dict[str, type[_Args]] = {
    "get_incident_context": IncidentContextArgs,
    "search_logs": SearchLogsArgs,
    "query_prometheus": QueryPrometheusArgs,
    "get_trace": GetTraceArgs,
    "get_recent_deployments": RecentDeploymentsArgs,
}

_SECRET = re.compile(
    r"(?i)(bearer\s+\S+|(?:password|token|api[_-]?key|secret)\s*[=:]\s*\S+)"
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


class ToolTransport(Protocol):
    async def call(self, name: str, arguments: Mapping[str, object]) -> ToolResult: ...


def _clean(text: str, limit: int = 500) -> str:
    text = _SECRET.sub("[REDACTED]", text)
    return _EMAIL.sub("[REDACTED_EMAIL]", text)[:limit]


def _safe_value(value: object) -> object:
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        return [_safe_value(item) for item in value[:100]]
    if isinstance(value, dict):
        return {str(k)[:80]: _safe_value(v) for k, v in list(value.items())[:30]}
    return value


def _valid_url(url: object) -> bool:
    if url is None:
        return True
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.query
        and _SECRET.search(str(url)) is None
        and _EMAIL.search(str(url)) is None
    )


def source_schema(source: DeployedSource) -> type[BaseModel]:
    return create_model(
        "DeployedFile",
        __base__=_Args,
        project_id=(str, ...),
        repository=(Literal[source.repository], ...),
        ref=(Literal[source.ref], ...),
        path=(Literal[source.path, *source.related_paths], ...),
    )


class SafeToolExecutor:
    def __init__(
        self,
        context: InvestigationContext,
        transport: ToolTransport,
        source: DeployedSource | None = None,
    ):
        self._context = context
        self._transport = transport
        self.schemas = dict(SCHEMAS)
        if len(context.service_ids) != 1:
            self.schemas.pop("get_recent_deployments")
        if (
            source
            and source.project_id == context.project_id
            and source.environment_id == context.environment_id
            and context.service_ids == [source.service_id]
        ):
            self.schemas["github_get_file"] = source_schema(source)

    async def execute(
        self, name: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        schema = self.schemas.get(name)
        if schema is None:
            raise ToolRejected("Tool is not in the approved diagnostic vertical")
        try:
            parsed = schema.model_validate(arguments)
            data = parsed.model_dump(mode="json", by_alias=True)
            context = self._context
            for key, expected in (
                ("project_id", context.project_id),
                ("environment_id", context.environment_id),
                ("incident_id", context.incident_id),
                ("investigation_id", context.investigation_id),
            ):
                if key in data and UUID(data[key]) != expected:
                    raise ToolRejected("Action is outside investigation scope")
            if (
                "service_id" in data
                and UUID(data["service_id"]) not in context.service_ids
            ):
                raise ToolRejected("Service outside investigation scope")
            for service_id in data.get("service_ids", []):
                if UUID(service_id) not in context.service_ids:
                    raise ToolRejected("Service is outside investigation scope")
            if "from" in data:
                start = parsed.from_
                end = parsed.to
                if (
                    start.tzinfo is None
                    or end.tzinfo is None
                    or start.utcoffset() != timedelta(0)
                    or end.utcoffset() != timedelta(0)
                    or start > end
                    or start < context.window.from_
                    or end > context.window.to
                ):
                    raise ToolRejected("Time window is outside investigation scope")
        except (ValidationError, ValueError, TypeError) as exc:
            raise ToolRejected("Invalid or out-of-scope tool arguments") from exc
        try:
            result = await self._transport.call(name, data)
        except MCPClientError:
            return {
                "status": "error",
                "summary": "Diagnostic source unavailable",
                "source_refs": [],
                "items": [],
                "truncated": False,
                "error": {
                    "code": "source_unavailable",
                    "message": "Diagnostic source unavailable",
                },
            }
        refs = []
        for source in result.source_refs[:100]:
            if not _valid_url(source.url):
                continue
            if any(
                key in source.metadata and str(source.metadata[key]) != str(expected)
                for key, expected in (
                    ("project_id", context.project_id),
                    ("environment_id", context.environment_id),
                    ("incident_id", context.incident_id),
                    ("investigation_id", context.investigation_id),
                )
            ):
                continue
            if "service_id" in source.metadata:
                allowed_services = data.get("service_ids") or [
                    str(item) for item in context.service_ids
                ]
                if str(source.metadata["service_id"]) not in allowed_services:
                    continue
            if source.source_id is None and source.url is None:
                continue
            if _SECRET.search(str(source.source_id)) or _EMAIL.search(
                str(source.source_id)
            ):
                continue
            link = source.model_dump(mode="json")
            link["metadata"] = {}
            refs.append(link)
        items = []
        item_bytes = 0
        truncated = result.truncated
        for item in result.items[:100]:
            if (
                name == "query_prometheus"
                and isinstance(item.get("points"), list)
                and len(item["points"]) > 100
            ):
                truncated = True
            if name == "github_get_file":
                content = item.get("content_excerpt")
                if (
                    not isinstance(content, str)
                    or len(content) > 500
                    or _safe_value(item) != item
                ):
                    raise ToolRejected("Incomplete or sensitive source")
            cleaned = _safe_value(item)
            size = len(json.dumps(cleaned, ensure_ascii=False).encode("utf-8"))
            if item_bytes + size > 65536:
                break
            items.append(cleaned)
            item_bytes += size
        return {
            "status": result.status,
            "summary": _clean(result.summary),
            "source_refs": refs,
            "items": items,
            "truncated": truncated or len(items) < len(result.items),
            "error": (
                {
                    "code": _clean(result.error.code, 80),
                    "message": _clean(result.error.message),
                }
                if result.error
                else None
            ),
        }
