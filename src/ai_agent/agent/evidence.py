import re
from collections.abc import Callable
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_agent.agent.code_evidence import code_evidence, comparison_evidence
from ai_agent.agent.log_signals import log_lead
from ai_agent.agent.verification import diagnostic_fact, trace_fact
from ai_agent.domain.models import (
    Evidence,
    Hypothesis,
    InvestigationContext,
    SourceLink,
    TimeWindow,
)

_SOURCE_TYPES = {
    "github_get_file": {"github"},
    "github_compare_commits": {"github"},
    "search_logs": {"elasticsearch", "loki"},
    "query_prometheus": {"prometheus"},
    "get_trace": {"tempo"},
    "get_recent_deployments": {"deployment"},
    "get_incident_context": {"manual"},
}
_SAFE_ID = re.compile(r"[A-Za-z0-9._:/#-]{1,256}\Z")
HypothesisVerifier = Callable[
    [InvestigationContext, tuple[Evidence, ...]], Hypothesis | None
]


def _utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.utcoffset() == timedelta(0) else None


def _in_window(value: object, window: TimeWindow) -> bool:
    stamp = _utc_timestamp(value)
    return stamp is not None and window.from_ <= stamp <= window.to


def _valid_source(source: SourceLink, context: InvestigationContext) -> bool:
    if not source.source_id or not _SAFE_ID.fullmatch(source.source_id):
        return False
    if source.observed_at and not (
        context.window.from_ <= source.observed_at <= context.window.to
    ):
        return False
    for key, expected in (
        ("project_id", context.project_id),
        ("environment_id", context.environment_id),
        ("incident_id", context.incident_id),
        ("investigation_id", context.investigation_id),
    ):
        if key in source.metadata and str(source.metadata[key]) != str(expected):
            return False
    if "service_id" in source.metadata and str(source.metadata["service_id"]) not in {
        str(item) for item in context.service_ids
    }:
        return False
    if source.url is not None:
        url = urlsplit(str(source.url))
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
        ):
            return False
    return True


def safe_source_refs(
    candidates: object, context: InvestigationContext
) -> list[dict[str, object]]:
    if not isinstance(candidates, list):
        return []
    refs = []
    for candidate in candidates:
        try:
            source = SourceLink.model_validate(candidate)
        except ValidationError:
            continue
        if _valid_source(source, context):
            refs.append(
                source.model_copy(update={"metadata": {}}).model_dump(mode="json")
            )
    return refs


