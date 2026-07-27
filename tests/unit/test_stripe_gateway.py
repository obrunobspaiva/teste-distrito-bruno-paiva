"""
Unit tests for the Stripe gateway.

HTTP is intercepted with respx, so no request ever leaves the machine and no
Stripe credentials are needed.
"""
import hashlib
import hmac
import json
import time
from decimal import Decimal

import httpx
import pytest
import respx

from src.gateway.base import PaymentGatewayError, WebhookVerificationError
from src.gateway.stripe_gateway import (
    WEBHOOK_TOLERANCE_SECONDS,
    StripeGateway,
    from_minor_units,
    to_minor_units,
)

API_KEY = "sk_test_fake"
WEBHOOK_SECRET = "whsec_fake_secret"
BASE_URL = "https://api.stripe.com"


def build_gateway() -> StripeGateway:
    return StripeGateway(api_key=API_KEY, webhook_secret=WEBHOOK_SECRET)


def sign(payload: bytes, *, secret: str = WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    """Builds a `Stripe-Signature` header the way Stripe does."""
    ts = timestamp if timestamp is not None else int(time.time())
    signed_payload = f"{ts}.".encode() + payload
    signature = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={signature}"


class TestMinorUnits:
    def test_converts_reais_to_centavos(self):
        assert to_minor_units(Decimal("10.00")) == 1000
        assert to_minor_units(Decimal("0.01")) == 1
        assert to_minor_units(Decimal("1234.56")) == 123456

    def test_round_trips(self):
        assert from_minor_units(to_minor_units(Decimal("99.99"))) == Decimal("99.99")


class TestCreateDepositIntent:
    @respx.mock
    async def test_returns_the_payment_intent(self):
        route = respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "pi_123",
                    "client_secret": "pi_123_secret",
                    "status": "requires_payment_method",
                },
            )
        )

        intent = await build_gateway().create_deposit_intent(
            amount=Decimal("50.00"),
            currency="BRL",
            metadata={"transaction_id": "tx-1"},
        )

        assert route.called
        assert intent.gateway_reference == "pi_123"
        assert intent.client_secret == "pi_123_secret"
        assert intent.status == "requires_payment_method"

    @respx.mock
    async def test_sends_amount_in_centavos_and_lowercase_currency(self):
        route = respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            return_value=httpx.Response(200, json={"id": "pi_1", "client_secret": None})
        )

        await build_gateway().create_deposit_intent(
            amount=Decimal("50.00"), currency="BRL", metadata={"transaction_id": "tx-1"}
        )

        body = route.calls.last.request.content.decode()
        assert "amount=5000" in body
        assert "currency=brl" in body

    @respx.mock
    async def test_sends_metadata_and_idempotency_key(self):
        route = respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            return_value=httpx.Response(200, json={"id": "pi_1", "client_secret": None})
        )

        await build_gateway().create_deposit_intent(
            amount=Decimal("10.00"), currency="BRL", metadata={"transaction_id": "tx-42"}
        )

        request = route.calls.last.request
        # A retry after a timeout must not create a second charge.
        assert request.headers["Idempotency-Key"] == "tx-42"
        assert "metadata%5Btransaction_id%5D=tx-42" in request.content.decode()

    @respx.mock
    async def test_authenticates_with_the_api_key(self):
        route = respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            return_value=httpx.Response(200, json={"id": "pi_1", "client_secret": None})
        )

        await build_gateway().create_deposit_intent(
            amount=Decimal("10.00"), currency="BRL", metadata={}
        )

        assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"

    @respx.mock
    async def test_api_error_becomes_a_gateway_error(self):
        respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            return_value=httpx.Response(
                402, json={"error": {"message": "Your card was declined."}}
            )
        )

        with pytest.raises(PaymentGatewayError, match="Your card was declined"):
            await build_gateway().create_deposit_intent(
                amount=Decimal("10.00"), currency="BRL", metadata={}
            )

    @respx.mock
    async def test_network_failure_becomes_a_gateway_error(self):
        respx.post(f"{BASE_URL}/v1/payment_intents").mock(
            side_effect=httpx.ConnectTimeout("timed out")
        )

        with pytest.raises(PaymentGatewayError, match="Could not reach Stripe"):
            await build_gateway().create_deposit_intent(
                amount=Decimal("10.00"), currency="BRL", metadata={}
            )


