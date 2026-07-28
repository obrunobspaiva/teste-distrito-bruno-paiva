"""
Integration tests for withdrawals, transfers and the transaction history.

Real PostgreSQL, real HTTP stack, Stripe intercepted with respx.
"""
import httpx
import respx
from httpx import AsyncClient

from tests.integration.helpers import (
    STRIPE_API,
    post_webhook,
    register_and_login,
    stripe_event,
)


def mock_payment_intent(intent_id: str = "pi_test"):
    return respx.post(f"{STRIPE_API}/v1/payment_intents").mock(
        return_value=httpx.Response(
            200, json={"id": intent_id, "client_secret": "cs", "status": "requires_payment_method"}
        )
    )


def mock_payout(payout_id: str = "po_test", *, status_code: int = 200):
    if status_code >= 400:
        return respx.post(f"{STRIPE_API}/v1/payouts").mock(
            return_value=httpx.Response(
                status_code, json={"error": {"message": "Insufficient funds in Stripe balance"}}
            )
        )
    return respx.post(f"{STRIPE_API}/v1/payouts").mock(
        return_value=httpx.Response(200, json={"id": payout_id, "status": "pending"})
    )


async def fund_wallet(client: AsyncClient, headers: dict, amount: str, reference: str) -> None:
    """Deposits and confirms, so a wallet has money to work with."""
    mock_payment_intent(reference)
    deposit = await client.post("/wallet/deposit", json={"amount": amount}, headers=headers)
    assert deposit.status_code == 202
    confirmation = await post_webhook(
        client, stripe_event("payment_intent.succeeded", reference)
    )
    assert confirmation.status_code == 200


class TestWithdraw:
    @respx.mock
    async def test_reserves_the_balance_immediately(self, client: AsyncClient):
        # S-03: the debit happens up front, before the payout settles.
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "200.00", "pi_w1")
        mock_payout("po_w1")

        response = await client.post(
            "/wallet/withdraw",
            json={"amount": "70.00", "destination": {"pix_key": "ana@example.com"}},
            headers=headers,
        )

        assert response.status_code == 202
        assert response.json()["status"] == "PENDING"

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "130.00"

    @respx.mock
    async def test_payout_paid_webhook_completes_the_withdrawal(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "200.00", "pi_w2")
        mock_payout("po_w2")

        await client.post(
            "/wallet/withdraw",
            json={"amount": "50.00", "destination": {"pix_key": "ana@example.com"}},
            headers=headers,
        )
        await post_webhook(client, stripe_event("payout.paid", "po_w2"))

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "150.00"

        transactions = await client.get(
            "/transactions", params={"type": "WITHDRAWAL"}, headers=headers
        )
        assert transactions.json()["items"][0]["status"] == "COMPLETED"

    @respx.mock
    async def test_payout_failed_webhook_gives_the_money_back(self, client: AsyncClient):
        # S-04
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "200.00", "pi_w3")
        mock_payout("po_w3")

        await client.post(
            "/wallet/withdraw",
            json={"amount": "50.00", "destination": {"pix_key": "ana@example.com"}},
            headers=headers,
        )
        await post_webhook(
            client,
            stripe_event("payout.failed", "po_w3", failure_message="account_closed"),
        )

        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "200.00"

        transactions = await client.get(
            "/transactions", params={"type": "WITHDRAWAL"}, headers=headers
        )
        assert transactions.json()["items"][0]["status"] == "FAILED"

    @respx.mock
    async def test_gateway_refusal_releases_the_reservation(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "100.00", "pi_w4")
        mock_payout(status_code=400)

        response = await client.post(
            "/wallet/withdraw",
            json={"amount": "40.00", "destination": {"pix_key": "ana@example.com"}},
            headers=headers,
        )

        assert response.status_code == 502
        wallet = await client.get("/wallet", headers=headers)
        assert wallet.json()["balance"] == "100.00"

    @respx.mock
    async def test_insufficient_funds_is_rejected(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "10.00", "pi_w5")

        response = await client.post(
            "/wallet/withdraw",
            json={"amount": "50.00", "destination": {"pix_key": "ana@example.com"}},
            headers=headers,
        )

        assert response.status_code == 422


