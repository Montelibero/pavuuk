"""User notes (M7): normalization, trigger policy, message collection, extractor, runner wiring."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from pavuuk.config import Settings
from pavuuk.freehand import FreehandPaths, build_argv
from pavuuk.harness import EchoHarness, HarnessInput, Message, format_task
from pavuuk.notes import (
    NoteExtractor,
    collect_user_messages,
    decide,
    normalize,
    read_notes,
    render,
    top_lines,
)
from pavuuk.runner import run_wake
from pavuuk.store import Store
from tests._async import run_async
from tests.test_runner import SID, human


def test_normalize_keeps_dated_facts_and_caps():
    raw = (
        "Заголовок\n\n- [2026-12-01] любит красный\n- любит оранжевый (красный разлюбил)\n"
        "пояснение без дефиса\n- [2026-12-01] любит красный\n"
        + "- [2026-12-02] факт %d\n"
        * 50
        % tuple(range(50))
    )
    out = normalize(raw, max_lines=10, max_bytes=4096)
    lines = out.splitlines()
    assert len(lines) == 10  # capped
    assert lines[0] == "- [2026-12-01] любит красный"
    assert lines[1].startswith("- [") and "оранжевый" in lines[1]  # date added (today)
    assert "Заголовок" not in out and "пояснение" not in out
    assert out.count("любит красный") == 1  # no duplicates
    tiny = normalize("- [2026-12-01] " + "x" * 100 + "\n- [2026-12-01] короткий", 10, 60)
    assert tiny == "" or len(tiny.encode()) <= 60  # byte cap drops lines that do not fit


def test_render_and_top_lines(tmp_path):
    text = render(
        "Вася",
        "GDLTH4KKMA4R2JGKA7XKI5DLHJBUT42D5RHVK6SS6YHZZLHVLCWJAYXI",
        "- [2026-12-01] а\n- [2026-12-02] б",
    )
    assert text.startswith("# Заметки о пользователе: Вася (GDLT…AYXI)")
    assert top_lines(text, 1) == ["- [2026-12-01] а"]


def test_decide_policy(tmp_path):
    s = Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path)
    now = time.time()
    assert decide(None, s, now) == "skip"
    assert (
        decide(
            {"extract_count": 0, "message_count": 3, "first_seen": now, "notes_updated_at": None},
            s,
            now,
        )
        == "now"
    )
    # established: many messages, older than a week, refreshed an hour ago -> skip
    u = {
        "extract_count": 5,
        "message_count": 50,
        "first_seen": now - 30 * 86400,
        "notes_updated_at": now - 3600,
    }
    assert decide(u, s, now) == "skip"
    u["notes_updated_at"] = now - 30 * 3600
    assert decide(u, s, now) == "sleep"
    u["message_count"] = 10  # still "new" by message count even if old
    assert decide(u, s, now) == "now"
    s2 = Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path, notes_enabled=False)
    assert decide(u, s2, now) == "skip"


def _history(data_dir: Path, sid: str, author: str, texts: list[str], t0: float) -> None:
    f = data_dir / "topics" / sid / "work" / "history" / "events.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        for i, t in enumerate(texts):
            fh.write(
                json.dumps(
                    {
                        "id": i + 1,
                        "method": "console/userMessage",
                        "ts": t0 + i,
                        "data": {"author": author, "author_kind": "human", "text": t},
                    }
                )
                + "\n"
            )


def test_collect_user_messages_reads_history(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    me, other = "GME", "GOTHER"
    t0 = 1000.0
    _history(tmp_path, "s1", me, ["раз", "два"], t0)
    _history(tmp_path, "s1", other, ["чужое"], t0)
    _history(tmp_path, "s2", me, ["три"], t0 + 10)
    s.mark_event(1, "s1", "console/userMessage", me, "human", t0)
    s.mark_event(2, "s1", "console/userMessage", me, "human", t0 + 1)
    s.mark_event(3, "s1", "console/userMessage", other, "human", t0 + 0.5)
    s.mark_event(4, "s2", "console/userMessage", me, "human", t0 + 10)
    msgs = collect_user_messages(s, tmp_path, me, None)
    assert [m["text"] for m in msgs] == ["раз", "два", "три"]
    assert [m["text"] for m in collect_user_messages(s, tmp_path, me, t0 + 1)] == ["три"]
    s.close()


class FakeComplete:
    def __init__(self, reply: str = "- [2026-12-04] просил змейку\n") -> None:
        self.reply, self.calls = reply, []

    async def __call__(self, system: str, user: str, max_tokens: int) -> str:
        self.calls.append((system, user, max_tokens))
        return self.reply


@run_async
async def test_extractor_writes_notes_and_skips_without_new_messages(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    settings = Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path)
    me = "GME"
    t0 = time.time() - 60
    s.user_seen(me, "Вася", t0)
    s.user_seen(me, "Вася", t0 + 1)
    _history(tmp_path, "s1", me, ["привет", "сделай змейку"], t0)
    s.mark_event(1, "s1", "console/userMessage", me, "human", t0)
    s.mark_event(2, "s1", "console/userMessage", me, "human", t0 + 1)
    fc = FakeComplete()
    ex = NoteExtractor(settings, s, fc)
    assert await ex.update(me, "Вася") is True
    text = read_notes(settings, me)
    assert "Вася" in text and "- [2026-12-04] просил змейку" in text
    assert "сделай змейку" in fc.calls[0][1] and "max_lines" not in fc.calls[0][0]
    u = s.get_user(me)
    assert u["extract_count"] == 1 and u["extracted_until_ts"] == t0 + 1 and u["message_count"] == 2
    # nothing new -> no completion
    assert await ex.update(me, "Вася") is False and len(fc.calls) == 1
    # participants for the task header
    parts = ex.participants({me: "Вася"})
    assert parts[0].notes_file == settings.data_dir / "users" / f"{me}.md" and parts[0].top
    s.close()


@run_async
async def test_extractor_failure_keeps_old_notes(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    settings = Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path)
    me = "GME"
    t0 = time.time() - 60
    s.user_seen(me, "Вася", t0)
    _history(tmp_path, "s1", me, ["привет"], t0)
    s.mark_event(1, "s1", "console/userMessage", me, "human", t0)

    class Boom:
        async def __call__(self, *a):
            raise RuntimeError("router down")

    ex = NoteExtractor(settings, s, Boom())
    assert await ex.update(me, "Вася") is False
    assert not (tmp_path / "users" / f"{me}.md").exists()
    assert s.get_user(me)["extract_count"] == 0  # not marked: retried next wake
    s.close()


@pytest.fixture
def notes_env(tmp_path, agent_kp):
    settings = Settings(
        montagora_host="https://aination.test",
        stellar_secret=agent_kp.secret,
        data_dir=tmp_path,
        max_attachment_bytes=1000,
    )
    store = Store(settings.db_path)
    fc = FakeComplete("- [2026-12-04] любит змейки\n- [2026-12-04] пишет по-русски\n")
    return settings, store, NoteExtractor(settings, store, fc), fc


@run_async
async def test_runner_records_users_and_spawns_notes(client, fake, notes_env):
    settings, store, notes, fc = notes_env
    human(fake, client.account, "сделай змейку", eid=1)
    status = await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness(), notes=notes
    )
    assert status == "posted"
    await notes.drain()
    u = store.get_user("GDLT" + "X" * 50 + "AYXI")
    assert u and u["message_count"] == 1 and u["extract_count"] == 1
    notes_file = settings.data_dir / "users" / f"{'GDLT' + 'X' * 50 + 'AYXI'}.md"
    assert notes_file.exists() and "любит змейки" in notes_file.read_text(encoding="utf-8")
    # next wake: the task shows the participants block with top facts
    human(fake, client.account, "ещё", eid=2)
    await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness(), notes=notes
    )
    await notes.drain()
    run = store.recent_runs()[0]
    task = (settings.topic_dir(SID) / "runs" / run["exec_id"] / "task.md").read_text(
        encoding="utf-8"
    )
    assert "## Участники" in task and "любит змейки" in task and "/users/" in task
    # no notes spawn for agent-only wakes
    fake.add_message(SID, text="бот", author="GBSRUBOT", kind="agent", to=[client.account], eid=3)
    n = len(fc.calls)
    await run_wake(
        SID, client=client, store=store, settings=settings, harness=EchoHarness(), notes=notes
    )
    await notes.drain()
    assert len(fc.calls) == n


ME = "GDLTH4KKMA4R2JGKA7XKI5DLHJBUT42D5RHVK6SS6YHZZLHVLCWJAYXI"
OTHER = "GBSRUOVZYQVBLGQ2QCN2FBZUXHTNTXR6KTJMYJCUWWV4CQLPTSIJOTHER"


def test_sandbox_mounts_notes_only_for_present_participants(tmp_path):
    me, other = ME, OTHER
    notes_dir = tmp_path / "users"
    notes_dir.mkdir()
    (notes_dir / f"{me}.md").write_text("- [2026-12-04] а\n")
    (notes_dir / f"{other}.md").write_text("- [2026-12-04] б\n")
    present = NoteExtractor(
        Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path),
        None,
        None,  # type: ignore[arg-type]
    ).participants({me: "Вася"})
    argv, _ = build_argv(
        FreehandPaths(
            launcher=Path("/x/freehand"), tool_dir=Path("/x/tool"), python_dir=Path("/x/py")
        ),
        workdir=tmp_path / "w",
        home=tmp_path / "h",
        run_dir=tmp_path / "r",
        uds_host=tmp_path / "p.sock",
        resume=None,
        model="m",
        notes_files=[
            (p.notes_file, Path("/users") / f"{p.addr}.md") for p in present if p.notes_file
        ],
    )
    joined = " ".join(argv)
    assert f"{notes_dir / f'{me}.md'} /users/{me}.md" in joined
    assert f"/users/{other}.md" not in joined
    inp = HarnessInput(
        sid="s",
        title="T",
        user=me,
        exec_id="e",
        messages=[Message(1, me, "Вася", "human", "привет", None, True)],
        attachments=[],
        workdir=tmp_path,
        run_dir=tmp_path,
        participants=present,
    )
    task = format_task(inp)
    assert f"- Вася (GDLT…AYXI): - [2026-12-04] а · полный файл: /users/{ME}.md" in task


@run_async
async def test_extractor_calls_the_real_maintenance_llm_signature(tmp_path, monkeypatch):
    """The extractor must match MaintenanceLLM.complete's keyword-only signature (a positional call
    broke notes on prod once)."""
    import httpx

    from pavuuk.llm import MaintenanceLLM
    from pavuuk.proxy import TokenMinter

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        chunks = [
            {"choices": [{"delta": {"role": "assistant", "content": "- [2026-12-04] "}}]},
            {"choices": [{"delta": {"content": "факт"}, "finish_reason": "stop"}]},
        ]
        body = (
            "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks)
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"}
        )

    settings = Settings(
        montagora_host="x",
        stellar_secret="s",
        data_dir=tmp_path,
        llm_models=("m",),
        proxy_uds=str(tmp_path / "p.sock"),
        notes_max_tokens=1234,
        maintenance_extra_body=(("reasoning_effort", "low"),),
    )
    llm = MaintenanceLLM(settings, TokenMinter(b"k" * 32), settings.proxy_uds)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    s = Store(tmp_path / "db.sqlite")
    me = "GME"
    t0 = time.time() - 60
    s.user_seen(me, "Вася", t0)
    _history(tmp_path, "s1", me, ["привет"], t0)
    s.mark_event(1, "s1", "console/userMessage", me, "human", t0)
    ex = NoteExtractor(settings, s, llm.complete)
    assert await ex.update(me, "Вася") is True
    assert (
        seen
        and seen[0]["max_tokens"] == 1234
        and seen[0]["reasoning_effort"] == "low"  # MAINTENANCE_EXTRA_BODY reaches the request
        and seen[0]["model"] == "m"
        and seen[0]["stream"] is True
    )
    assert (
        seen[0]["messages"][0]["role"] == "system" and "Вася" in seen[0]["messages"][1]["content"]
    )
    assert "- [2026-12-04] факт" in read_notes(settings, me)
    await llm._http.aclose()
    s.close()


@run_async
async def test_maintenance_llm_reports_empty_stream_details(tmp_path):
    import httpx

    from pavuuk.llm import MaintenanceError, MaintenanceLLM
    from pavuuk.proxy import TokenMinter

    def handler(request: httpx.Request) -> httpx.Response:
        chunk = {"choices": [{"delta": {"reasoning_content": "думаю…"}, "finish_reason": "length"}]}
        return httpx.Response(
            200,
            content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(),
            headers={"content-type": "text/event-stream"},
        )

    settings = Settings(
        montagora_host="x",
        stellar_secret="s",
        data_dir=tmp_path,
        llm_models=("m",),
        proxy_uds=str(tmp_path / "p.sock"),
    )
    llm = MaintenanceLLM(settings, TokenMinter(b"k" * 32), settings.proxy_uds)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await llm.complete("s", "u", max_tokens=10)
        raise AssertionError("expected MaintenanceError")
    except MaintenanceError as e:
        assert (
            "finish_reason='length'" in str(e)
            and "reasoning_chars" in str(e)
            and "model=m" in str(e)
        )
    await llm._http.aclose()


@run_async
async def test_maintenance_llm_zero_max_tokens_means_no_cap(tmp_path):
    import httpx

    from pavuuk.llm import MaintenanceLLM
    from pavuuk.proxy import TokenMinter

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        chunk = {"choices": [{"delta": {"content": "- [2026-12-04] ok"}, "finish_reason": "stop"}]}
        return httpx.Response(
            200, content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
        )

    settings = Settings(
        montagora_host="x", stellar_secret="s", data_dir=tmp_path, llm_models=("m",)
    )
    llm = MaintenanceLLM(settings, TokenMinter(b"k" * 32), str(tmp_path / "p.sock"))
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await llm.complete("s", "u", max_tokens=0) == "- [2026-12-04] ok"
    assert "max_tokens" not in seen[0]
    await llm.complete("s", "u", max_tokens=5)
    assert seen[1]["max_tokens"] == 5
    await llm._http.aclose()


def test_participants_block_explains_notes_and_privacy(tmp_path):
    from pavuuk.notes import Participant

    inp = HarnessInput(
        sid="s",
        title="T",
        user=ME,
        exec_id="e",
        messages=[Message(1, ME, "Вася", "human", "привет", None, True)],
        attachments=[],
        workdir=tmp_path,
        run_dir=tmp_path,
        participants=[
            Participant(
                addr=ME, name="Вася", top=["- [2026-12-04] а"], notes_file=tmp_path / "u.md"
            )
        ],
    )
    task = format_task(inp)
    assert "заметки самого Павуука" in task and "Монтагора их не ведёт" in task
    assert "не рассказывай факты одного участника другим участникам" in task
