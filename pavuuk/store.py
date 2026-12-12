"""SQLite store: topics, seen events, runs. WAL, one connection (single asyncio loop)."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    sid TEXT PRIMARY KEY,
    title TEXT,
    owner TEXT,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    history_last_id INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    session_turns INTEGER NOT NULL DEFAULT 0,
    session_started REAL,
    rotated_at REAL,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events_seen (
    event_id INTEGER PRIMARY KEY,
    sid TEXT NOT NULL,
    method TEXT,
    author TEXT,
    author_kind TEXT,
    ts REAL,
    name TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    exec_id TEXT PRIMARY KEY,
    sid TEXT NOT NULL,
    user TEXT,
    harness TEXT,
    request_id TEXT,
    started REAL NOT NULL,
    finished REAL,
    status TEXT NOT NULL,
    reply_chars INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS runs_sid ON runs (sid, started);
CREATE INDEX IF NOT EXISTS runs_user ON runs (user, started);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    user TEXT NOT NULL,
    sid TEXT,
    exec_id TEXT,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER,
    ttfb_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cached_tokens INTEGER,
    cost_micro INTEGER NOT NULL DEFAULT 0,
    usage_source TEXT,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS usage_user_ts ON usage (user, ts);
CREATE INDEX IF NOT EXISTS usage_exec ON usage (exec_id);
CREATE TABLE IF NOT EXISTS users (
    addr TEXT PRIMARY KEY,
    name TEXT,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    extracted_until_ts REAL,
    extract_count INTEGER NOT NULL DEFAULT 0,
    notes_updated_at REAL
);
"""

# (from_version, to_version, statements) applied in order on an existing database file.
_MIGRATIONS: list[tuple[int, int, list[str]]] = [
    (
        1,
        2,
        [
            "ALTER TABLE topics ADD COLUMN history_last_id INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE topics ADD COLUMN message_count INTEGER NOT NULL DEFAULT 0",
        ],
    ),
    (2, 3, []),  # usage table is created by the schema above (IF NOT EXISTS)
    (3, 4, ["ALTER TABLE events_seen ADD COLUMN name TEXT"]),  # display name of the author
    (4, 5, []),  # users table is created by the schema above (IF NOT EXISTS)
]


@dataclass
class Topic:
    sid: str
    title: str | None
    owner: str | None
    last_event_id: int
    history_last_id: int
    message_count: int
    session_id: str | None
    session_turns: int
    session_started: float | None
    rotated_at: float | None
    created: float
    updated: float