class TestTransfer:
    @respx.mock
    async def test_moves_money_between_two_users(self, client: AsyncClient):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "300.00", "pi_t1")

        response = await client.post(
            "/wallet/transfer",
            json={"amount": "120.00", "recipient_email": "bob@example.com"},
            headers=alice,
        )

        assert response.status_code == 201
        assert response.json()["type"] == "TRANSFER_DEBIT"
        assert response.json()["status"] == "COMPLETED"
        # T-05: the credit is reachable from the debit.
        assert response.json()["counterpart_transaction_id"] is not None

        wallet = await client.get("/wallet", headers=alice)
        assert wallet.json()["balance"] == "180.00"

    @respx.mock
    async def test_recipient_receives_the_credit(self, client: AsyncClient):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "300.00", "pi_t2")

        await client.post(
            "/wallet/transfer",
            json={"amount": "120.00", "recipient_email": "bob@example.com"},
            headers=alice,
        )

        wallet = await client.get("/wallet", headers=bob)
        assert wallet.json()["balance"] == "120.00"

        transactions = await client.get("/transactions", headers=bob)
        assert transactions.json()["items"][0]["type"] == "TRANSFER_CREDIT"

    @respx.mock
    async def test_unknown_recipient_is_a_404(self, client: AsyncClient):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await fund_wallet(client, alice, "100.00", "pi_t3")

        response = await client.post(
            "/wallet/transfer",
            json={"amount": "10.00", "recipient_email": "ninguem@example.com"},
            headers=alice,
        )

        assert response.status_code == 404

    @respx.mock
    async def test_transfer_to_self_is_rejected(self, client: AsyncClient):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await fund_wallet(client, alice, "100.00", "pi_t4")

        response = await client.post(
            "/wallet/transfer",
            json={"amount": "10.00", "recipient_email": "alice@example.com"},
            headers=alice,
        )

        assert response.status_code == 422

    @respx.mock
    async def test_insufficient_funds_is_rejected(self, client: AsyncClient):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await register_and_login(client, email="bob@example.com", name="Bob")

        response = await client.post(
            "/wallet/transfer",
            json={"amount": "10.00", "recipient_email": "bob@example.com"},
            headers=alice,
        )

        assert response.status_code == 422


class TestDepositClientSecret:
    @respx.mock
    async def test_deposit_returns_the_client_secret(self, client: AsyncClient):
        # Without it the caller can create a deposit but never pay it — the
        # flow would be unfinishable from outside.
        headers = await register_and_login(client)
        mock_payment_intent("pi_cs")

        response = await client.post(
            "/wallet/deposit", json={"amount": "10.00"}, headers=headers
        )

        assert response.status_code == 202
        assert response.json()["client_secret"] == "cs"

    @respx.mock
    async def test_history_never_hands_the_client_secret_out_again(
        self, client: AsyncClient
    ):
        # It is a one-time handoff: anyone holding it can confirm the payment,
        # so it must not sit in every listing response.
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "10.00", "pi_cs2")

        listing = await client.get("/transactions", headers=headers)
        transaction_id = listing.json()["items"][0]["id"]
        detail = await client.get(f"/transactions/{transaction_id}", headers=headers)

        assert "client_secret" not in listing.json()["items"][0]
        assert "client_secret" not in detail.json()

    @respx.mock
    async def test_withdraw_and_transfer_do_not_carry_a_client_secret(
        self, client: AsyncClient
    ):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "300.00", "pi_cs3")
        mock_payout("po_cs")

        transfer = await client.post(
            "/wallet/transfer",
            json={"amount": "10.00", "recipient_email": "bob@example.com"},
            headers=alice,
        )
        withdraw = await client.post(
            "/wallet/withdraw",
            json={"amount": "10.00", "destination": {"pix_key": "x@y.com"}},
            headers=alice,
        )

        assert "client_secret" not in transfer.json()
        assert "client_secret" not in withdraw.json()


