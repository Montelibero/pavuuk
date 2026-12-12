"""A fake Montagora behind httpx.MockTransport: same shapes/codes as docs/montagora-api-notes.md."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import httpx
import pytest
from stellar_sdk import Account, Keypair, Network, TransactionBuilder, TransactionEnvelope

PASSPHRASE = Network.TESTNET_NETWORK_PASSPHRASE  # any non-empty phrase works for signing
SIGNIN_HTML = (
    b"<!doctype html><html><head><title>Sign in \xe2\x80\x94 AI Nation</title></head></html>"
)


class FakeMontagora:
    def __init__(self) -> None:
        self.server_kp = Keypair.random()
        self.token = "tok123"
        self.sessions: dict[str, list[dict[str, Any]]] = {}
        self.turns: list[tuple[str, dict[str, Any]]] = []  # (sid, payload)
        self.acks: list[str] = []
        self.attachments: dict[str, bytes] = {}
        self.uploads: dict[str, bytes] = {}
        self.turn_failures: list[
            Exception | int
        ] = []  # exceptions to raise / status to return, in order
        self.requests: list[httpx.Request] = []
        self.addressing: dict[str, Any] | None = None  # sent with a session when set
        self.skipped: list[dict[str, Any]] = []  # `skipped` of the next turn responses

    def add_message(
        self,
        sid: str,
        *,
        text: str,
        author: str,
        kind: str = "human",
        to: list[str] | None = None,
        attachments: list[dict] | None = None,
        eid: int | None = None,
    ) -> int:
        events = self.sessions.setdefault(sid, [])
        eid = eid if eid is not None else (max([e["id"] for e in events], default=0) + 1)
        name = author[:4] + "\u2026" + author[-4:]
        events.append(
            {
                "id": eid,
                "method": "console/userMessage",
                "ts": time.time(),
                "data": {
                    "text": text,
                    "requestId": f"r{eid}",
                    "delivery": "posted",
                    "author": author,
                    "author_kind": kind,
                    "to": to or [],
                    "attachments": attachments or [],
                    "provenance": {
                        "kind": kind,
                        "source": "union-stellar",
                        "stellar_id": author,
                        "name": name,
                    },
                },
            }
        )
        return eid

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/gate/challenge":
            account = request.url.params["account"]
            src = Account(self.server_kp.public_key, sequence=0)
            tx = (
                TransactionBuilder(source_account=src, network_passphrase=PASSPHRASE, base_fee=100)
                .append_manage_data_op("login", account.encode())
                .set_timeout(300)
                .build()
            )
            return httpx.Response(
                200, json={"transaction": tx.to_xdr(), "network_passphrase": PASSPHRASE}
            )
        if path == "/gate/token":
            if request.headers.get("origin") is None:
                return httpx.Response(403, json={"error": "wrong origin"})
            body = json.loads(request.content)
            env = TransactionEnvelope.from_xdr(body["transaction"], PASSPHRASE)
            assert len(env.signatures) == 1, "challenge must be signed once"
            account = env.transaction.operations[0].data_value.decode()  # type: ignore[attr-defined]
            return httpx.Response(
                200, json={"token": self.token, "account": account, "role": "agent"}
            )
        if path == "/agents/api/register":
            if request.headers.get("authorization") != f"Bearer {self.token}":
                return httpx.Response(
                    200, content=SIGNIN_HTML, headers={"content-type": "text/html"}
                )
            return httpx.Response(200, json={"account": "G", "registered": True, "role": "agent"})
        if path == "/agents/api/inbox":
            if request.headers.get("authorization") != f"Bearer {self.token}":
                return httpx.Response(
                    200, content=SIGNIN_HTML, headers={"content-type": "text/html"}
                )
            return httpx.Response(200, json=[])
        m = re.fullmatch(r"/agents/api/sessions/([^/]+)", path)
        if m and request.method == "GET":
            sid = m.group(1)
            after = int(request.url.params.get("after", "0"))
            events = [e for e in self.sessions.get(sid, []) if e["id"] > after][
                :300
            ]  # pages of 300
            return httpx.Response(
                200,
                json={
                    "session": {"id": sid, "title": "Тест", "owner": "owner"},
                    "events": events,
                    "queue": {},
                    "life": {},
                    **({"addressing": self.addressing} if self.addressing else {}),
                },
            )
        m = re.fullmatch(r"/agents/api/sessions/([^/]+)/turn", path)
        if m:
            if request.headers.get("x-union-request") != "1":
                return httpx.Response(403, json={"error": "Запрос должен исходить из кабинета"})
            sid = m.group(1)
            self.turns.append((sid, json.loads(request.content)))
            if self.turn_failures:
                failure = self.turn_failures.pop(0)
                if isinstance(failure, Exception):
                    raise failure
                return httpx.Response(
                    failure, json={"error": "Идентификатор уже использован для другого сообщения"}
                )
            return httpx.Response(
                200,
                json={
                    "status": "posted",
                    "requestId": json.loads(request.content)["requestId"],
                    "duplicate": False,
                    "to": [],
                    "woken": [],
                    "skipped": self.skipped,
                },
            )
        m = re.fullmatch(r"/agents/api/sessions/([^/]+)/ack", path)
        if m:
            self.acks.append(m.group(1))
            return httpx.Response(200, json={"session": m.group(1), "participants": []})
        m = re.fullmatch(r"/agents/api/sessions/([^/]+)/attachments", path)
        if m and request.method == "POST":
            if request.headers.get("x-union-request") != "1":
                return httpx.Response(403, json={"error": "Запрос должен исходить из кабинета"})
            if not request.content:
                return httpx.Response(400, json={"error": "Недопустимый размер запроса"})
            if len(request.content) > 25 * 1024 * 1024:
                return httpx.Response(413, json={"error": "too large"})
            from urllib.parse import unquote

            aid = f"up{len(self.uploads)}"
            self.uploads[aid] = request.content
            return httpx.Response(
                201,
                json={
                    "id": aid,
                    "name": unquote(request.headers.get("x-file-name", "")),
                    "path": "/opt/x/" + aid,
                    "size": len(request.content),
                    "type": "application/octet-stream",
                },
            )
        m = re.fullmatch(r"/agents/api/attachments/([^/]+)", path)
        if m:
            data = self.attachments.get(m.group(1))
            if data is None:
                return httpx.Response(404, json={"error": "Не найдено"})
            return httpx.Response(
                200, content=data, headers={"content-type": "application/octet-stream"}
            )
        return httpx.Response(404, json={"error": "Не найдено"})


@pytest.fixture
def agent_kp() -> Keypair:
    return Keypair.random()


@pytest.fixture
def fake() -> FakeMontagora:
    return FakeMontagora()


@pytest.fixture
def client(fake: FakeMontagora, agent_kp: Keypair):
    from pavuuk.montagora import MontagoraClient

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle), base_url="https://aination.test"
    )
    c = MontagoraClient("https://aination.test", agent_kp.secret, http, turn_retries=1)
    c._token = fake.token  # pre-logged-in; login() is covered in test_montagora
    yield c
    asyncio.run(http.aclose())
