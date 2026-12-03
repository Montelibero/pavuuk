from __future__ import annotations

import json

import pytest

from pavuuk.config import Settings
from pavuuk.harness import EchoHarness, sanitize_reply
from pavuuk.runner import run_wake
from pavuuk.store import Store
from tests._async import run_async

SID = "f1daead1-test"


@pytest.fixture
def settings(tmp_path, agent_kp) -> Settings:
    return Settings(
        montagora_host="https://aination.test",
        stellar_secret=agent_kp.secret,
        data_dir=tmp_path,
        max_attachment_bytes=1000,
    )


@pytest.fixture
def store(tmp_path, settings) -> Store:
    return Store(settings.db_path)


def human(fake, account, text, **kw):
    return fake.add_message(SID, text=text, author="GDLT" + "X" * 50 + "AYXI", to=[account], **kw)


@run_async
async def test_wake_posts_reply_and_acks(client, fake, store, settings):
    account = client.account
    fake.sessions[SID] = [{"id": 590753, "method": "console/status", "data": {}, "ts": 1.0}]
    human(fake, account, "Проверка связи", eid=590755)
    fake.add_message(SID, text="я тоже тут", author="GBSRUOTHER", kind="agent", to=[], eid=590756)

    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted"
    assert [s for s, _ in fake.turns] == [SID]
    sid, payload = fake.turns[0]
    assert json.loads(json.dumps(payload))["requestId"]
    assert "echo" in payload["text"] and "Проверка связи" in payload["text"]
    assert fake.acks == [SID]
    t = store.get_topic(SID)
    assert t.last_event_id == 590756 and t.session_turns == 1
    assert store.run_counts() == {"posted": 1}
    run = store.recent_runs()[0]
    assert run["user"] == "GDLT" + "X" * 50 + "AYXI" and run["request_id"] == payload["requestId"]
    assert (settings.topic_dir(SID) / "runs" / run["exec_id"] / "reply.txt").read_text() == payload[
        "text"
    ]
    assert (settings.topic_dir(SID) / "runs" / run["exec_id"] / "task.md").exists()


@run_async
async def test_wake_with_only_agent_messages_acks_without_turn(client, fake, store, settings):
    fake.add_message(
        SID, text="бот тоже пишет", author="GBSRUOTHER", kind="agent", to=[client.account], eid=7
    )
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "no_address"
    assert fake.turns == [] and fake.acks == [SID]
    assert store.get_topic(SID).last_event_id == 7


@run_async
async def test_wake_second_time_sees_only_new_events(client, fake, store, settings):
    human(fake, client.account, "раз", eid=1)
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    human(fake, client.account, "два", eid=2)
    fake.sessions[SID].append({"id": 3, "method": "console/ack", "data": {}, "ts": 2.0})
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted"
    assert "«два»" in fake.turns[-1][1]["text"] and "«раз»" not in fake.turns[-1][1]["text"]
    assert store.get_topic(SID).last_event_id == 3
    # Nothing new: ack, no reply.
    assert (
        await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
        == "nothing"
    )
    assert len(fake.turns) == 2 and fake.acks == [SID] * 3


@run_async
async def test_wake_human_message_not_addressed_to_us_is_context_only(
    client, fake, store, settings
):
    fake.add_message(SID, text="просто болтаем", author="GHUMAN", kind="human", to=[], eid=1)
    human(fake, client.account, "Pavuuk, привет", eid=2)
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    text = fake.turns[-1][1]["text"]
    assert "реплик от людей — 2" in text and "обращений ко мне — 1" in text


@run_async
async def test_wake_saves_attachments_under_limit_and_reports_oversize(
    client, fake, store, settings
):
    fake.attachments["a-small"] = b"x" * 10
    fake.add_message(
        SID,
        text="файлы",
        author="GHUMAN",
        to=[client.account],
        eid=1,
        attachments=[
            {"id": "a-small", "name": "notes.md", "size": 10, "type": "text/markdown"},
            {"id": "a-big", "name": "big.bin", "size": 5000, "type": "application/octet-stream"},
        ],
    )
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    inbox = settings.topic_dir(SID) / "work" / "inbox"
    assert (inbox / "1-notes.md").read_bytes() == b"x" * 10
    assert not (inbox / "1-big.bin").exists()
    text = fake.turns[-1][1]["text"]
    assert "notes.md" in text and "big.bin" in text and "too large" in text


@run_async
async def test_wake_harness_failure_still_posts_error_reply_and_acks(client, fake, store, settings):
    human(fake, client.account, "сломайся", eid=1)

    class Broken:
        name = "broken"

        async def run(self, inp):
            raise RuntimeError("nope")

    status = await run_wake(SID, client=client, store=store, settings=settings, harness=Broken())
    assert status == "error"
    assert "не смог ответить" in fake.turns[-1][1]["text"] and fake.acks == [SID]
    assert store.run_counts() == {"error": 1}
    assert "RuntimeError" in store.recent_runs()[0]["error"]


@run_async
async def test_wake_turn_permanent_failure_is_recorded_and_acked(client, fake, store, settings):
    await client.login()
    human(fake, client.account, "привет", eid=1)
    fake.turn_failures.extend([400, 400])
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "turn_failed" and fake.acks == [SID]
    assert store.run_counts() == {"turn_failed": 1}


def test_sanitize_reply_breaks_mentions_and_truncates():
    assert sanitize_reply("@Эхо сделай x@y.com @ kiro", 100) == "@\u200bЭхо сделай x@y.com @ kiro"
    assert sanitize_reply("a" * 50, 10) == "a" * 9 + "…"
    assert sanitize_reply("  \n ", 10) == ""


@run_async
async def test_wake_reads_beyond_one_page(client, fake, store, settings):
    for i in range(1, 650):
        fake.add_message(SID, text=f"m{i}", author="GHUMAN", to=[client.account], eid=i)
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted"
    assert "реплик от людей — 649" in fake.turns[-1][1]["text"]
    assert store.get_topic(SID).last_event_id == 649
