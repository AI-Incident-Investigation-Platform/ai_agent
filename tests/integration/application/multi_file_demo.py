import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid5

from pydantic import BaseModel, ConfigDict
from terminal_demo import tool_result

from ai_agent.agent.evidence import collect_evidence
from ai_agent.domain.models import Evidence, Hypothesis
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatCompletion, ChatMessage
from ai_agent.mcp.safe_tools import QueryPrometheusArgs, SearchLogsArgs

REPOSITORY = "demo-shop/payment-service"
REVISION = "3b871406ad2edddaf6bc69b2364d9055907c212d"
FILES = Path(__file__).resolve().parents[2] / "fixtures/payment_timeout_repo"
FilePath = Literal[
    "payments/api/router.py",
    "payments/services/payment.py",
    "payments/db/repository.py",
    "payments/config/database.py",
    "payments/main.py",
    "payments/api/schemas.py",
    "payments/db/pool.py",
    "payments/observability.py",
]
ROUTE, SERVICE, REPO, CONFIG = (
    "payments/api/router.py",
    "payments/services/payment.py",
    "payments/db/repository.py",
    "payments/config/database.py",
)


def source_line(path: str, marker: str) -> int:
    lines = (FILES / path).read_text(encoding="utf-8").splitlines()
    return next(number for number, line in enumerate(lines, 1) if marker in line)


ROUTE_LINE = source_line(ROUTE, "raise HTTPException(500")
CONFIG_LINE = source_line(CONFIG, "/ 1_000_000")
ROUTE_LOCATION = f"{ROUTE}:{ROUTE_LINE}"
CONFIG_LOCATION = f"{CONFIG}:{CONFIG_LINE}"
BEFORE = "2026-10-19T14:30:08Z"
OBSERVED_AT = "2026-10-19T14:35:08Z"
LOG_ID = "multi-file-payment-log"
LOG = {
    "log_id": LOG_ID,
    "timestamp": OBSERVED_AT,
    "service_name": "payment-service",
    "level": "error",
    "message": "POST /payments → HTTP 500: PostgreSQL connection pool timeout",
    "stack": f"{ROUTE_LOCATION} in submit_payment",
    "repository": REPOSITORY,
    "ref": REVISION,
}
KIBANA = "https://kibana.example/app/discover#/view/payment-errors"
GRAFANA = "https://grafana.example/d/payment-overview/payment-service"
METRICS = {
    "http_5xx_rate": ("multi-file-payment-5xx", (0, 18), "HTTP 5xx: 0 → 18 запросов/с"),
    "db_pool_checked_out": (
        "multi-file-payment-pool",
        (7, 8),
        "Занятые соединения PostgreSQL: 7 → 8 из 20",
    ),
}
ROOT_CAUSE = f"Неверное преобразование миллисекунд в секунды в {CONFIG_LOCATION}"
REMEDIATION = (
    f"В {CONFIG_LOCATION} делить миллисекунды на 1_000. "
    "Проверить, что pool.acquire() получает 0,25 секунды."
)
REGRESSION = (
    "Проверить преобразование 250 мс в 0,25 секунды и запрос, "
    "который получает соединение через 35 мс."
)


class MultiFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    repository: Literal[REPOSITORY]
    path: FilePath
    ref: Literal[REVISION]


class MultiFileMetricsArgs(QueryPrometheusArgs):
    query_id: Literal["http_5xx_rate", "db_pool_checked_out"]


def code_record(path: str) -> dict[str, object]:
    lines = (FILES / path).read_text(encoding="utf-8").splitlines()
    markers = {
        ROUTE: ("await save_payment", "except TimeoutError", "raise HTTPException"),
        REPO: ("self.pool.acquire", "return self.payments"),
    }
    numbered = [
        f"{number:>2} {line}"
        for number, line in enumerate(lines, 1)
        if path not in markers
        or number <= 5
        or any(marker in line for marker in markers[path])
    ]
    return {
        "repository": REPOSITORY,
        "path": path,
        "ref": REVISION,
        "content_excerpt": "\n".join(numbered)[:480],
        "truncated": False,
    }


def code_id(path: str) -> str:
    return f"{REPOSITORY}/{REVISION}/{path}"


def code_url(path: str) -> str:
    line = {ROUTE: f"#L{ROUTE_LINE}", CONFIG: f"#L{CONFIG_LINE}"}.get(path, "")
    return f"https://github.example/{REPOSITORY}/blob/{REVISION}/{path}{line}"


def code_summary(path: str) -> str:
    if path == CONFIG:
        return (
            f"{CONFIG_LOCATION} · POOL_TIMEOUT_MS = 250, "
            "checkout_timeout() divides by 1_000_000 with fault enabled"
        )
    return f"Снимок {path} @ {REVISION}"