class TestTransactionRecordShape:
    @respx.mock
    async def test_record_exposes_every_field_required_by_h03(self, client: AsyncClient):
        # H-03 enumerates what each record must expose. Asserting the field set
        # rather than a couple of values means dropping one is a test failure.
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "100.00", "pi_shape")

        record = (await client.get("/transactions", headers=headers)).json()["items"][0]

        required = {
            "id",
            "type",
            "amount",
            "currency",
            "status",
            "created_at",
            "description",
            "counterpart_transaction_id",
            "gateway_reference",
        }
        assert required <= record.keys(), f"faltando: {required - record.keys()}"

    @respx.mock
    async def test_currency_comes_from_the_wallet(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "100.00", "pi_cur")

        wallet = (await client.get("/wallet", headers=headers)).json()
        record = (await client.get("/transactions", headers=headers)).json()["items"][0]
        detail = (await client.get(f"/transactions/{record['id']}", headers=headers)).json()

        assert record["currency"] == wallet["currency"] == "BRL"
        assert detail["currency"] == "BRL"

    @respx.mock
    async def test_transfer_and_withdraw_records_also_carry_currency(
        self, client: AsyncClient
    ):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "300.00", "pi_cur2")
        mock_payout("po_cur")

        transfer = await client.post(
            "/wallet/transfer",
            json={"amount": "50.00", "recipient_email": "bob@example.com"},
            headers=alice,
        )
        withdraw = await client.post(
            "/wallet/withdraw",
            json={"amount": "20.00", "destination": {"pix_key": "x@y.com"}},
            headers=alice,
        )

        assert transfer.json()["currency"] == "BRL"
        assert withdraw.json()["currency"] == "BRL"


class TestTransactionHistory:
    @respx.mock
    async def test_only_returns_the_callers_transactions(self, client: AsyncClient):
        # H-01 plus the scoping rule the agent depends on.
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "100.00", "pi_h1")

        bob_history = await client.get("/transactions", headers=bob)

        assert bob_history.json()["total"] == 0

    @respx.mock
    async def test_filters_by_type(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "200.00", "pi_h2")
        mock_payout("po_h2")
        await client.post(
            "/wallet/withdraw",
            json={"amount": "20.00", "destination": {"pix_key": "x@y.com"}},
            headers=headers,
        )

        deposits = await client.get("/transactions", params={"type": "DEPOSIT"}, headers=headers)
        withdrawals = await client.get(
            "/transactions", params={"type": "WITHDRAWAL"}, headers=headers
        )

        assert deposits.json()["total"] == 1
        assert withdrawals.json()["total"] == 1

    @respx.mock
    async def test_filters_by_amount_range(self, client: AsyncClient):
        # H-02
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "500.00", "pi_h3")
        mock_payout("po_h3a")
        await client.post(
            "/wallet/withdraw",
            json={"amount": "10.00", "destination": {"pix_key": "x@y.com"}},
            headers=headers,
        )

        big = await client.get("/transactions", params={"min_amount": "100"}, headers=headers)
        small = await client.get("/transactions", params={"max_amount": "50"}, headers=headers)

        assert big.json()["total"] == 1
        assert small.json()["total"] == 1

    @respx.mock
    async def test_paginates(self, client: AsyncClient):
        headers = await register_and_login(client)
        await fund_wallet(client, headers, "500.00", "pi_h4")
        mock_payout("po_h4")
        await client.post(
            "/wallet/withdraw",
            json={"amount": "10.00", "destination": {"pix_key": "x@y.com"}},
            headers=headers,
        )

        page = await client.get(
            "/transactions", params={"page": 1, "page_size": 1}, headers=headers
        )

        body = page.json()
        assert len(body["items"]) == 1
        assert body["total"] == 2
        assert body["page_size"] == 1

    @respx.mock
    async def test_transaction_detail_is_scoped_to_the_owner(self, client: AsyncClient):
        # A-04's REST counterpart: another user's transaction id must 404.
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        await fund_wallet(client, alice, "100.00", "pi_h5")

        alice_history = await client.get("/transactions", headers=alice)
        transaction_id = alice_history.json()["items"][0]["id"]

        as_owner = await client.get(f"/transactions/{transaction_id}", headers=alice)
        as_stranger = await client.get(f"/transactions/{transaction_id}", headers=bob)

        assert as_owner.status_code == 200
        assert as_stranger.status_code == 404
