#!/usr/bin/env python3
"""Sends a signed Stripe-shaped webhook to the local API.

Manual testing tool. Signing locally (instead of going through `stripe listen`)
is what makes the failure paths reachable on demand: a forged signature, a
replayed timestamp, or the same event delivered twice.

    python scripts/webhook.py pi_3ABC...                     # payment succeeded
    python scripts/webhook.py pi_3ABC... --type failed       # payment failed
    python scripts/webhook.py po_1XYZ... --type payout-paid
    python scripts/webhook.py pi_3ABC... --forge             # bad signature -> 400
    python scripts/webhook.py pi_3ABC... --age 400           # stale -> 400

Reads STRIPE_WEBHOOK_SECRET from .env; nothing is printed from that file.
"""
import argparse
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

EVENT_TYPES = {
    "succeeded": "payment_intent.succeeded",
    "failed": "payment_intent.payment_failed",
    "payout-paid": "payout.paid",
    "payout-failed": "payout.failed",
    "unrelated": "customer.subscription.created",
}


def read_webhook_secret() -> str:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        sys.exit("error: .env not found — copy .env.example and fill it in")

    for line in env.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "STRIPE_WEBHOOK_SECRET":
            # Strip an inline comment, the way python-dotenv does.
            return value.split("#")[0].strip()

    sys.exit("error: STRIPE_WEBHOOK_SECRET not set in .env")


def sign(payload: bytes, secret: str, timestamp: int) -> str:
    signed = f"{timestamp}.".encode() + payload
    signature = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("object_id", help="gateway_reference (pi_... or po_...)")
    parser.add_argument("--type", default="succeeded", choices=sorted(EVENT_TYPES))
    parser.add_argument("--url", default="http://localhost:8000/webhooks/gateway")
    parser.add_argument(
        "--forge", action="store_true", help="sign with the wrong secret (expect 400)"
    )
    parser.add_argument(
        "--age", type=int, default=0, help="backdate the signature N seconds (expect 400 over 300)"
    )
    args = parser.parse_args()

    body = {
        "id": "evt_manual_test",
        "type": EVENT_TYPES[args.type],
        "data": {"object": {"id": args.object_id, "failure_message": "manual test"}},
    }
    # The raw bytes are what gets signed — re-serialising later would break it.
    payload = json.dumps(body).encode()

    secret = "whsec_deliberately_wrong" if args.forge else read_webhook_secret()
    header = sign(payload, secret, int(time.time()) - args.age)

    request = urllib.request.Request(
        args.url,
        data=payload,
        headers={"Content-Type": "application/json", "Stripe-Signature": header},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request) as response:
            print(f"HTTP {response.status}  {response.read().decode()}")
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}  {exc.read().decode()}")
    except urllib.error.URLError as exc:
        sys.exit(f"could not reach {args.url}: {exc.reason}")


if __name__ == "__main__":
    main()
