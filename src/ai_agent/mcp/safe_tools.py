import asyncio
import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from ai_agent.agent.code_evidence import added_line_hash
from ai_agent.agent.source_inspection import inspect_source
from ai_agent.agent.workspace import inspect_workspace
from ai_agent.core.config import DeployedSource, SourcePath, valid_source_path
from ai_agent.domain.models import InvestigationContext
from ai_agent.mcp.client import MCPClientError, MCPTimeoutError, ToolResult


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


class WorkspaceArgs(_Args):
    project_id: str
    path: SourcePath | None = Field(
        default=None, description="Relative file or null for project configuration scan"
    )


class CompareLineArgs(_Args):
    project_id: str
    path: SourcePath
    line: int = Field(ge=1, le=999999, strict=True)


class CodeSearchArgs(_Args):
    project_id: str
    query: str = Field(
        pattern=r"^[a-zA-Z_][a-zA-Z0-9_.-]{1,79}$",
        description="Symbol or configuration key",
    )
    limit: int = Field(default=10, ge=1, le=30, strict=True)


def _diagnostic(data: dict, status: str = "ok", truncated: bool = False) -> dict:
    return {
        "status": status,
        "items": [],
        "source_refs": [],
        "truncated": truncated,
        "diagnostic": data,
        "summary": "Source inspection",
    }


def source_schema(source: DeployedSource) -> type[BaseModel]:
    return create_model(
        "DeployedFile",
        __base__=_Args,
        project_id=(str, ...),
        repository=(Literal[source.repository], ...),
        ref=(Literal[source.ref], ...),
        path=(
            Literal[source.path, *source.related_paths] if source.path else SourcePath,
            ...,
        ),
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
            self._source = source
            if source.repository:
                self.schemas["github_get_file"] = source_schema(source)
                if source.previous_ref:
                    self.schemas["github_compare_commits"] = CompareLineArgs
                if source.path is None:
                    self.schemas["github_search_code"] = CodeSearchArgs
            if source.workspace:
                self.schemas["inspect_workspace"] = WorkspaceArgs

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
        if name == "inspect_workspace":
            report = await asyncio.to_thread(
                inspect_workspace, self._source.workspace, data["path"]
            )
            return _diagnostic(
                report, "ok" if report["scanned"] else "empty", report["truncated"]
            )
        if name == "github_compare_commits":
            source = self._source
            path, line = data["path"], data["line"]
            if source.path and path not in (source.path, *source.related_paths):
                raise ToolRejected("Path outside deployed source")
            data = {
                "project_id": data["project_id"],
                "repository": source.repository,
                "base": source.previous_ref,
                "head": source.ref,
                "max_files": 50,
            }
        try:
            result = await self._transport.call(name, data)
        except MCPClientError as exc:
            return {
                "status": "error",
                "summary": "Diagnostic source unavailable",
                "source_refs": [],
                "items": [],
                "truncated": False,
                "error": {
                    "code": "timeout"
                    if isinstance(exc, MCPTimeoutError)
                    else "source_unavailable",
                    "message": "Diagnostic source unavailable",
                },
            }
        if name == "github_compare_commits":
            changes = [r for r in result.items if r.get("file_path") == path]
            if (
                result.status != "ok"
                or result.error
                or result.truncated
                or len(result.items) > 50
                or len(changes) != 1
                or len(result.source_refs) != 1
                or any(
                    r.get(k) != data[k]
                    for r in result.items
                    for k in ("repository", "base", "head")
                )
            ):
                return _diagnostic(
                    {}, "error" if result.error or result.status == "error" else "empty"
                )
            patch = changes[0].get("patch_excerpt")
            if not isinstance(patch, str) or len(patch.encode()) > 100000:
                raise ToolRejected("Invalid patch")
            digest = added_line_hash(patch, line)
            if not digest:
                return _diagnostic({}, "empty")
            result = result.model_copy(
                update={
                    "items": [
                        {
                            "base": data["base"],
                            "head": data["head"],
                            "repository": data["repository"],
                            "line_hash": digest,
                        }
                    ],
                    "summary": "Compared deployed source line",
                }
            )
        if name == "github_search_code":
            paths = (
                list(
                    dict.fromkeys(
                        item["path"]
                        for item in result.items[: data["limit"]]
                        if item.get("repository") == self._source.repository
                        and item.get("ref", self._source.ref) == self._source.ref
                        and isinstance(item.get("path"), str)
                        and valid_source_path(item["path"])
                    )
                )
                if result.status in {"ok", "partial"} and not result.error
                else []
            )
            return _diagnostic(
                {"matches": paths},
                result.status if paths or result.status == "error" else "empty",
                result.truncated,
            )
        if name == "github_get_file":
            if (
                result.status != "ok"
                or result.error
                or result.truncated
                or len(result.items) != 1
            ):
                return _diagnostic(
                    {},
                    "empty" if result.status == "empty" else "error",
                    result.truncated,
                )
            item = result.items[0]
            text = item.get("content_excerpt")
            if (
                any(item.get(k) != data[k] for k in ("path", "repository", "ref"))
                or item.get("truncated") is not False
                or not isinstance(text, str)
                or len(text.encode()) > 100000
                or "\x00" in text
            ):
                raise ToolRejected("Incomplete or mismatched source")
            facts = inspect_source(data["path"], text)
            diagnostic = {
                "path": data["path"],
                **{k: v[:32] for k, v in facts.items() if v},
            }
            if any(len(v) > 32 for v in facts.values()):
                diagnostic["limited"] = True
            if (
                not data["path"].endswith((".py", ".ts", ".tsx"))
                or data["path"].split("/")[-1].startswith(".env")
                or _SECRET.search(text)
                or _EMAIL.search(text)
            ):
                return _diagnostic(diagnostic)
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
        failure = {}
        if name == "get_trace" and len(refs) == len(result.source_refs) == 1:
            meta = result.source_refs[0].metadata
            if "span_id" in meta and "status" in meta:
                failure = {
                    k: meta[k]
                    for k in (
                        "span_id",
                        "status",
                        "http.response.status_code",
                        "error.code",
                        "exception.type",
                        "error.type",
                    )
                    if k in meta
                }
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
            if failure and item.get("span_id") == failure["span_id"]:
                if any(k in item and item[k] != v for k, v in failure.items()):
                    raise ToolRejected("Conflicting span attributes")
                item = {**item, **failure}
            if name == "github_get_file":
                cleaned = {
                    k: item[k]
                    for k in (
                        "path",
                        "repository",
                        "ref",
                        "content_excerpt",
                        "truncated",
                    )
                }
            else:
                cleaned = _safe_value(item)
            size = len(json.dumps(cleaned, ensure_ascii=False).encode("utf-8"))
            if name != "github_get_file" and item_bytes + size > 65536:
                break
            items.append(cleaned)
            item_bytes += size
        return {
            "status": result.status,
            "summary": "Source inspection"
            if name == "github_get_file"
            else _clean(result.summary),
            **({"diagnostic": diagnostic} if name == "github_get_file" else {}),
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
