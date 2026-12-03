"""Listener: long-poll the inbox forever; re-login on non-JSON; hand items to the dispatcher."""

from __future__ import annotations

import asyncio
import logging

import httpx

from .config import Settings
from .dispatcher import Dispatcher
from .montagora import ApiError, MontagoraClient, MontagoraError, NotJson

log = logging.getLogger("pavuuk.listener")


async def listen_forever(
    client: MontagoraClient, dispatcher: Dispatcher, settings: Settings
) -> None:
    if not client.logged_in:
        await client.login()
    while True:
        try:
            items = await client.inbox(wait=settings.inbox_wait)
        except NotJson as e:
            log.warning("inbox: %s -> re-login", e)
            try:
                await client.login()
            except MontagoraError:
                log.exception("re-login failed; retry in 30s")
                await asyncio.sleep(30)
            continue
        except ApiError as e:
            log.error("inbox API error: %s; retry in 60s", e)
            await asyncio.sleep(60)
            continue
        except httpx.HTTPError as e:
            log.warning("inbox transport error: %r; retry in 5s", e)
            await asyncio.sleep(5)
            continue

        if not items:
            continue
        fresh = [it for it in items if isinstance(it, dict) and it.get("id")]
        busy = [it for it in fresh if dispatcher.in_progress(it["id"])]
        for it in fresh:
            if it not in busy:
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
