from __future__ import annotations

import time

from pavuuk.store import Store


def test_store_roundtrip(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    assert s.get_topic("s1") is None
    t = s.upsert_topic("s1", title="T", owner="G1")
    assert (t.title, t.owner, t.last_event_id) == ("T", "G1", 0)
    s.set_last_event_id("s1", 10)
    s.set_last_event_id("s1", 3)  # never goes back
    assert s.get_topic("s1").last_event_id == 10
    assert not s.event_seen(5)
    s.mark_event(5, "s1", "console/userMessage", "G2", "human", time.time())
    assert s.event_seen(5)
    now = time.time()
    s.start_run("e1", "s1", user="G2", harness="echo", started=now)
    s.set_request_id("e1", "rid")
    s.finish_run("e1", status="posted", finished=now, reply_chars=12)
    assert s.run_counts() == {"posted": 1}
    assert s.recent_runs()[0]["status"] == "posted"
    s.set_session("s1", "sess-1", rotate=True)
    s.bump_session_turns("s1")
    t = s.get_topic("s1")
    assert (t.session_id, t.session_turns) == ("sess-1", 1)
    s.close()
