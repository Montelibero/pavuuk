"""One wake of one topic: events -> history file + context -> harness -> reply -> ack.

Context policy (docs/architecture.md §3): the harness sees the last CONTEXT_MESSAGES messages
of the topic plus every message addressed to us since our last wake; the full history is kept
as files under work/history/ for the harness to search with its own tools.
Shapes: docs/montagora-api-notes.md.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .config import Settings
from .dispatcher import Postpone
from .harness import (
    Attachment,
    Callee,
    Harness,
    HarnessInput,
    Message,
    format_task,
    sanitize_reply,
)
from .montagora import AttachmentTooLarge, MontagoraClient, MontagoraError
from .notes import NoteExtractor
from .store import Store

log = logging.getLogger("pavuuk.runner")

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_CONSOLE_METHODS = {
    "console/participant",
    "console/status",
}  # rendered into topic.md besides messages


def safe_name(name: str) -> str:
    cleaned = _SAFE.sub("_", name).strip("._") or "file"
    return cleaned[:80]


async def run_wake(
    sid: str,
    *,
    client: MontagoraClient,
    store: Store,
    settings: Settings,
    harness: Harness,
    notes: NoteExtractor | None = None,
    resumed: bool = False,
) -> str | Postpone:
    """Process one inbox item. Returns the run status — or `Postpone` when only an agent
    called us and we answered an agent in this topic less than AGENT_REPLY_PAUSE ago: nothing
    is stored or acked, the dispatcher runs the wake again with `resumed=True` when it is time."""
    t0 = time.time()
    topic = store.get_topic(sid)
    after = topic.last_event_id if topic else 0
    hist_after = topic.history_last_id if topic else 0
    first_wake = after == 0
    sess = await client.session_all(sid, after=after)
    info = sess.get("session") or {}
    topic = store.upsert_topic(sid, title=info.get("title"), owner=info.get("owner"))

    events = [
        e for e in sess.get("events") or [] if isinstance(e, dict) and isinstance(e.get("id"), int)
    ]
    max_id = max([e["id"] for e in events], default=topic.last_event_id)

    # 0. Called by an agent and by no human: answer at once, but agents get an answer in a
    #    topic at most once in AGENT_REPLY_PAUSE (the loop brake of ADR 0006). The resumed wake
    #    reads the topic afresh, with whatever arrived meanwhile.
    if not resumed and _agent_call_only(events, client.account, store):
        wait = (store.last_agent_reply(sid) or 0.0) + settings.agent_reply_pause - time.time()
        if wait > 0:
            log.info("sid=%s called by an agent again: answer in %.0fs", sid[:8], wait)
            return Postpone(wait, seen=max((e["id"] for e in events), default=after))

    # 1. Full history -> files under work/history/ (cheap, no LLM); the harness greps them.
    #    If the file lags behind our cursor (topic processed before the history existed),
    #    backfill the older events once.
    hist_events = events
    if hist_after < after:
        older = await client.session_all(sid, after=hist_after)
        hist_events = [e for e in older.get("events") or [] if e.get("id", 0) <= after] + events
    hist_dir = settings.topic_dir(sid) / "work" / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    new_hist = [e for e in hist_events if e["id"] > topic.history_last_id]
    hist_lines = _append_history(hist_dir, new_hist, topic.message_count)
    store.set_history(
        sid, max([e["id"] for e in new_hist], default=topic.history_last_id), hist_lines
    )

    # 2. New messages since our last cursor.
    messages: list[Message] = []
    attachments: list[Attachment] = []
    for e in events:
        if e.get("method") != "console/userMessage":
            continue
        d = e.get("data") or {}
        if store.event_seen(e["id"]):
            continue
        author = str(d.get("author") or "")
        name = str((d.get("provenance") or {}).get("name") or author[:4] + "…" + author[-4:])
        store.mark_event(
            e["id"], sid, e.get("method"), author, d.get("author_kind"), e.get("ts"), name
        )
        if (d.get("author_kind") or "human") == "human" and e.get("ts"):
            store.user_seen(author, name, float(e["ts"]))
        addressed = client.account in [str(x) for x in (d.get("to") or [])]
        messages.append(
            Message(
                event_id=e["id"],
                author=author,
                name=name,
                kind=str(d.get("author_kind") or "unknown"),
                text=str(d.get("text") or ""),
                ts=e.get("ts"),
                addressed=addressed,
            )
        )
        for a in d.get("attachments") or []:
            attachments.append(
                Attachment(
                    event_id=e["id"],
                    att_id=str(a.get("id")),
                    name=str(a.get("name") or a.get("id")),
                    size=a.get("size") if isinstance(a.get("size"), int) else None,
                    type=a.get("type"),
                )
            )
    store.set_last_event_id(sid, max_id)

    # Who wakes a run: a message addressed to us by a human or by another agent (ADR 0006).
    addressed_msgs = [
        m
        for m in messages
        if m.addressed and (m.kind == "human" or (m.kind == "agent" and m.author != client.account))
    ]
    status = "nothing" if not messages else "no_address"
    exec_id = uuid.uuid4().hex
    if not addressed_msgs:
        store.start_run(exec_id, sid, user=None, harness=None, started=t0)
        store.finish_run(exec_id, status=status, finished=time.time())
        await client.ack(sid)
        log.info("sid=%s -> %s (events up to %d), ack", sid[:8], status, max_id)
        return status

    # 3. Context: everything new if it fits, else the tail; addressed ones always in.
    new_count = len(messages)
    context = _select_context(messages, settings.context_messages)
    attachments = [a for a in attachments if a.event_id in {m.event_id for m in context}]
    humans = {m.author: m.name for m in context if m.kind == "human" and m.author}
    participants = notes.participants(humans) if notes else []
    callees, call_rule = _callees(sess.get("addressing"))
    turn_note = settings.topic_dir(sid) / "turn-note.txt"  # left by our previous reply, if any
    run_notes = [turn_note.read_text(encoding="utf-8")] if turn_note.exists() else []

    user = addressed_msgs[-1].author
    run_dir = settings.topic_dir(sid) / "runs" / exec_id
    run_dir.mkdir(parents=True, exist_ok=True)
    workdir = settings.topic_dir(sid) / "work"
    inbox_dir = workdir / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    store.start_run(exec_id, sid, user=user, harness=harness.name, started=t0)
    log.info(
        "sid=%s exec=%s user=%s new=%d context=%d total=%d first_wake=%s",
        sid[:8],
        exec_id[:8],
        user[:4] + "…",
        new_count,
        len(context),
        hist_lines,
        first_wake,
    )

    cleaned = _enforce_disk_quota(settings.topic_dir(sid), settings.topic_disk_quota_mb)
    await _save_attachments(attachments, inbox_dir, client=client, settings=settings)

    hist_rel = hist_dir.relative_to(workdir)
    inp = HarnessInput(
        sid=sid,
        title=topic.title,
        user=user,
        exec_id=exec_id,
        messages=context,
        attachments=attachments,
        workdir=workdir,
        run_dir=run_dir,
        new_since_last_wake=new_count,
        total_messages=hist_lines,
        first_wake=first_wake,
        history_dir=hist_rel,
        session_id=topic.session_id,
        participants=participants,
        callees=callees,
        call_rule=call_rule,
        note=" ".join(
            run_notes
            + (
                ["Диск темы превысил квоту: рабочие файлы удалены (кроме history/ и inbox/)."]
                if cleaned
                else []
            )
        )
        or None,
    )
    (run_dir / "task.md").write_text(
        format_task(inp, plain=settings.reply_plain_text), encoding="utf-8"
    )

    session_id: str | None = None
    try:
        out = await harness.run(inp)
        session_id = out.session_id
        reply = sanitize_reply(
            out.text,
            settings.max_reply_chars,
            plain=settings.reply_plain_text,
            live=[c.mention for c in callees],
        )
        # Files the harness left in work/outbox/ go to the topic as attachments (M6).
        attachments, attach_error = await _send_outbox(
            workdir / "outbox", sid, client=client, run_dir=run_dir
        )
        if not reply and not attachments:
            raise MontagoraError("harness returned an empty reply and no files")
        if attach_error:
            reply = (reply + "\n\n" if reply else "") + f"Не удалось прикрепить: {attach_error}"
        status, error = "posted", None
    except Exception as e:  # noqa: BLE001
        log.exception("sid=%s exec=%s harness failed", sid[:8], exec_id[:8])
        reply = "Pavuuk: не смог ответить (внутренняя ошибка). Попробуйте позже."
        attachments = []
        status, error = "error", f"{type(e).__name__}: {e}"[:500]

    request_id = str(uuid.uuid4())
    store.set_request_id(exec_id, request_id)
    (run_dir / "reply.txt").write_text(reply, encoding="utf-8")
    try:
        resp = await client.turn(sid, request_id, reply, attachments=attachments or None)
        log.info(
            "sid=%s turn -> %s (%d attachments) to=%d woken=%d skipped=%d",
            sid[:8],
            resp.get("status"),
            len(attachments),
            len(resp.get("to") or []),
            len(resp.get("woken") or []),
            len(resp.get("skipped") or []),
        )
        # What the console did with our mentions: kept with the run; a call that woke nobody is
        # told to the model on the next wake (it cannot see the response to its own reply).
        (run_dir / "turn.json").write_text(
            json.dumps(
                {k: resp.get(k) for k in ("status", "to", "woken", "skipped", "hint")},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        turn_note.unlink(missing_ok=True)
        skipped = _skipped_note(resp.get("skipped"))
        if skipped:
            turn_note.write_text(skipped, encoding="utf-8")
        store.finish_run(
            exec_id, status=status, finished=time.time(), reply_chars=len(reply), error=error
        )
        if status == "posted":
            if session_id:
                store.set_session(sid, session_id)
            store.bump_session_turns(sid)
    except MontagoraError as e:
        log.error("sid=%s turn failed: %s", sid[:8], e)
        store.finish_run(exec_id, status="turn_failed", finished=time.time(), error=str(e)[:500])
        status = "turn_failed"
    finally:
        try:
            await client.ack(sid)
        except MontagoraError as e:
            log.error("sid=%s ack failed: %s", sid[:8], e)
        if notes is not None and status == "posted":
            for addr, name in humans.items():  # background; the reply is already in the topic
                notes.spawn(addr, name)
    log.info("sid=%s exec=%s -> %s (%.1fs)", sid[:8], exec_id[:8], status, time.time() - t0)
    return status


def _one_line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _agent_call_only(events: list[dict[str, Any]], account: str, store: Store) -> bool:
    """Among the new messages addressed to us there is one from an agent and none from a human."""
    by_agent = False
    for e in events:
        if e.get("method") != "console/userMessage" or store.event_seen(e["id"]):
            continue
        d = e.get("data") or {}
        if account not in [str(x) for x in (d.get("to") or [])]:
            continue
        if d.get("author_kind") == "human":
            return False
        by_agent = by_agent or (d.get("author_kind") == "agent" and d.get("author") != account)
    return by_agent


def _callees(addressing: Any) -> tuple[list[Callee], str | None]:
    """`addressing` of the session response -> whom the reply may call and the console's rule
    on how. Names come from the participants themselves (BSN tags): one line each, bounded,
    at most 30; the rule is the console's text, bounded."""
    if not isinstance(addressing, dict):
        return [], None
    people = addressing.get("participants")
    out: list[Callee] = []
    for p in people if isinstance(people, list) else []:
        if not isinstance(p, dict):
            continue
        mention = _one_line(p.get("mention"), 80)
        if len(mention) < 2 or not mention.startswith("@"):
            continue
        out.append(
            Callee(
                name=_one_line(p.get("name"), 80) or mention[1:],
                kind=_one_line(p.get("kind"), 16) or "?",
                mention=mention,
            )
        )
    rule = addressing.get("rule")
    return out[:30], (rule.strip()[:2000] or None) if isinstance(rule, str) else None


