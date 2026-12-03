"""Harness interface: what turns a wake into a reply. FreeHand (in bwrap) implements this later."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class Attachment:
    event_id: int
    att_id: str
    name: str
    size: int | None
    type: str | None
    path: Path | None = None  # set once saved under the topic's work/inbox
    error: str | None = None  # set when download failed


@dataclass
class Message:
    event_id: int
    author: str
    name: str
    kind: str  # human | agent
    text: str
    ts: float | None
    addressed: bool  # our account is in `to`


@dataclass
class HarnessInput:
    sid: str
    title: str | None
    user: str  # accounting key: author of the message that woke us
    messages: list[Message]
    attachments: list[Attachment]
    workdir: Path
    run_dir: Path


@dataclass
class HarnessOutput:
    text: str
    session_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


class Harness(Protocol):
    name: str

    async def run(self, inp: HarnessInput) -> HarnessOutput: ...


class EchoHarness:
    """No LLM: reports what it saw. Used for M1 and as a canary."""

    name = "echo"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        humans = [m for m in inp.messages if m.kind == "human"]
        authors = ", ".join(sorted({m.name for m in humans})) or "—"
        last = humans[-1].text if humans else ""
        saved = [a for a in inp.attachments if a.path]
        failed = [a for a in inp.attachments if a.error]
        addressed = sum(m.addressed for m in humans)
        lines = [
            f"Pavuuk (echo, без LLM): реплик от людей — {len(humans)} "
            f"({authors}), обращений ко мне — {addressed}.",
        ]
        if last:
            lines.append(f"Последняя: «{last[:300]}»")
        if saved:
            lines.append(
                "Вложения сохранены: " + ", ".join(f"{a.name} ({a.size or '?'} B)" for a in saved)
            )
        if failed:
            lines.append(
                "Не удалось скачать: " + ", ".join(f"{a.name} ({a.error})" for a in failed)
            )
        return HarnessOutput(text="\n".join(lines), meta={"duration_ms": 0})


_MENTION = re.compile(r"(?<![\w@])@(?=\w)")


def sanitize_reply(text: str, max_chars: int) -> str:
    """Make the reply safe to post: no live @-mentions (they wake console agents),
    bounded length."""
    text = (text or "").strip()
    if not text:
        return text
    text = _MENTION.sub("@\u200b", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def format_task(inp: HarnessInput) -> str:
    """The task text handed to a harness: context header + new messages with authors and files."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    out = [f"# Тема: {inp.title or inp.sid}", f"# Время (UTC): {ts}", "", "## Новые реплики:"]
    for m in inp.messages:
        mark = "→ Pavuuk" if m.addressed else ""
        when = time.strftime("%H:%M", time.gmtime(m.ts)) if m.ts else "--:--"
        out.append(f"[{when}] {m.name} ({m.kind}) {mark}: {m.text}")
    if inp.attachments:
        out.extend(["", "## Вложения:"])
        for a in inp.attachments:
            out.append(f"- {a.name} ({a.type or '?'}, {a.size or '?'} B): {a.path or a.error}")
    out.extend(
        ["", "## Задание: ответь участникам темы. Твоё финальное сообщение уйдёт в тему как есть."]
    )
    return "\n".join(out)
