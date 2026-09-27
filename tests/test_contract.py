from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app import main

app = main.app


def test_health_is_live_but_unconfigured_gateway_is_not_ready(monkeypatch) -> None:
    monkeypatch.setattr("app.main.MERCHANT", "")
    client = TestClient(app)

    assert client.get("/api/zibal/v1/health").status_code == 200
    assert client.get("/api/zibal/v1/ready").status_code == 503


def test_unconfigured_gateway_rejects_payment_creation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.main.MERCHANT", "")
    monkeypatch.setattr("app.main.DB", str(tmp_path / "payments.sqlite3"))
    response = TestClient(app).post(
        "/api/zibal/v1/payments",
        json={"amount": 1000, "callback_url": "https://merchant.example/paid"},
    )

    assert response.status_code == 503
    assert not (tmp_path / "payments.sqlite3").exists()


def test_missing_payment_is_not_found(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.main.DB", str(tmp_path / "payments.sqlite3"))
    response = TestClient(app).get("/api/zibal/v1/payments/missing")

    assert response.status_code == 404


def test_payment_creation_and_callback_use_shop_contract(monkeypatch, tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/request"):
            return httpx.Response(200, json={"result": 100, "trackId": 821})
        return httpx.Response(200, json={"result": 100, "amount": 12500})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(main, "MERCHANT", "merchant-test")
    monkeypatch.setattr(main, "DB", str(tmp_path / "payments.sqlite3"))
    monkeypatch.setattr(main, "PUBLIC_BASE_URL", "https://getmirza.ir")
    monkeypatch.setattr(
        main.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(provider_response), **kwargs),
    )
    client = TestClient(app)

    created = client.post(
        "/api/zibal/v1/payments",
        json={"amount": 12500, "callback_url": "https://merchant.example/paid"},
    )
    uid = created.json()["uid"]
    callback = client.get(
        f"/api/zibal/v1/payments/{uid}/callback?trackId=821",
        follow_redirects=False,
    )

    assert created.status_code == 200
    assert callback.status_code == 303
    assert client.get(f"/api/zibal/v1/payments/{uid}").json()["status"] == "SUCCESS"
    assert requests[0].url == "https://gateway.zibal.ir/v1/request"
    assert "https://getmirza.ir/api/zibal/v1/payments/" in requests[0].read().decode()
