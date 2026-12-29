import re
from datetime import datetime, timedelta
from uuid import uuid5

from ai_agent.domain.models import (
    Evidence,
    Hypothesis,
    InvestigationContext,
    TimeWindow,
)

_POOL_TIMEOUT = re.compile(
    r"(?:(?:GET|POST|PUT|PATCH|DELETE) /[\w/.-]+ (?:→ |-> )?)?"
    r"HTTP 500: PostgreSQL connection pool timeout"
    r"(?: \[unreleased at (?P<location>[\w/-]+\.py:[1-9]\d{0,5}) "
    r"ref=(?P<revision>[a-f0-9]{40})\])?",
    re.IGNORECASE,
)
_DEPENDENCIES = {
    "redis": ("HTTP 500: Redis connection refused", "redis.connect", "http_5xx_rate"),
    "slow_sql": (
        "HTTP 504: PostgreSQL statement timeout",
        "postgresql.select",
        "http_p95_latency",
    ),
    "external_api": (
        "HTTP 502: upstream API timeout",
        "http.client.request",
        "http_5xx_rate",
    ),
}
_RELEASE = re.compile(
    r"Startup failed: missing ([A-Z][A-Z0-9_]{1,47}) \[version=([a-zA-Z0-9._-]{1,48})\]"
)
_SERVICE = re.compile(r"[a-zA-Z0-9._-]{1,64}")
_CAUSES = {
    "redis": (
        r"\bHTTP\s+5(?:00|xx)\b",
        "Отказ в подключении к Redis",
        "Запрос завершился HTTP 500 при подключении к Redis. "
        "Операция подключения видна в той же трассировке, частота HTTP 5xx выросла.",
    ),
    "slow_sql": (
        r"\b(?:latency|slow|задержк\w*|HTTP 504)\b",
        "Таймаут медленного SELECT в PostgreSQL",
        "В запросе с HTTP 504 журнал зафиксировал таймаут SQL. "
        "Длительный SELECT виден в этой же трассировке, p95 задержки вырос.",
    ),
    "external_api": (
        r"\bHTTP\s+5(?:02|xx)\b",
        "Таймаут запроса к внешнему API",
        "Запрос завершился HTTP 502 при ожидании ответа внешнего API. "
        "В трассировке есть исходящий HTTP-запрос, частота HTTP 5xx выросла.",
    ),
    "failed_release": (
        r"\b(?:deploy\w*|release|релиз\w*|выкладк\w*)\b",
        "Релиз {version} не запустился из-за отсутствия {setting}",
        "Реестр отметил неудачную выкладку. При запуске этой версии "
        "отсутствовал {setting}, доступность сервиса упала с 1 до 0.",
    ),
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


def trace_fact(spans: list[dict], window: TimeWindow) -> tuple[dict, str] | None:
    matches = [
        (span, cause, operation)
        for span in spans
        for cause, (_, operation, _) in _DEPENDENCIES.items()
        if span.get("operation") == operation
    ]
    if len(matches) != 1:
        return None
    span, cause, operation = matches[0]
    duration = span.get("duration_ms")
    service = span.get("service_name")
    if (
        not isinstance(service, str)
        or not _SERVICE.fullmatch(service)
        or not isinstance(span.get("span_id"), str)
        or type(duration) not in (int, float)
        or not 0 < duration <= 1200000
        or (cause == "slow_sql" and duration < 1000)
    ):
        return None
    start = datetime.fromisoformat(span["started_at"])
    end = start + timedelta(milliseconds=duration)
    if not window.from_ <= start <= end <= window.to:
        return None
    return {
        "operation_cause": cause,
        "service": service,
        "ended_at": end.timestamp(),
    }, f"{service}: {operation} — {duration} мс"


def diagnostic_fact(name: str, arguments: dict, item: dict) -> tuple[dict, str] | None:
    service = item.get("service_name")
    valid_service = isinstance(service, str) and _SERVICE.fullmatch(service)
    if name == "get_recent_deployments":
        version = item.get("version")
        if (
            valid_service
            and isinstance(version, str)
            and re.fullmatch(r"[a-zA-Z0-9._-]{1,48}", version)
            and item.get("status") == "failed"
        ):
            return {
                "version": version,
                "service": service,
            }, f"{service}: выкладка {version} завершилась ошибкой"
        return None
    if name == "search_logs":
        message = item.get("message")
        if not isinstance(message, str) or str(item.get("level")).lower() not in (
            "error",
            "fatal",
        ):
            return None
        if valid_service:
            release = _RELEASE.fullmatch(message)
            if release:
                setting, version = release.groups()
                return {
                    "diagnostic_fact": "failed_release",
                    "setting": setting,
                    "version": version,
                    "service": service,
                }, f"{service}: при запуске {version} отсутствует {setting}"
            trace = item.get("trace_id")
            for cause, (error, _, _) in _DEPENDENCIES.items():
                if (
                    message == error
                    and isinstance(trace, str)
                    and re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", trace)
                ):
                    return {
                        "diagnostic_fact": cause,
                        "service": service,
                        "trace_id": trace,
                    }, f"{service}: {error} (trace_id={trace})"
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
    if query not in (
        "db_pool_timeouts",
        "pod_restarts",
        "http_5xx_rate",
        "db_pool_checked_out",
        "service_up",
        "http_p95_latency",
    ):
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
    confirmed = values[-2] < values[-1]
    if query == "service_up":
        confirmed = values[-2:] == [1, 0]
    if query == "db_pool_checked_out":
        capacity = labels.get("capacity")
        if not isinstance(capacity, str) or not re.fullmatch(
            r"[1-9][0-9]{0,8}", capacity
        ):
            return None
        confirmed = confirmed and values[-1] == int(capacity)
        summary += f" из {capacity}"
    return {"diagnostic_fact": query, "confirmed": confirmed}, summary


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
    related = []
    meta = logs[0].source.metadata
    if cause in _DEPENDENCIES:
        required = {_DEPENDENCIES[cause][2]}
        related = [
            e
            for e in evidence
            if e.source.source_type == "tempo"
            and e.source.source_id == meta["trace_id"]
        ]
        if len(related) != 1:
            return None
        span = related[0].source.metadata
        if (
            span.get("operation_cause") != cause
            or span.get("service") != meta["service"]
            or abs(at.timestamp() - span["ended_at"]) > 1
        ):
            return None
    elif cause == "failed_release":
        required = {"service_up"}
        related = [e for e in evidence if e.source.source_type == "deployment"]
        if len(related) != 1:
            return None
        deploy = related[0].source
        if (
            deploy.metadata.get("service") != meta["service"]
            or deploy.metadata.get("version") != meta["version"]
            or deploy.observed_at is None
            or not timedelta(0) <= at - deploy.observed_at <= timedelta(minutes=5)
        ):
            return None
        title = title.format_map(meta)
        explanation = explanation.format_map(meta)
    location = meta.get("location")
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
        sample = metric.source.observed_at
        aligned = sample == at
        if related and sample is not None:
            aligned = metric.source.metadata.get(
                "previous_at", at.timestamp()
            ) < at.timestamp() and at <= sample <= at + timedelta(minutes=1)
        if (
            key in matched
            or not aligned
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
        support = [*related, *logs, *matched.values()]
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


def is_verified_cause(context: InvestigationContext, hypothesis: Hypothesis) -> bool:
    return any(hypothesis.id == uuid5(context.investigation_id, key) for key in _CAUSES)
