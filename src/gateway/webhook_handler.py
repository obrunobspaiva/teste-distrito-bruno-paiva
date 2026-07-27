import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_session
from src.gateway.base import PaymentGateway, WebhookVerificationError
from src.gateway.factory import get_gateway
from src.wallet.service import WalletService

logger = logging.getLogger(__name__)

router = APIRouter()

# Stripe event -> the settlement it triggers. Anything not listed is acknowledged
# and ignored: Stripe sends far more event types than a wallet cares about, and
# answering non-200 to them only makes it retry noise forever.
DEPOSIT_SUCCEEDED = "payment_intent.succeeded"
DEPOSIT_FAILED = {"payment_intent.payment_failed", "payment_intent.canceled"}
PAYOUT_SUCCEEDED = {"payout.paid"}
PAYOUT_FAILED = {"payout.failed", "payout.canceled"}


@router.post("/webhooks/gateway", status_code=status.HTTP_200_OK)
async def receive_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    gateway: PaymentGateway = Depends(get_gateway),
):
    # The raw bytes are what was signed. Letting FastAPI parse the JSON and
    # re-serialising it would change the payload and invalidate the signature.
    raw_body = await request.body()
    signature = request.headers.get("stripe-signature", "")

    try:
        event = gateway.verify_webhook(raw_body, signature)
    except WebhookVerificationError as exc:
        # 400, not 401: the caller is the payment provider, not a user, and a bad
        # signature means the payload is untrustworthy (D-05).
        logger.warning("webhook.rejected", extra={"reason": str(exc)})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    event_type = event.get("type", "")
    obj = event.get("data", {}).get("object", {})
    gateway_reference = obj.get("id")

    if not gateway_reference:
        logger.warning("webhook.no_object_id", extra={"event_type": event_type})
        return {"status": "ignored", "reason": "event carries no object id"}

    service = WalletService(session, gateway)

    if event_type == DEPOSIT_SUCCEEDED:
        await service.confirm_deposit(gateway_reference)
    elif event_type in DEPOSIT_FAILED:
        await service.fail_deposit(gateway_reference, reason=_failure_reason(obj, event_type))
    elif event_type in PAYOUT_SUCCEEDED:
        await service.confirm_withdrawal(gateway_reference)
    elif event_type in PAYOUT_FAILED:
        await service.fail_withdrawal(gateway_reference, reason=_failure_reason(obj, event_type))
    else:
        logger.info("webhook.ignored", extra={"event_type": event_type})
        return {"status": "ignored", "event_type": event_type}

    return {"status": "processed", "event_type": event_type}


def _failure_reason(obj: dict, event_type: str) -> str:
    error = obj.get("last_payment_error") or {}
    return (
        error.get("message")
        or obj.get("failure_message")
        or obj.get("failure_code")
        or event_type
    )
