"""Proxy against the mock upstream (ASGI transport, no network)."""

from __future__ import annotations

import httpx
import pytest

from pavuuk.config import Settings
from pavuuk.proxy import TokenMinter, create_proxy_app, make_upstream_client
from pavuuk.store import Store
from scripts import mock_upstream as mock
from tests._async import run_async

MODELS = ("mock-a", "mock-b", "mock-c")


def make(tmp_path, **over) -> Settings:
    base = dict(
        montagora_host="https://aination.test",
        stellar_secret="S",
        data_dir=tmp_path,
        llm_base_url="http://mock.test/v1",
        llm_api_key="REAL-KEY",
        llm_models=MODELS,
        limit_usd_per_hour=10.0,
        limit_usd_per_day=100.0,
        limit_usd_per_week=500.0,
        exec_max_calls=3,
        exec_max_usd=3.0,
    )
    base.update(over)
    return Settings(**base)


class Proxy:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings, self.store = settings, store
        self.minter = TokenMinter(b"k" * 32)
        self.upstream = make_upstream_client(settings, transport=httpx.ASGITransport(app=mock.app))
        self.app = create_proxy_app(settings, store, self.minter, self.upstream)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://proxy.test"
        )

    def token(self, user="GUSER", exec_id="e1", sid="s1") -> str:
        return self.minter.mint(sid=sid, user=user, exec_id=exec_id)

    def headers(self, **kw) -> dict:
        return {"Authorization": f"Bearer {self.token(**kw)}"}


@pytest.fixture
def store(tmp_path) -> Store:
    return Store(tmp_path / "db.sqlite")


@pytest.fixture
def proxy(tmp_path, store):
    mock.STATE.calls.clear()
    mock.STATE.behavior.clear()
    mock.STATE.tool_issued.clear()
    return Proxy(make(tmp_path), store)


def body(model="mock-a", **kw) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "привет"}], **kw}


@run_async
async def test_requires_valid_token(proxy):
    r = await proxy.http.post("/v1/chat/completions", json=body())
    assert r.status_code == 401
    r = await proxy.http.post(
        "/v1/chat/completions", json=body(), headers={"Authorization": "Bearer v1.x.y"}
    )
    assert r.status_code == 401


@run_async
async def test_non_stream_records_usage_and_cost(proxy):
    r = await proxy.http.post("/v1/chat/completions", json=body(), headers=proxy.headers())
    assert r.status_code == 200 and r.json()["model"] == "mock-a"
    # the real key reached the upstream, never the client response
    assert mock.STATE.calls[-1]["auth"] == "Bearer REAL-"
    rows = proxy.store.usage_totals("GUSER")
    assert rows[0]["calls"] == 1 and rows[0]["cost_micro"] > 0 and rows[0]["cached_tokens"] >= 0
    assert "usage" in r.json()


@run_async
async def test_stream_passthrough_and_usage_from_final_chunk(proxy):
    r = await proxy.http.post(
        "/v1/chat/completions", json=body(stream=True), headers=proxy.headers()
    )
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    raw = r.text
    assert raw.count("data: ") >= 4 and "mock-a" in raw and "data: [DONE]" in raw
    rows = proxy.store.usage_totals("GUSER")
    assert rows[0]["calls"] == 1


@run_async
async def test_fallback_on_500_then_429_then_ok(proxy):
    mock.STATE.behavior["mock-a"] = {"status": 500, "times": 5}
    mock.STATE.behavior["mock-b"] = {"status": 429, "times": 5}
    r = await proxy.http.post("/v1/chat/completions", json=body("mock-a"), headers=proxy.headers())
    assert r.status_code == 200 and r.json()["model"] == "mock-c"
    assert [c["model"] for c in mock.STATE.calls] == ["mock-a", "mock-b", "mock-c"]
    rows = {(x["model"], x["status"]) for x in proxy.store.usage_totals()}
    assert ("mock-c", "ok") in rows


@run_async
async def test_fallback_exhausted_is_502(proxy):
    for m in MODELS:
        mock.STATE.behavior[m] = {"status": 500, "times": 5}
    r = await proxy.http.post("/v1/chat/completions", json=body("mock-a"), headers=proxy.headers())
    assert r.status_code == 502 and r.json()["error"]["type"] == "upstream_unavailable"


@run_async
async def test_client_4xx_is_not_retried_on_next_model(proxy):
    class Teapot:
        async def __call__(self, scope, receive, send):  # ASGI app returning 400 once
            await send(
                {
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {"type": "http.response.body", "body": b'{"error":{"message":"bad tool schema"}}'}
            )

    proxy.upstream = make_upstream_client(
        proxy.settings, transport=httpx.ASGITransport(app=Teapot())
    )
    proxy.app = create_proxy_app(proxy.settings, proxy.store, proxy.minter, proxy.upstream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy.app), base_url="http://proxy.test"
    ) as c:
        r = await c.post("/v1/chat/completions", json=body("mock-a"), headers=proxy.headers())
    assert r.status_code == 400 and "bad tool schema" in r.text


@run_async
async def test_unknown_model_is_rejected(proxy):
    r = await proxy.http.post(
        "/v1/chat/completions", json=body("gpt-nope"), headers=proxy.headers()
    )
    assert r.status_code == 400 and r.json()["error"]["type"] == "model_not_found"


@run_async
async def test_user_limit_429_with_reset_at(proxy):
    proxy.store.record_usage(
        {
            "ts": __import__("time").time(),
            "user": "GUSER",
            "model": "mock-a",
            "status": "ok",
            "cost_micro": 10_000_000,
        }
    )  # 10 USD spent this hour
    r = await proxy.http.post("/v1/chat/completions", json=body(), headers=proxy.headers())
    assert r.status_code == 429
    err = r.json()["error"]
    assert err["type"] == "limit_reached" and err["window"] == "hour" and err["reset_at"] > 0
    # system calls are exempt from user limits
    r = await proxy.http.post(
        "/v1/chat/completions", json=body(), headers=proxy.headers(user="system", exec_id="sys-1")
    )
    assert r.status_code == 200


@run_async
async def test_exec_budget_calls(proxy):
    h = proxy.headers(exec_id="e-budget")
    for _ in range(3):  # exec_max_calls=3
        assert (
            await proxy.http.post("/v1/chat/completions", json=body(), headers=h)
        ).status_code == 200
    r = await proxy.http.post("/v1/chat/completions", json=body(), headers=h)
    assert r.status_code == 429 and r.json()["error"]["type"] == "execution_budget_exhausted"


@run_async
async def test_pricing_flash_and_multiplier(tmp_path):
    from pavuuk.proxy import Pricing

    s = make(tmp_path, model_price_multipliers=(("mock-x", 10.0),))
    p = Pricing(s)
    # 1M uncached prompt + 1M cached + 1M completion = 1 + 0.1 + 5 = 6.1 USD
    assert p.cost_micro("mock-a", 2_000_000, 1_000_000, 1_000_000) == 6_100_000
    assert p.cost_micro("mock-x", 2_000_000, 1_000_000, 1_000_000) == 61_000_000
