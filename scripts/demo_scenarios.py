#!/usr/bin/env python3
"""Runs one of each scenario end to end, so both sides can be inspected.

Every scenario uses a distinct amount, which makes it easy to match a row in
the Stripe dashboard to a row in our transactions table.

    python scripts/demo_scenarios.py
"""
import io
import subprocess
import sys
import time
from pathlib import Path

import httpx

API = "http://localhost:8000"
STRIPE = "https://api.stripe.com"
ROOT = Path(__file__).resolve().parent.parent

USER = {"email": "demo@teste.com", "name": "Demo", "password": "uma-senha-forte"}


def env(name: str) -> str:
    for line in io.open(ROOT / ".env", encoding="utf-8"):
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.split("#")[0].strip()
    sys.exit(f"{name} não encontrado no .env")


STRIPE_AUTH = {"Authorization": f"Bearer {env('STRIPE_SECRET_KEY')}"}


def title(text: str) -> None:
    print(f"\n{'=' * 72}\n{text}\n{'=' * 72}")


def signal_webhook(reference: str, kind: str) -> str:
    """Delivers the signed event our API would receive from Stripe."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "webhook.py"), reference, "--type", kind],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def confirm_on_stripe(reference: str, payment_method: str) -> str:
    """Confirms the PaymentIntent with a test card — what a frontend would do."""
    response = httpx.post(
        f"{STRIPE}/v1/payment_intents/{reference}/confirm",
        headers=STRIPE_AUTH,
        data={"payment_method": payment_method, "return_url": "https://example.com"},
        timeout=60,
    )
    body = response.json()
    if response.status_code >= 400:
        error = body.get("error", {})
        return f"recusado ({error.get('decline_code') or error.get('code')})"
    return body.get("status", "?")


def main() -> None:
    httpx.post(f"{API}/auth/register", json=USER, timeout=30)
    token = httpx.post(
        f"{API}/auth/token",
        data={"username": USER["email"], "password": USER["password"]},
        timeout=30,
    ).json()["access_token"]
    auth = {"Authorization": f"Bearer {token}"}

    def balance() -> str:
        return httpx.get(f"{API}/wallet", headers=auth, timeout=30).json()["balance"]

    # -- 1. deposit that actually gets paid ---------------------------------
    title("CENÁRIO 1 — Depósito aprovado (R$ 111,00)")
    deposit = httpx.post(
        f"{API}/wallet/deposit", headers=auth, json={"amount": "111.00"}, timeout=60
    ).json()
    print(f"  nossa API      : {deposit['status']}  ref={deposit['gateway_reference']}")
    print(f"  saldo antes    : {balance()}   <- nada creditado ainda (D-02)")
    print(f"  Stripe confirm : {confirm_on_stripe(deposit['gateway_reference'], 'pm_card_visa')}")
    print(f"  webhook        : {signal_webhook(deposit['gateway_reference'], 'succeeded')}")
    print(f"  saldo depois   : {balance()}")
    print("  no Stripe      : cobrança BEM-SUCEDIDA de R$ 111,00")

    # -- 2. card declined ----------------------------------------------------
    title("CENÁRIO 2 — Depósito recusado pelo cartão (R$ 222,00)")
    declined = httpx.post(
        f"{API}/wallet/deposit", headers=auth, json={"amount": "222.00"}, timeout=60
    ).json()
    print(f"  nossa API      : {declined['status']}  ref={declined['gateway_reference']}")
    print(f"  Stripe confirm : {confirm_on_stripe(declined['gateway_reference'], 'pm_card_chargeDeclined')}")
    print(f"  webhook        : {signal_webhook(declined['gateway_reference'], 'failed')}")
    print(f"  saldo          : {balance()}   <- inalterado (D-04)")
    print("  no Stripe      : cobrança RECUSADA de R$ 222,00")

    # -- 3. insufficient funds ----------------------------------------------
    title("CENÁRIO 3 — Cartão sem limite (R$ 333,00)")
    nofunds = httpx.post(
        f"{API}/wallet/deposit", headers=auth, json={"amount": "333.00"}, timeout=60
    ).json()
    print(f"  Stripe confirm : {confirm_on_stripe(nofunds['gateway_reference'], 'pm_card_visa_chargeDeclinedInsufficientFunds')}")
    print(f"  webhook        : {signal_webhook(nofunds['gateway_reference'], 'failed')}")
    print(f"  saldo          : {balance()}")
    print("  no Stripe      : recusa com motivo 'insufficient_funds'")

    # -- 4. transfer: internal, never reaches Stripe -------------------------
    title("CENÁRIO 4 — Transferência interna (R$ 44,00) — NÃO aparece no Stripe")
    httpx.post(
        f"{API}/auth/register",
        json={"email": "demo2@teste.com", "name": "Demo Dois", "password": "uma-senha-forte"},
        timeout=30,
    )
    transfer = httpx.post(
        f"{API}/wallet/transfer",
        headers=auth,
        json={"amount": "44.00", "recipient_email": "demo2@teste.com"},
        timeout=30,
    )
    if transfer.status_code == 201:
        body = transfer.json()
        print(f"  nossa API      : {body['type']} {body['amount']} {body['status']}")
        print(f"  gateway_ref    : {body['gateway_reference']}   <- vazio, é interna (T-04)")
    else:
        print(f"  nossa API      : HTTP {transfer.status_code} {transfer.text[:120]}")
    print(f"  saldo          : {balance()}")
    print("  no Stripe      : NADA — e é assim que deve ser")

    # -- 5. withdrawal -------------------------------------------------------
    title("CENÁRIO 5 — Saque (R$ 55,00)")
    before = balance()
    withdraw = httpx.post(
        f"{API}/wallet/withdraw",
        headers=auth,
        json={"amount": "55.00", "destination": {"pix_key": "demo@teste.com"}},
        timeout=60,
    )
    print(f"  saldo antes    : {before}")
    if withdraw.status_code == 202:
        body = withdraw.json()
        print(f"  nossa API      : {body['status']} ref={body['gateway_reference']}")
        print("  no Stripe      : repasse (payout) criado")
    else:
        print(f"  nossa API      : HTTP {withdraw.status_code}  <- Stripe recusou o payout")
        print(f"  motivo         : {withdraw.json().get('detail', '')[:110]}")
    print(f"  saldo depois   : {balance()}   <- reserva devolvida se recusado (S-04)")

    # -- os dois lados -------------------------------------------------------
    title("LADO STRIPE — o que existe na conta")
    charges = httpx.get(f"{STRIPE}/v1/charges?limit=20", headers=STRIPE_AUTH, timeout=30).json()
    for charge in charges.get("data", []):
        state = "OK      " if charge["paid"] else "RECUSADA"
        reason = charge.get("failure_message") or ""
        print(f"  {state}  {charge['amount']/100:>8.2f} {charge['currency'].upper()}  {charge['id']}  {reason[:40]}")
    print(f"  total de cobranças: {len(charges.get('data', []))}")

    payouts = httpx.get(f"{STRIPE}/v1/payouts?limit=10", headers=STRIPE_AUTH, timeout=30).json()
    print(f"  total de repasses : {len(payouts.get('data', []))}")

    title("LADO NOSSO BANCO — o registro completo")
    print("  rode:  docker compose exec -T db psql -U wallet -d wallet -c \\")
    print("         \"SELECT u.email, t.type, t.amount, t.status, t.gateway_reference\"")
    print("         \" FROM transactions t JOIN wallets w ON w.id=t.wallet_id\"")
    print("         \" JOIN users u ON u.id=w.user_id ORDER BY t.created_at;\"")


if __name__ == "__main__":
    main()
