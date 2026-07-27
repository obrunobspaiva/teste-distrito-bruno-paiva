from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


class PaymentGatewayError(Exception):
    """Raised when the provider rejects a call or is unreachable.

    Lets the service layer tell a gateway failure apart from a bug of ours,
    which is what decides whether a reservation gets released (S-04).
    """


class WebhookVerificationError(Exception):
    """Raised when a webhook payload fails signature verification (D-05)."""


@dataclass
class PaymentIntent:
    gateway_reference: str
    client_secret: str | None
    status: str


class PaymentGateway(Protocol):
    async def create_deposit_intent(
        self,
        amount: Decimal,
        currency: str,
        metadata: dict,
    ) -> PaymentIntent: ...

    async def create_payout(
        self,
        amount: Decimal,
        destination: dict,
        metadata: dict,
    ) -> PaymentIntent: ...

    def verify_webhook(self, payload: bytes, signature: str) -> dict: ...
