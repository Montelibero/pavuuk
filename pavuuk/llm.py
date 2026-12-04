"""Maintenance LLM calls: no tools, no sandbox, short outputs — for notes and summaries.

Goes through our own proxy over its Unix socket with a *system* scoped token (user="system"):
counted in `usage` separately, exempt from user limits, still bounded by the per-run budget.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx

from .config import Settings
from .proxy import TokenMinter

log = logging.getLogger("pavuuk.llm")


class MaintenanceError(Exception):
    pass


class MaintenanceLLM:
    def __init__(self, settings: Settings, minter: TokenMinter, uds: str | Any) -> None:
        self.settings = settings
        self.minter = minter
        self._transport = httpx.AsyncHTTPTransport(uds=str(uds))
        self._http = httpx.AsyncClient(
            transport=self._transport, timeout=httpx.Timeout(120.0, connect=10.0)
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def complete(
        self, system: str, user: str, *, max_tokens: int, purpose: str = "notes"
    ) -> str:
        """One chat completion; returns the text. Raises MaintenanceError on any failure."""
        model = self.settings.llm_models[0] if self.settings.llm_models else ""
        if not model:
            raise MaintenanceError("LLM_MODELS is empty")
        token = self.minter.mint(
            sid="-", user="system", exec_id=f"sys-{purpose[:12]}-{uuid.uuid4().hex[:8]}", ttl=300
        )
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "stream": False,
        }
        try:
            r = await self._http.post(
                "http://pavuuk-proxy/v1/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as e:
            raise MaintenanceError(f"proxy unreachable: {e!r}") from e
        if r.status_code != 200:
            raise MaintenanceError(f"proxy HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        try:
            text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        except Exception as e:  # noqa: BLE001
            raise MaintenanceError(f"bad completion shape: {e}") from e
        if not text.strip():
            raise MaintenanceError("empty completion")
        return text.strip()
