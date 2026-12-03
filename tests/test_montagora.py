from __future__ import annotations

import httpx
import pytest

from pavuuk.montagora import ApiError, NotJson
from tests._async import run_async


@pytest.fixture
def fresh_client(fake, agent_kp):
    """Not logged in: for the login test."""
    from pavuuk.montagora import MontagoraClient

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handle), base_url="https://aination.test"
    )
    return MontagoraClient("https://aination.test", agent_kp.secret, http, turn_retries=1)


@run_async
async def test_login_signs_challenge_once(fresh_client, fake):
    client = fresh_client
    assert not client.logged_in
    await client.login()
    assert client.logged_in
    token_req = [r for r in fake.requests if r.url.path == "/gate/token"][0]
    assert token_req.headers["origin"] == "https://aination.test"


@run_async
async def test_inbox_without_token_is_html_not_401(client, fake):
    # Even after a token is set, an expired one yields HTML with HTTP 200: must surface as NotJson.
    await client.login()
    fake.token = "rotated"
    try:
        await client.inbox()
        raise AssertionError("expected NotJson")
    except NotJson as e:
        assert e.status == 200
    fake.token = "tok123"
    assert await client.inbox(wait=1) == []


@run_async
async def test_turn_retries_identical_payload(client, fake):
    await client.login()
    client._retries = 2
    fake.turn_failures.extend([httpx.ConnectError("boom"), httpx.ReadTimeout("slow")])
    resp = await client.turn("sid1", "rid-1", "привет")
    assert resp["status"] == "posted"
    assert [p for _, p in fake.turns] == [{"requestId": "rid-1", "text": "привет"}] * 3
    assert all(
        r.headers["x-union-request"] == "1" for r in fake.requests if r.url.path.endswith("/turn")
    )


@run_async
async def test_turn_409_counts_as_posted(client, fake):
    await client.login()
    fake.turn_failures.append(409)
    resp = await client.turn("sid1", "rid-1", "x")
    assert resp["status"] == "duplicate"


@run_async
async def test_turn_4xx_is_api_error(client, fake):
    await client.login()
    fake.turn_failures.append(400)
    try:
        await client.turn("sid1", "rid-1", "x")
        raise AssertionError("expected ApiError")
    except ApiError as e:
        assert e.status == 400


@run_async
async def test_download_attachment_streams_bytes(client, fake):
    await client.login()
    fake.attachments["a1"] = b"hello"
    data = await client.download_attachment({"id": "a1", "name": "t.txt", "size": 5}, limit=10)
    assert data == b"hello"


@run_async
async def test_session_all_follows_pages_of_100(client, fake):
    for i in range(1, 651):
        fake.add_message("s-long", text=f"m{i}", author="GHUMAN", to=[client.account], eid=i)
    data = await client.session_all("s-long", after=0)
    ids = [e["id"] for e in data["events"]]
    assert len(ids) == 650 and ids[0] == 1 and ids[-1] == 650
    data = await client.session_all("s-long", after=640)
    assert [e["id"] for e in data["events"]] == list(range(641, 651))


@run_async
async def test_upload_and_turn_with_attachments(client, fake):
    await client.login()
    meta = await client.upload_attachment("sid1", "змейка.py", b"print('snake')")
    assert (
        meta["name"] == "змейка.py"
        and meta["size"] == 14
        and fake.uploads[meta["id"]] == b"print('snake')"
    )
    resp = await client.turn("sid1", "rid-2", "", attachments=[meta["id"]])
    assert resp["status"] == "posted" and fake.turns[-1][1]["attachments"] == [meta["id"]]
    try:
        await client.upload_attachment("sid1", "empty.bin", b"")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