class MetricSnapshot(BaseModel):
    source_id: str
    points: list[dict[str, object]]
    summary: str


class TelemetrySnapshot(BaseModel):
    start: str
    end: str
    log: dict[str, str]
    log_type: Literal["elasticsearch", "loki"]
    pool_capacity: float
    metrics: dict[str, MetricSnapshot]
    log_url: str | None = None
    metric_url: str | None = None


SYNTHETIC_TELEMETRY = TelemetrySnapshot(
    start=BEFORE,
    end=OBSERVED_AT,
    log=LOG,
    log_type="elasticsearch",
    pool_capacity=20,
    metrics={
        query_id: MetricSnapshot(
            source_id=source_id,
            points=[
                {"at": at, "value": value}
                for at, value in zip((BEFORE, OBSERVED_AT), values, strict=True)
            ],
            summary=summary,
        )
        for query_id, (source_id, values, summary) in METRICS.items()
    },
    log_url=KIBANA,
    metric_url=GRAFANA,
)


class MultiFileTools:
    def __init__(self, telemetry: TelemetrySnapshot, *, serve_config: bool = True):
        self.telemetry = telemetry
        self.serve_config = serve_config
        self.calls = []

    async def call(self, _context, params):
        telemetry = self.telemetry
        log = telemetry.log
        stamp = log["timestamp"]
        log_label = (
            "Loki / Grafana"
            if telemetry.log_type == "loki"
            else "Elasticsearch / Kibana"
        )
        match params.name:
            case "search_logs":
                args = SearchLogsArgs.model_validate(params.arguments)
                self.calls.append(args)
                if args.query.casefold() not in log["message"].casefold():
                    print(f"MCP search_logs → {log_label}: совпадений нет", flush=True)
                    return tool_result(
                        telemetry.log_type,
                        log["log_id"],
                        "No matching records",
                        [],
                        observed_at=stamp,
                    )
                print(
                    f"MCP search_logs → {log_label} · {log['message']}\n"
                    f"  {log['stack']} @ {REVISION}"
                    + (f"\n  {telemetry.log_url}" if telemetry.log_url else ""),
                    flush=True,
                )
                return tool_result(
                    telemetry.log_type,
                    log["log_id"],
                    log["message"],
                    [log],
                    observed_at=stamp,
                    url=telemetry.log_url,
                )
            case "query_prometheus":
                args = MultiFileMetricsArgs.model_validate(params.arguments)
                self.calls.append(args)
                metric = telemetry.metrics[args.query_id]
                print(
                    f"MCP query_prometheus ({args.query_id}) → Prometheus / Grafana · "
                    f"{metric.summary}"
                    + (f"\n  {telemetry.metric_url}" if telemetry.metric_url else ""),
                    flush=True,
                )
                items = [
                    {
                        "labels": {
                            "project_id": args.project_id,
                            "environment_id": args.environment_id,
                        },
                        "points": metric.points,
                    }
                ]
                return tool_result(
                    "prometheus",
                    metric.source_id,
                    metric.summary,
                    items,
                    observed_at=stamp,
                    url=telemetry.metric_url,
                )
            case "github_get_file":
                args = MultiFileArgs.model_validate(params.arguments)
                self.calls.append(args)
                if args.path == CONFIG and not self.serve_config:
                    print(
                        f"MCP github_get_file → {CONFIG}: снимок недоступен", flush=True
                    )
                    return tool_result(
                        "github",
                        code_id(args.path),
                        "Snapshot unavailable",
                        [],
                        observed_at=stamp,
                    )
                if args.path == ROUTE:
                    print(
                        "Рабочая версия: таймаут мог задаваться в HTTP-обработчике "
                        "из стека. Проверяем файл.",
                        flush=True,
                    )
                record = code_record(args.path)
                print(
                    f"MCP github_get_file → {args.path} @ {args.ref[:8]}\n"
                    f"{record['content_excerpt']}",
                    flush=True,
                )
                return tool_result(
                    "github",
                    code_id(args.path),
                    args.path,
                    [record],
                    observed_at=stamp,
                    url=code_url(args.path),
                )
            case _:
                raise ValueError(f"Unknown demo tool: {params.name}")


