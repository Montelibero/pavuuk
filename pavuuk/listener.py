"""Listener: long-poll the inbox forever; re-login on non-JSON; hand items to the dispatcher."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from .config import Settings
from .dispatcher import Dispatcher
from .montagora import ApiError, MontagoraClient, MontagoraError, NotJson

log = logging.getLogger("pavuuk.listener")


class ListenerState:
    """What /stats shows about the loop."""

    def __init__(self) -> None:
        self.polls = 0
        self.last_poll_at: float | None = None
        self.last_wake_at: float | None = None
        self.last_error: str | None = None
        self.relogins = 0
        self.inbox_wait: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "polls": self.polls,
            "last_poll_at": self.last_poll_at,
            "last_wake_at": self.last_wake_at,
            "last_error": self.last_error,
            "relogins": self.relogins,
            "inbox_wait": self.inbox_wait,
        }


async def listen_forever(
    client: MontagoraClient,
    dispatcher: Dispatcher,
    settings: Settings,
    state: ListenerState | None = None,
) -> None:
    state = state or ListenerState()
    state.inbox_wait = settings.inbox_wait
    if not client.logged_in:
        await client.login()
    while True:
        try:
            items = await client.inbox(wait=settings.inbox_wait)
            state.polls += 1
            state.last_poll_at = time.time()
            state.last_error = None
        except NotJson as e:
            log.warning("inbox: %s -> re-login", e)
            state.relogins += 1
            try:
                await client.login()
            except MontagoraError:
                log.exception("re-login failed; retry in 30s")
                state.last_error = "relogin failed"
                await asyncio.sleep(30)
            continue
        except ApiError as e:
            log.error("inbox API error: %s; retry in 60s", e)
            state.last_error = str(e)[:200]
            await asyncio.sleep(60)
            continue
        except httpx.HTTPError as e:
            log.warning("inbox transport error: %r; retry in 5s", e)
            state.last_error = repr(e)[:200]
            await asyncio.sleep(5)
            continue

        if not items:
            continue
        fresh = [it for it in items if isinstance(it, dict) and it.get("id")]
        busy = [it for it in fresh if dispatcher.in_progress(it["id"])]
        for it in fresh:
            if it in busy:
                dispatcher.poke(it["id"], it.get("last_id"))
            else:
                state.last_wake_at = time.time()
                log.info(
                    "wake: sid=%s from=%s unread=%s preview=%r",
                    str(it["id"])[:8],
                    it.get("from"),
                    it.get("unread"),
                    (it.get("preview") or "")[:60],
                )
                dispatcher.enqueue(it["id"])
        if len(busy) == len(fresh):
            # Unread items belong to running wakes (they ack when done); do not hot-loop.
            await asyncio.sleep(1.0)
