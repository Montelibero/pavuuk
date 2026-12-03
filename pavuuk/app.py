"""FastAPI app: /health, /stats on localhost; the listener runs in the lifespan."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from . import __version__
from .config import Settings
from .dispatcher import Dispatcher
from .harness import EchoHarness, Harness
from .listener import listen_forever
from .montagora import MontagoraClient
from .runner import run_wake
from .store import Store

log = logging.getLogger("pavuuk")


def build_harness(name: str) -> Harness:
    if name == "echo":
        return EchoHarness()
    raise ValueError(f"unknown harness {name!r} (only 'echo' so far)")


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
    harness = build_harness(settings.harness)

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

            async def run_once(sid: str) -> str:
                return await run_wake(
                    sid, client=client, store=store, settings=settings, harness=harness
                )

            dispatcher = Dispatcher(run_once, max_concurrent=settings.max_concurrent_runs)
            listener = asyncio.create_task(
                listen_forever(client, dispatcher, settings), name="listener"
            )
            app.state.client, app.state.store, app.state.dispatcher = client, store, dispatcher
            log.info(
                "pavuuk %s up: account=%s host=%s harness=%s data=%s",
                __version__,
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
        store.close()

    app = FastAPI(title="pavuuk", version=__version__, lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "account": app.state.client.account}

    @app.get("/stats")
    async def stats() -> dict[str, Any]:
        d: Dispatcher = app.state.dispatcher
        return {
            "account": app.state.client.account,
            "logged_in": app.state.client.logged_in,
            "active_wakes": d.active,
            "runs": store.run_counts(),
            "recent_runs": store.recent_runs(),
        }

    return app


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    host, _, port = settings.listen_admin.rpartition(":")
    uvicorn.run(
        create_app(settings), host=host or "127.0.0.1", port=int(port or 18768), log_level="info"
    )


if __name__ == "__main__":
    main()
