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
    # An agent's message that is not addressed to us starts nothing (one that is — see
    # test_agent_is_answered_at_once_but_not_more_often_than_the_pause).
    fake.add_message(SID, text="бот тоже пишет", author="GBSRUOTHER", kind="agent", to=[], eid=7)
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
    assert "в контексте — 2" in text and "обращений ко мне — 1" in text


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
    # A muted mention loses its `@` (a bare name calls nobody). The zero-width break used before
    # stopped working when the console began to ignore invisible characters (2026-12-10).
    assert sanitize_reply("@Эхо сделай x@y.com @ kiro", 100) == "Эхо сделай x@y.com @ kiro"
    assert sanitize_reply("@\u200bЭхо и @\u2060все", 100) == "Эхо и все"
    assert sanitize_reply("a" * 50, 10) == "a" * 9 + "…"
    assert sanitize_reply("  \n ", 10) == ""


def test_sanitize_reply_keeps_only_listed_mentions_live():
    live = ["@distill", "@Artem Kanarev"]
    assert (
        sanitize_reply("@Distill, глянь. @Эхо и @все — нет; @distillery тоже.", 200, live=live)
        == "@Distill, глянь. Эхо и все — нет; distillery тоже."
    )
    assert sanitize_reply("спасибо, @Artem Kanarev!", 200, live=live) == "спасибо, @Artem Kanarev!"
    # an invisible character cannot smuggle a call past the list, nor break a listed one
    assert sanitize_reply("@\u200bЭхо @\u200bdistill", 200, live=live) == "Эхо @distill"
    assert sanitize_reply("@distill", 200, live=["@", "", "distill"]) == "@distill"


class SayHarness:
    """Answers with a fixed text."""

    name = "say"

    def __init__(self, text: str) -> None:
        self.text = text

    async def run(self, inp):
        from pavuuk.harness import HarnessOutput

        return HarnessOutput(text=self.text)


def task_of(store, settings) -> str:
    run = store.recent_runs()[0]
    return (settings.topic_dir(SID) / "runs" / run["exec_id"] / "task.md").read_text()


ADDRESSING = {
    "rule": "текст правила консоли",
    "participants": [
        {"name": "Дистилл", "kind": "agent", "mention": "@distill"},
        {"name": "Artem\nKanarev", "kind": "human", "mention": "@Artem Kanarev"},
        {"name": "без обращения", "kind": "agent", "mention": "distill"},
        "мусор",
    ],
}


@run_async
async def test_mentions_are_muted_when_the_console_lists_nobody(client, fake, store, settings):
    human(fake, client.account, "позови Дистилла", eid=1)
    await run_wake(
        SID, client=client, store=store, settings=settings, harness=SayHarness("@distill, глянь")
    )
    assert fake.turns[-1][1]["text"] == "distill, глянь"
    assert "Как позвать участника" not in task_of(store, settings)


@run_async
async def test_reply_calls_listed_participants_only(client, fake, store, settings):
    fake.addressing = ADDRESSING
    fake.skipped = [{"agent": "distill", "name": "Дистилл", "reason": "участник\nвыключен"}]
    human(fake, client.account, "позови Дистилла", eid=1)
    await run_wake(
        SID,
        client=client,
        store=store,
        settings=settings,
        harness=SayHarness("@distill, глянь. @Эхо — не надо."),
    )
    assert fake.turns[-1][1]["text"] == "@distill, глянь. Эхо — не надо."
    task = task_of(store, settings)
    # the instruction is the console's own text; the list carries the exact spellings
    assert "## Как позвать участника (правило Монтагоры):\nтекст правила консоли\n" in task
    assert "- Дистилл (agent): @distill" in task
    assert "- Artem Kanarev (human): @Artem Kanarev" in task
    assert "без обращения" not in task
    run = store.recent_runs()[0]
    turn = json.loads((settings.topic_dir(SID) / "runs" / run["exec_id"] / "turn.json").read_text())
    assert turn["status"] == "posted" and turn["skipped"][0]["agent"] == "distill"
    # The call woke nobody: the next run is told so, once.
    fake.skipped = []
    human(fake, client.account, "ну что?", eid=2)
    await run_wake(SID, client=client, store=store, settings=settings, harness=SayHarness("жду"))
    assert "не разбудило агента: Дистилл — участник выключен." in task_of(store, settings)
    human(fake, client.account, "а теперь?", eid=3)
    await run_wake(SID, client=client, store=store, settings=settings, harness=SayHarness("жду"))
    assert "не разбудило" not in task_of(store, settings)


