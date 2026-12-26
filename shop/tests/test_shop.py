from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from shop import settings
from shop.orders import apply_promotion
from shop.provider import app as provider_app
from shop.telemetry import instrument

TOKEN = {"x-chaos-token": settings.CHAOS_TOKEN}


def requests_count(route: str, status: str) -> float:
    value = REGISTRY.get_sample_value("http_requests_total", {"method": "GET", "route": route, "status": status})
    return value or 0.0


def test_promotion_takes_the_discount():
    assert apply_promotion(Decimal("100.00"), "welcome10") == Decimal("90.00")
    assert apply_promotion(Decimal("19.99"), "SPRING5") == Decimal("18.99")


def test_chaos_switches_need_the_token():
    client = TestClient(provider_app)
    assert client.get("/__chaos").status_code == 403
    assert client.put("/__chaos", json={"extra_latency_ms": 5}, headers={"x-chaos-token": "wrong"}).status_code == 403


def test_chaos_switches_set_and_reset():
    client = TestClient(provider_app)
    unknown = client.put("/__chaos", json={"no_such_switch": 1}, headers=TOKEN)
    assert unknown.status_code == 400
    # One test process imports every service, so other services' switches show up here too.
    assert client.put("/__chaos", json={"extra_latency_ms": 5}, headers=TOKEN).json()["extra_latency_ms"] == 5
    reset = client.delete("/__chaos", headers=TOKEN).json()
    assert reset["extra_latency_ms"] == 0 and reset["error_rate"] == 0.0


def test_chaos_requests_leave_no_metrics():
    client = TestClient(provider_app)
    client.get("/__chaos", headers=TOKEN)
    assert requests_count("/__chaos", "200") == 0


def test_unhandled_error_becomes_a_counted_500():
    app = FastAPI()
    instrument(app)

    @app.get("/boom/{item}")
    async def boom(item: str):
        raise KeyError(item)

    before = requests_count("/boom/{item}", "500")
    response = TestClient(app).get("/boom/abc")
    assert response.status_code == 500
    assert response.json() == {"error": "internal server error"}
    assert requests_count("/boom/{item}", "500") == before + 1


def test_a_request_past_the_deadline_is_cancelled_and_answered_with_504(monkeypatch):
    """Abandoned work must not pile up: after an outage it kept the gateway saturated for hours."""
    import asyncio

    monkeypatch.setattr(settings, "REQUEST_DEADLINE_S", 0.2)
    app = FastAPI()
    instrument(app)
    cancelled = []

    @app.get("/stuck")
    async def stuck():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    before = requests_count("/stuck", "504")
    response = TestClient(app).get("/stuck")
    assert response.status_code == 504
    assert cancelled == [True]
    assert requests_count("/stuck", "504") == before + 1


class _FakeConn:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeEngine:
    def __init__(self, on_connect=None) -> None:
        self.on_connect = on_connect
        self.handed_out: list[_FakeConn] = []

    def connect(self) -> _FakeConn:
        if self.on_connect:
            self.on_connect()
        conn = _FakeConn()
        self.handed_out.append(conn)
        return conn


def test_leaked_connections_are_released_on_reset():
    from shop.db import Leak

    state = {"on": True}
    engine = _FakeEngine()
    leak = Leak(lambda: engine, lambda: state["on"])
    leak.one()
    leak.one()
    assert len(leak) == 2
    state["on"] = False
    leak.release()
    assert len(leak) == 0
    assert all(c.closed for c in engine.handed_out)


def test_a_request_waiting_for_the_pool_during_reset_does_not_leak_again():
    # The request saw the fault on, then waited in connect() while the reset ran. The
    # connection it finally gets must go back to the pool, not into the leak.
    from shop.db import Leak

    state = {"on": True}
    leak = None

    def reset_while_waiting() -> None:
        state["on"] = False
        leak.release()

    engine = _FakeEngine(on_connect=reset_while_waiting)
    leak = Leak(lambda: engine, lambda: state["on"])
    leak.one()
    assert len(leak) == 0
    assert engine.handed_out[0].closed


def test_payments_1_1_0_sends_a_currency_the_bank_rejects(monkeypatch):
    from shop import payments

    monkeypatch.setattr(settings, "APP_VERSION", "1.0.0")
    assert payments.currency() == "USD"
    monkeypatch.setattr(settings, "APP_VERSION", "1.1.0")
    assert payments.currency() == "usd"
    client = TestClient(provider_app)
    body = {"reference": "ord_1", "amount": 10.0, "currency": "usd"}
    rejected = client.post("/v1/authorize", json=body)
    assert rejected.status_code == 400 and "unsupported currency" in rejected.text
    assert client.post("/v1/authorize", json={**body, "currency": "USD"}).status_code == 200


def test_provider_error_rate_switch_fails_authorizations():
    client = TestClient(provider_app)
    body = {"reference": "ord_1", "amount": 10.0, "currency": "USD"}
    try:
        assert client.put("/__chaos", json={"error_rate": 1.0}, headers=TOKEN).status_code == 200
        assert client.post("/v1/authorize", json=body).status_code == 503
    finally:
        client.delete("/__chaos", headers=TOKEN)
    assert client.post("/v1/authorize", json=body).status_code == 200
