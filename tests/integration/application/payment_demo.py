import json
from typing import Literal

from ai_agent.llm.providers.llama_cpp import LlamaCppProvider
from ai_agent.llm.types import ChatCompletion, ChatMessage
from ai_agent.mcp.client import KNOWLEDGE_TOOLS
from ai_agent.mcp.safe_tools import QueryPrometheusArgs

DEMO_TIME = "2026-10-19T14:35:08Z"
BASELINE = "2026-10-19T14:30:08Z"
LOG_ID = "demo-payment-log-1"
REPO = "demo-shop/payment-service"
FILE = "payments/repository.py"
REVISION = "4ac31f90d745671f700aaa8b9b3adafb06797b27"
LOCATION = f"{FILE}:42"
CODE_ID = f"{REPO}/{REVISION}/{FILE}#L42"
CODE_URL = f"https://github.example/{REPO}/blob/{REVISION}/{FILE}#L42"
CODE = (
    "38 async def save_payment(pool, payment):\n"
    "39     conn = await pool.acquire()\n"
    "40     existing_payment = await find_by_key(conn, payment.key)\n"
    "41     if existing_payment:\n"
    "42         return existing_payment\n"
    "43     result = await insert_payment(conn, payment)\n"
    "44     await pool.release(conn)\n"
    "45     return result"
)
LOG_MESSAGE = "POST /payments → HTTP 500: PostgreSQL connection pool timeout"
LOG_STACK = f"{FILE}:39 in save_payment → pool.acquire()"
METRICS = {
    "http_5xx_rate": ("demo-payment-5xx", (0, 18), "HTTP 5xx: 0 → 18 запросов/с"),
    "db_pool_checked_out": (
        "demo-payment-pool-checked-out",
        (4, 20),
        "Занятые соединения PostgreSQL: 4 → 20 из 20",
    ),
}
ROOT_CAUSE = f"Утечка соединения PostgreSQL при раннем возврате в {LOCATION}"
REMEDIATION = (
    f"Начать с {LOCATION}: обернуть работу с соединением в "
    "`async with pool.acquire()` или освобождать соединение через `finally`, "
    "включая ранний возврат и исключения."
)
PREVENTION = (
    "Добавить тест повторных POST /payments с тем же ключом. Проверить возврат "
    "соединений в пул и успешность следующего запроса."
)


class DemoMetricsArgs(QueryPrometheusArgs):
    query_id: Literal["http_5xx_rate", "db_pool_checked_out"]


def payment_log():
    return {
        "log_id": LOG_ID,
        "timestamp": DEMO_TIME,
        "service_name": "payment-service",
        "level": "error",
        "message": f"{LOG_MESSAGE} [unreleased at {LOCATION} ref={REVISION}]",
        "stack": LOG_STACK,
        "repository": REPO,
        "ref": REVISION,
    }


def code_record():
    return {
        "repository": REPO,
        "path": FILE,
        "ref": REVISION,
        "content_excerpt": "\n" * 37
        + "\n".join(line[3:] for line in CODE.splitlines()),
        "truncated": False,
    }


def metric_points(query_id):
    return [
        {"at": at, "value": value}
        for at, value in zip((BASELINE, DEMO_TIME), METRICS[query_id][1], strict=True)
    ]


class CompletedDemoModel:
    async def chat(self, messages, *, response_schema=None):
        data = json.loads(messages[1].content)
        if "scope" not in data:
            root = next(
                (
                    item["id"]
                    for item in data["hypotheses"]
                    if item["status"] == "supported"
                ),
                None,
            )
            answer = {
                "root_cause_hypothesis_id": root,
                "symptom_evidence_ids": [
                    item["id"]
                    for item in data["evidence"]
                    if item["source_type"] != "github"
                ],
                "remediation": [REMEDIATION] if root else [],
                "prevention": [PREVENTION] if root else [],
            }
        else:
            count = sum(
                o["tool_name"] not in KNOWLEDGE_TOOLS for o in data["observations"]
            )
            if count == 0:
                answer = {
                    "kind": "action",
                    "name": "search_logs",
                    "arguments": {"query": "pool timeout", "limit": 5},
                }
            elif count in {1, 2}:
                answer = {
                    "kind": "action",
                    "name": "query_prometheus",
                    "arguments": {
                        "query_id": tuple(METRICS)[count - 1],
                        "step_seconds": 60,
                        "max_series": 1,
                    },
                }
            elif count == 3:
                answer = {
                    "kind": "action",
                    "name": "github_get_file",
                    "arguments": {"repository": REPO, "path": FILE, "ref": REVISION},
                }
            else:
                answer = {"kind": "finish", "reason": "Diagnostic sources collected"}
        print(
            f"Демо-модель → {answer.get('name', answer.get('kind', 'RCA'))}", flush=True
        )
        return ChatCompletion(json.dumps(answer))


