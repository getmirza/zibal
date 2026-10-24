import asyncio
import json
import sqlite3
from dataclasses import replace
from typing import Any

import httpx
from app.main import create_app
from app.payments import service
from app.payments.store import PaymentStore
from app.settings import settings
from fastapi.testclient import TestClient


class FakeStore:
    def __init__(self) -> None:
        self.payments: dict[str, dict[str, Any]] = {}

    async def initialize(self, legacy_path: str) -> None:
        del legacy_path

    async def get_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        return next(
            (p for p in self.payments.values() if p.get("idempotency_key") == key), None
        )

    async def get(self, uid: str) -> dict[str, Any] | None:
        return self.payments.get(uid)

    async def reserve(self, payment: dict[str, Any]) -> bool:
        if await self.get_by_idempotency_key(payment["idempotency_key"]):
            return False
        self.payments[payment["uid"]] = payment.copy()
        return True

    async def update(self, uid: str, values: dict[str, Any]) -> None:
        self.payments[uid].update(values)

    async def transition(
        self,
        uid: str,
        from_statuses: list[str],
        values: dict[str, Any],
        entry: dict[str, Any],
    ) -> dict[str, Any] | None:
        payment = self.payments.get(uid)
        if payment is None or payment["status"] not in from_statuses:
            return None
        payment.update(values)
        payment.setdefault("transitions", []).append(entry)
        return payment.copy()


class FakeClient:
    async def close(self) -> None:
        return None


class FakeCollection:
    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}

    async def create_index(self, field: str, **kwargs: Any) -> None:
        del field, kwargs

    async def update_one(
        self, selector: dict[str, Any], update: dict[str, Any], *, upsert: bool
    ) -> None:
        del upsert
        key_field, key = next(iter(selector.items()))
        if key_field == "_id":
            key_field = "migration_id"
        if key not in self.documents:
            self.documents[key] = update["$setOnInsert"] | {key_field: key}

    async def find_one(self, selector: dict[str, Any]) -> dict[str, Any] | None:
        key = next(iter(selector.values()))
        return self.documents.get(key)


def test_payment_contract_creates_once_and_checkout_redirects(monkeypatch) -> None:
    store = FakeStore()
    provider_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        if request.url.path.endswith("/request"):
            return httpx.Response(200, json={"result": 100, "trackId": 821})
        return httpx.Response(200, json={"result": 100, "amount": 12500})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(
        replace(
            settings, merchant="merchant-test", public_base_url="https://getmirza.ir"
        ),
        factory,
    )
    payload = {
        "amount": 12500,
        "callback_url": "https://shop.example/paid",
        "description": "top up",
    }
    headers = {"Idempotency-Key": "purchase-1:1"}
    with TestClient(app) as client:
        created = client.post("/api/zibal/v1/payments", headers=headers, json=payload)
        replay = client.post("/api/zibal/v1/payments", headers=headers, json=payload)
        uid = created.json()["uid"]
        start = client.get(
            f"/api/zibal/v1/payments/{uid}/start", follow_redirects=False
        )
        invalid_callback = client.get(
            f"/api/zibal/v1/payments/{uid}/callback?trackId=wrong",
            follow_redirects=False,
        )
        pending = client.get(f"/api/zibal/v1/payments/{uid}")
        callback = client.get(
            f"/api/zibal/v1/payments/{uid}/callback?trackId=821",
            follow_redirects=False,
        )
        status = client.get(f"/api/zibal/v1/payments/{uid}")

        assert created.status_code == 201
        assert replay.json()["uid"] == uid
        assert (
            sum(request.url.path.endswith("/request") for request in provider_requests)
            == 1
        )
        assert provider_requests[0].url == "https://gateway.zibal.ir/v1/request"
        assert json.loads(provider_requests[0].content)["amount"] == 12500
        assert start.status_code == 303
        assert start.headers["location"] == "https://gateway.zibal.ir/start/821"
        assert invalid_callback.status_code == 400
        assert pending.json()["status"] == "PENDING"
        assert callback.status_code == 303
        assert "success=true" in callback.headers["location"]
        assert status.json()["status"] == "SUCCESS"


def test_payment_contract_rejects_reused_idempotency_key() -> None:
    store = FakeStore()
    store.payments["payment-1"] = {
        "uid": "payment-1",
        "idempotency_key": "purchase-1:1",
        "amount": 100,
        "callback_url": "https://shop.example/paid",
        "status": "PENDING",
        "payment_url": "https://gateway.zibal.ir/start/821",
    }

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, merchant="merchant-test"), factory)
    with TestClient(app) as client:
        response = client.post(
            "/api/zibal/v1/payments",
            headers={"Idempotency-Key": "purchase-1:1"},
            json={"amount": 200, "callback_url": "https://shop.example/paid"},
        )

        assert response.status_code == 409


def test_ambiguous_provider_error_cannot_create_duplicate_payment(monkeypatch) -> None:
    store = FakeStore()
    provider_requests: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(502)

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, merchant="merchant-test"), factory)
    with TestClient(app) as client:
        first = client.post(
            "/api/zibal/v1/payments",
            headers={"Idempotency-Key": "uncertain-payment-1"},
            json={"amount": 12500, "callback_url": "https://shop.example/paid"},
        )
        retry = client.post(
            "/api/zibal/v1/payments",
            headers={"Idempotency-Key": "uncertain-payment-1"},
            json={"amount": 12500, "callback_url": "https://shop.example/paid"},
        )

    assert first.status_code == 502
    assert retry.status_code == 409
    assert len(provider_requests) == 1


def test_legacy_sqlite_payments_import_once_without_replacing_mongo_records(
    tmp_path,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE payments (id TEXT, provider_id TEXT, amount INTEGER, "
            "return_url TEXT, status TEXT, payment_url TEXT)"
        )
        database.executemany(
            "INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    "payment-1",
                    "821",
                    12500,
                    "https://shop.example/paid",
                    "PENDING",
                    "https://gateway.zibal.ir/start/821",
                ),
                (
                    "payment-2",
                    "822",
                    25000,
                    "https://shop.example/paid",
                    "PENDING",
                    "https://gateway.zibal.ir/start/822",
                ),
            ],
        )

    collection = FakeCollection()
    collection.documents["payment-1"] = {"uid": "payment-1", "status": "SUCCESS"}
    migrations = FakeCollection()
    store = PaymentStore(collection, migrations)
    asyncio.run(store.initialize(str(path)))
    asyncio.run(store.initialize(str(path)))

    assert collection.documents["payment-1"]["status"] == "SUCCESS"
    assert collection.documents["payment-2"]["provider_id"] == "822"
    assert migrations.documents["legacy-sqlite-import-v1"]["imported_count"] == 2