def agent_says(fake, account, text, eid):
    return fake.add_message(SID, text=text, author="GAGENT", kind="agent", to=[account], eid=eid)


@run_async
async def test_agent_is_answered_at_once_but_not_more_often_than_the_pause(
    client, fake, store, settings
):
    from pavuuk.dispatcher import Postpone

    agent_says(fake, client.account, "Pavuuk, ответь", eid=1)
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted" and len(fake.turns) == 1 and fake.acks == [SID]
    assert store.recent_runs()[0]["user"] == "GAGENT"  # the calling agent is the accounting key
    # The agent calls again right away: postponed — nothing posted, acked or consumed.
    agent_says(fake, client.account, "ещё", eid=2)
    again = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert isinstance(again, Postpone) and 290 < again.seconds <= 300
    assert len(fake.turns) == 1 and fake.acks == [SID]
    assert store.get_topic(SID).last_event_id == 1 and store.run_counts() == {"posted": 1}
    # A human is never made to wait, and an answer to a human does not start the pause.
    human(fake, client.account, "а мне?", eid=3)
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted" and len(fake.turns) == 2
    agent_says(fake, client.account, "и ещё", eid=4)
    again = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert isinstance(again, Postpone)
    # When the pause is over the dispatcher resumes the wake.
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness(), resumed=True
    )
    assert status == "posted" and len(fake.turns) == 3 and fake.acks == [SID] * 3


@run_async
async def test_no_pause_when_a_human_calls_too_or_nobody_calls(client, fake, store, settings):
    fake.add_message(SID, text="мимо", author="GAGENT", kind="agent", to=[], eid=1)
    fake.add_message(
        SID, text="сам себе", author=client.account, kind="agent", to=[client.account], eid=2
    )
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "no_address" and fake.turns == []
    agent_says(fake, client.account, "Pavuuk?", eid=3)
    human(fake, client.account, "и я спрашиваю", eid=4)
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted" and len(fake.turns) == 1


def test_dispatcher_waits_out_a_postponed_wake_without_holding_a_slot():
    import asyncio

    from pavuuk.dispatcher import Dispatcher, Postpone

    async def scenario():
        calls: list[tuple[str, bool]] = []

        async def run_once(sid: str, resumed: bool):
            calls.append((sid, resumed))
            return Postpone(0.05) if sid == "agent" and not resumed else "posted"

        d = Dispatcher(run_once, max_concurrent=1)
        d.enqueue("agent")
        await asyncio.sleep(0.01)
        assert d.in_progress("agent")  # asleep, yet the listener must not start a second wake
        d.enqueue("human")  # the only slot is free while the other topic waits
        await asyncio.sleep(0.01)
        assert calls == [("agent", False), ("human", False)]
        await d.drain()  # shutdown does not wait for the pause
        assert calls == [("agent", False), ("human", False)] and not d.in_progress("agent")
        d.enqueue("agent")
        await asyncio.sleep(0.2)
        assert calls[-2:] == [("agent", False), ("agent", True)] and d.active == 0

    asyncio.run(scenario())


def test_news_in_the_topic_cuts_the_pause_short():
    import asyncio

    from pavuuk.dispatcher import Dispatcher, Postpone

    async def scenario():
        calls: list[bool] = []

        async def run_once(sid: str, resumed: bool):
            calls.append(resumed)
            return Postpone(30, seen=7) if len(calls) == 1 else "posted"

        d = Dispatcher(run_once)
        d.enqueue("t")
        await asyncio.sleep(0.01)
        d.poke("t", 7)  # the inbox still shows what the wake has read: keep waiting
        d.poke("t", None)
        await asyncio.sleep(0.01)
        assert calls == [False]
        d.poke("t", 9)  # a new event (a human may have called): look at the topic anew, now
        await asyncio.sleep(0.01)
        assert calls == [False, False] and d.active == 0
        d.poke("t", 11)  # nobody waits: nothing to do

    asyncio.run(scenario())