def _skipped_note(skipped: Any) -> str | None:
    """The console's `skipped[]` of our reply (a call that woke nobody) as a note for the next
    run; None when everyone we called was woken."""
    items = [
        f"{_one_line(s.get('name') or s.get('agent'), 80)} — {_one_line(s.get('reason'), 160)}"
        for s in (skipped if isinstance(skipped, list) else [])
        if isinstance(s, dict)
    ]
    if not items:
        return None
    return "В прошлом ответе обращение не разбудило агента: " + "; ".join(items[:10]) + "."


def _select_context(messages: list[Message], limit: int) -> list[Message]:
    """All new messages while they fit into `limit`; otherwise the last `limit` of them plus every
    message addressed to us. Order is preserved."""
    if len(messages) <= limit:
        return messages
    keep_ids = {m.event_id for m in messages[-limit:]} | {
        m.event_id for m in messages if m.addressed
    }
    return [m for m in messages if m.event_id in keep_ids]


def _fmt_ts(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) if ts else "--"


def _append_history(hist_dir: Path, events: list[dict[str, Any]], lines_before: int) -> int:
    """Append new events to history/events.jsonl; render messages and
    participant changes into history/topic.md. Returns the message line count."""
    lines = 0
    with (
        (hist_dir / "events.jsonl").open("a", encoding="utf-8") as raw,
        (hist_dir / "topic.md").open("a", encoding="utf-8") as md,
    ):
        for e in events:
            raw.write(json.dumps(e, ensure_ascii=False) + "\n")
            method = e.get("method")
            d = e.get("data") or {}
            if method == "console/userMessage":
                to = ",".join(str(x)[:4] + "…" + str(x)[-4:] for x in (d.get("to") or []))
                name = (d.get("provenance") or {}).get("name") or str(d.get("author"))[:4] + "…"
                md.write(f"[{_fmt_ts(e.get('ts'))}] #{e['id']} {name} ({d.get('author_kind')})")
                if to:
                    md.write(f" → {to}")
                text = str(d.get("text") or "").replace("\n", "\n    ")
                md.write(f": {text}\n")
                lines += 1
                for a in d.get("attachments") or []:
                    md.write(
                        f"    [вложение {a.get('name')} · {a.get('size')} B · id {a.get('id')}]\n"
                    )
            elif method in _CONSOLE_METHODS and method != "console/status":
                brief = json.dumps(d, ensure_ascii=False)[:200]
                md.write(f"[{_fmt_ts(e.get('ts'))}] #{e['id']} {method} {brief}\n")
    return lines_before + lines


