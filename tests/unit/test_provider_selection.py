"""
Unit tests for the two configuration-driven factories.

Swapping the LLM provider or the payment gateway is meant to be an environment
change with no code edit (BUSINESS_SPEC §8.5, §7). These tests hold the
factories to that: they assert the branch each setting selects, and that an
unknown value fails loudly instead of silently defaulting.
"""
import pytest

from src.agent.agent import get_llm
from src.config import settings
from src.gateway.factory import get_gateway
from src.gateway.stripe_gateway import StripeGateway


class TestLLMProviderSelection:
    def test_anthropic_is_the_configured_default(self, monkeypatch):
        monkeypatch.setattr(settings, "llm_provider", "anthropic")

        llm = get_llm()

        assert type(llm).__name__ == "ChatAnthropic"

    def test_model_id_comes_from_configuration(self, monkeypatch):
        monkeypatch.setattr(settings, "llm_provider", "anthropic")
        monkeypatch.setattr(settings, "llm_model", "claude-sonnet-4-6")

        llm = get_llm()

        assert llm.model == "claude-sonnet-4-6"

    def test_openai_branch_is_reachable(self, monkeypatch):
        # The adapter itself is an optional dependency (commented out in
        # pyproject.toml). What matters here is that selecting it routes to the
        # OpenAI branch rather than falling through to the error.
        pytest.importorskip(
            "langchain_openai",
            reason="optional provider — uncomment langchain-openai in pyproject.toml",
        )
        monkeypatch.setattr(settings, "llm_provider", "openai")

        llm = get_llm()

        assert type(llm).__name__ == "ChatOpenAI"

    def test_unknown_provider_is_rejected(self, monkeypatch):
        # Failing loudly beats silently answering with the wrong model.
        monkeypatch.setattr(settings, "llm_provider", "llama")

        with pytest.raises(ValueError, match="Unsupported LLM provider"):
            get_llm()


class TestGatewaySelection:
    def test_stripe_is_the_configured_default(self, monkeypatch):
        monkeypatch.setattr(settings, "gateway_provider", "stripe")
        monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_x")

        gateway = get_gateway()

        assert isinstance(gateway, StripeGateway)
        assert gateway.api_key == "sk_test_x"
        assert gateway.webhook_secret == "whsec_x"

    def test_provider_name_is_case_insensitive(self, monkeypatch):
        monkeypatch.setattr(settings, "gateway_provider", "Stripe")

        assert isinstance(get_gateway(), StripeGateway)

    def test_mercado_pago_reports_that_it_is_not_implemented(self, monkeypatch):
        # BUSINESS_SPEC §7 asks for one gateway; the unimplemented branch must
        # say so rather than fail somewhere deeper with a confusing error.
        monkeypatch.setattr(settings, "gateway_provider", "mercadopago")

        with pytest.raises(NotImplementedError, match="Mercado Pago"):
            get_gateway()

    def test_unknown_gateway_is_rejected(self, monkeypatch):
        monkeypatch.setattr(settings, "gateway_provider", "paypal")

        with pytest.raises(ValueError, match="Unsupported gateway provider"):
            get_gateway()
