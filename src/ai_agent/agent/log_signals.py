import json
import re

from ai_agent.core.config import valid_source_path

_TYPES = {
    "redisconnectionexception": "redis_connection",
    "redisconnectionerror": "redis_connection",
    "sqltimeoutexception": "slow_sql",
    "postgresqlstatementtimeout": "slow_sql",
    "httpx.readtimeout": "external_api",
    "httpclienttimeout": "external_api",
    "postgresqlconnectionpooltimeout": "db_pool_timeouts",
    "oomkilled": "pod_restarts",
    "missingenvironmentvariable": "failed_release",
}
_LEGACY = {
    "redisconnectionrefused": "redis",
    "postgresqlstatementtimeout": "slow_sql",
    "upstreamapitimeout": "external_api",
}
_STATUS_KEYS = ("http.response.status_code", "http.status_code", "status_code")
_STATUS = {"redis": 500, "slow_sql": 504, "external_api": 502, "db_pool_timeouts": 500}


def _unique(pairs: list[tuple]) -> dict:
    item = {}
    for key, value in pairs:
        if key in item:
            raise ValueError("Duplicate field")
        item[key] = value
    return item


def _structured(text: str, item: dict) -> dict | None:
    try:
        data = json.loads(text, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict) or any(
        key in data and data[key] != item.get(key)
        for key in ("trace_id", "service_name")
    ):
        return None
    error = data.get("error", {})
    if not isinstance(error, dict):
        return None
    types = [data.get("exception.type"), data.get("error.type"), error.get("type")]
    if data.get("reason") == "OOMKilled":
        types.append("OOMKilled")
    causes = set()
    for value in types:
        if value is None:
            continue
        if not isinstance(value, str):
            return None
        name = value.casefold()
        causes.add(_TYPES.get(name) or _TYPES.get(name.rsplit(".", 1)[-1]))
    code = data.get("error.code", error.get("code"))
    if code == "ECONNREFUSED" and data.get("db.system") == "redis":
        causes.discard("redis_connection")
        causes.add("redis")
    if len(causes) != 1 or None in causes:
        return None
    cause = causes.pop()
    statuses = [data[k] for k in _STATUS_KEYS if k in data]
    if any(
        type(s) is not int or not 500 <= s < 600 or s != statuses[0] for s in statuses
    ):
        return None
    if cause in _STATUS and statuses and statuses[0] != _STATUS[cause]:
        return None
    if (
        cause in ("redis", "redis_connection")
        and data.get("db.system", "redis") != "redis"
    ):
        return None
    if cause == "failed_release":
        setting, version = data.get("setting"), data.get("version")
        if not (
            isinstance(setting, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]{1,47}", setting)
            and isinstance(version, str)
            and re.fullmatch(r"[a-zA-Z0-9._-]{1,48}", version)
        ):
            return None
        return {"diagnostic_fact": cause, "setting": setting, "version": version}
    return {"diagnostic_fact": cause}


def log_signal(item: dict) -> dict | None:
    text = item["message"].strip()
    if text.startswith("{"):
        return _structured(text, item)
    if re.match(r"^(?:[\w]+\.)*RedisConnection(?:Exception|Error)(?::|$)", text, re.I):
        return {"diagnostic_fact": "redis_connection"}
    if text.casefold() in {"oomkilled", "previous container exited with oomkilled"}:
        return {"diagnostic_fact": "pod_restarts"}
    if match := re.fullmatch(r"HTTP\s+(5\d\d)\s*[:=-]\s*([\w .-]+)", text, re.I):
        cause = _LEGACY.get(re.sub(r"[ ._-]+", "", match[2]).casefold())
        if _STATUS.get(cause) == int(match[1]):
            return {"diagnostic_fact": cause}
    return None


_IDENTIFIER = re.compile(r"[A-Za-z_][\w.-]{1,119}", re.ASCII)
_EXCEPTION = re.compile(r"\b([\w.]+(?:Exception|Error|Fault))\s*(?=:|$)", re.M)


