"""Dispatcher: at most one wake per topic at a time, at most N topics in parallel."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("pavuuk.dispatcher")


@dataclass(frozen=True)
class Postpone:
    """Returned by a wake instead of a status: run it again in `seconds`, as a resumed one —
    or earlier and anew, once the topic gets an event newer than `seen` (a human may call)."""

    seconds: float
    seen: int = 0  # the newest event id the wake has read


class Dispatcher:
    def __init__(
        self, run_once: Callable[[str, bool], Awaitable[Any]], *, max_concurrent: int = 2
    ) -> None:
        self._run_once = run_once
        self._sem = asyncio.Semaphore(max_concurrent)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._pending: set[str] = set()
        # postponed wakes: asleep, holding no run slot; sid -> (newest event read, "news" flag)
        self._waiting: dict[str, tuple[int, asyncio.Event]] = {}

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

    def poke(self, sid: str, last_id: Any) -> None:
        """The inbox shows this topic at event `last_id`: a postponed wake that has not read
        that far stops waiting and looks at the topic anew (a human does not wait out the pause)."""
        waiting = self._waiting.get(sid)
        if waiting and isinstance(last_id, int) and last_id > waiting[0]:
            waiting[1].set()

    async def _worker(self, sid: str) -> None:
        try:
            async with self._sem:
                result = await self._run_once(sid, False)
            while isinstance(result, Postpone):
                # The topic stays in progress (the listener does not start a second wake),
                # but the run slot is free for other topics while we wait.
                news = asyncio.Event()
                self._waiting[sid] = (result.seen, news)
                try:
                    async with asyncio.timeout(result.seconds):
                        await news.wait()
                except TimeoutError:
                    pass
                finally:
                    self._waiting.pop(sid, None)
                async with self._sem:
                    # time is up -> the answer is due (resumed); news -> decide again
                    result = await self._run_once(sid, not news.is_set())
        except Exception:  # noqa: BLE001
            log.exception("wake failed: sid=%s", sid)
        finally:
            self._tasks.pop(sid, None)
            if sid in self._pending:
                self._pending.discard(sid)
                self.enqueue(sid)

    async def drain(self) -> None:
        self._pending.clear()
        for sid in list(self._waiting):  # unread in the inbox: picked up after a restart
            if sid in self._tasks:
                self._tasks[sid].cancel()
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