def collect_multi_file_evidence(
    context, action, result, existing, *, collected_at, telemetry: TelemetrySnapshot
):
    collected = collect_evidence(
        context, action, result, existing, collected_at=collected_at
    )
    if result.get("status") != "ok" or result.get("truncated"):
        return collected
    match action["name"]:
        case "github_get_file":
            args = MultiFileArgs.model_validate(action["arguments"])
            record = code_record(args.path)
            source_id = code_id(args.path)
            refs = result.get("source_refs", [])
            if (
                args.project_id != str(context.project_id)
                or result.get("items") != [record]
                or len(refs) != 1
                or refs[0].get("source_type") != "github"
                or refs[0].get("source_id") != source_id
                or refs[0].get("url") != code_url(args.path)
                or refs[0].get("observed_at") != telemetry.log["timestamp"]
                or any(item["source"]["source_id"] == source_id for item in existing)
            ):
                return collected
            if args.path == ROUTE:
                print(
                    "Версия об обработчике отпала. Он оборачивает TimeoutError в "
                    "HTTP 500 и передаёт работу в save_payment.",
                    flush=True,
                )
            return [
                *collected,
                Evidence(
                    id=uuid5(context.investigation_id, source_id),
                    investigation_id=context.investigation_id,
                    source=refs[0],
                    title=args.path,
                    summary=code_summary(args.path),
                    excerpt=record["content_excerpt"],
                    service_ids=context.service_ids,
                    hypothesis_ids=[],
                    collected_at=collected_at,
                ).model_dump(mode="json"),
            ]
        case "search_logs":
            for item in collected[len(existing) :]:
                if result["items"] == [telemetry.log]:
                    item["summary"] = telemetry.log["message"]
                    item["excerpt"] = (
                        f"{telemetry.log['stack']} @ {REVISION} in {REPOSITORY}"
                    )
        case "query_prometheus":
            query_id = action["arguments"]["query_id"]
            for item in collected[len(existing) :]:
                if result["items"][0]["points"] == telemetry.metrics[query_id].points:
                    item["summary"] = telemetry.metrics[query_id].summary
    return collected


def verify_multi_file_cause(context, evidence, *, telemetry: TelemetrySnapshot):
    peak_pool = max(
        float(point["value"])
        for point in telemetry.metrics["db_pool_checked_out"].points
    )
    if peak_pool >= telemetry.pool_capacity:
        return None
    expected = {
        telemetry.log["log_id"]: telemetry.log["message"],
        **{metric.source_id: metric.summary for metric in telemetry.metrics.values()},
        **{
            code_id(path): code_summary(path) for path in (ROUTE, SERVICE, REPO, CONFIG)
        },
    }
    found = {
        item.source.source_id: item.id
        for item in evidence
        if item.service_ids == context.service_ids
        and item.confidence_note is None
        and item.summary == expected.get(item.source.source_id)
    }
    if expected.keys() != found.keys():
        return None
    print(
        f"Причина подтверждена → {CONFIG_LOCATION} · 250 мс превратились в 0,25 мс",
        flush=True,
    )
    return Hypothesis(
        id=uuid5(context.investigation_id, ROOT_CAUSE),
        investigation_id=context.investigation_id,
        title=ROOT_CAUSE,
        explanation=(
            f"HTTP 500 выходит из {ROUTE_LOCATION}, "
            "где обработчик оборачивает TimeoutError. "
            f"Через {SERVICE} запрос доходит до {REPO}, "
            f"который передаёт таймаут из {CONFIG_LOCATION}. Деление на 1_000_000 "
            "сокращает 250 мс до 0,25 мс. Получение соединения обрывается "
            f"по таймауту даже при {peak_pool:g} занятых соединениях "
            f"из {telemetry.pool_capacity:g}."
        ),
        status="supported",
        confidence="medium",
        evidence_ids=list(found.values()),
        updated_at=datetime.now(UTC),
    )


def final_demo_decision(data):
    root = next(
        (item["id"] for item in data["hypotheses"] if item["status"] == "supported"),
        None,
    )
    return {
        "root_cause_hypothesis_id": root,
        "symptom_evidence_ids": [
            item["id"] for item in data["evidence"] if item["source_type"] != "github"
        ],
        "remediation": [REMEDIATION] if root else [],
        "prevention": [REGRESSION] if root else [],
    }


class MultiFileReplay:
    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[1].content)
        if "scope" not in data:
            return ChatCompletion(json.dumps(final_demo_decision(data)))
        if any(CONFIG in action for action in data["recent_actions"]):
            return ChatCompletion('{"kind":"finish","reason":"Code trace finished"}')
        step = len(data["observations"])
        if step == 0:
            name, arguments = "search_logs", {"query": "pool timeout", "limit": 5}
        elif step in {1, 2}:
            name = "query_prometheus"
            arguments = {
                "query_id": tuple(METRICS)[step - 1],
                "step_seconds": 60,
                "max_series": 1,
            }
        elif 3 <= step <= 6:
            name = "github_get_file"
            path = (ROUTE, SERVICE, REPO, CONFIG)[step - 3]
            arguments = {"repository": REPOSITORY, "path": path, "ref": REVISION}
        else:
            return ChatCompletion('{"kind":"finish","reason":"Code trace finished"}')
        print(f"Демо-модель → {name}", flush=True)
        return ChatCompletion(
            json.dumps({"kind": "action", "name": name, "arguments": arguments})
        )


