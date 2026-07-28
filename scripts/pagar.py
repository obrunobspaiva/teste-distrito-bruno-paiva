#!/usr/bin/env python3
"""Executa um depósito completo até o dinheiro aparecer no saldo.

São três passos que precisam acontecer em ordem, e parar no meio é o erro mais
comum — o depósito fica PENDING e o saldo não se move:

    1. nossa API cria o PaymentIntent na Stripe   (saldo continua igual)
    2. o cartão é informado e o pagamento confirmado  <- vira cobrança na Stripe
    3. o webhook confirma e a API credita o saldo

    python scripts/pagar.py 250.00
    python scripts/pagar.py 100.00 --card recusado
    python scripts/pagar.py 50.00 --email outro@teste.com

Lê STRIPE_SECRET_KEY e STRIPE_WEBHOOK_SECRET do .env.
"""
import argparse
import hashlib
import hmac
import io
import json
import sys
import time
from pathlib import Path

import httpx

API = "http://localhost:8000"
STRIPE = "https://api.stripe.com"
ROOT = Path(__file__).resolve().parent.parent

CARTOES = {
    "aprovado": "pm_card_visa",
    "recusado": "pm_card_chargeDeclined",
    "sem-limite": "pm_card_visa_chargeDeclinedInsufficientFunds",
}


def env(nome: str) -> str:
    for linha in io.open(ROOT / ".env", encoding="utf-8"):
        chave, _, valor = linha.partition("=")
        if chave.strip() == nome:
            return valor.split("#")[0].strip()
    sys.exit(f"{nome} não encontrado no .env")


def passo(numero: int, texto: str) -> None:
    print(f"\n[{numero}] {texto}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("valor", help="valor do depósito, ex: 250.00")
    p.add_argument("--email", default="postman@teste.com")
    p.add_argument("--senha", default="uma-senha-forte")
    p.add_argument("--card", default="aprovado", choices=sorted(CARTOES))
    args = p.parse_args()

    stripe_auth = {"Authorization": f"Bearer {env('STRIPE_SECRET_KEY')}"}

    # -- autentica ----------------------------------------------------------
    resposta = httpx.post(
        f"{API}/auth/token",
        data={"username": args.email, "password": args.senha},
        timeout=30,
    )
    if resposta.status_code != 200:
        sys.exit(
            f"login falhou ({resposta.status_code}). O usuário {args.email} existe?\n"
            f"Crie pelo Postman (1.1) ou passe --email/--senha."
        )
    auth = {"Authorization": f"Bearer {resposta.json()['access_token']}"}

    def saldo() -> str:
        return httpx.get(f"{API}/wallet", headers=auth, timeout=30).json()["balance"]

    inicial = saldo()
    print(f"usuário : {args.email}")
    print(f"saldo   : {inicial}")

    # -- 1. cria ------------------------------------------------------------
    passo(1, f"Criando depósito de {args.valor} na nossa API...")
    deposito = httpx.post(
        f"{API}/wallet/deposit", headers=auth, json={"amount": args.valor}, timeout=60
    )
    if deposito.status_code != 202:
        sys.exit(f"    falhou: HTTP {deposito.status_code} {deposito.text[:200]}")

    tx = deposito.json()
    referencia = tx["gateway_reference"]
    print(f"    PaymentIntent : {referencia}")
    print(f"    status        : {tx['status']}")
    print(f"    saldo         : {saldo()}   <- ainda não mudou, e está correto")

    # -- 2. paga ------------------------------------------------------------
    passo(2, f"Informando o cartão ({CARTOES[args.card]}) e confirmando na Stripe...")
    confirmacao = httpx.post(
        f"{STRIPE}/v1/payment_intents/{referencia}/confirm",
        headers=stripe_auth,
        data={"payment_method": CARTOES[args.card], "return_url": "https://example.com"},
        timeout=60,
    )
    corpo = confirmacao.json()

    if confirmacao.status_code >= 400:
        erro = corpo.get("error", {})
        motivo = erro.get("decline_code") or erro.get("code") or "desconhecido"
        print(f"    recusado pela Stripe: {motivo}")
        evento = "payment_intent.payment_failed"
    else:
        print(f"    status na Stripe: {corpo.get('status')}")
        evento = "payment_intent.succeeded"

    # -- 3. webhook ---------------------------------------------------------
    passo(3, f"Entregando o webhook {evento}...")
    payload = json.dumps(
        {
            "id": "evt_pagar",
            "type": evento,
            "data": {"object": {"id": referencia, "failure_message": "cartão recusado"}},
        }
    ).encode()

    agora = int(time.time())
    assinatura = hmac.new(
        env("STRIPE_WEBHOOK_SECRET").encode(),
        f"{agora}.".encode() + payload,
        hashlib.sha256,
    ).hexdigest()

    entrega = httpx.post(
        f"{API}/webhooks/gateway",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={agora},v1={assinatura}",
        },
        timeout=30,
    )
    print(f"    HTTP {entrega.status_code}  {entrega.text}")

    # -- resultado ----------------------------------------------------------
    final = saldo()
    print(f"\n{'=' * 56}")
    print(f"  saldo antes  : {inicial}")
    print(f"  saldo depois : {final}")
    if final != inicial:
        print(f"  >>> creditado com sucesso")
    else:
        print(f"  >>> saldo inalterado — correto para pagamento recusado")
    print(f"{'=' * 56}")
    print(f"\nNa Stripe: https://dashboard.stripe.com/test/payments/{referencia}")


if __name__ == "__main__":
    main()
