import asyncio
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

import httpx

STAND = Path(__file__).resolve().parents[1] / "tests/fixtures/payment_timeout_repo"
PAYMENT = "http://127.0.0.1:18081"
PROMETHEUS = "http://127.0.0.1:19090"
LOKI = "http://127.0.0.1:13100"
GRAFANA = "http://127.0.0.1:13000"
REQUESTS_PER_SECOND = 18


def collect_stand_telemetry() -> dict:
    subprocess.run(
        ["docker", "compose", "-f", "docker.compose.yaml", "up", "-d", "--build"],
        cwd=STAND,
        check=True,
    )
    return asyncio.run(observe())


async def wait_ready(client: httpx.AsyncClient) -> None:
    urls = {
        f"{PAYMENT}/health",
        f"{PROMETHEUS}/-/ready",
        f"{LOKI}/ready",
        f"{GRAFANA}/api/dashboards/uid/payment-demo",
    }

    async def ready(url):
        try:
            return (await client.get(url)).is_success
        except httpx.RequestError:
            return False

    try:
        async with asyncio.timeout(90):
            while urls:
                urls = {url for url in urls if not await ready(url)}
                if urls:
                    await asyncio.sleep(1)
    except TimeoutError as exc:
        raise RuntimeError(f"Стенд не готов: {', '.join(sorted(urls))}") from exc


async def observe() -> dict:
    run_id = str(uuid4())
    dashboard = f"{GRAFANA}/d/payment-demo/payment-service?var-run={run_id}"
    print(f"Grafana → {dashboard}&from=now-1m&to=now", flush=True)
    async with httpx.AsyncClient(timeout=5) as client:
        await wait_ready(client)
        printed_start = await client.post(f"{PAYMENT}/demo/start/{run_id}")
        printed_start.raise_for_status()
        start = time()
        print("Нагрузка → 18 запросов/с · первые 10 секунд штатный режим", flush=True)
        stop = asyncio.Event()
        traffic = asyncio.create_task(send_payments(client, run_id, stop))
        try:
            await wait_alert(client, run_id, traffic)
            print(
                "Prometheus → PaymentHTTP500 firing · получаем данные для RCA",
                flush=True,
            )
            await asyncio.sleep(4)
        finally:
            stop.set()
            counts = await traffic
        end = time()
        if not counts[200] or not counts[500]:
            raise RuntimeError("В прогоне ожидались успешные запросы и HTTP 500")
        print(
            f"Нагрузка → HTTP 200: {counts[200]} · HTTP 500: {counts[500]}", flush=True
        )
        print(
            f"Grafana за этот прогон → {dashboard}&from={int(start * 1000)}"
            f"&to={int(end * 1000)}",
            flush=True,
        )
        return await read_telemetry(client, run_id, start, end)


async def send_payments(client: httpx.AsyncClient, run_id: str, stop: asyncio.Event):
    sent = 0
    started_at = monotonic()
    counts = {200: 0, 500: 0}

    async def send():
        response = await client.post(
            f"{PAYMENT}/payments",
            headers={"X-Demo-Run": run_id},
            json={"order_id": str(uuid4()), "amount_minor": 1250, "currency": "USD"},
        )
        if response.status_code not in counts:
            raise RuntimeError(
                f"Неожиданный ответ payment-service: {response.status_code}"
            )
        if response.status_code == 500 and not counts[500]:
            print(f"Первый HTTP 500 через {monotonic() - started_at:.1f} с", flush=True)
        counts[response.status_code] += 1

    async with asyncio.TaskGroup() as group:
        while not stop.is_set():
            group.create_task(send())
            sent += 1
            await asyncio.sleep(
                max(0, started_at + sent / REQUESTS_PER_SECOND - monotonic())
            )
    return counts


async def wait_alert(client: httpx.AsyncClient, run_id: str, traffic: asyncio.Task):
    try:
        async with asyncio.timeout(35):
            while True:
                if traffic.done():
                    traffic.result()
                    raise RuntimeError("Нагрузка завершилась до алерта")
                response = await client.get(f"{PROMETHEUS}/api/v1/alerts")
                response.raise_for_status()
                if any(
                    alert["state"] == "firing"
                    and alert["labels"].get("alertname") == "PaymentHTTP500"
                    and alert["labels"].get("run") == run_id
                    for alert in response.json()["data"]["alerts"]
                ):
                    return
                await asyncio.sleep(0.5)
    except TimeoutError as exc:
        raise RuntimeError("Prometheus не перевёл PaymentHTTP500 в firing") from exc


def utc_stamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


async def read_telemetry(client: httpx.AsyncClient, run: str, start: float, end: float):
    scope = f'run="{run}"'
    filters = {
        "http_5xx_rate": (
            f'rate(payments_http_requests_total{{{scope},status="500"}}[4s])'
        ),
        "db_pool_checked_out": f"payments_db_pool_checked_out{{{scope}}}",
        "pool_capacity": f"payments_db_pool_capacity{{{scope}}}",
    }
    results = await asyncio.gather(
        *(
            client.get(
                f"{PROMETHEUS}/api/v1/query_range",
                params={"query": query, "start": start, "end": end, "step": "1s"},
            )
            for query in filters.values()
        ),
        client.get(
            f"{LOKI}/loki/api/v1/query_range",
            params={
                "query": f'{{service="payment-service",{scope}}} |= "HTTP 500"',
                "start": str(int(start * 1_000_000_000)),
                "end": str(int(end * 1_000_000_000)),
                "limit": 1,
                "direction": "forward",
            },
        ),
    )
    for response in results:
        response.raise_for_status()
    series = {}
    for name, response in zip(filters, results[:-1], strict=True):
        matches = response.json()["data"]["result"]
        if len(matches) != 1 or not matches[0]["values"]:
            raise RuntimeError(
                f"Prometheus не вернул один ряд {name} для текущего запуска"
            )
        series[name] = [
            {"at": utc_stamp(at), "value": round(float(value), 2)}
            for at, value in matches[0]["values"]
        ]
    logs = results[-1].json()["data"]["result"]
    if not logs or not logs[0]["values"]:
        raise RuntimeError("Loki не вернул запись HTTP 500 для текущего запуска")
    log = json.loads(logs[0]["values"][0][1])
    capacity = max(point["value"] for point in series.pop("pool_capacity"))
    peak_rate = max(point["value"] for point in series["http_5xx_rate"])
    peak_pool = max(point["value"] for point in series["db_pool_checked_out"])
    if (
        not any(point["value"] == 0 for point in series["http_5xx_rate"])
        or peak_rate <= 0
    ):
        raise RuntimeError("Ряд HTTP 5xx не содержит перехода от нуля к ошибкам")
    return {
        "start": utc_stamp(start),
        "end": utc_stamp(end),
        "log": log,
        "log_type": "loki",
        "pool_capacity": capacity,
        "metrics": {
            "http_5xx_rate": {
                "source_id": f"payment-{run}-5xx",
                "points": series["http_5xx_rate"],
                "summary": f"HTTP 5xx: от 0 до {peak_rate:g} запросов/с",
            },
            "db_pool_checked_out": {
                "source_id": f"payment-{run}-pool",
                "points": series["db_pool_checked_out"],
                "summary": (
                    "Занятые соединения PostgreSQL: "
                    f"максимум {peak_pool:g} из {capacity:g}"
                ),
            },
        },
    }