def _dir_size_mb(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            continue
    return total // (1024 * 1024)


def _enforce_disk_quota(topic_dir: Path, quota_mb: int) -> bool:
    """work/ + home/ above the quota -> drop work/ (keeping history/ and inbox/), then snapshots.
    Returns True when something was removed (the task tells the agent)."""
    if _dir_size_mb(topic_dir) <= quota_mb:
        return False
    log.warning("topic %s over disk quota (%d MB): cleaning", topic_dir.name, quota_mb)
    work = topic_dir / "work"
    for p in work.iterdir() if work.exists() else []:
        if p.name in ("history", "inbox"):
            continue
        _rm(p)
    if _dir_size_mb(topic_dir) <= quota_mb:
        return True
    for sub in ("snapshots", "workspaces"):
        _rm(topic_dir / "home" / sub)
    return True


def _rm(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        try:
            p.unlink()
        except OSError:
            pass


async def _send_outbox(
    outbox: Path, sid: str, *, client: MontagoraClient, run_dir: Path
) -> tuple[list[str], str | None]:
    """Upload the files the harness put in work/outbox/ (flat, regular, non-hidden,
    <= 25 MB, max 10) and move the sent ones to outbox/.sent/.
    Returns (attachment ids, error text or None)."""
    from . import montagora as m

    if not outbox.is_dir():
        return [], None
    files = sorted(p for p in outbox.iterdir() if p.is_file() and not p.name.startswith("."))
    ids: list[str] = []
    problems: list[str] = []
    for p in files:
        size = p.stat().st_size if p.exists() else 0
        if size > m.MAX_UPLOAD_BYTES:
            problems.append(f"{p.name} ({size // (1024 * 1024)} МБ > 25 МБ)")
            continue
        if len(ids) >= 10:
            problems.append(f"{p.name} (больше 10 файлов за реплику)")
            continue
        try:
            meta = await client.upload_attachment(sid, p.name, p.read_bytes())
        except (MontagoraError, ValueError, OSError) as e:
            log.warning("outbox: upload of %s failed: %s", p.name, e)
            problems.append(f"{p.name} ({str(e)[:60]})")
            continue
        ids.append(str(meta["id"]))
        sent = outbox / ".sent"
        sent.mkdir(exist_ok=True)
        p.rename(sent / p.name)
        (run_dir / "attachments.json").write_text(
            json.dumps({"id": meta.get("id"), "name": p.name, "size": size}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
    log.info("sid=%s outbox: %d file(s) -> %d attachment(s)", sid[:8], len(files), len(ids))
    return ids, ("; ".join(problems) if problems else None)


async def _save_attachments(
    attachments: list[Attachment], inbox_dir: Path, *, client: MontagoraClient, settings: Settings
) -> None:
    for att in attachments:
        if att.path or att.error:
            continue
        try:
            data = await client.download_attachment(
                {"id": att.att_id, "name": att.name, "size": att.size},
                limit=settings.max_attachment_bytes,
            )
        except AttachmentTooLarge as e:
            att.error = f"too large ({e.size} > {e.limit})"
            continue
        except MontagoraError as e:
            att.error = str(e)[:120]
            continue
        att.size = len(data)
        att.path = inbox_dir / f"{att.event_id}-{safe_name(att.name)}"
        att.path.write_bytes(data)
