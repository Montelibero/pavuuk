"""Montagora agents API client (SEP-10 login, inbox, sessions, turn, ack, attachments).

Shapes and codes: docs/montagora-api-notes.md. Never logs the secret or the token.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from stellar_sdk import Keypair, TransactionEnvelope

log = logging.getLogger("pavuuk.montagora")


class MontagoraError(Exception):
    """Base error for the agents API."""


class NotJson(MontagoraError):
    """The API answered with non-JSON (the HTML sign-in page): the token is gone, re-login."""

    def __init__(self, status: int, content_type: str) -> None:
        super().__init__(f"non-JSON response: HTTP {status} {content_type!r}")
        self.status = status
        self.content_type = content_type


class ApiError(MontagoraError):
    """A JSON error response from the API (4xx/5xx)."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class AttachmentTooLarge(MontagoraError):
    def __init__(self, name: str, size: int, limit: int) -> None:
        super().__init__(f"attachment {name!r} is {size} bytes, limit {limit}")
        self.name = name
        self.size = size
        self.limit = limit


def is_json(r: httpx.Response) -> bool:
    return "json" in r.headers.get("content-type", "")


PAGE = 300  # events per REST page (confirmed by the console maintainers: 300, not 100)
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # outbound attachment limit (413 above)


class MontagoraClient:
    def __init__(
        self,
        host: str,
        secret: str,
        client: httpx.AsyncClient,
        *,
        inbox_timeout: float = 40.0,
        turn_retries: int = 3,
    ) -> None:
        self.host = host.rstrip("/")
        self._kp = Keypair.from_secret(secret)
        self.account: str = self._kp.public_key
        self._client = client
        self._inbox_timeout = inbox_timeout
        self._retries = turn_retries
        self._token: str | None = None

    @property
    def logged_in(self) -> bool:
        return bool(self._token)

    # -- headers ---------------------------------------------------------------------
    def _auth(self) -> dict[str, str]:
        if not self._token:
            raise RuntimeError("not logged in")
        return {"Authorization": f"Bearer {self._token}"}

    def _write(self) -> dict[str, str]:
        return {**self._auth(), "Origin": self.host, "X-Union-Request": "1"}

    def _check(self, r: httpx.Response) -> None:
        if not is_json(r):
            raise NotJson(r.status_code, r.headers.get("content-type", ""))
        if r.status_code in (401, 403):
            raise ApiError(r.status_code, r.text)
        if r.status_code >= 400:
            raise ApiError(r.status_code, r.text)

    # -- login -----------------------------------------------------------------------
    async def login(self) -> None:
        """SEP-10: challenge -> sign -> token (30 days)."""
        r = await self._client.get(f"{self.host}/gate/challenge", params={"account": self.account})
        if r.status_code != 200 or not is_json(r):
            raise ApiError(r.status_code, r.text)
        ch = r.json()
        tx = TransactionEnvelope.from_xdr(ch["transaction"], ch["network_passphrase"])
        tx.sign(self._kp)
        r = await self._client.post(
            f"{self.host}/gate/token",
            json={"transaction": tx.to_xdr(), "audience": "gaming-club"},
            headers={"Origin": self.host},
        )
        if not is_json(r):
            raise ApiError(r.status_code, r.text)
        if r.status_code != 200:
            raise ApiError(r.status_code, r.text)
        tok = r.json().get("token")
        if not tok:
            raise ApiError(r.status_code, r.text)
        self._token = tok
        log.info("logged in as %s", self.account)

    # -- reads -----------------------------------------------------------------------
    async def register(self) -> dict[str, Any]:
        r = await self._client.get(f"{self.host}/agents/api/register", headers=self._auth())
        self._check(r)
        return r.json()

    async def inbox(self, wait: int = 0) -> list[dict[str, Any]]:
        r = await self._client.get(
            f"{self.host}/agents/api/inbox",
            params={"wait": wait} if wait else None,
            headers=self._auth(),
            timeout=self._inbox_timeout + 5 if wait else None,
        )
        self._check(r)
        data = r.json()
        return data if isinstance(data, list) else []

    async def session(self, sid: str, after: int = 0) -> dict[str, Any]:
        """One page of the topic (session + queue + life + up to PAGE events)."""
        r = await self._client.get(
            f"{self.host}/agents/api/sessions/{sid}", params={"after": after}, headers=self._auth()
        )
        self._check(r)
        return r.json()

    async def session_all(self, sid: str, after: int = 0) -> dict[str, Any]:
        """The topic with ALL events after `after`: follow pages while a full page comes back
        (MCP's read_topic documents 100 per call; REST is assumed to page the same way)."""
        data = await self.session(sid, after=after)
        events = list(data.get("events") or [])
        while len(events) >= PAGE:
            nxt = await self.session(sid, after=events[-1]["id"])
            page = nxt.get("events") or []
            if not page:
                break
            events.extend(page)
        data["events"] = events
        return data

    async def download_attachment(self, att: dict[str, Any], *, limit: int) -> bytes:
        """Fetch an attachment's bytes; refuse above `limit` (declared size or streamed)."""
        aid = att.get("id")
        name = att.get("name") or aid
        declared = att.get("size")
        if isinstance(declared, int) and declared > limit:
            raise AttachmentTooLarge(name, declared, limit)
        chunks: list[bytes] = []
        total = 0
        async with self._client.stream(
            "GET", f"{self.host}/agents/api/attachments/{aid}", headers=self._auth()
        ) as r:
            if r.status_code != 200:
                raise ApiError(r.status_code, r.text[:300])
            async for chunk in r.aiter_bytes():
                total += len(chunk)
                if total > limit:
                    raise AttachmentTooLarge(name, total, limit)
                chunks.append(chunk)
        return b"".join(chunks)

    # -- writes ----------------------------------------------------------------------
    async def turn(
        self, sid: str, request_id: str, text: str, *, attachments: list[str] | None = None
    ) -> dict[str, Any]:
        """Post a reply. The identical payload is retried on transport errors
        (idempotent by requestId). `attachments`: ids from upload_attachment(); max 10,
        same topic only (else 403). Text may be empty when there are attachments."""
        payload: dict[str, Any] = {"requestId": request_id, "text": text}
        if attachments:
            payload["attachments"] = list(attachments)
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                r = await self._client.post(
                    f"{self.host}/agents/api/sessions/{sid}/turn",
                    json=payload,
                    headers=self._write(),
                )
            except httpx.TransportError as e:
                last = e
                log.warning("turn transport error (attempt %d): %r", attempt + 1, e)
                await asyncio.sleep(min(2**attempt, 10))
                continue
            if not is_json(r):
                raise NotJson(r.status_code, r.headers.get("content-type", ""))
            if r.status_code == 200:
                return r.json()
            if r.status_code == 409:
                # Same requestId already accepted earlier: the reply is in the topic.
                log.warning("turn 409 for requestId=%s (treated as posted)", request_id)
                return {"status": "duplicate", "requestId": request_id}
            raise ApiError(r.status_code, r.text)
        raise MontagoraError(f"turn failed after {self._retries + 1} attempts") from last

    async def ack(self, sid: str) -> dict[str, Any]:
        r = await self._client.post(
            f"{self.host}/agents/api/sessions/{sid}/ack", json={}, headers=self._write()
        )
        self._check(r)
        return r.json()

    async def upload_attachment(self, sid: str, name: str, data: bytes) -> dict[str, Any]:
        """Upload a file to the topic: raw bytes, name in X-File-Name (URL-encoded), <= 25 MB.
        Returns {id, name, path, size, type}. The file shows on a reply only once its id is
        passed to turn(attachments=[...])."""
        from urllib.parse import quote

        if not data:
            raise ValueError("empty attachment")
        if len(data) > MAX_UPLOAD_BYTES:
            raise AttachmentTooLarge(name, len(data), MAX_UPLOAD_BYTES)
        r = await self._client.post(
            f"{self.host}/agents/api/sessions/{sid}/attachments",
            content=data,
            headers={
                **self._write(),
                "Content-Type": "application/octet-stream",
                "X-File-Name": quote(name),
            },
        )
        if r.status_code == 413:
            raise AttachmentTooLarge(name, len(data), MAX_UPLOAD_BYTES)
        self._check(r)
        return r.json()
