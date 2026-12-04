import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from payments.config.database import POOL_SIZE

SERVICE = "payment-service"
REPOSITORY = "demo-shop/payment-service"
REVISION = "3b871406ad2edddaf6bc69b2364d9055907c212d"
logger = logging.getLogger("uvicorn.error")


@dataclass
class DemoRun:
    id: str
    fault_at: float
    requests: Counter[int] = field(default_factory=Counter)

    def metrics(self, checked_out: int) -> str:
        labels = f'service="{SERVICE}",run="{self.id}"'
        return "\n".join(
            [
                "# TYPE payments_http_requests_total counter",
                *[
                    f'payments_http_requests_total{{{labels},status="{status}"}} '
                    f"{self.requests[status]}"
                    for status in (200, 500)
                ],
                "# TYPE payments_db_pool_checked_out gauge",
                f"payments_db_pool_checked_out{{{labels}}} {checked_out}",
                "# TYPE payments_db_pool_capacity gauge",
                f"payments_db_pool_capacity{{{labels}}} {POOL_SIZE}",
                "",
            ]
        )

    async def log(self, client: httpx.AsyncClient, status: int, stack: str | None):
        row = {
            "log_id": str(uuid4()),
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "service_name": SERVICE,
            "level": "error" if status == 500 else "info",
            "message": f"POST /payments → HTTP {status}"
            + (": PostgreSQL connection pool timeout" if status == 500 else ""),
            "stack": stack,
            "repository": REPOSITORY,
            "ref": REVISION,
        }
        try:
            response = await client.post(
                "/loki/api/v1/push",
                json={
                    "streams": [
                        {
                            "stream": {"service": SERVICE, "run": self.id},
                            "values": [[str(time.time_ns()), json.dumps(row)]],
                        }
                    ]
                },
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("Loki push failed: %s", exc)
