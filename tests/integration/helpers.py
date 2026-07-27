"""Shared helpers for the integration suite."""
import hashlib
import hmac
import json
import time

from httpx import AsyncClient

# The secret the test client's gateway is built with. Signatures produced here
# are the ones the app will accept.
TEST_WEBHOOK_SECRET = "whsec_test_secret"

STRIPE_API = "https://api.stripe.com"


async def register_and_login(
    client: AsyncClient,
    *,
    email: str = "ana@example.com",
    name: str = "Ana Souza",
    password: str = "uma-senha-forte",
) -> dict[str, str]:
    """Creates an account and returns the Authorization header for it."""
    response = await client.post(
        "/auth/register", json={"email": email, "name": name, "password": password}
    )
    assert response.status_code == 201, response.text

    token_response = await client.post(
        "/auth/token", data={"username": email, "password": password}
    )
    assert token_response.status_code == 200, token_response.text

    return {"Authorization": f"Bearer {token_response.json()['access_token']}"}


def sign_webhook(payload: bytes, *, secret: str = TEST_WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    """Builds a Stripe-Signature header the way Stripe does."""
    ts = timestamp if timestamp is not None else int(time.time())
    signed_payload = f"{ts}.".encode() + payload
    signature = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={signature}"


def stripe_event(event_type: str, object_id: str, **object_fields) -> bytes:
    """Serialises a Stripe-shaped event. Returns bytes, since the raw body is
    what gets signed — re-encoding it later would invalidate the signature."""
    return json.dumps(
        {
            "id": "evt_test",
            "type": event_type,
            "data": {"object": {"id": object_id, **object_fields}},
        }
    ).encode()


async def post_webhook(client: AsyncClient, payload: bytes, *, signature: str | None = None):
    return await client.post(
        "/webhooks/gateway",
        content=payload,
        headers={
            "stripe-signature": signature if signature is not None else sign_webhook(payload),
            "content-type": "application/json",
        },
    )
