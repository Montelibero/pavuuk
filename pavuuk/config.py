"""Runtime settings from the environment (.env for local runs)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    # Montagora
    montagora_host: str
    stellar_secret: str
    inbox_wait: int = 25
    inbox_timeout: float = 40.0
    turn_retries: int = 3
    # runtime
    data_dir: Path = ROOT / "data"
    listen_admin: str = "127.0.0.1:18768"
    max_concurrent_runs: int = 2
    harness: str = "echo"  # echo (no LLM) | freehand (later)
    log_level: str = "INFO"
    # reply shaping
    max_reply_chars: int = 4000
    max_attachment_bytes: int = 10 * 1024 * 1024
    context_messages: int = (
        10  # last N messages of a topic given to the harness; full history stays on disk
    )

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        load_dotenv(env_file or ROOT / ".env")
        host = os.environ.get("MONTAGORA_HOST", "https://aination.center").rstrip("/")
        return cls(
            montagora_host=host,
            stellar_secret=os.environ.get("STELLAR_SECRET", ""),
            inbox_wait=_int("INBOX_WAIT", 25),
            inbox_timeout=_float("INBOX_TIMEOUT", 40.0),
            turn_retries=_int("TURN_RETRIES", 3),
            data_dir=Path(os.environ.get("DATA_DIR", str(ROOT / "data"))),
            listen_admin=os.environ.get("LISTEN_ADMIN", "127.0.0.1:18768"),
            max_concurrent_runs=_int("MAX_CONCURRENT_RUNS", 2),
            harness=os.environ.get("PAVUUK_HARNESS", "echo"),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
            max_reply_chars=_int("MAX_REPLY_CHARS", 4000),
            max_attachment_bytes=_int("MAX_ATTACHMENT_BYTES", 10 * 1024 * 1024),
            context_messages=_int("CONTEXT_MESSAGES", 10),
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pavuuk.db"

    @property
    def topics_dir(self) -> Path:
        return self.data_dir / "topics"

    def topic_dir(self, sid: str) -> Path:
        return self.topics_dir / sid