def _matching_items(
    name: str,
    source: SourceLink,
    items: list[object],
    context: InvestigationContext,
    arguments: dict[str, object],
    window: TimeWindow,
) -> list[dict[str, object]]:
    matched = []
    requested = arguments.get("service_ids", [])
    if not requested and "service_id" in arguments:
        requested = [arguments["service_id"]]
    allowed_services = (
        {str(value) for value in requested}
        if requested
        else {str(value) for value in context.service_ids}
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        if "service_id" in item and str(item["service_id"]) not in allowed_services:
            continue
        if name == "search_logs":
            valid = item.get("log_id") == source.source_id and _in_window(
                item.get("timestamp"), window
            )
        elif name == "get_recent_deployments":
            valid = _in_window(item.get("deployed_at"), window)
        elif name == "get_trace":
            valid = (
                source.source_id == arguments.get("trace_id")
                and item.get("trace_id", source.source_id) == source.source_id
                and bool(item.get("span_id"))
                and _in_window(item.get("started_at"), window)
            )
        elif name == "query_prometheus":
            labels = item.get("labels")
            points = item.get("points")
            valid = (
                isinstance(labels, dict)
                and labels.get("project_id") == str(context.project_id)
                and labels.get("environment_id") == str(context.environment_id)
                and isinstance(points, list)
                and bool(points)
                and all(
                    isinstance(point, dict) and _in_window(point.get("at"), window)
                    for point in points
                )
            )
        elif name == "get_incident_context":
            valid = item.get("incident_id") == str(context.incident_id)
        else:
            valid = False
        if valid:
            matched.append(item)
    return matched


def collect_evidence(
    context: InvestigationContext,
    action: dict[str, object],
    result: dict[str, object],
    existing: list[dict[str, object]],
    *,
    collected_at: datetime,
) -> list[dict[str, object]]:
    evidence = list(existing)
    name = action.get("name")
    arguments = action.get("arguments")
    if (
        name not in _SOURCE_TYPES
        or not isinstance(arguments, dict)
        or result.get("status") not in {"ok", "partial"}
        or not isinstance(result.get("items"), list)
        or not result["items"]
        or not isinstance(result.get("source_refs"), list)
    ):
        return evidence
    if name == "get_incident_context":
        if arguments.get("incident_id") != str(context.incident_id) or arguments.get(
            "investigation_id"
        ) != str(context.investigation_id):
            return evidence
    elif name in {"github_get_file", "github_compare_commits"}:
        if len(result["source_refs"]) != 1:
            return evidence
        try:
            source = SourceLink.model_validate(result["source_refs"][0])
            if source.source_type != "github" or not _valid_source(source, context):
                return evidence
            if name == "github_compare_commits":
                code = comparison_evidence(
                    context, arguments, result, source, existing, collected_at
                )
            else:
                frames = tuple(
                    frame
                    for entry in existing
                    for frame in entry["source"]["metadata"]
                    .get("frames", "")
                    .splitlines()
                )
                code = code_evidence(
                    context, arguments, result, source, collected_at, frames
                )
        except ValidationError:
            return evidence
        if code and all(item["id"] != str(code.id) for item in existing):
            evidence.append(code.model_dump(mode="json"))
        return evidence
    elif arguments.get("project_id") != str(context.project_id) or arguments.get(
        "environment_id"
    ) != str(context.environment_id):
        return evidence
    window = context.window
    if name in {"search_logs", "query_prometheus", "get_recent_deployments"}:
        start = _utc_timestamp(arguments.get("from"))
        end = _utc_timestamp(arguments.get("to"))
        if (
            start is None
            or end is None
            or not window.from_ <= start <= end <= window.to
        ):
            return evidence
        window = TimeWindow(from_=start, to=end)
    if name in {"query_prometheus", "get_recent_deployments"} and (
        len(result["source_refs"]) != 1 or len(result["items"]) != 1
    ):
        return evidence
    requested_services = arguments.get("service_ids", [])
    if not requested_services and "service_id" in arguments:
        requested_services = [arguments["service_id"]]
    if not isinstance(requested_services, list) or any(
        str(service_id) not in {str(item) for item in context.service_ids}
        for service_id in requested_services
    ):
        return evidence
    if name == "get_trace" and len(result["source_refs"]) != 1:
        return evidence
    known_ids = {item["id"] for item in existing}
    for candidate in result["source_refs"]:
        try:
            source = SourceLink.model_validate(candidate)
        except ValidationError:
            continue
        if source.source_type not in _SOURCE_TYPES[name] or not _valid_source(
            source, context
        ):
            continue
        if (
            "service_id" in source.metadata
            and requested_services
            and str(source.metadata["service_id"]) not in requested_services
        ):
            continue
        matched = _matching_items(
            name, source, result["items"], context, arguments, window
        )
        if not matched:
            continue
        if name in {"search_logs", "get_recent_deployments"}:
            field = "timestamp" if name == "search_logs" else "deployed_at"
            timestamps = {_utc_timestamp(item[field]) for item in matched}
            if len(timestamps) != 1:
                continue
            timestamp = next(iter(timestamps))
            if source.observed_at is not None and source.observed_at != timestamp:
                continue
            source = source.model_copy(update={"observed_at": timestamp})
        evidence_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{context.investigation_id}:{name}:{source.source_type}:{source.source_id}",
            )
        )
        if evidence_id in known_ids:
            continue
        known_ids.add(evidence_id)
        reported_services = {
            str(item["service_id"]) for item in matched if "service_id" in item
        }
        if reported_services:
            service_ids = [UUID(service_id) for service_id in sorted(reported_services)]
        elif len(requested_services) == 1:
            service_ids = [UUID(requested_services[0])]
        else:
            service_ids = []
        excerpt = None
        metadata = {}
        summary = f"{len(matched)} record(s) from {name}"
        complete = (
            result["status"] == "ok"
            and result.get("truncated") is False
            and not result.get("error")
        )
        if (
            name == "get_trace"
            and complete
            and len(context.service_ids) == 1
            and len(matched) == len(result["items"])
        ):
            fact = trace_fact(matched, window)
            if fact:
                metadata, summary = fact
                service_ids = context.service_ids
        elif complete and len(matched) == 1 and len(requested_services) == 1:
            fact = diagnostic_fact(name, arguments, matched[0])
            if fact and name == "query_prometheus":
                times = [_utc_timestamp(p["at"]) for p in matched[0]["points"]]
                if any(a >= b for a, b in pairwise(times)) or (
                    source.observed_at is not None and source.observed_at != times[-1]
                ):
                    fact = None
                else:
                    source = source.model_copy(update={"observed_at": times[-1]})
                    fact[0]["previous_at"] = times[-2].timestamp()
            if fact:
                metadata, summary = fact
            elif name == "search_logs" and (lead := log_lead(matched[0])):
                metadata, excerpt = lead
                summary = (
                    f"{metadata['service']}: {metadata.get('error_name', 'Ошибка')}"
                )
                if trace := metadata.get("trace_id"):
                    summary += f" (trace_id={trace})"
        record = Evidence(
            id=UUID(evidence_id),
            investigation_id=context.investigation_id,
            source=source.model_copy(update={"metadata": metadata}),
            title=f"{name}: {source.source_type}",
            summary=summary,
            excerpt=excerpt,
            service_ids=service_ids,
            hypothesis_ids=[],
            collected_at=collected_at,
            confidence_note=(
                "Источник вернул неполные данные"
                if result["status"] == "partial" or result.get("truncated")
                else None
            ),
        )
        evidence.append(record.model_dump(mode="json"))
    return evidence