def unread_dependencies(
    telemetry: TelemetrySnapshot, evidence: list[dict]
) -> list[str]:
    candidates = [telemetry.log["stack"].split(":", 1)[0]]
    for item in evidence:
        for module, symbol in re.findall(
            r"from (payments[.\w]+) import (\w+)", item.get("excerpt", "")
        ):
            if symbol in {"save_payment", "PaymentRepository", "checkout_timeout"}:
                candidates.append(module.replace(".", "/") + ".py")
    summaries = {item["summary"] for item in evidence}
    return [
        path
        for path in dict.fromkeys(candidates)
        if code_summary(path) not in summaries
    ]


def source_decision_schema(schema: dict, unread: list[str], *, explain: bool) -> dict:
    if "oneOf" not in schema:
        return schema
    for choice in schema["oneOf"]:
        props = choice["properties"]
        if not unread and props.get("kind", {}).get("const") == "finish":
            return {
                **choice,
                "properties": {
                    name: prop for name, prop in props.items() if name != "hypotheses"
                },
            }
        if unread and props.get("name", {}).get("const") == "github_get_file":
            arguments = props["arguments"]
            props = {
                **props,
                "arguments": {
                    **arguments,
                    "properties": {**arguments["properties"], "path": {"enum": unread}},
                },
            }
            required = choice["required"]
            if explain:
                props["diagnostic_note"] = {"type": "string", "maxLength": 180}
                required = [*required, "diagnostic_note"]
            return {**choice, "properties": props, "required": required}
    return schema


class MultiFileQwen(LlamaCppProvider):
    def __init__(self, settings, telemetry: TelemetrySnapshot):
        super().__init__(settings)
        self.telemetry = telemetry

    async def chat(self, messages, **options):
        data = json.loads(messages[1].content)
        if "scope" not in data:
            print("RCA → итог по проверенным данным", flush=True)
            return ChatCompletion(json.dumps(final_demo_decision(data)))
        summaries = {item["summary"] for item in data["evidence"]}
        checks = {
            self.telemetry.log[
                "message"
            ]: "search_logs (query='pool timeout', limit=5)",
            **{
                metric.summary: f"query_prometheus (query_id='{query}', "
                "step_seconds=60, max_series=1)"
                for query, metric in self.telemetry.metrics.items()
            },
        }
        missing = [
            check for summary, check in checks.items() if summary not in summaries
        ]
        if missing:
            guidance = (
                " Gather these missing observations one at a time: "
                + ", ".join(missing)
                + ". Do not repeat calls for observations already available."
            )
        else:
            unread = unread_dependencies(self.telemetry, data["evidence"])
            last = data["observations"][-1]
            if last["tool_name"] == "github_get_file" and last["status"] in {
                "empty",
                "error",
            }:
                unread = []
            explain = bool(unread) and code_summary(SERVICE) not in summaries
            options["response_schema"] = source_decision_schema(
                options["response_schema"], unread, explain=explain
            )
            if unread:
                guidance = (
                    " Follow the timeout through code. Unread files seen in "
                    f"the stack or imports: {', '.join(unread)}. "
                    "Use github_get_file and avoid rereading files. Finish if "
                    "a referenced file was requested and returned no data."
                )
            else:
                guidance = " Finish with the evidence gathered so far."
            if explain:
                guidance += (
                    " For github_get_file, include a one-sentence public "
                    "diagnostic_note in Russian. Before reading the first file, "
                    "say what you want to check in it. After reading that file, "
                    "state what the source established and what you will inspect."
                )
        adapted = [ChatMessage("system", messages[0].content + guidance), *messages[1:]]
        response = await super().chat(adapted, **options)
        try:
            action = json.loads(response.content or "")
        except ValueError:
            action = None
        if isinstance(action, dict):
            name = action.get("name", action.get("kind", "RCA"))
            args = action.get("arguments", {})
            target = (
                args.get("path") or args.get("query_id")
                if isinstance(args, dict)
                else None
            )
            print(f"Qwen → {name}" + (f" · {target}" if target else ""), flush=True)
            note = action.pop("diagnostic_note", None)
            if isinstance(note, str) and note.strip():
                print(f"  Qwen: {' '.join(note.split())[:180]}", flush=True)
                response = replace(response, content=json.dumps(action))
        return response