def error_identity(data: dict, text: str = "") -> str | None:
    nested = data.get("error", {})
    nested = nested if isinstance(nested, dict) else {}
    names = [data.get(k) for k in ("exception.type", "error.type", "exception_type")]
    names.append(nested.get("type"))
    if not any(names):
        names = _EXCEPTION.findall(text)
    if not names:
        names = [data.get("error.code"), nested.get("code"), data.get("error_code")]
    values = [v for v in names if v is not None]
    if not values or any(v != values[0] for v in values):
        return None
    value = values[0]
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def stack_frames(text: str) -> list[str]:
    python = re.findall(r'(?m)^\s*File "([^"\n]+\.py)", line ([1-9]\d{0,5})\b', text)
    node = re.findall(
        r"(?m)^\s*at (?:[\w.$<>]+ \()?([\w./-]+\.tsx?):([1-9]\d{0,5}):\d+\)?\s*$",
        text,
    )
    if python and node:
        return []
    frames = python or list(reversed(node))
    if any(
        not valid_source_path(path) or not re.fullmatch(r"[a-zA-Z0-9_./-]+", path)
        for path, _ in frames
    ):
        return []
    return [f"{path}:{line}" for path, line in frames[-8:]]


def log_lead(item: dict) -> tuple[dict, str] | None:
    text = item.get("message")
    if not isinstance(text, str) or not text.strip():
        return None
    data = {}
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text, object_pairs_hook=_unique)
        except ValueError, RecursionError:
            return None
        if not isinstance(data, dict):
            return None
        text = next(
            (
                data[k]
                for k in ("Exception", "exception", "message", "msg", "MessageTemplate")
                if isinstance(data.get(k), str)
            ),
            "",
        )
    meta = {}
    for key, aliases, pattern in (
        ("service", ("service_name", "service.name"), r"[\w.-]{1,64}"),
        ("trace_id", ("trace_id", "traceId", "TraceId"), r"[\w-]{8,64}"),
        ("span_id", ("span_id", "spanId", "SpanId"), r"[\w-]{1,64}"),
        ("level", ("level", "Level", "severity"), r"(?i)error|fatal|critical|err"),
    ):
        for source in (item, data):
            for alias in aliases:
                value = source.get(alias)
                if value is None:
                    continue
                if not isinstance(value, str) or not re.fullmatch(
                    pattern, value, re.ASCII
                ):
                    return None
                if key != "level" and key in meta and meta[key] != value:
                    return None
                meta[key] = value
    if not meta.pop("level", None) or "service" not in meta:
        return None
    for source in (item, data):
        for key in _STATUS_KEYS:
            if key in source:
                status = source[key]
                if (
                    type(status) is not int
                    or not 500 <= status < 600
                    or meta.get("http_status", status) != status
                ):
                    return None
                meta["http_status"] = status
    identity = error_identity(data, text)
    outer = error_identity(item)
    for source, name in ((item, outer), (data, identity)):
        nested = source.get("error")
        if not name and (
            any(
                k in source
                for k in (
                    "error.type",
                    "exception.type",
                    "exception_type",
                    "error.code",
                    "error_code",
                )
            )
            or isinstance(nested, dict)
            and ("type" in nested or "code" in nested)
        ):
            return None
    if outer and identity and outer != identity:
        return None
    if identity or outer:
        meta["error_name"] = identity or outer
    stack = data.get("exception.stacktrace", data.get("stack", text))
    if isinstance(stack, str) and (frames := stack_frames(stack)):
        meta["frames"] = "\n".join(frames)
    text = re.sub(
        r"(?i)(?:bearer\s+|(?:password|token|secret|api[_-]?key|authorization|cookie)[\"']?\s*[:=]).*",
        "[REDACTED]",
        text,
        flags=re.S,
    )
    text = re.sub(r"\S+@\S+|https?://\S+|\b[\w-]{32,}\b", "[REDACTED]", text)
    return meta, " ".join(text.split())[:240]
