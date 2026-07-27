import hashlib
import hmac
import json
import logging
import time
from decimal import Decimal

import httpx

from src.gateway.base import (
    PaymentGatewayError,
    PaymentIntent,
    WebhookVerificationError,
)

logger = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com"

# Stripe rejects webhooks older than this by default. Bounding the age is what
# stops a captured-and-replayed payload from being accepted forever.
WEBHOOK_TOLERANCE_SECONDS = 300


def to_minor_units(amount: Decimal) -> int:
    """Stripe works in the currency's smallest unit — centavos for BRL."""
    return int((amount * 100).to_integral_value())


def from_minor_units(amount: int) -> Decimal:
    return (Decimal(amount) / 100).quantize(Decimal("0.01"))


class StripeGateway:
    """PaymentGateway backed by Stripe's REST API.

    Talks to the API over plain httpx rather than the official SDK: the SDK is
    synchronous, and blocking the event loop inside an async request handler
    would serialise the whole application.
    """

    def __init__(
        self,
        api_key: str,
        webhook_secret: str,
        *,
        base_url: str = STRIPE_API_BASE,
        timeout: float = 15.0,
    ) -> None:
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.base_url = base_url
        self.timeout = timeout

    async def _post(self, path: str, data: dict, idempotency_key: str | None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        # Stripe deduplicates by this key for 24h, so a retry after a timeout
        # cannot charge or pay out twice.
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url}{path}", data=data, headers=headers
                )
        except httpx.HTTPError as exc:
            raise PaymentGatewayError(f"Could not reach Stripe: {exc}") from exc

        if response.status_code >= 400:
            detail = self._error_message(response)
            raise PaymentGatewayError(f"Stripe rejected {path}: {detail}")

        return response.json()

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        try:
            return response.json().get("error", {}).get("message", response.text)
        except ValueError:
            return response.text

    @staticmethod
    def _flatten_metadata(metadata: dict) -> dict:
        """Stripe takes nested values as form keys like `metadata[foo]=bar`."""
        return {f"metadata[{key}]": str(value) for key, value in metadata.items()}

    async def create_deposit_intent(
        self, amount: Decimal, currency: str, metadata: dict
    ) -> PaymentIntent:
        payload = {
            "amount": to_minor_units(amount),
            "currency": currency.lower(),
            "automatic_payment_methods[enabled]": "true",
            **self._flatten_metadata(metadata),
        }
        body = await self._post(
            "/v1/payment_intents",
            payload,
            idempotency_key=metadata.get("transaction_id"),
        )

        return PaymentIntent(
            gateway_reference=body["id"],
            client_secret=body.get("client_secret"),
            status=body.get("status", "unknown"),
        )

    async def create_payout(
        self, amount: Decimal, destination: dict, metadata: dict
    ) -> PaymentIntent:
        payload = {
            "amount": to_minor_units(amount),
            "currency": str(destination.get("currency", "brl")).lower(),
            **self._flatten_metadata({**metadata, **destination}),
        }
        # Stripe picks the payout destination from the account's external
        # accounts; `destination` here is recorded as metadata for reconciliation
        # rather than sent as a bank account of its own.
        if "stripe_destination" in destination:
            payload["destination"] = destination["stripe_destination"]

        body = await self._post(
            "/v1/payouts",
            payload,
            idempotency_key=metadata.get("transaction_id"),
        )

        return PaymentIntent(
            gateway_reference=body["id"],
            client_secret=None,
            status=body.get("status", "unknown"),
        )

    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        """Validates Stripe's `Stripe-Signature` header and returns the event.

        The header looks like `t=1699999999,v1=<hex>,v1=<hex>`; the signed value
        is `"{timestamp}.{raw body}"`. The raw bytes matter — re-serialising the
        JSON first would change the payload and break the signature.
        """
        if not signature:
            raise WebhookVerificationError("Missing Stripe-Signature header")

        timestamp, signatures = self._parse_signature_header(signature)

        age = abs(time.time() - timestamp)
        if age > WEBHOOK_TOLERANCE_SECONDS:
            raise WebhookVerificationError(
                f"Webhook timestamp is {int(age)}s old, outside the "
                f"{WEBHOOK_TOLERANCE_SECONDS}s tolerance"
            )

        signed_payload = f"{timestamp}.".encode() + payload
        expected = hmac.new(
            self.webhook_secret.encode(), signed_payload, hashlib.sha256
        ).hexdigest()

        # compare_digest, not ==: a plain comparison leaks how many leading
        # characters matched through its timing.
        if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
            raise WebhookVerificationError("Signature does not match the payload")

        try:
            return json.loads(payload)
        except ValueError as exc:
            raise WebhookVerificationError(f"Payload is not valid JSON: {exc}") from exc

    @staticmethod
    def _parse_signature_header(header: str) -> tuple[int, list[str]]:
        timestamp: int | None = None
        signatures: list[str] = []

        for part in header.split(","):
            key, _, value = part.strip().partition("=")
            if key == "t":
                try:
                    timestamp = int(value)
                except ValueError:
                    raise WebhookVerificationError("Malformed timestamp in signature header")
            elif key == "v1":
                signatures.append(value)

        if timestamp is None or not signatures:
            raise WebhookVerificationError("Signature header is missing `t` or `v1`")

        return timestamp, signatures
