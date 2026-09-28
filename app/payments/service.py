import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from fastapi import HTTPException

from app.payments.schemas import PaymentInput
from app.payments.store import PaymentStore
from app.settings import Settings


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


async def verify_payment(
    payment: dict[str, Any], settings: Settings, track_id: str
) -> bool | None:
    if not configured(settings):
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{settings.provider_base_url}/verify",
                json={"merchant": settings.merchant, "trackId": int(track_id)},
            )
            response.raise_for_status()
            result = response.json()
    except (ValueError, httpx.HTTPError):
        return None
    if result.get("result") != 100:
        return None
    if result.get("amount", payment["amount"]) != payment["amount"]:
        return None
    return True