class TestCreatePayout:
    @respx.mock
    async def test_returns_the_payout(self):
        respx.post(f"{BASE_URL}/v1/payouts").mock(
            return_value=httpx.Response(200, json={"id": "po_1", "status": "pending"})
        )

        intent = await build_gateway().create_payout(
            amount=Decimal("25.00"),
            destination={"pix_key": "ana@example.com"},
            metadata={"transaction_id": "tx-9"},
        )

        assert intent.gateway_reference == "po_1"
        assert intent.status == "pending"
        assert intent.client_secret is None

    @respx.mock
    async def test_api_error_becomes_a_gateway_error(self):
        respx.post(f"{BASE_URL}/v1/payouts").mock(
            return_value=httpx.Response(
                400, json={"error": {"message": "Insufficient funds in Stripe balance"}}
            )
        )

        with pytest.raises(PaymentGatewayError, match="Insufficient funds"):
            await build_gateway().create_payout(
                amount=Decimal("25.00"), destination={}, metadata={"transaction_id": "tx-9"}
            )


class TestVerifyWebhook:
    def test_accepts_a_correctly_signed_payload(self):
        payload = json.dumps({"type": "payment_intent.succeeded"}).encode()

        event = build_gateway().verify_webhook(payload, sign(payload))

        assert event["type"] == "payment_intent.succeeded"

    def test_rejects_a_tampered_payload(self):
        original = json.dumps({"amount": 100}).encode()
        header = sign(original)
        tampered = json.dumps({"amount": 999999}).encode()

        with pytest.raises(WebhookVerificationError, match="does not match"):
            build_gateway().verify_webhook(tampered, header)

    def test_rejects_a_signature_from_another_secret(self):
        payload = json.dumps({"type": "payment_intent.succeeded"}).encode()
        header = sign(payload, secret="whsec_someone_elses_secret")

        with pytest.raises(WebhookVerificationError, match="does not match"):
            build_gateway().verify_webhook(payload, header)

    def test_rejects_a_missing_header(self):
        with pytest.raises(WebhookVerificationError, match="Missing"):
            build_gateway().verify_webhook(b"{}", "")

    def test_rejects_a_header_without_a_signature(self):
        with pytest.raises(WebhookVerificationError, match="missing"):
            build_gateway().verify_webhook(b"{}", "t=123")

    def test_rejects_a_malformed_timestamp(self):
        with pytest.raises(WebhookVerificationError, match="Malformed timestamp"):
            build_gateway().verify_webhook(b"{}", "t=not-a-number,v1=abc")

    def test_rejects_a_replayed_old_payload(self):
        # Replay protection: a signature captured yesterday stays valid forever
        # without a timestamp check.
        payload = json.dumps({"type": "payment_intent.succeeded"}).encode()
        stale = int(time.time()) - WEBHOOK_TOLERANCE_SECONDS - 60

        with pytest.raises(WebhookVerificationError, match="tolerance"):
            build_gateway().verify_webhook(payload, sign(payload, timestamp=stale))

    def test_accepts_a_payload_inside_the_tolerance_window(self):
        payload = json.dumps({"type": "payment_intent.succeeded"}).encode()
        recent = int(time.time()) - (WEBHOOK_TOLERANCE_SECONDS // 2)

        event = build_gateway().verify_webhook(payload, sign(payload, timestamp=recent))

        assert event["type"] == "payment_intent.succeeded"

    def test_accepts_when_one_of_several_signatures_matches(self):
        # Stripe sends several v1 values while a webhook secret is being rotated.
        payload = json.dumps({"type": "payout.paid"}).encode()
        valid = sign(payload)
        timestamp = valid.split(",")[0].removeprefix("t=")
        header = f"t={timestamp},v1=deadbeef,{valid.split(',')[1]}"

        event = build_gateway().verify_webhook(payload, header)

        assert event["type"] == "payout.paid"

    def test_rejects_a_signed_payload_that_is_not_json(self):
        payload = b"this is not json"

        with pytest.raises(WebhookVerificationError, match="not valid JSON"):
            build_gateway().verify_webhook(payload, sign(payload))
