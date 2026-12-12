"""Runtime settings from the environment (.env for local runs)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _parse_json_object(raw: str) -> tuple[tuple[str, Any], ...]:
    """MAINTENANCE_EXTRA_BODY='{"reasoning_effort": "low"}' -> tuple of items; invalid -> ()."""
    import json

    raw = (raw or "").strip()
    if not raw:
        return ()
    try:
        obj = json.loads(raw)
    except ValueError:
        return ()
    return tuple(obj.items()) if isinstance(obj, dict) else ()


def _parse_multiplier(item: str) -> tuple[str, float]:
    name, _, mult = item.partition(":")
    return name.strip(), float(mult.strip() or 1.0)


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
    harness: str = "echo"  # echo (no LLM) | freehand (in bwrap, through the proxy)
    log_level: str = "INFO"
    # reply shaping and context
    max_reply_chars: int = 4000
    # REPLY_PLAIN_TEXT=1 strips markdown to plain text (fallback mode); the console renders markdown
    reply_plain_text: bool = False
    max_attachment_bytes: int = 10 * 1024 * 1024
    # minimum seconds between our answers to agents in one topic (ADR 0006)
    agent_reply_pause: float = 300.0
    context_messages: int = (
        10  # last N messages of a topic in the context; full history stays on disk
    )
    run_timeout: float = 1800.0  # one harness run, seconds (builds take time)
    # sandbox resources (docs/architecture.md §4.2): the bubble must not starve others
    egress_quota_mb: int = 2048  # internet bytes per run, enforced by the in-sandbox forwarder
    tmpfs_mb: int = 512  # /tmp inside the sandbox is RAM: bound it
    max_file_mb: int = 500  # RLIMIT_FSIZE inside the sandbox
    max_procs: int = 256
    topic_disk_quota_mb: int = 2000  # work/ + home/ per topic; exceeded -> work/ is cleaned
    # user notes (docs/architecture.md §5.7, backlog 2.1): per-user memory files
    notes_enabled: bool = True
    notes_max_lines: int = 40
    notes_max_bytes: int = 4096
    notes_new_user_messages: int = 20  # "new user" until this many messages ...
    notes_new_user_days: int = 7  # ... and this many days since first seen
    notes_sleep_hours: int = 24  # established users: refresh at most this often
    notes_top_lines: int = 5  # facts per participant shown in the task header
    notes_max_tokens: int = (
        16000  # generous: reasoning models think first; 0 = no limit on the maintenance call
    )
    maintenance_extra_body: tuple[
        tuple[str, Any], ...
    ] = ()  # extra request fields (JSON env), see docs
    # LLM proxy (docs/architecture.md §5)
    llm_base_url: str = ""  # OpenAI-compatible router, e.g. https://router.internal/v1
    llm_api_key: str = ""  # lives only here and in the proxy's memory
    llm_models: tuple[str, ...] = ()  # ordered fallback chain, primary first
    proxy_uds: str = ""  # e.g. /run/pavuuk/proxy.sock; empty = proxy disabled
    upstream_ttfb_timeout: float = 30.0  # no first byte for this long -> next model
    price_in_per_m: float = 1.0  # USD per 1M prompt tokens (cache miss), flash tier
    price_cached_in_per_m: float = 0.1
    price_out_per_m: float = 5.0
    model_price_multipliers: tuple[tuple[str, float], ...] = ()
    limit_usd_per_hour: float = 10.0
    limit_usd_per_day: float = 100.0
    limit_usd_per_week: float = 500.0
    exec_max_calls: int = 40
    exec_max_usd: float = 3.0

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
            reply_plain_text=os.environ.get("REPLY_PLAIN_TEXT", "1").strip()
            not in ("0", "false", "no"),
            max_attachment_bytes=_int("MAX_ATTACHMENT_BYTES", 10 * 1024 * 1024),
            agent_reply_pause=_float("AGENT_REPLY_PAUSE", 300.0),
            context_messages=_int("CONTEXT_MESSAGES", 10),
            run_timeout=_float("RUN_TIMEOUT", 1800.0),
            egress_quota_mb=_int("EGRESS_QUOTA_MB", 2048),
            tmpfs_mb=_int("TMPFS_MB", 512),
            max_file_mb=_int("MAX_FILE_MB", 500),
            max_procs=_int("MAX_PROCS", 256),
            topic_disk_quota_mb=_int("TOPIC_DISK_QUOTA_MB", 2000),
            notes_enabled=os.environ.get("NOTES_ENABLED", "1").strip() not in ("0", "false", "no"),
            notes_max_lines=_int("NOTES_MAX_LINES", 40),
            notes_max_bytes=_int("NOTES_MAX_BYTES", 4096),
            notes_new_user_messages=_int("NOTES_NEW_USER_MESSAGES", 20),
            notes_new_user_days=_int("NOTES_NEW_USER_DAYS", 7),
            notes_sleep_hours=_int("NOTES_SLEEP_HOURS", 24),
            notes_top_lines=_int("NOTES_TOP_LINES", 5),
            notes_max_tokens=_int("NOTES_MAX_TOKENS", 16000),
            maintenance_extra_body=_parse_json_object(os.environ.get("MAINTENANCE_EXTRA_BODY", "")),
            llm_base_url=os.environ.get("LLM_BASE_URL", "").strip(),
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            llm_models=tuple(
                m.strip() for m in os.environ.get("LLM_MODELS", "").split(",") if m.strip()
            ),
            proxy_uds=os.environ.get("PROXY_UDS", "").strip(),
            upstream_ttfb_timeout=_float("UPSTREAM_TTFB_TIMEOUT", 30.0),
            price_in_per_m=_float("PRICE_IN_PER_M", 1.0),
            price_cached_in_per_m=_float("PRICE_CACHED_IN_PER_M", 0.1),
            price_out_per_m=_float("PRICE_OUT_PER_M", 5.0),
            model_price_multipliers=tuple(
                _parse_multiplier(m)
                for m in os.environ.get("MODEL_PRICE_MULTIPLIERS", "").split(",")
                if m.strip()
            ),
            limit_usd_per_hour=_float("LIMIT_USD_PER_HOUR", 10.0),
            limit_usd_per_day=_float("LIMIT_USD_PER_DAY", 100.0),
            limit_usd_per_week=_float("LIMIT_USD_PER_WEEK", 500.0),
            exec_max_calls=_int("EXEC_MAX_CALLS", 40),
            exec_max_usd=_float("EXEC_MAX_USD", 3.0),
        )

    @property
    def egress_uds(self) -> Path | None:
        """Second socket for internet egress; derived from PROXY_UDS when not set explicitly."""
        raw = os.environ.get("PROXY_EGRESS_UDS", "").strip()
        if raw:
            return Path(raw)
        return Path(self.proxy_uds + ".net") if self.proxy_uds else None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pavuuk.db"

    @property
    def topics_dir(self) -> Path:
        return self.data_dir / "topics"

    def topic_dir(self, sid: str) -> Path:
        return self.topics_dir / sid
