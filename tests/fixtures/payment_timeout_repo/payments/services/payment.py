from payments.api.schemas import PaymentRequest, PaymentResponse
from payments.db.repository import PaymentRepository


async def save_payment(
    repo: PaymentRepository, payment: PaymentRequest, fault: bool
) -> PaymentResponse:
    return await repo.save(payment, fault)
