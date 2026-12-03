"""Dispatcher: at most one wake per topic at a time, at most N topics in parallel."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger("pavuuk.dispatcher")


class Dispatcher:
    def __init__(
        self, run_once: Callable[[str], Awaitable[Any]], *, max_concurrent: int = 2
    ) -> None:
        self._run_once = run_once
        self._sem = asyncio.Semaphore(max_concurrent)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._pending: set[str] = set()

    def in_progress(self, sid: str) -> bool:
        return sid in self._tasks

    @property
    def active(self) -> int:
        return len(self._tasks)

    def enqueue(self, sid: str) -> None:
        if sid in self._tasks:
            # A wake is already running for this topic; re-run afterwards
            # to catch what arrived meanwhile.
            self._pending.add(sid)
            return
        self._tasks[sid] = asyncio.create_task(self._worker(sid), name=f"wake-{sid[:8]}")

    async def _worker(self, sid: str) -> None:
        try:
            async with self._sem:
                await self._run_once(sid)
        except Exception:  # noqa: BLE001
            log.exception("wake failed: sid=%s", sid)
        finally:
            self._tasks.pop(sid, None)
            if sid in self._pending:
                self._pending.discard(sid)
                self.enqueue(sid)

    async def drain(self) -> None:
        self._pending.clear()
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