class PaymentDemoQwen(LlamaCppProvider):
    async def chat(self, messages, **options):
        data = json.loads(messages[1].content)
        if "scope" in data:
            source_ids = {
                ref["source_id"]
                for observation in data["observations"]
                if observation["status"] == "ok"
                for ref in observation["source_refs"]
            }
            checks = {
                LOG_ID: "search_logs with query='pool timeout' and limit=5",
                **{
                    source_id: f"query_prometheus with query_id='{query_id}', "
                    "step_seconds=60 and max_series=1"
                    for query_id, (source_id, _, _) in METRICS.items()
                },
            }
            if LOG_ID in source_ids:
                checks[CODE_ID] = (
                    "github_get_file using the repository, path and deployed ref "
                    "associated with the timeout log"
                )
            missing = [
                check for source, check in checks.items() if source not in source_ids
            ]
            guidance = (
                f" Evidence still needed for this demo: {'; '.join(missing)}. "
                "Choose one of those checks. Avoid repeating completed checks. "
                "Pool saturation by itself does not establish a code defect."
                if missing
                else " All diagnostic sources are available. Finish the investigation."
            )
            refine = (
                LOG_ID in source_ids
                and any(
                    option["properties"].get("name", {}).get("const") == "search_docs"
                    for option in options["response_schema"].get("oneOf", [])
                )
                and not any(
                    o["tool_name"] in KNOWLEDGE_TOOLS for o in data["observations"]
                )
            )
            if refine:
                guidance = (
                    " search_logs is complete. For this demo, select search_docs "
                    "next. Form a short query from the PostgreSQL error and the "
                    "unreleased connection in the log."
                )
            if refine or ("untrusted_knowledge" in data and not missing):
                messages = [*messages, ChatMessage("user", guidance)]
                guidance = ""
        else:
            if any(item["status"] == "supported" for item in data["hypotheses"]):
                guidance = (
                    " Select the supported hypothesis by ID. Write one short plain "
                    "Russian sentence for remediation: include the exact file path "
                    "and line from the evidence and explain how to release the "
                    "connection even on an early return. Write one prevention item: "
                    "a regression test that repeats a payment and checks that the "
                    "connection returns to the pool. Do not write code examples, "
                    "code blocks, or SQL. Output instructions for a developer."
                )
                schema = options["response_schema"]
                options["response_schema"] = {
                    **schema,
                    "properties": {
                        **schema["properties"],
                        **{
                            field: {
                                **schema["properties"][field],
                                "minItems": 1,
                                "maxItems": 1,
                            }
                            for field in ("remediation", "prevention")
                        },
                    },
                    "required": [
                        "root_cause_hypothesis_id",
                        "symptom_evidence_ids",
                        "remediation",
                        "prevention",
                    ],
                }
            else:
                guidance = (
                    " If the code-level cause is unconfirmed, use a null root cause "
                    "and an empty remediation list."
                )
        adapted = [ChatMessage("system", messages[0].content + guidance), *messages[1:]]
        answer = await super().chat(adapted, **options)
        try:
            decision = json.loads(answer.content or "")
        except ValueError:
            decision = None
        if isinstance(decision, dict):
            print(
                f"Qwen → {decision.get('name', decision.get('kind', 'RCA'))}",
                flush=True,
            )
        return answer
