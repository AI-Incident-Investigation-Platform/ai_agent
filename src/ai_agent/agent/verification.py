import re
from uuid import uuid5

from ai_agent.domain.models import Evidence, Hypothesis, InvestigationContext

_POOL_TIMEOUT = re.compile(
    r"(?:(?:GET|POST|PUT|PATCH|DELETE) /[\w/.-]+ (?:→ |-> )?)?"
    r"HTTP 500: PostgreSQL connection pool timeout"
    r"(?: \[unreleased at (?P<location>[\w/-]+\.py:[1-9]\d{0,5}) "
    r"ref=(?P<revision>[a-f0-9]{40})\])?",
    re.IGNORECASE,
)
_CAUSES = {
    "db_pool_timeouts": (
        r"\bHTTP\s+5(?:00|xx)\b",
        "Таймаут получения соединения PostgreSQL",
        "Запрос завершился HTTP 500 при ожидании соединения PostgreSQL. "
        "В этот момент метрика таймаутов пула выросла. "
        "Причина нехватки свободных соединений пока неизвестна.",
    ),
    "pod_restarts": (
        r"\b(?:restarts?|restarting|перезапуск\w*)\b",
        "Перезапуск после завершения контейнера по OOM",
        "Журнал зафиксировал OOMKilled, а метрика перезапусков выросла. "
        "Причина повышенного потребления памяти пока неизвестна.",
    ),
}


def diagnostic_fact(name: str, arguments: dict, item: dict) -> tuple[dict, str] | None:
    if name == "search_logs":
        message = item.get("message")
        if not isinstance(message, str) or str(item.get("level")).lower() not in (
            "error",
            "fatal",
        ):
            return None
        match = _POOL_TIMEOUT.fullmatch(message)
        if match:
            metadata = {"diagnostic_fact": "db_pool_timeouts"}
            if match["location"]:
                metadata.update(match.groupdict())
            summary = "HTTP 500 при ожидании соединения PostgreSQL"
            if match["location"]:
                summary += f", соединение не возвращено в {match['location']}"
            return metadata, summary
        if message in ("OOMKilled", "Previous container exited with OOMKilled"):
            return {
                "diagnostic_fact": "pod_restarts"
            }, "Контейнер завершён с причиной OOMKilled"
        return None
    if name != "query_prometheus":
        return None
    query = arguments.get("query_id")
    if query not in (*_CAUSES, "http_5xx_rate", "db_pool_checked_out"):
        return None
    labels = item["labels"]
    if labels.get("service_id") != arguments["service_ids"][0]:
        return None
    values = [point.get("value") for point in item["points"]]
    if len(values) < 2 or any(
        type(v) not in (int, float) or not 0 <= v < 1e15 for v in values
    ):
        return None
    summary = f"{query} — {values[-2]} → {values[-1]}"
    rising = values[-2] < values[-1]
    if query == "db_pool_checked_out":
        capacity = labels.get("capacity")
        if not isinstance(capacity, str) or not re.fullmatch(
            r"[1-9][0-9]{0,8}", capacity
        ):
            return None
        rising = rising and values[-1] == int(capacity)
        summary += f" из {capacity}"
    return {"diagnostic_fact": query, "confirmed": rising}, summary


def verify_cause(
    context: InvestigationContext, evidence: tuple[Evidence, ...]
) -> Hypothesis | None:
    logs = [
        e
        for e in evidence
        if e.source.source_type in ("loki", "elasticsearch")
        and e.source.metadata.get("diagnostic_fact")
    ]
    if not logs:
        return None
    cause = logs[0].source.metadata["diagnostic_fact"]
    if cause not in _CAUSES:
        return None
    pattern, title, explanation = _CAUSES[cause]
    if not re.search(pattern, context.alert_summary, re.IGNORECASE):
        return None
    at = logs[0].source.observed_at
    if at is None or any(
        e.source.metadata != logs[0].source.metadata or e.source.observed_at != at
        for e in logs
    ):
        return None
    metrics = [e for e in evidence if e.source.source_type == "prometheus"]
    required = {cause}
    location = logs[0].source.metadata.get("location")
    if location:
        code = [
            e
            for e in evidence
            if e.source.source_type == "github"
            and e.source.metadata.get("location") == location
            and e.source.metadata.get("revision") == logs[0].source.metadata["revision"]
        ]
        if len(code) != 1:
            return None
        cause = "pool_leak"
        required = {"http_5xx_rate", "db_pool_checked_out"}
        title = f"Утечка соединения PostgreSQL при раннем возврате в {location}"
        explanation = (
            f"В {location} возврат обходит освобождение соединения. "
            "В журнале указаны та же строка и версия кода. "
            "Пул достиг лимита, получение соединения завершилось таймаутом "
            "и выросла частота HTTP 500."
        )
    matched = {}
    for metric in metrics:
        key = metric.source.metadata.get("diagnostic_fact")
        if key not in required:
            continue
        if (
            key in matched
            or metric.source.observed_at != at
            or metric.source.metadata.get("confirmed") is not True
        ):
            return None
        matched[key] = metric
    if matched.keys() != required:
        return None
    if cause == "pool_leak":
        support = [
            *code,
            matched["db_pool_checked_out"],
            *logs,
            matched["http_5xx_rate"],
        ]
    else:
        support = [*logs, matched[cause]]
    if len(context.service_ids) != 1 or any(
        item.confidence_note is not None
        or item.service_ids != context.service_ids
        or item.investigation_id != context.investigation_id
        for item in support
    ):
        return None
    return Hypothesis(
        id=uuid5(context.investigation_id, cause),
        investigation_id=context.investigation_id,
        title=title,
        explanation=explanation,
        status="supported",
        confidence="medium",
        evidence_ids=[e.id for e in support],
        updated_at=max(e.collected_at for e in support),
    )
