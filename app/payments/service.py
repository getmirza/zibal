import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from fastapi import HTTPException

from app.payments.schemas import PaymentInput
from app.payments.store import PaymentStore
from app.settings import Settings
from app.tracing import get_trace_id

logger = logging.getLogger(__name__)

# Zibal ``status`` values that mean the payer did not pay, or the payment was
# returned to the payer (Zibal verify/inquiry status table).
FAILED_PROVIDER_STATUSES: dict[int, str] = {
    3: "cancelled_by_user",
    4: "invalid_card_number",
    5: "insufficient_balance",
    6: "wrong_password",
    7: "too_many_requests",
    8: "daily_payment_count_exceeded",
    9: "daily_payment_amount_exceeded",
    10: "invalid_card_issuer",
    11: "switch_error",
    12: "card_unreachable",
    15: "refunded",
    16: "refunding",
    18: "reversed",
}
WAITING_PROVIDER_STATUS = -1


def configured(settings: Settings) -> bool:
    return bool(
        settings.provider_base_url and settings.merchant and settings.public_base_url
    )


def result_url(base: str, uid: str, success: bool) -> str:
    parsed = urlparse(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"success": str(success).lower(), "payment_id": uid})
    return urlunparse(parsed._replace(query=urlencode(query)))


def payment_response(payment: dict[str, Any]) -> dict[str, Any]:
    return {
        "uid": payment["uid"],
        "provider_id": payment.get("provider_id"),
        "status": payment["status"],
        "amount": payment["amount"],
        "payment_url": payment.get("payment_url"),
        "failure_code": payment.get("failure_code"),
        "failure_reason": payment.get("failure_reason"),
        "ref_number": payment.get("ref_number"),
        "verified_at": payment.get("verified_at"),
        "created_at": payment.get("created_at"),
    }


def matches_request(payment: dict[str, Any], payload: PaymentInput) -> bool:
    return all(
        payment.get(field) == value
        for field, value in {
            "amount": payload.amount,
            "callback_url": str(payload.callback_url),
            "description": payload.description,
            "phone": payload.phone,
        }.items()
    )