def _row_to_topic(row: sqlite3.Row) -> Topic:
    return Topic(**{k: row[k] for k in Topic.__dataclass_fields__})  # type: ignore[arg-type]


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # Fresh file: the schema above is already the current one.
            self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        else:
            for from_v, to_v, statements in _MIGRATIONS:
                if version == from_v:
                    for stmt in statements:
                        self._db.execute(stmt)
                    self._db.execute(f"PRAGMA user_version={to_v}")
                    version = to_v
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # -- topics ----------------------------------------------------------------------
    def get_topic(self, sid: str) -> Topic | None:
        row = self._db.execute("SELECT * FROM topics WHERE sid=?", (sid,)).fetchone()
        return _row_to_topic(row) if row else None

    def upsert_topic(self, sid: str, *, title: str | None, owner: str | None) -> Topic:
        now = time.time()
        self._db.execute(
            "INSERT INTO topics (sid, title, owner, created, updated) VALUES (?,?,?,?,?) "
            "ON CONFLICT(sid) DO UPDATE SET title=COALESCE(excluded.title, topics.title), "
            "owner=COALESCE(excluded.owner, topics.owner), updated=excluded.updated",
            (sid, title, owner, now, now),
        )
        self._db.commit()
        return self.get_topic(sid)  # type: ignore[return-value]

    def set_last_event_id(self, sid: str, event_id: int) -> None:
        self._db.execute(
            "UPDATE topics SET last_event_id=MAX(last_event_id, ?), updated=? WHERE sid=?",
            (event_id, time.time(), sid),
        )
        self._db.commit()

    def set_history(self, sid: str, history_last_id: int, message_count: int) -> None:
        self._db.execute(
            "UPDATE topics SET history_last_id=MAX(history_last_id, ?), message_count=? "
            "WHERE sid=?",
            (history_last_id, message_count, sid),
        )
        self._db.commit()

    def set_session(self, sid: str, session_id: str | None, *, rotate: bool = False) -> None:
        now = time.time()
        if rotate:
            self._db.execute(
                "UPDATE topics SET session_id=?, session_turns=0, session_started=?, "
                "rotated_at=?, updated=? WHERE sid=?",
                (session_id, now, now, now, sid),
            )
        else:
            self._db.execute(
                "UPDATE topics SET session_id=COALESCE(?, session_id), updated=? WHERE sid=?",
                (session_id, now, sid),
            )
        self._db.commit()

    def bump_session_turns(self, sid: str) -> None:
        self._db.execute(
            "UPDATE topics SET session_turns=session_turns+1, updated=? WHERE sid=?",
            (time.time(), sid),
        )
        self._db.commit()

    # -- events ----------------------------------------------------------------------
    def event_seen(self, event_id: int) -> bool:
        return (
            self._db.execute("SELECT 1 FROM events_seen WHERE event_id=?", (event_id,)).fetchone()
            is not None
        )

    def mark_event(
        self,
        event_id: int,
        sid: str,
        method: str | None,
        author: str | None,
        author_kind: str | None,
        ts: float | None,
        name: str | None = None,
    ) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO events_seen "
            "(event_id, sid, method, author, author_kind, ts, name) VALUES (?,?,?,?,?,?,?)",
            (event_id, sid, method, author, author_kind, ts, name),
        )
        self._db.commit()

    def last_agent_reply(self, sid: str) -> float | None:
        """When we last answered an agent in this topic (a posted run whose caller is an agent)."""
        row = self._db.execute(
            "SELECT MAX(finished) AS ts FROM runs WHERE sid=? AND status IN ('posted', 'error') "
            "AND user IN (SELECT author FROM events_seen WHERE author_kind='agent')",
            (sid,),
        ).fetchone()
        return row["ts"] if row else None

    # -- users (notes) ---------------------------------------------------------------
    def user_seen(self, addr: str, name: str | None, ts: float) -> None:
        if not addr:
            return
        self._db.execute(
            "INSERT INTO users (addr, name, first_seen, last_seen, message_count) "
            "VALUES (?,?,?,?,1) "
            "ON CONFLICT(addr) DO UPDATE SET name=COALESCE(excluded.name, users.name), "
            "first_seen=MIN(users.first_seen, excluded.first_seen), "
            "last_seen=MAX(users.last_seen, excluded.last_seen), "
            "message_count=users.message_count+1",
            (addr, name, ts, ts),
        )
        self._db.commit()

    def get_user(self, addr: str) -> dict | None:
        row = self._db.execute("SELECT * FROM users WHERE addr=?", (addr,)).fetchone()
        return dict(row) if row else None

    def mark_extracted(self, addr: str, until_ts: float, now: float | None = None) -> None:
        self._db.execute(
            "UPDATE users SET extracted_until_ts=MAX(COALESCE(extracted_until_ts, 0), ?), "
            "extract_count=extract_count+1, notes_updated_at=? WHERE addr=?",
            (until_ts, now or time.time(), addr),
        )
        self._db.commit()

    def user_sids_since(self, addr: str, since_ts: float | None) -> list[str]:
        if since_ts is None:
            rows = self._db.execute(
                "SELECT DISTINCT sid FROM events_seen WHERE author=? AND author_kind='human'",
                (addr,),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT DISTINCT sid FROM events_seen "
                "WHERE author=? AND author_kind='human' AND ts>?",
                (addr, since_ts),
            ).fetchall()
        return [r["sid"] for r in rows]

    # -- admin: summaries ------------------------------------------------------------
    def topics_summary(self) -> list[dict]:
        rows = self._db.execute(
            "SELECT t.sid, t.title, t.owner, t.last_event_id, t.message_count, t.session_turns, "
            "t.session_id, t.created, t.updated, "
            "(SELECT COUNT(*) FROM runs r WHERE r.sid=t.sid) AS runs, "
            "(SELECT status FROM runs r WHERE r.sid=t.sid ORDER BY r.started DESC LIMIT 1) "
            "AS last_status FROM topics t ORDER BY t.updated DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def runs_per_day(self, days: int = 14) -> list[dict]:
        since = time.time() - days * 86400
        rows = self._db.execute(
            "SELECT date(started, 'unixepoch') AS day, status, COUNT(*) AS n, "
            "AVG(finished - started) AS avg_s FROM runs WHERE started > ? "
            "GROUP BY day, status ORDER BY day",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]

    def users_summary(self) -> list[dict]:
        rows = self._db.execute(
            "SELECT author, MAX(name) AS name, COUNT(*) AS messages, MIN(ts) AS first_seen, "
            "MAX(ts) AS last_seen FROM events_seen "
            "WHERE author_kind='human' AND author != '' GROUP BY author ORDER BY last_seen DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def usage_per_day(self, days: int = 14) -> list[dict]:
        since = time.time() - days * 86400
        rows = self._db.execute(
            "SELECT date(ts, 'unixepoch') AS day, user, model, COUNT(*) AS calls, "
            "SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, "
            "SUM(cost_micro) AS cost_micro FROM usage WHERE ts > ? "
            "GROUP BY day, user, model ORDER BY day",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]

    def usage_windows(self, user: str) -> dict[str, dict]:
        """Spend of one user inside each limit window (USD) with the window's cap."""
        now = time.time()
        out: dict[str, dict] = {}
        for name, window in (("hour", 3600.0), ("day", 86400.0), ("week", 604800.0)):
            used, oldest = self.user_cost_since(user, now - window)
            out[name] = {
                "used_usd": round(used / 1e6, 6),
                "reset_at": (oldest + window) if oldest else None,
            }
        return out

    # -- runs ------------------------------------------------------------------------
    def start_run(
        self, exec_id: str, sid: str, *, user: str | None, harness: str | None, started: float
    ) -> None:
        self._db.execute(
            "INSERT INTO runs (exec_id, sid, user, harness, started, status) VALUES (?,?,?,?,?,?)",
            (exec_id, sid, user, harness, started, "started"),
        )
        self._db.commit()

    def set_request_id(self, exec_id: str, request_id: str) -> None:
        self._db.execute("UPDATE runs SET request_id=? WHERE exec_id=?", (request_id, exec_id))
        self._db.commit()

    def finish_run(
        self,
        exec_id: str,
        *,
        status: str,
        finished: float,
        reply_chars: int | None = None,
        error: str | None = None,
    ) -> None:
        self._db.execute(
            "UPDATE runs SET status=?, finished=?, reply_chars=?, error=? WHERE exec_id=?",
            (status, finished, reply_chars, error, exec_id),
        )
        self._db.commit()

    def run_counts(self) -> dict[str, int]:
        rows = self._db.execute("SELECT status, COUNT(*) AS n FROM runs GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def recent_runs(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute(
            "SELECT exec_id, sid, user, harness, request_id, status, reply_chars, "
            "error, started, finished FROM runs ORDER BY started DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- usage -----------------------------------------------------------------------
    def record_usage(self, row: dict) -> int:
        cols = (
            "ts",
            "user",
            "sid",
            "exec_id",
            "model",
            "status",
            "latency_ms",
            "ttfb_ms",
            "prompt_tokens",
            "completion_tokens",
            "cached_tokens",
            "cost_micro",
            "usage_source",
            "raw_json",
        )
        cur = self._db.execute(
            f"INSERT INTO usage ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [row.get(c) for c in cols],
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def user_cost_since(self, user: str, since: float) -> tuple[int, float | None]:
        """(sum cost_micro, oldest ts) of a user's usage inside the window."""
        row = self._db.execute(
            "SELECT COALESCE(SUM(cost_micro), 0) AS c, MIN(ts) AS oldest FROM usage "
            "WHERE user=? AND ts>?",
            (user, since),
        ).fetchone()
        return int(row["c"]), row["oldest"]

    def exec_spend(self, exec_id: str) -> tuple[int, int]:
        """(calls, cost_micro) of one run so far."""
        row = self._db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(cost_micro), 0) AS c FROM usage WHERE exec_id=?",
            (exec_id,),
        ).fetchone()
        return int(row["n"]), int(row["c"])

    def usage_totals(self, user: str | None = None, since: float | None = None) -> list[dict]:
        sql = (
            "SELECT user, model, status, COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, "
            "SUM(completion_tokens) AS completion_tokens, SUM(cached_tokens) AS cached_tokens, "
            "SUM(cost_micro) AS cost_micro FROM usage WHERE 1=1"
        )
        args: list = []
        if user:
            sql += " AND user=?"
            args.append(user)
        if since:
            sql += " AND ts>?"
            args.append(since)
        sql += " GROUP BY user, model, status ORDER BY user, model"
        return [dict(r) for r in self._db.execute(sql, args).fetchall()]
