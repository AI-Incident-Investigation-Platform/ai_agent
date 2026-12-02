from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Literal

CallbackKind = Literal["event", "result"]


class DeliveryOutcome(StrEnum):
    ACKNOWLEDGED = "acknowledged"
    RETRY = "retry"
    REJECTED = "rejected"


Delivery = Callable[[CallbackKind, dict], Awaitable[DeliveryOutcome]]
