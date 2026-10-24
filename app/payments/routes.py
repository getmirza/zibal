from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pymongo.errors import PyMongoError

from app.payments.schemas import PaymentInput
from app.payments.service import (
    apply_outcome,
    configured,
    create_payment,
    payment_response,
    reconcile_payment,
    result_url,
    verify_payment,
)
from app.payments.store import PaymentStore
from app.settings import Settings

router = APIRouter()
API_PREFIX = "/api/zibal/v1"


def store(request: Request) -> PaymentStore:
    return request.app.state.payment_store


def configuration(request: Request) -> Settings:
    return request.app.state.settings


@router.get(f"{API_PREFIX}/health")
async def health() -> dict[str, str]:
    return {"status": "up", "provider": "zibal"}


@router.get(f"{API_PREFIX}/ready")
async def ready(request: Request) -> dict[str, str]:
    if not configured(configuration(request)) or not hasattr(
        request.app.state, "mongo_client"
    ):
        raise HTTPException(status_code=503, detail="provider not configured")
    try:
        await request.app.state.mongo_client.admin.command("ping")
    except PyMongoError as error:
        raise HTTPException(
            status_code=503, detail="payment storage unavailable"
        ) from error
    return {"status": "ready", "provider": "zibal"}


@router.post(f"{API_PREFIX}/payments", status_code=201)
async def create(
    payload: PaymentInput,
    request: Request,
    x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    settings = configuration(request)
    if not configured(settings):
        raise HTTPException(status_code=503, detail="provider not configured")
    idempotency_key = x_idempotency_key or payload.idempotency_key
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key is required")
    payment = await create_payment(store(request), settings, payload, idempotency_key)
    return payment_response(payment) | {"callback_url": payment["callback_url"]}


@router.get(f"{API_PREFIX}/payments/{{uid}}", response_model=None)
async def get_payment(uid: str, request: Request) -> dict[str, Any] | JSONResponse:
    payment = await store(request).get(uid)
    if payment is None:
        return JSONResponse({"detail": "payment not found"}, status_code=404)
    return payment_response(payment)


@router.get(f"{API_PREFIX}/payments/{{uid}}/start")
async def start_payment(uid: str, request: Request) -> RedirectResponse:
    payment = await store(request).get(uid)
    if payment is None:
        raise HTTPException(status_code=404, detail="payment not found")
    if payment["status"] != "PENDING" or not payment.get("payment_url"):
        raise HTTPException(status_code=409, detail="payment cannot be started")
    return RedirectResponse(payment["payment_url"], status_code=303)


@router.get(f"{API_PREFIX}/payments/{{uid}}/callback", response_model=None)
async def callback(uid: str, request: Request) -> RedirectResponse | JSONResponse:
    payment = await store(request).get(uid)
    if payment is None:
        return JSONResponse({"detail": "payment not found"}, status_code=404)
    if payment["status"] == "SUCCESS":
        return RedirectResponse(
            result_url(payment["callback_url"], uid, True), status_code=303
        )
    track_id = request.query_params.get("trackId", "")
    if track_id != str(payment["provider_id"]):
        return JSONResponse({"detail": "invalid payment callback"}, status_code=400)
    settings = configuration(request)
    # The callback's own ``success``/``status`` parameters are not trusted:
    # anyone can call this URL. Zibal's verify answer decides the outcome.
    outcome = await verify_payment(payment, settings, track_id)
    payment = await apply_outcome(
        store(request), payment, outcome, source="callback", settings=settings
    )
    # Every outcome returns the payer to Shop, which shows the purchase state.
    # A payment still unresolved stays PENDING and is settled by the reconciler.
    return RedirectResponse(
        result_url(payment["callback_url"], uid, payment["status"] == "SUCCESS"),
        status_code=303,
    )


@router.post(f"{API_PREFIX}/payments/{{uid}}/reconcile", response_model=None)
async def reconcile(uid: str, request: Request) -> dict[str, Any] | JSONResponse:
    """
    Ask Zibal for the real state of an open payment and record it.

    Internal only: Traefik routes just ``start`` and ``callback`` publicly.
    Shop's payment reconciler calls this for payments whose payer never
    returned. Safe to call repeatedly and concurrently with the callback.
    """
    payment = await store(request).get(uid)
    if payment is None:
        return JSONResponse({"detail": "payment not found"}, status_code=404)
    payment = await reconcile_payment(store(request), configuration(request), payment)
    return payment_response(payment)
