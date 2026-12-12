"""FastAPI app: /health and /stats on localhost, the LLM proxy on a Unix socket,
the listener in the lifespan."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from . import build_info
from .admin import build_stats, render_html
from .config import Settings
from .dispatcher import Dispatcher
from .egress import EgressProxy
from .freehand import FreehandHarness
from .harness import EchoHarness, Harness
from .listener import ListenerState, listen_forever
from .llm import MaintenanceLLM
from .montagora import MontagoraClient
from .notes import NoteExtractor
from .proxy import TokenMinter, create_proxy_app, make_upstream_client
from .runner import run_wake
from .store import Store

log = logging.getLogger("pavuuk")


def build_harness(
    settings: Settings, minter: TokenMinter, uds: Path | None, uds_net: Path | None
) -> Harness:
    if settings.harness == "echo":
        return EchoHarness()
    if settings.harness == "freehand":
        if not (settings.llm_base_url and settings.llm_api_key and settings.llm_models and uds):
            raise RuntimeError(
                "freehand needs LLM_BASE_URL, LLM_API_KEY, LLM_MODELS and PROXY_UDS in .env"
            )
        return FreehandHarness(settings, minter, uds_host=uds, uds_net=uds_net)
    raise ValueError(f"unknown harness {settings.harness!r} (echo | freehand)")


async def _serve_proxy(app: Any, uds: Path) -> tuple[asyncio.Task[None], Any]:
    if uds.exists():
        uds.unlink()
    uds.parent.mkdir(parents=True, exist_ok=True)
    cfg = uvicorn.Config(app, uds=str(uds), log_level="warning", lifespan="off", access_log=False)
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve(), name="proxy-server")
    for _ in range(100):  # wait for the socket
        if uds.exists():
            break
        await asyncio.sleep(0.05)
    os.chmod(uds, 0o660)
    return task, server


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if not settings.stellar_secret:
        raise RuntimeError("STELLAR_SECRET is missing (.env)")

    store = Store(settings.db_path)
    minter = TokenMinter()
    uds = Path(settings.proxy_uds) if settings.proxy_uds else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(timeout=30.0) as http:
            client = MontagoraClient(
                settings.montagora_host,
                settings.stellar_secret,
                http,
                inbox_timeout=settings.inbox_timeout,
                turn_retries=settings.turn_retries,
            )
            proxy_task = proxy_server = None
            upstream = None
            if uds:  # the proxy first: the harness needs its socket
                upstream = make_upstream_client(settings)
                proxy_app = create_proxy_app(settings, store, minter, upstream)
                proxy_task, proxy_server = await _serve_proxy(proxy_app, uds)
                log.info(
                    "llm proxy on %s -> %s (models: %s)",
                    uds,
                    settings.llm_base_url,
                    settings.llm_models,
                )
            egress = None
            uds_net = settings.egress_uds
            if uds_net is not None:  # internet for the sandbox, internal ranges denied
                egress = EgressProxy(uds_net)
                await egress.serve()
            harness = build_harness(settings, minter, uds, uds_net)
            notes = None
            if uds is not None:  # maintenance completions go through the proxy (system token)
                notes = NoteExtractor(
                    settings, store, MaintenanceLLM(settings, minter, uds).complete
                )

            async def run_once(sid: str, resumed: bool = False) -> Any:
                return await run_wake(
                    sid,
                    client=client,
                    store=store,
                    settings=settings,
                    harness=harness,
                    notes=notes,
                    resumed=resumed,
                )

            dispatcher = Dispatcher(run_once, max_concurrent=settings.max_concurrent_runs)
            state = ListenerState()
            listener = asyncio.create_task(
                listen_forever(client, dispatcher, settings, state), name="listener"
            )
            app.state.client, app.state.store, app.state.dispatcher = client, store, dispatcher
            app.state.egress = egress
            app.state.listener = state
            app.state.started_at = time.time()
            b = build_info()
            log.info(
                "pavuuk %s (%s, %s) up: account=%s host=%s harness=%s data=%s",
                b["version"],
                b["commit"][:12],
                b["date"],
                client.account,
                settings.montagora_host,
                harness.name,
                settings.data_dir,
            )
            try:
                yield
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
                await dispatcher.drain()
                if notes is not None:
                    await notes.drain()
                if proxy_server is not None:
                    proxy_server.should_exit = True
                if proxy_task is not None:
                    await asyncio.gather(proxy_task, return_exceptions=True)
                if egress is not None:
                    await egress.stop()
                if upstream is not None:
                    await upstream.aclose()
        store.close()

    app = FastAPI(title="pavuuk", version=build_info()["version"], lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "build": build_info(),
            "account": app.state.client.account,
            "harness": settings.harness,
            "proxy": str(uds) if uds else None,
            "egress": settings.egress_uds is not None,
        }

    def _stats(user: str | None, hours: float | None) -> dict[str, Any]:
        d: Dispatcher = app.state.dispatcher
        eg: EgressProxy | None = getattr(app.state, "egress", None)
        li: ListenerState = app.state.listener
        return build_stats(
            store,
            settings,
            account=app.state.client.account,
            logged_in=app.state.client.logged_in,
            harness=settings.harness,
            active_wakes=d.active,
            listener=li.as_dict(),
            egress=eg.counters.as_dict() if eg else None,
            started_at=app.state.started_at,
            build=build_info(),
            user=user,
            hours=hours,
        )

    @app.get("/", response_class=HTMLResponse)
    async def admin() -> str:
        return render_html(_stats(None, None))

    @app.get("/stats")
    async def stats(user: str | None = None, hours: float | None = None) -> dict[str, Any]:
        return _stats(user, hours)

    return app


def main() -> None:
    settings = Settings.from_env()
    host, _, port = settings.listen_admin.rpartition(":")
    uvicorn.run(
        create_app(settings), host=host or "127.0.0.1", port=int(port or 18768), log_level="info"
    )


if __name__ == "__main__":
    main()
