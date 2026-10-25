"""Failure recording, reconciliation and expiry for Zibal payments."""

import asyncio
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_contract import FakeClient, FakeStore

from app.main import create_app
from app.payments import service
from app.payments.store import PaymentStore
from app.settings import settings

Handler = Callable[[httpx.Request], httpx.Response]


def _payment(
    uid: str = "pay-1",
    *,
    status: str = "PENDING",
    age_minutes: int = 5,
    provider_id: str | None = "821",
) -> dict[str, Any]:
    created = datetime.now(UTC) - timedelta(minutes=age_minutes)
    return {
        "uid": uid,
        "idempotency_key": f"{uid}:1",
        "provider_id": provider_id,
        "amount": 12500,
        "callback_url": "https://shop.example/paid",
        "description": "Mirza",
        "phone": None,
        "status": status,
        "payment_url": "https://gateway.zibal.ir/start/821",
        "created_at": created,
        "updated_at": created,
    }


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Mock Zibal. Set ``state["handler"]``; every request is recorded."""
    state: dict[str, Any] = {"requests": [], "handler": None}
    real_async_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return state["handler"](request)

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )
    return state


def _client(store: FakeStore) -> TestClient:
    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(
        replace(
            settings,
            merchant="merchant-test",
            public_base_url="https://getmirza.ir",
            payment_expiry_minutes=60,
        ),
        factory,
    )
    return TestClient(app)


def _verify(answer: dict[str, Any], inquiry: dict[str, Any] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/inquiry"):
            return httpx.Response(200, json=inquiry or {"result": 203})
        return httpx.Response(200, json=answer)

    return handler


def test_cancelled_callback_records_failed_with_reason(provider: dict) -> None:
    """Regression: a cancelled payment used to answer 202 "verifying" forever."""
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 202, "status": 3})
    with _client(store) as client:
        response = client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821&success=0&status=3",
            follow_redirects=False,
        )
        status = client.get("/api/zibal/v1/payments/pay-1").json()

    assert response.status_code == 303
    assert "success=false" in response.headers["location"]
    assert status["status"] == "FAILED"
    assert status["failure_reason"] == "cancelled_by_user"
    assert status["failure_code"] == "3"
    entry = store.payments["pay-1"]["transitions"][-1]
    assert entry["from"] == "PENDING"
    assert entry["to"] == "FAILED"
    assert entry["source"] == "callback"
    assert entry["gateway_code"] == "3"


@pytest.mark.parametrize("provider_status", [4, 5, 6, 11, 12, 18])
def test_card_failures_are_failed(provider: dict, provider_status: int) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 202, "status": provider_status})
    with _client(store) as client:
        client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821", follow_redirects=False
        )
    assert store.payments["pay-1"]["status"] == "FAILED"


def test_success_param_in_callback_is_not_trusted(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 202, "status": -1})
    with _client(store) as client:
        response = client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821&success=1&status=2",
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert "success=false" in response.headers["location"]
    assert store.payments["pay-1"]["status"] == "PENDING"


def test_unreachable_provider_leaves_payment_pending(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    provider["handler"] = timeout
    with _client(store) as client:
        callback = client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821", follow_redirects=False
        )
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()

    assert callback.status_code == 303
    assert reconciled["status"] == "PENDING"
    assert "transitions" not in store.payments["pay-1"]


def test_provider_5xx_leaves_payment_pending(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(age_minutes=600)
    provider["handler"] = lambda request: httpx.Response(503)
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_reconcile_verifies_a_paid_payment_whose_payer_left(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 100, "amount": 12500, "refNumber": 77})
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()

    assert reconciled["status"] == "SUCCESS"
    assert reconciled["ref_number"] == "77"
    body = json.loads(provider["requests"][0].content)
    assert body == {"merchant": "merchant-test", "trackId": 821}
    assert store.payments["pay-1"]["transitions"][-1]["source"] == "reconciler"


def test_already_verified_uses_inquiry_amount(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify(
        {"result": 201}, inquiry={"result": 100, "amount": 12500, "status": 1}
    )
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "SUCCESS"


def test_amount_mismatch_is_never_success(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 100, "amount": 1000})
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
        callback = client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821", follow_redirects=False
        )
    assert reconciled["status"] == "PENDING"
    assert "success=false" in callback.headers["location"]


def test_already_verified_without_any_amount_stays_pending(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = _verify({"result": 201})
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_waiting_payment_is_left_alone_inside_the_window(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(age_minutes=20)
    provider["handler"] = _verify({"result": 202, "status": -1})
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_waiting_payment_expires_after_the_window(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(age_minutes=61)
    provider["handler"] = _verify({"result": 202, "status": -1})
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "FAILED"
    assert reconciled["failure_reason"] == "expired"


@pytest.mark.parametrize(
    "answer", [{"result": 203}, {"result": 102}, {"result": 202, "status": -2}]
)
def test_unrecognized_answers_never_fail_an_old_payment(
    provider: dict, answer: dict
) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(age_minutes=6000)
    provider["handler"] = _verify(answer)
    with _client(store) as client:
        reconciled = client.post("/api/zibal/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_creation_unknown_without_track_id_expires(provider: dict) -> None:
    store = FakeStore()
    store.payments["old"] = _payment(
        "old", status="CREATION_UNKNOWN", provider_id=None, age_minutes=120
    )
    store.payments["new"] = _payment(
        "new", status="CREATION_UNKNOWN", provider_id=None, age_minutes=5
    )
    provider["handler"] = lambda request: pytest.fail("Zibal must not be called")
    with _client(store) as client:
        old = client.post("/api/zibal/v1/payments/old/reconcile").json()
        new = client.post("/api/zibal/v1/payments/new/reconcile").json()
    assert old["status"] == "FAILED"
    assert old["failure_reason"] == "creation_failed"
    assert new["status"] == "CREATION_UNKNOWN"


def test_settled_payments_are_not_sent_to_zibal(provider: dict) -> None:
    store = FakeStore()
    store.payments["ok"] = _payment("ok", status="SUCCESS")
    store.payments["ko"] = _payment("ko", status="FAILED")
    provider["handler"] = lambda request: pytest.fail("Zibal must not be called")
    with _client(store) as client:
        assert client.post("/api/zibal/v1/payments/ok/reconcile").json()["status"] == (
            "SUCCESS"
        )
        assert client.post("/api/zibal/v1/payments/ko/reconcile").json()["status"] == (
            "FAILED"
        )


def test_late_genuine_payment_replaces_a_recorded_failure(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(status="FAILED")
    provider["handler"] = _verify({"result": 100, "amount": 12500})
    with _client(store) as client:
        response = client.get(
            "/api/zibal/v1/payments/pay-1/callback?trackId=821", follow_redirects=False
        )
    assert "success=true" in response.headers["location"]
    assert store.payments["pay-1"]["status"] == "SUCCESS"
    assert store.payments["pay-1"]["transitions"][-1]["from"] == "FAILED"


def test_failure_never_replaces_success() -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(status="SUCCESS")
    outcome = service.VerifyOutcome("FAILED", code="3", reason="cancelled_by_user")
    result = asyncio.run(
        service.apply_outcome(
            store,
            store.payments["pay-1"] | {"status": "PENDING"},
            outcome,
            source="callback",
            settings=replace(settings, merchant="m"),
        )
    )
    assert result["status"] == "SUCCESS"


def test_reconcile_unknown_payment_is_404(provider: dict) -> None:
    with _client(FakeStore()) as client:
        assert client.post("/api/zibal/v1/payments/nope/reconcile").status_code == 404


MONGO_TEST_URI = os.getenv("MONGO_TEST_URI")


@pytest.mark.skipif(not MONGO_TEST_URI, reason="needs a throwaway MongoDB")
def test_concurrent_transitions_on_real_mongo_apply_once() -> None:
    from pymongo import AsyncMongoClient

    async def scenario() -> tuple[list[Any], dict[str, Any]]:
        client = AsyncMongoClient(MONGO_TEST_URI)
        database = client[f"zibal_test_{uuid.uuid4().hex[:8]}"]
        store = PaymentStore(database["payments"], database["migrations"])
        await store.initialize("/nonexistent")
        await store.reserve(_payment())
        entry = service.transition_entry("PENDING", "SUCCESS", source="test")
        results = await asyncio.gather(
            *[
                store.transition("pay-1", ["PENDING"], {"status": "SUCCESS"}, entry)
                for _ in range(10)
            ]
        )
        stored = await store.get("pay-1")
        await client.drop_database(database.name)
        await client.close()
        return results, stored

    results, stored = asyncio.run(scenario())
    assert sum(result is not None for result in results) == 1
    assert stored["status"] == "SUCCESS"
    assert len(stored["transitions"]) == 1