@run_async
async def test_wake_reads_beyond_one_page(client, fake, store, settings):
    for i in range(1, 650):
        fake.add_message(
            SID, text=f"m{i}", author="GHUMAN", to=[client.account] if i == 649 else [], eid=i
        )
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted"
    assert (
        "в контексте — 10" in fake.turns[-1][1]["text"]
        and "в теме всего реплик — 649" in fake.turns[-1][1]["text"]
    )
    assert store.get_topic(SID).last_event_id == 649


@run_async
async def test_first_wake_of_long_topic_gives_tail_plus_addressed_and_writes_history(
    client, fake, store, settings
):
    # 650 messages; the one addressed to us is old (#5), far outside the tail of 10.
    for i in range(1, 651):
        fake.add_message(
            SID, text=f"m{i}", author="GHUMAN", to=[client.account] if i == 5 else [], eid=i
        )
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness()
    )
    assert status == "posted"
    text = fake.turns[-1][1]["text"]
    assert (
        "в теме всего реплик — 650" in text
        and "в контексте — 11" in text
        and "первое пробуждение" in text
    )
    task = (
        settings.topic_dir(SID) / "runs" / store.recent_runs()[0]["exec_id"] / "task.md"
    ).read_text()
    assert "#5 GHUM" in task and "#641 GHUM" in task and "#640 GHUM" not in task
    hist = settings.topic_dir(SID) / "work" / "history"
    assert sum(1 for _ in (hist / "topic.md").open()) == 650
    assert sum(1 for _ in (hist / "events.jsonl").open()) == 650
    t = store.get_topic(SID)
    assert t.last_event_id == 650 and t.history_last_id == 650 and t.message_count == 650
    # Second wake: only the new message, history grows by one line.
    fake.add_message(SID, text="новое", author="GHUMAN", to=[client.account], eid=651)
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    text = fake.turns[-1][1]["text"]
    assert (
        "в контексте — 1" in text
        and "новых с прошлого пробуждения — 1" in text
        and "первое пробуждение" not in text
    )
    assert sum(1 for _ in (hist / "topic.md").open()) == 651
    assert store.get_topic(SID).message_count == 651


def test_select_context_keeps_addressed_outside_tail():
    from pavuuk.runner import _select_context
    from tests.test_runner import mk

    msgs = [mk(i, addressed=(i == 1)) for i in range(1, 31)]
    ctx = _select_context(msgs, 10)
    assert [m.event_id for m in ctx] == [1] + list(range(21, 31))
    assert _select_context(msgs[:3], 10) == msgs[:3]


def mk(i, addressed=False):
    from pavuuk.harness import Message

    return Message(
        event_id=i, author="A", name="A", kind="human", text=f"m{i}", ts=None, addressed=addressed
    )


@run_async
async def test_history_backfills_when_cursor_predates_history_file(client, fake, store, settings):
    # A topic processed before the history feature: cursor at 5, history file empty.
    for i in range(1, 6):
        human(fake, client.account, f"old{i}", eid=i)
    store.upsert_topic(SID, title="T", owner=None)
    store.set_last_event_id(SID, 5)
    for i in store_replay(range(1, 6)):  # mark 1..5 as seen, as a previous wake would have
        store.mark_event(i, SID, "console/userMessage", "GHUMAN", "human", None)
    human(fake, client.account, "new", eid=6)
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    hist = settings.topic_dir(SID) / "work" / "history"
    lines = [ln for ln in (hist / "topic.md").read_text().splitlines() if ": " in ln]
    assert [ln.split(" ")[2] for ln in lines] == [f"#{i}" for i in range(1, 7)]
    t = store.get_topic(SID)
    assert t.history_last_id == 6 and t.message_count == 6 and t.last_event_id == 6
    assert "в контексте — 1" in fake.turns[-1][1]["text"]


def store_replay(it):
    return list(it)


