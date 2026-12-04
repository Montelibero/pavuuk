"""Admin JSON + HTML: what /stats counts and / renders."""

from __future__ import annotations

import time

from pavuuk.admin import build_stats, render_html
from pavuuk.config import Settings
from pavuuk.store import Store


def _filled(tmp_path) -> tuple[Store, Settings]:
    s = Store(tmp_path / "db.sqlite")
    s.upsert_topic("s1", title="Тест", owner="GOWNER")
    s.set_last_event_id("s1", 10)
    s.set_history("s1", 10, 10)
    s.mark_event(1, "s1", "console/userMessage", "GUSER1", "human", time.time(), "Вася")
    s.mark_event(2, "s1", "console/userMessage", "GUSER1", "human", time.time(), "Вася")
    s.mark_event(3, "s1", "console/userMessage", "GBOT", "agent", time.time(), "Бот")
    s.start_run("e1", "s1", user="GUSER1", harness="freehand", started=time.time())
    s.finish_run("e1", status="posted", finished=time.time(), reply_chars=42)
    s.record_usage(
        {
            "ts": time.time(),
            "user": "GUSER1",
            "sid": "s1",
            "exec_id": "e1",
            "model": "m",
            "status": "ok",
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "cached_tokens": 100,
            "cost_micro": 1_090,
            "usage_source": "reported",
        }
    )
    settings = Settings(montagora_host="x", stellar_secret="s", data_dir=tmp_path)
    return s, settings


def test_build_stats_counts(tmp_path):
    s, settings = _filled(tmp_path)
    st = build_stats(
        s,
        settings,
        account="GACC",
        logged_in=True,
        harness="freehand",
        active_wakes=0,
        listener={"polls": 3},
        egress={"connections": 1, "denied": 2, "bytes_in": 10, "bytes_out": 20},
        started_at=time.time() - 5,
    )
    assert (
        st["topics"]["total"] == 1
        and st["topics"]["active_7d"] == 1
        and st["topics"]["with_session"] == 0
    )
    assert st["users"]["total"] == 1  # the agent author is not a human
    u = st["users"]["items"][0]
    assert (
        u["author"] == "GUSER1"
        and u["name"] == "Вася"
        and u["messages"] == 2
        and not u["notes"]["exists"]
    )
    assert u["windows"]["hour"]["used_usd"] > 0 and u["windows"]["day"]["limit_usd"] == 100.0
    assert st["runs"]["by_status"] == {"posted": 1} and st["runs"]["per_day"][0]["n"] == 1
    assert (
        st["usage"]["cost_today_usd"] > 0 and st["usage"]["by_user_model_status"][0]["model"] == "m"
    )
    assert st["limits"]["per_user_usd"]["hour"] == 10.0 and st["egress"]["denied"] == 2
    # filtered by user
    st2 = build_stats(
        s,
        settings,
        account="GACC",
        logged_in=True,
        harness="freehand",
        active_wakes=0,
        listener={},
        egress=None,
        started_at=time.time(),
        user="GUSER1",
    )
    assert st2["users"]["total"] == 1 and len(st2["usage"]["by_user_model_status"]) == 1


def test_render_html(tmp_path):
    s, settings = _filled(tmp_path)
    st = build_stats(
        s,
        settings,
        account="GACC",
        logged_in=True,
        harness="freehand",
        active_wakes=0,
        listener={"polls": 0},
        egress={"connections": 0, "denied": 0, "recent": []},
        started_at=time.time(),
    )
    page = render_html(st)
    assert page.startswith("<!doctype html>") and "pavuuk · admin" in page
    assert "Вася" in page and "Тест" in page and "/stats" in page and "<table>" in page
    assert "&lt;" not in page[:200]  # head not escaped
    s.close()


def test_build_info_from_env_and_in_stats_and_footer(tmp_path, monkeypatch):
    from pavuuk import build_info

    monkeypatch.setenv("PAVUUK_VERSION", "main")
    monkeypatch.setenv("PAVUUK_COMMIT", "5363563b38330c3c5c48dbb5a63df64fbe4f99a4")
    monkeypatch.setenv("PAVUUK_BUILD_DATE", "2026-12-03T20:00:00Z")
    assert build_info()["version"] == "main"
    s, settings = _filled(tmp_path)
    st = build_stats(
        s,
        settings,
        account="GACC",
        logged_in=True,
        harness="freehand",
        active_wakes=0,
        listener={},
        egress=None,
        started_at=time.time(),
        build=build_info(),
    )
    assert st["build"]["commit"].startswith("5363563") and st["version"] == "main"
    page = render_html(st)
    assert (
        "vmain" in page
        and "commit/5363563b38330c3c5c48dbb5a63df64fbe4f99a4" in page
        and "2026-12-03T20:00:00Z" in page
    )
    # without CI args: dev/unknown
    for k in ("PAVUUK_VERSION", "PAVUUK_COMMIT", "PAVUUK_BUILD_DATE"):
        monkeypatch.delenv(k)
    assert build_info() == {"version": "0.1.0", "commit": "unknown", "date": "unknown"}
    s.close()
