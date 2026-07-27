"""
Integration tests for the agent chat endpoints.

These tests hit the FastAPI app end to end. The LLM must be stubbed — do NOT
make real calls to Anthropic/OpenAI. Inject a fake chat model (or patch
`src.agent.agent.get_llm`) that returns deterministic tool calls and answers,
so the tool-call → result → answer contract can be asserted without a network.

Covers BUSINESS_SPEC A-01..A-06: scoped tool calls, multi-turn history, and
graceful handling of empty/ambiguous queries.
"""
import httpx
import pytest
import pytest_asyncio
import respx
from httpx import AsyncClient
from langchain_core.messages import AIMessage, ToolMessage

import src.agent.agent as agent_module
from src.agent.session import session_store
from tests.integration.helpers import (
    STRIPE_API,
    post_webhook,
    register_and_login,
    stripe_event,
)


class FakeChatModel:
    """Deterministic stand-in for the LLM.

    `script` is consumed one entry per turn. An entry is either a ready-made
    AIMessage or a callable receiving the conversation so far — the callable
    form is what lets a test assert the answer was built from real tool output
    rather than invented.
    """

    def __init__(self, script):
        self.script = list(script)
        self.received: list[list] = []
        self.tools: list = []

    def bind_tools(self, tools):
        self.tools = tools
        return self

    async def ainvoke(self, messages):
        self.received.append(list(messages))
        entry = self.script.pop(0)
        return entry(messages) if callable(entry) else entry


def tool_call(name: str, args: dict | None = None, call_id: str = "call_1") -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args or {}, "id": call_id}]
    )


def answer_from_last_tool_result(messages) -> AIMessage:
    """Answers with the raw tool output, so a test can assert grounding."""
    last = next(m for m in reversed(messages) if isinstance(m, ToolMessage))
    return AIMessage(content=f"Resultado: {last.content}")


@pytest_asyncio.fixture(autouse=True)
async def clean_session_store():
    # The store is process-global; leaking sessions between tests would make
    # the ownership assertions meaningless.
    session_store._sessions.clear()
    yield
    session_store._sessions.clear()


@pytest.fixture
def fake_llm(monkeypatch):
    def install(script) -> FakeChatModel:
        model = FakeChatModel(script)
        monkeypatch.setattr(agent_module, "get_llm", lambda: model)
        return model

    return install


async def seed_deposit(client: AsyncClient, headers: dict, amount: str, reference: str) -> None:
    respx.post(f"{STRIPE_API}/v1/payment_intents").mock(
        return_value=httpx.Response(
            200, json={"id": reference, "client_secret": "cs", "status": "requires_payment_method"}
        )
    )
    await client.post("/wallet/deposit", json={"amount": amount}, headers=headers)
    await post_webhook(client, stripe_event("payment_intent.succeeded", reference))


