from src.config import settings
from src.gateway.base import PaymentGateway
from src.gateway.stripe_gateway import StripeGateway


def get_gateway() -> PaymentGateway:
    """Resolves the configured provider.

    Every caller depends on the PaymentGateway protocol rather than on this
    function's concrete return type, so adding a provider means adding a branch
    here and nothing else.
    """
    provider = settings.gateway_provider.lower()

    if provider == "stripe":
        return StripeGateway(
            api_key=settings.stripe_secret_key,
            webhook_secret=settings.stripe_webhook_secret,
        )

    if provider == "mercadopago":
        # BUSINESS_SPEC §7 asks for one gateway; Stripe is the one implemented.
        raise NotImplementedError(
            "Mercado Pago is not implemented — set GATEWAY_PROVIDER=stripe"
        )

    raise ValueError(f"Unsupported gateway provider: {settings.gateway_provider!r}")