async def create_payment(
    store: PaymentStore,
    settings: Settings,
    payload: PaymentInput,
    idempotency_key: str,
) -> dict[str, Any]:
    previous = await store.get_by_idempotency_key(idempotency_key)
    if previous:
        if not matches_request(previous, payload):
            raise HTTPException(
                status_code=409, detail="idempotency key reused with another payment"
            )
        if previous["status"] == "PENDING":
            return previous
        raise HTTPException(
            status_code=409, detail="payment creation is already in progress"
        )

    uid = str(uuid.uuid4())
    now = datetime.now(UTC)
    payment = {
        "uid": uid,
        "idempotency_key": idempotency_key,
        "provider_id": None,
        "amount": payload.amount,
        "callback_url": str(payload.callback_url),
        "description": payload.description,
        "phone": payload.phone,
        "status": "CREATING",
        "payment_url": None,
        "created_at": now,
        "updated_at": now,
    }
    reserved = await store.reserve(payment)
    if not reserved:
        previous = await store.get_by_idempotency_key(idempotency_key)
        if (
            previous
            and matches_request(previous, payload)
            and previous["status"] == "PENDING"
        ):
            return previous
        raise HTTPException(
            status_code=409, detail="payment creation is already in progress"
        )
    request_data = {
        "merchant": settings.merchant,
        "amount": payload.amount,
        "callbackUrl": f"{settings.public_base_url}/api/zibal/v1/payments/{uid}/callback",
        "description": payload.description,
        "mobile": payload.phone,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{settings.provider_base_url}/request", json=request_data
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as error:
        await store.update(
            uid, {"status": "CREATION_UNKNOWN", "updated_at": datetime.now(UTC)}
        )
        raise HTTPException(
            status_code=502, detail="Zibal did not create a payment"
        ) from error
    track_id = result.get("trackId")
    if result.get("result") != 100 or not track_id:
        await store.update(
            uid, {"status": "CREATION_UNKNOWN", "updated_at": datetime.now(UTC)}
        )
        raise HTTPException(status_code=502, detail="Zibal did not create a payment")

    await store.update(
        uid,
        {
            "provider_id": str(track_id),
            "status": "PENDING",
            "payment_url": f"https://gateway.zibal.ir/start/{track_id}",
            "updated_at": datetime.now(UTC),
        },
    )
    payment.update({
        "provider_id": str(track_id),
        "status": "PENDING",
        "payment_url": f"https://gateway.zibal.ir/start/{track_id}",
    })
    return payment


@dataclass(frozen=True)
class VerifyOutcome:
    """
    What Zibal said about one payment.

    ``state`` is ``SUCCESS`` (paid, verified and the amount matches), ``FAILED``
    (Zibal reports a definite failure), ``WAITING`` (not paid yet) or
    ``UNKNOWN`` (Zibal could not be asked, or gave an answer we never act on).
    """

    state: str
    code: str | None = None
    reason: str | None = None
    ref_number: str | None = None


def _provider_status(result: dict[str, Any]) -> int | None:
    try:
        return int(result["status"])
    except (KeyError, TypeError, ValueError):
        return None


async def _post_provider(
    settings: Settings, path: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{settings.provider_base_url}/{path}", json=payload
            )
            response.raise_for_status()
            result = response.json()
    except (ValueError, httpx.HTTPError) as error:
        logger.warning(
            "zibal %s request failed error_type=%s", path, type(error).__name__
        )
        return None
    return result if isinstance(result, dict) else None


async def _inquiry_amount(settings: Settings, track_id: int) -> int | None:
    result = await _post_provider(
        settings, "inquiry", {"merchant": settings.merchant, "trackId": track_id}
    )
    if not result or result.get("result") != 100:
        return None
    amount = result.get("amount")
    return amount if isinstance(amount, int) else None


async def verify_payment(
    payment: dict[str, Any], settings: Settings, track_id: str
) -> VerifyOutcome:
    """
    Verify one payment with Zibal and classify the answer.

    Verify is idempotent at Zibal (a repeated call answers ``201``), so the
    callback and the reconciler may both call it.
    """
    if not configured(settings):
        return VerifyOutcome("UNKNOWN", reason="provider_not_configured")
    try:
        track = int(track_id)
    except (TypeError, ValueError):
        return VerifyOutcome("UNKNOWN", reason="invalid_track_id")
    result = await _post_provider(
        settings, "verify", {"merchant": settings.merchant, "trackId": track}
    )
    if result is None:
        return VerifyOutcome("UNKNOWN", reason="provider_unreachable")
    code = result.get("result")
    if code in {100, 201}:
        amount = result.get("amount")
        if amount is None:
            amount = await _inquiry_amount(settings, track)
        if amount != payment["amount"]:
            logger.error(
                "zibal amount mismatch payment=%s expected=%s reported=%s",
                payment["uid"],
                payment["amount"],
                amount,
            )
            return VerifyOutcome(
                "UNKNOWN", code=str(code), reason="amount_mismatch_or_missing"
            )
        reference = result.get("refNumber")
        return VerifyOutcome(
            "SUCCESS",
            code=str(code),
            ref_number=str(reference) if reference is not None else None,
        )
    provider_status = _provider_status(result)
    if code == 202 and provider_status in FAILED_PROVIDER_STATUSES:
        return VerifyOutcome(
            "FAILED",
            code=str(provider_status),
            reason=FAILED_PROVIDER_STATUSES[provider_status],
        )
    if code == 202 and provider_status == WAITING_PROVIDER_STATUS:
        return VerifyOutcome("WAITING", code=str(provider_status), reason="waiting")
    return VerifyOutcome(
        "UNKNOWN",
        code=str(provider_status if provider_status is not None else code),
        reason="unrecognized_provider_answer",
    )


def _as_aware(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_expired(payment: dict[str, Any], settings: Settings, now: datetime) -> bool:
    """True once the payment is older than the configured validity window."""
    created_at = _as_aware(payment.get("created_at"))
    if created_at is None:
        return False
    return now - created_at > timedelta(minutes=settings.payment_expiry_minutes)


def transition_entry(
    previous: str,
    new: str,
    *,
    source: str,
    outcome: VerifyOutcome | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Audit record appended to ``transitions`` for every status change."""
    return {
        "from": previous,
        "to": new,
        "reason": reason or (outcome.reason if outcome else None),
        "gateway_code": outcome.code if outcome else None,
        "source": source,
        "trace_id": get_trace_id(),
        "at": datetime.now(UTC),
    }


async def apply_outcome(
    store: PaymentStore,
    payment: dict[str, Any],
    outcome: VerifyOutcome,
    *,
    source: str,
    settings: Settings,
) -> dict[str, Any]:
    """
    Record what Zibal said, once, and return the stored payment.

    A success may replace a recorded failure (a late but genuine payment must
    never be lost); a failure never replaces a success.
    """
    now = datetime.now(UTC)
    uid = payment["uid"]
    previous = payment["status"]
    updated: dict[str, Any] | None = None
    if outcome.state == "SUCCESS":
        values: dict[str, Any] = {"status": "SUCCESS", "verified_at": now}
        if outcome.ref_number:
            values["ref_number"] = outcome.ref_number
        updated = await store.transition(
            uid,
            ["PENDING", "FAILED"],
            values,
            transition_entry(previous, "SUCCESS", source=source, outcome=outcome),
        )
    elif outcome.state == "FAILED":
        updated = await store.transition(
            uid,
            ["PENDING"],
            {
                "status": "FAILED",
                "failure_code": outcome.code,
                "failure_reason": outcome.reason,
            },
            transition_entry(previous, "FAILED", source=source, outcome=outcome),
        )
    elif outcome.state == "WAITING" and is_expired(payment, settings, now):
        updated = await store.transition(
            uid,
            ["PENDING"],
            {
                "status": "FAILED",
                "failure_code": "expired",
                "failure_reason": "expired",
            },
            transition_entry(
                previous, "FAILED", source=source, outcome=outcome, reason="expired"
            ),
        )
    if updated is not None:
        logger.info(
            "zibal payment transition payment=%s from=%s to=%s reason=%s "
            "gateway_code=%s source=%s",
            uid,
            previous,
            updated["status"],
            updated.get("failure_reason"),
            outcome.code,
            source,
        )
        return updated
    if outcome.state == "UNKNOWN":
        logger.warning(
            "zibal payment unresolved payment=%s reason=%s gateway_code=%s source=%s",
            uid,
            outcome.reason,
            outcome.code,
            source,
        )
    return await store.get(uid) or payment


async def reconcile_payment(
    store: PaymentStore, settings: Settings, payment: dict[str, Any]
) -> dict[str, Any]:
    """Ask Zibal for the real state of a payment whose callback never settled it."""
    status = payment["status"]
    if status in {"SUCCESS", "FAILED"}:
        return payment
    now = datetime.now(UTC)
    if status in {"CREATING", "CREATION_UNKNOWN"} or not payment.get("provider_id"):
        # Without a trackId the payer never reached a Zibal page: no money moved.
        if not is_expired(payment, settings, now):
            return payment
        updated = await store.transition(
            payment["uid"],
            ["CREATING", "CREATION_UNKNOWN"],
            {
                "status": "FAILED",
                "failure_code": "creation_failed",
                "failure_reason": "creation_failed",
            },
            transition_entry(
                status, "FAILED", source="reconciler", reason="creation_failed"
            ),
        )
        return updated or await store.get(payment["uid"]) or payment
    outcome = await verify_payment(payment, settings, str(payment["provider_id"]))
    return await apply_outcome(
        store, payment, outcome, source="reconciler", settings=settings
    )
