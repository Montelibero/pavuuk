"""Maintenance LLM calls: no tools, no sandbox, short outputs — for notes and summaries.

Goes through our own proxy over its Unix socket with a *system* scoped token (user="system"):
counted in `usage` separately, exempt from user limits, still bounded by the per-run budget.
"""

from __future__ import annotations

import json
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
        """One streamed chat completion, aggregated to text; raises MaintenanceError on failure.

        Streaming is used because that is the path the harness already uses with this router; the
        non-streamed path of some routers returns an empty `content`."""
        model = self.settings.llm_models[0] if self.settings.llm_models else ""
        if not model:
            raise MaintenanceError("LLM_MODELS is empty")
        token = self.minter.mint(
            sid="-", user="system", exec_id=f"sys-{purpose[:12]}-{uuid.uuid4().hex[:8]}", ttl=300
        )
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.2,
            "stream": True,
            **dict(self.settings.maintenance_extra_body),  # provider knobs, e.g. disable thinking
        }
        if max_tokens > 0:  # 0 = let the model decide how long to think
            body["max_tokens"] = max_tokens
        parts: list[str] = []
        finish: str | None = None
        reasoning_chars = 0
        first_keys: list[str] = []
        try:
            async with self._http.stream(
                "POST",
                "http://pavuuk-proxy/v1/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            ) as r:
                if r.status_code != 200:
                    raise MaintenanceError(
                        f"proxy HTTP {r.status_code}: {(await r.aread())[:200]!r}"
                    )
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except ValueError:
                        continue
                    for ch in obj.get("choices") or []:
                        finish = ch.get("finish_reason") or finish
                        delta = ch.get("delta") or {}
                        if not first_keys and delta:
                            first_keys = sorted(delta.keys())
                        parts.append(str(delta.get("content") or ""))
                        reasoning_chars += len(str(delta.get("reasoning_content") or ""))
        except MaintenanceError:
            raise
        except httpx.HTTPError as e:
            raise MaintenanceError(f"proxy unreachable: {e!r}") from e
        text = "".join(parts).strip()
        if not text:
            raise MaintenanceError(
                f"empty completion (finish_reason={finish!r}, reasoning_chars={reasoning_chars}, "
                f"delta_keys={first_keys}, model={model})"
            )
        return text
