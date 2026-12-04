from fastapi import APIRouter, HTTPException, Request
from payments.api.schemas import PaymentRequest, PaymentResponse
from payments.services.payment import save_payment

router = APIRouter(tags=["payments"])


@router.post("/payments", response_model=PaymentResponse)
async def submit_payment(payment: PaymentRequest, request: Request) -> PaymentResponse:
    try:
        return await save_payment(
            request.app.state.service, payment, request.state.fault
        )
    except TimeoutError as exc:
        raise HTTPException(500, "PostgreSQL connection pool timeout") from exc
