"""
Integration tests for the deposit → webhook → balance flow.

These tests hit a real PostgreSQL instance (managed by conftest.py).
The gateway is stubbed so no real payment provider is called.
"""
import httpx
import pytest
import respx
from httpx import AsyncClient

from tests.integration.helpers import (
    STRIPE_API,
    post_webhook,
    register_and_login,
    sign_webhook,
    stripe_event,
)


def mock_payment_intent(intent_id: str = "pi_test_123"):
    """Intercepts the call Stripe would receive when a deposit is started."""
    return respx.post(f"{STRIPE_API}/v1/payment_intents").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": intent_id,
                "client_secret": f"{intent_id}_secret",
                "status": "requires_payment_method",
            },
        )
    )


class TestDepositWebhookFlow:
    @respx.mock
    async def test_webhook_credits_balance_on_payment_success(self, client: AsyncClient):
        mock_payment_intent()
        headers = await register_and_login(client)

        deposit = await client.post(
            "/wallet/deposit", json={"amount": "150.00"}, headers=headers
        )
        assert deposit.status_code == 202
        reference = deposit.json()["gateway_reference"]
        assert deposit.json()["status"] == "PENDING"

        # The balance must not move before the provider confirms (D-02).
        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "0.00"

        response = await post_webhook(
            client, stripe_event("payment_intent.succeeded", reference)
        )
        assert response.status_code == 200

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "150.00"

        transactions = await client.get("/transactions", headers=headers)
        assert transactions.json()["items"][0]["status"] == "COMPLETED"

    @respx.mock
    async def test_webhook_is_idempotent(self, client: AsyncClient):
        mock_payment_intent()
        headers = await register_and_login(client)

        deposit = await client.post(
            "/wallet/deposit", json={"amount": "100.00"}, headers=headers
        )
        reference = deposit.json()["gateway_reference"]
        payload = stripe_event("payment_intent.succeeded", reference)

        first = await post_webhook(client, payload)
        second = await post_webhook(client, payload)

        # Both are acknowledged, but the money is credited exactly once (D-05).
        assert first.status_code == 200
        assert second.status_code == 200

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "100.00"

    @respx.mock
    async def test_failed_payment_leaves_the_balance_untouched(self, client: AsyncClient):
        # D-04
        mock_payment_intent()
        headers = await register_and_login(client)

        deposit = await client.post(
            "/wallet/deposit", json={"amount": "80.00"}, headers=headers
        )
        reference = deposit.json()["gateway_reference"]

        response = await post_webhook(
            client,
            stripe_event(
                "payment_intent.payment_failed",
                reference,
                last_payment_error={"message": "card_declined"},
            ),
        )
        assert response.status_code == 200

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "0.00"

        transactions = await client.get("/transactions", headers=headers)
        assert transactions.json()["items"][0]["status"] == "FAILED"

    @respx.mock
    async def test_duplicate_gateway_reference_is_rejected(self, client: AsyncClient):
        # The gateway_reference column has a UNIQUE constraint. Two deposits that
        # somehow resolve to the same reference must not both be stored.
        mock_payment_intent("pi_always_the_same")
        headers = await register_and_login(client)

        first = await client.post("/wallet/deposit", json={"amount": "10.00"}, headers=headers)
        assert first.status_code == 202

        with pytest.raises(Exception):
            # The unique index rejects the second write rather than silently
            # creating a second transaction for one payment.
            await client.post("/wallet/deposit", json={"amount": "20.00"}, headers=headers)

    @respx.mock
    async def test_webhook_rejects_invalid_signature(self, client: AsyncClient):
        mock_payment_intent()
        headers = await register_and_login(client)
        deposit = await client.post(
            "/wallet/deposit", json={"amount": "50.00"}, headers=headers
        )
        reference = deposit.json()["gateway_reference"]
        payload = stripe_event("payment_intent.succeeded", reference)

        response = await post_webhook(
            client, payload, signature=sign_webhook(payload, secret="whsec_wrong_secret")
        )

        assert response.status_code == 400

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "0.00"

    async def test_webhook_rejects_missing_signature(self, client: AsyncClient):
        response = await post_webhook(
            client, stripe_event("payment_intent.succeeded", "pi_x"), signature=""
        )

        assert response.status_code == 400

    async def test_webhook_for_an_unknown_reference_is_acknowledged(self, client: AsyncClient):
        # Answering non-200 would make Stripe retry an event we will never
        # recognise, forever.
        response = await post_webhook(
            client, stripe_event("payment_intent.succeeded", "pi_never_seen")
        )

        assert response.status_code == 200

    async def test_unrelated_event_types_are_ignored(self, client: AsyncClient):
        response = await post_webhook(
            client, stripe_event("customer.subscription.created", "sub_1")
        )

        assert response.status_code == 200
        assert response.json()["status"] == "ignored"


class TestDepositAuthorization:
    async def test_deposit_requires_authentication(self, client: AsyncClient):
        response = await client.post("/wallet/deposit", json={"amount": "10.00"})

        assert response.status_code == 401

    async def test_wallet_requires_authentication(self, client: AsyncClient):
        response = await client.get("/wallet")

        assert response.status_code == 401
