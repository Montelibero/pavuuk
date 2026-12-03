"""Async tests without pytest-asyncio: run scenarios with asyncio.run()."""

from __future__ import annotations

import asyncio
import collections.abc
import functools
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


def run_async(test: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an async test (may take sync fixtures)."""

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        gen_or_coro = test(*args, **kwargs)
        if isinstance(gen_or_coro, collections.abc.AsyncGenerator):

            async def _drive() -> None:
                async for _ in gen_or_coro:
                    pass

            return asyncio.run(_drive())
        return asyncio.run(gen_or_coro)

    return wrapper
