from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class PaymentRequest(BaseModel):
    order_id: UUID
    amount_minor: int = Field(gt=0)
    currency: Literal["USD", "EUR", "RUB"]


class PaymentResponse(BaseModel):
    id: UUID
    order_id: UUID
    status: Literal["accepted"] = "accepted"