class TestAgentChat:
    async def test_chat_requires_authentication(self, client: AsyncClient):
        response = await client.post("/agent/chat", json={"message": "Qual meu saldo?"})

        assert response.status_code == 401

    @respx.mock
    async def test_chat_answers_grounded_in_tool_results(self, client: AsyncClient, fake_llm):
        headers = await register_and_login(client)
        await seed_deposit(client, headers, "250.00", "pi_a1")

        fake_llm([tool_call("get_wallet_summary"), answer_from_last_tool_result])

        response = await client.post(
            "/agent/chat", json={"message": "Qual o meu saldo?"}, headers=headers
        )

        assert response.status_code == 200
        # The balance in the answer came from the database through the tool,
        # not from the model inventing a number.
        assert "250.00" in response.json()["answer"]

    @respx.mock
    async def test_aggregation_question_uses_real_data(self, client: AsyncClient, fake_llm):
        # A-06
        headers = await register_and_login(client)
        await seed_deposit(client, headers, "100.00", "pi_a2")
        await seed_deposit(client, headers, "300.00", "pi_a3")

        fake_llm(
            [
                tool_call("aggregate_transactions", {"operation": "SUM", "type": "DEPOSIT"}),
                answer_from_last_tool_result,
            ]
        )

        response = await client.post(
            "/agent/chat", json={"message": "Quanto depositei no total?"}, headers=headers
        )

        assert "400.00" in response.json()["answer"]

    @respx.mock
    async def test_multi_turn_history_is_preserved(self, client: AsyncClient, fake_llm):
        # A-05
        headers = await register_and_login(client)
        model = fake_llm(
            [
                AIMessage(content="Seu saldo é R$ 0,00."),
                AIMessage(content="Como eu disse, R$ 0,00."),
            ]
        )

        first = await client.post(
            "/agent/chat", json={"message": "Qual meu saldo?"}, headers=headers
        )
        session_id = first.json()["session_id"]

        second = await client.post(
            "/agent/chat",
            json={"message": "E de novo?", "session_id": session_id},
            headers=headers,
        )

        assert second.json()["session_id"] == session_id
        # The second call must carry the first exchange into the prompt.
        rendered = " ".join(str(m.content) for m in model.received[-1])
        assert "Qual meu saldo?" in rendered
        assert "Seu saldo é R$ 0,00." in rendered

    @respx.mock
    async def test_tool_calls_are_scoped_to_the_caller(self, client: AsyncClient, fake_llm):
        # A-04: user A cannot retrieve user B's data through the agent.
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        await seed_deposit(client, bob, "9999.00", "pi_bob")

        fake_llm([tool_call("list_transactions"), answer_from_last_tool_result])

        response = await client.post(
            "/agent/chat", json={"message": "Liste minhas transações"}, headers=alice
        )

        answer = response.json()["answer"]
        assert "9999.00" not in answer
        assert "'total': 0" in answer

    @respx.mock
    async def test_transaction_detail_is_scoped_to_the_caller(
        self, client: AsyncClient, fake_llm
    ):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        await seed_deposit(client, bob, "9999.00", "pi_bob2")

        bob_history = await client.get("/transactions", headers=bob)
        bobs_transaction_id = bob_history.json()["items"][0]["id"]

        fake_llm(
            [
                tool_call("get_transaction_detail", {"transaction_id": bobs_transaction_id}),
                answer_from_last_tool_result,
            ]
        )

        response = await client.post(
            "/agent/chat",
            json={"message": f"Detalhe a transação {bobs_transaction_id}"},
            headers=alice,
        )

        answer = response.json()["answer"]
        assert "9999.00" not in answer
        assert "not found" in answer.lower()

    @respx.mock
    async def test_handles_empty_result_gracefully(self, client: AsyncClient, fake_llm):
        headers = await register_and_login(client)

        fake_llm([tool_call("list_transactions"), answer_from_last_tool_result])

        response = await client.post(
            "/agent/chat", json={"message": "Meus saques de janeiro?"}, headers=headers
        )

        assert response.status_code == 200
        assert "'items': []" in response.json()["answer"]

    @respx.mock
    async def test_tool_errors_do_not_crash_the_turn(self, client: AsyncClient, fake_llm):
        # The loop must feed an unknown tool name back as a result instead of
        # raising, so a model mistake degrades into an answer.
        headers = await register_and_login(client)

        fake_llm([tool_call("no_such_tool"), answer_from_last_tool_result])

        response = await client.post(
            "/agent/chat", json={"message": "Faça algo impossível"}, headers=headers
        )

        assert response.status_code == 200
        assert "Unknown tool" in response.json()["answer"]


class TestSessionHistory:
    @respx.mock
    async def test_get_session_returns_conversation_history(self, client: AsyncClient, fake_llm):
        headers = await register_and_login(client)
        fake_llm([AIMessage(content="Olá! Seu saldo é R$ 0,00.")])

        chat = await client.post("/agent/chat", json={"message": "Oi"}, headers=headers)
        session_id = chat.json()["session_id"]

        history = await client.get(f"/agent/sessions/{session_id}", headers=headers)

        assert history.status_code == 200
        messages = history.json()["messages"]
        assert messages[0]["role"] == "user"
        assert messages[0]["content"] == "Oi"
        assert messages[-1]["role"] == "assistant"
        assert "R$ 0,00" in messages[-1]["content"]

    @respx.mock
    async def test_cannot_read_another_users_session(self, client: AsyncClient, fake_llm):
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        fake_llm([AIMessage(content="Informação privada da Alice.")])

        chat = await client.post("/agent/chat", json={"message": "Oi"}, headers=alice)
        alices_session = chat.json()["session_id"]

        response = await client.get(f"/agent/sessions/{alices_session}", headers=bob)

        assert response.status_code == 404
        assert "privada" not in response.text

    async def test_session_history_requires_authentication(self, client: AsyncClient):
        response = await client.get("/agent/sessions/00000000-0000-0000-0000-000000000000")

        assert response.status_code == 401

    @respx.mock
    async def test_reusing_another_users_session_id_starts_a_fresh_session(
        self, client: AsyncClient, fake_llm
    ):
        # Passing someone else's session_id must not graft onto their history.
        alice = await register_and_login(client, email="alice@example.com", name="Alice")
        bob = await register_and_login(client, email="bob@example.com", name="Bob")
        fake_llm([AIMessage(content="Segredo da Alice."), AIMessage(content="Olá, Bob.")])

        chat = await client.post("/agent/chat", json={"message": "Oi"}, headers=alice)
        alices_session = chat.json()["session_id"]

        bobs_chat = await client.post(
            "/agent/chat",
            json={"message": "Oi", "session_id": alices_session},
            headers=bob,
        )

        assert bobs_chat.json()["session_id"] != alices_session