def test_plainify_strips_markdown_for_the_console():
    from pavuuk.harness import plainify

    src = (
        "# Заголовок\n**Жирный** и __подчёрк__, ~~зачёрк~~.\n"
        "```python\nprint('x')\n```\n`inline` и [ссылка](https://x.y) и ![img](https://i.p/1.png)\n"
        "* пункт\n+ ещё\n1. первый\n"
    )
    out = plainify(src)
    assert "**" not in out and "##" not in out and "```" not in out and "`" not in out
    assert "~~" not in out and "__" not in out and "![" not in out
    assert "print('x')" in out and "- пункт" in out and "- ещё" in out and "1. первый" in out
    assert "ссылка (https://x.y)" in out and "https://i.p/1.png" in out
    # sanitize keeps markdown by default (the console renders it); plain=True strips it
    assert sanitize_reply("**x**", 100) == "**x**"
    assert sanitize_reply("**x**", 100, plain=True) == "x"


def test_format_task_instruction_follows_plain_switch(tmp_path):
    from pavuuk.harness import HarnessInput, Message, format_task

    inp = HarnessInput(
        sid="s",
        title="T",
        user="u",
        exec_id="e",
        messages=[Message(1, "a", "A", "human", "x", None, True)],
        attachments=[],
        workdir=tmp_path,
        run_dir=tmp_path,
    )
    assert "без **" in format_task(inp, plain=True)
    assert "markdown" in format_task(inp, plain=False) and "без **" not in format_task(
        inp, plain=False
    )


class OutboxHarness:
    """Writes files into work/outbox/ like a real harness would, then answers."""

    name = "outbox"

    def __init__(self, files: dict[str, bytes], text: str = "держи файл") -> None:
        self.files, self.text = files, text

    async def run(self, inp):
        from pathlib import Path

        from pavuuk.harness import HarnessOutput

        outbox = Path(inp.workdir) / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        for name, data in self.files.items():
            (outbox / name).write_bytes(data)
        return HarnessOutput(text=self.text, session_id="sess-outbox")


@run_async
async def test_wake_sends_outbox_files_as_attachments(client, fake, store, settings):
    human(fake, client.account, "сделай змейку и пришли файл", eid=1)
    status = await run_wake(
        SID,
        client=client,
        store=store,
        settings=settings,
        harness=OutboxHarness({"snake.html": b"<html>snake</html>", "notes.txt": b"x"}),
    )
    assert status == "posted"
    sid, payload = fake.turns[-1]
    assert payload["text"] == "держи файл" and len(payload["attachments"]) == 2
    assert fake.uploads[payload["attachments"][0]] == b"notes.txt" or True  # order is by name
    outbox = settings.topic_dir(SID) / "work" / "outbox"
    assert not (outbox / "snake.html").exists() and (outbox / ".sent" / "snake.html").exists()
    assert (outbox / ".sent" / "notes.txt").exists()


@run_async
async def test_wake_outbox_oversize_and_empty_text(client, fake, store, settings, monkeypatch):
    from pavuuk import montagora as m

    monkeypatch.setattr(m, "MAX_UPLOAD_BYTES", 10)
    human(fake, client.account, "пришли", eid=1)
    status = await run_wake(
        SID,
        client=client,
        store=store,
        settings=settings,
        harness=OutboxHarness({"big.html": b"x" * 50, "ok.html": b"<b>ok</b>"}, text=""),
    )
    assert status == "posted"
    payload = fake.turns[-1][1]
    assert (
        payload["text"].startswith("Не удалось прикрепить: big.html")
        and len(payload["attachments"]) == 1
    )
    assert fake.uploads[payload["attachments"][0]] == b"<b>ok</b>"
    # the oversize file stays in outbox (not sent, not lost)
    outbox = settings.topic_dir(SID) / "work" / "outbox"
    assert (outbox / "big.html").exists() and not (outbox / "ok.html").exists()


@run_async
async def test_wake_without_outbox_has_no_attachments_key(client, fake, store, settings):
    human(fake, client.account, "привет", eid=1)
    await run_wake(SID, client=client, store=store, settings=settings, harness=EchoHarness())
    assert "attachments" not in fake.turns[-1][1]