class _HypothesisProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    explanation: str = Field(min_length=1, max_length=1000)
    evidence_for_ids: list[UUID]
    evidence_against_ids: list[UUID]
    confidence: Literal["high", "medium", "low"]


def update_hypotheses(
    context: InvestigationContext,
    proposals: list[dict[str, object]],
    evidence: list[dict[str, object]],
    *,
    updated_at: datetime,
    verify_hypothesis: HypothesisVerifier | None = None,
) -> tuple[list[dict[str, object]], dict[str, dict[str, list[str]]]]:
    if len(proposals) > 3:
        raise ValueError("No more than three hypotheses are allowed")
    evidence_by_id = {}
    for item in evidence:
        parsed = Evidence.model_validate(item)
        if (
            parsed.investigation_id != context.investigation_id
            or not _valid_source(parsed.source, context)
            or any(service not in context.service_ids for service in parsed.service_ids)
        ):
            raise ValueError("Out-of-scope evidence")
        if parsed.id in evidence_by_id:
            raise ValueError("Duplicate evidence ID")
        evidence_by_id[parsed.id] = parsed
    hypotheses = []
    relations = {}
    seen_titles = set()
    for raw in proposals:
        proposal = _HypothesisProposal.model_validate(raw)
        if proposal.title in seen_titles:
            raise ValueError("Duplicate hypothesis")
        seen_titles.add(proposal.title)
        supporting = proposal.evidence_for_ids
        opposing = proposal.evidence_against_ids
        if any(item not in evidence_by_id for item in [*supporting, *opposing]):
            raise ValueError("Unknown evidence reference")
        if set(supporting) & set(opposing):
            raise ValueError("Evidence cannot support and oppose the same hypothesis")
        all_ids = list(dict.fromkeys([*supporting, *opposing]))
        hypothesis_id = uuid5(
            NAMESPACE_URL, f"{context.investigation_id}:hypothesis:{proposal.title}"
        )
        record = Hypothesis(
            id=hypothesis_id,
            investigation_id=context.investigation_id,
            title=proposal.title,
            explanation=proposal.explanation,
            status="pending",
            confidence="low",
            evidence_ids=all_ids,
            updated_at=updated_at,
        )
        hypotheses.append(record.model_dump(mode="json"))
        relations[str(hypothesis_id)] = {
            "for": [str(item) for item in supporting],
            "against": [str(item) for item in opposing],
        }
    if verify_hypothesis is not None:
        verified = verify_hypothesis(context, tuple(evidence_by_id.values()))
        if (
            verified is not None
            and verified.status == "supported"
            and verified.investigation_id == context.investigation_id
            and str(verified.id) not in relations
            and verified.evidence_ids
            and all(
                ref in evidence_by_id and evidence_by_id[ref].confidence_note is None
                for ref in verified.evidence_ids
            )
        ):
            refs = {str(ref) for ref in verified.evidence_ids}
            for candidate in hypotheses:
                relation = relations[candidate["id"]]
                same = candidate["title"] == verified.title
                if relation["against"] and (
                    same
                    or refs.intersection(relation["for"])
                    or refs.intersection(relation["against"])
                ):
                    return hypotheses, relations
            for candidate in hypotheses:
                if candidate["title"] == verified.title:
                    hypotheses.remove(candidate)
                    del relations[candidate["id"]]
                    break
            if len(hypotheses) == 3:
                del relations[hypotheses.pop()["id"]]
            hypotheses.append(verified.model_dump(mode="json"))
            relations[str(verified.id)] = {
                "for": [str(ref) for ref in verified.evidence_ids],
                "against": [],
            }
    return hypotheses, relations


def link_evidence(
    evidence: list[dict[str, object]], hypotheses: list[dict[str, object]]
) -> list[dict[str, object]]:
    links: dict[UUID, list[UUID]] = {}
    for item in hypotheses:
        hypothesis = Hypothesis.model_validate(item)
        for evidence_id in hypothesis.evidence_ids:
            links.setdefault(evidence_id, []).append(hypothesis.id)
    return [
        record.model_copy(
            update={"hypothesis_ids": links.get(record.id, [])}
        ).model_dump(mode="json")
        for record in (Evidence.model_validate(item) for item in evidence)
    ]
