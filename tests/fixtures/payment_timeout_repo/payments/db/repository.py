from uuid import uuid4

from payments.api.schemas import PaymentRequest, PaymentResponse
from payments.config.database import checkout_timeout
from payments.db.pool import DemoPool


class PaymentRepository:
    def __init__(self, pool: DemoPool):
        self.pool = pool
        self.payments = {}

    async def save(self, payment: PaymentRequest, fault: bool) -> PaymentResponse:
        async with self.pool.acquire(timeout=checkout_timeout(fault)):
            if payment.order_id not in self.payments:
                self.payments[payment.order_id] = PaymentResponse(
                    id=uuid4(), order_id=payment.order_id
                )
            return self.payments[payment.order_id]
