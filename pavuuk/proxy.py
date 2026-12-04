"""LLM reverse proxy (docs/architecture.md §5): the only holder of the upstream key.

Listens on a Unix socket that the sandbox's forwarder bridges to. Per request:
scoped token -> limits -> upstream with fallback along LLM_MODELS -> SSE passthrough -> usage row.

Scoped token: `v1.<b64url(json)>.<b64url(hmac-sha256)>` with claims {sid, user, exec, exp}.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Settings
from .store import Store

log = logging.getLogger("pavuuk.proxy")

WINDOWS = (("hour", 3600.0), ("day", 86400.0), ("week", 604800.0))
_DATA = re.compile(rb"^data: (.*)\r?\n?$", re.M)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class TokenMinter:
    """HMAC-signs short-lived execution tokens; the secret lives in memory only."""

    def __init__(self, secret: bytes | None = None) -> None:
        self._secret = secret or hashlib.sha256(os.urandom(32)).digest()

    def mint(self, *, sid: str, user: str, exec_id: str, ttl: float = 3600.0) -> str:
        claims = {"sid": sid, "user": user, "exec": exec_id, "exp": time.time() + ttl}
        body = _b64(json.dumps(claims, separators=(",", ":")).encode())
        return f"v1.{body}.{_b64(hmac.new(self._secret, body.encode(), hashlib.sha256).digest())}"

    def verify(self, token: str) -> dict[str, Any] | None:
        try:
            version, body, sig = token.split(".")
            if version != "v1":
                return None
            expected = hmac.new(self._secret, body.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _unb64(sig)):
                return None
            claims = json.loads(_unb64(body))
            if float(claims.get("exp", 0)) < time.time():
                return None
            return claims
        except Exception:  # noqa: BLE001
            return None


class Pricing:
    def __init__(self, settings: Settings) -> None:
        self.p_in = settings.price_in_per_m
        self.p_cached = settings.price_cached_in_per_m
        self.p_out = settings.price_out_per_m
        self.mult = dict(settings.model_price_multipliers)

    def cost_micro(self, model: str, prompt: int, completion: int, cached: int) -> int:
        mult = self.mult.get(model, 1.0)
        uncached = max(prompt - cached, 0)
        usd = (uncached * self.p_in + cached * self.p_cached + completion * self.p_out) / 1e6 * mult
        return int(round(usd * 1e6))


def _usage_fields(usage: dict[str, Any] | None, text_chars: int) -> dict[str, Any]:
    """Normalize an OpenAI-style usage object; estimate when the router gives none."""
    if usage:
        details = usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens")
        if cached is None:
            cached = usage.get("prompt_cache_hit_tokens") or 0
        return {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cached_tokens": int(cached or 0),
            "usage_source": "reported",
            "raw_json": json.dumps(usage, ensure_ascii=False)[:2000],
        }
    # Estimate: ~4 chars per token; the prompt size is unknown here.
    return {
        "prompt_tokens": 0,
        "completion_tokens": max(1, text_chars // 4),
        "cached_tokens": 0,
        "usage_source": "estimated",
        "raw_json": None,
    }


def _content_text(data: dict[str, Any]) -> str:
    try:
        return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    except Exception:  # noqa: BLE001
        return ""


def _usage_from_sse(buf: bytes) -> tuple[dict[str, Any] | None, int]:
    usage: dict[str, Any] | None = None
    text_chars = 0
    for m in _DATA.finditer(buf):
        raw = m.group(1).strip()
        if raw == b"[DONE]":
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if obj.get("usage"):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            delta = ch.get("delta") or {}
            text_chars += len(delta.get("content") or "")
            for tc in delta.get("tool_calls") or []:
                text_chars += len(((tc.get("function") or {}).get("arguments")) or "")
    return usage, text_chars


def _record(
    store: Store,
    pricing: Pricing,
    *,
    model: str,
    user: str,
    exec_id: str,
    sid: str | None,
    status: str,
    started: float,
    ttfb_ms: int | None,
    usage: dict[str, Any] | None,
    text_chars: int,
) -> None:
    fields = _usage_fields(usage, text_chars)
    prompt, completion, cached = (
        fields["prompt_tokens"],
        fields["completion_tokens"],
        fields["cached_tokens"],
    )
    store.record_usage(
        {
            "ts": started,
            "user": user,
            "sid": sid,
            "exec_id": exec_id,
            "model": model,
            "status": status,
            "latency_ms": int((time.time() - started) * 1000),
            "ttfb_ms": ttfb_ms,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cached_tokens": cached,
            "cost_micro": pricing.cost_micro(model, prompt, completion, cached),
            "usage_source": fields["usage_source"],
            "raw_json": fields["raw_json"],
        }
    )


def _err(status: int, typ: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(
        {"error": {"type": typ, "message": message, "code": status, **extra}}, status_code=status
    )


def _switchable(status: int) -> bool:
    """Statuses worth trying the next model for (before any byte reached the client)."""
    return status == 429 or status == 408 or status >= 500


def create_proxy_app(
    settings: Settings, store: Store, minter: TokenMinter, upstream: httpx.AsyncClient
) -> FastAPI:
    app = FastAPI(title="pavuuk-proxy", docs_url=None, openapi_url=None)
    pricing = Pricing(settings)
    models = list(settings.llm_models)
    limits = {
        "hour": settings.limit_usd_per_hour,
        "day": settings.limit_usd_per_day,
        "week": settings.limit_usd_per_week,
    }
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": m, "object": "model", "owned_by": "pavuuk-proxy"} for m in models],
        }

    async def _passthrough(
        r: httpx.Response,
        it: AsyncIterator[bytes],
        first: bytes,
        *,
        model: str,
        user: str,
        exec_id: str,
        sid: str | None,
        started: float,
        ttfb_ms: int,
    ) -> AsyncIterator[bytes]:
        buf = first
        status = "ok"
        try:
            yield first
            async for chunk in it:
                buf += chunk
                yield chunk
        except Exception:  # noqa: BLE001
            status = "aborted"
            raise
        finally:
            await r.aclose()
            usage, text_chars = _usage_from_sse(buf)
            _record(
                store,
                pricing,
                model=model,
                user=user,
                exec_id=exec_id,
                sid=sid,
                status=status,
                started=started,
                ttfb_ms=ttfb_ms,
                usage=usage,
                text_chars=text_chars,
            )

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        auth = request.headers.get("authorization", "")
        claims = minter.verify(auth[7:]) if auth.startswith("Bearer ") else None
        if not claims:
            return _err(401, "invalid_token", "bad or expired execution token")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _err(400, "bad_request", "body is not JSON")
        requested = str(body.get("model") or (models[0] if models else ""))
        if requested not in models:
            return _err(400, "model_not_found", f"model {requested!r} is not in LLM_MODELS")
        chain = models[models.index(requested) :]

        user, exec_id, sid = str(claims["user"]), str(claims["exec"]), claims.get("sid")
        is_stream = bool(body.get("stream"))
        now = time.time()

        # Limits: per-user windows (system calls exempt) and the per-run budget.
        if user != "system":
            for name, window in WINDOWS:
                used, oldest = store.user_cost_since(user, now - window)
                if used >= int(limits[name] * 1e6):
                    reset_at = (oldest + window) if oldest else now + window
                    return _err(
                        429,
                        "limit_reached",
                        f"Лимит за {name} исчерпан.",
                        window=name,
                        reset_at=reset_at,
                        limit_usd=limits[name],
                        used_usd=used / 1e6,
                    )
        calls, spent = store.exec_spend(exec_id)
        if exec_id and (
            calls >= settings.exec_max_calls or spent >= int(settings.exec_max_usd * 1e6)
        ):
            return _err(
                429,
                "execution_budget_exhausted",
                f"Run budget exhausted: {calls} calls, {spent / 1e6:.4f} USD",
                calls=calls,
                used_usd=spent / 1e6,
            )

        # Upstream with fallback along the chain: switch only before the first byte.
        started = time.time()
        last_err: tuple[int, str] | None = None
        for model in chain:
            payload = {**body, "model": model}
            t0 = time.time()
            if is_stream:
                req = upstream.build_request("POST", url, json=payload, headers=headers)
                try:
                    r = await upstream.send(req, stream=True)
                except httpx.TransportError as e:
                    log.warning("upstream %s: connect failed (%r), next in chain", model, e)
                    last_err = (502, repr(e)[:300])
                    continue
                if r.status_code >= 400:
                    text = (await r.aread()).decode("utf-8", "replace")[:500]
                    await r.aclose()
                    if _switchable(r.status_code):
                        log.warning(
                            "upstream %s -> %d, next in chain: %s", model, r.status_code, text[:120]
                        )
                        last_err = (r.status_code, text)
                        continue
                    return _err(r.status_code, "upstream_error", text)
                it = r.aiter_bytes()
                try:
                    first = await it.__anext__()
                except (httpx.TransportError, StopAsyncIteration) as e:
                    await r.aclose()
                    log.warning("upstream %s: no first byte (%r), next in chain", model, e)
                    last_err = (504, repr(e)[:300])
                    continue
                ttfb_ms = int((time.time() - t0) * 1000)
                return StreamingResponse(
                    _passthrough(
                        r,
                        it,
                        first,
                        model=model,
                        user=user,
                        exec_id=exec_id,
                        sid=sid,
                        started=started,
                        ttfb_ms=ttfb_ms,
                    ),
                    status_code=200,
                    media_type=r.headers.get("content-type", "text/event-stream"),
                )
            try:
                r = await upstream.post(url, json=payload, headers=headers)
            except httpx.TransportError as e:
                log.warning("upstream %s failed: %r, next in chain", model, e)
                last_err = (502, repr(e)[:300])
                continue
            if _switchable(r.status_code):
                log.warning("upstream %s -> %d, next in chain", model, r.status_code)
                last_err = (r.status_code, r.text[:300])
                continue
            if r.status_code >= 400:
                return _err(r.status_code, "upstream_error", r.text[:500])
            data = r.json()
            text = _content_text(data)
            _record(
                store,
                pricing,
                model=model,
                user=user,
                exec_id=exec_id,
                sid=sid,
                status="ok",
                started=started,
                ttfb_ms=int((time.time() - t0) * 1000),
                usage=data.get("usage"),
                text_chars=len(text),
            )
            return JSONResponse(data)

        status, detail = last_err or (502, "no model in chain")
        _record(
            store,
            pricing,
            model=requested,
            user=user,
            exec_id=exec_id,
            sid=sid,
            status=f"upstream_{status}",
            started=started,
            ttfb_ms=None,
            usage=None,
            text_chars=0,
        )
        return _err(502, "upstream_unavailable", f"no model answered: {detail}")

    return app


def make_upstream_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=10.0, read=settings.upstream_ttfb_timeout, write=60.0, pool=10.0
        ),
        transport=transport,
    )
