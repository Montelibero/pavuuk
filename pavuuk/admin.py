"""Admin surface: one JSON document with everything we count, and an HTML page rendered from it.

JSON (`/stats`): overview, listener, topics (dialogs), users, runs, LLM usage, per-user limits, egress.
HTML (`/`): the same data as tables. Both are localhost-only (docs/runbooks/production.md).
"""

from __future__ import annotations

import html
import time
from typing import Any

from .config import Settings
from .store import Store

LIMIT_WINDOWS = (
    ("hour", "limit_usd_per_hour", 3600.0),
    ("day", "limit_usd_per_day", 86400.0),
    ("week", "limit_usd_per_week", 604800.0),
)
ACTIVE_AFTER = 7 * 86400  # a topic is "active" if updated within a week


def build_stats(
    store: Store,
    settings: Settings,
    *,
    account: str,
    logged_in: bool,
    harness: str,
    active_wakes: int,
    listener: dict[str, Any],
    egress: dict[str, Any] | None,
    started_at: float,
    build: dict[str, str] | None = None,
    user: str | None = None,
    hours: float | None = None,
) -> dict[str, Any]:
    now = time.time()
    build = build or {"version": "dev", "commit": "unknown", "date": "unknown"}
    since = now - hours * 3600 if hours else None
    since_day = now - 86400
    since_week = now - 7 * 86400

    topics = store.topics_summary()
    for t in topics:
        t["active"] = bool(t["updated"] and now - t["updated"] < ACTIVE_AFTER)
        t["age_days"] = round((now - t["created"]) / 86400, 1) if t.get("created") else None
    users = store.users_summary()
    usage_all = store.usage_totals(user=user, since=since)
    for u in usage_all:
        u["cost_usd"] = round(u.pop("cost_micro") / 1e6, 6)
    cost_by_user: dict[str, float] = {}
    for u in store.usage_totals():
        cost_by_user[u["user"]] = cost_by_user.get(u["user"], 0.0) + u["cost_micro"] / 1e6
    for u in users:
        if user and u["author"] != user:
            continue
        u["cost_usd"] = round(cost_by_user.get(u["author"], 0.0), 6)
        u["windows"] = store.usage_windows(u["author"])
        note = settings.data_dir / "users" / f"{u['author']}.md"
        u["notes"] = {
            "path": str(note),
            "exists": note.exists(),
            "bytes": note.stat().st_size if note.exists() else 0,
        }
    limits_cfg = {name: getattr(settings, attr) for name, attr, _ in LIMIT_WINDOWS}
    for u in users:
        for name, _, _ in LIMIT_WINDOWS:
            u["windows"].setdefault(name, {})["limit_usd"] = limits_cfg[name]

    cost_today = sum(r["cost_micro"] for r in store.usage_totals(since=since_day)) / 1e6
    cost_week = sum(r["cost_micro"] for r in store.usage_totals(since=since_week)) / 1e6
    runs_per_day = store.runs_per_day(14)
    usage_per_day = store.usage_per_day(14)
    for r in usage_per_day:
        r["cost_usd"] = round(r.pop("cost_micro") / 1e6, 6)

    human_users = [u for u in users if not (user and u["author"] != user)]
    return {
        "account": account,
        "logged_in": logged_in,
        "harness": harness,
        "build": build,
        "version": build["version"],
        "uptime_s": round(now - started_at, 1),
        "now": now,
        "active_wakes": active_wakes,
        "listener": listener,
        "topics": {
            "total": len(topics),
            "active_7d": sum(1 for t in topics if t["active"]),
            "with_session": sum(1 for t in topics if t.get("session_id")),
            "items": topics,
        },
        "users": {
            "total": len(human_users),
            "with_notes": sum(1 for u in human_users if u["notes"]["exists"]),
            "items": human_users,
        },
        "runs": {
            "by_status": store.run_counts(),
            "per_day": runs_per_day,
            "recent": store.recent_runs(),
        },
        "usage": {
            "by_user_model_status": usage_all,
            "per_day": usage_per_day,
            "cost_today_usd": round(cost_today, 6),
            "cost_7d_usd": round(cost_week, 6),
        },
        "limits": {
            "per_user_usd": limits_cfg,
            "per_run": {"calls": settings.exec_max_calls, "usd": settings.exec_max_usd},
        },
        "egress": egress,
    }


# ----------------------------------------------------------------------------- HTML

_CSS = """
body{font:14px/1.45 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;background:#0f1115;color:#e6e8ee;margin:0;padding:20px 24px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:22px 0 8px;color:#9ecbff}
.sub{color:#8a91a5;font-size:12px}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin:12px 0}
.card{background:#171a21;border:1px solid #262b36;border-radius:8px;padding:10px 14px;min-width:130px}
.card b{font-size:20px;display:block}.card span{color:#8a91a5;font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px;margin-bottom:6px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #222732;vertical-align:top}
th{color:#8a91a5;font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
code{font:12px/1.3 ui-monospace,Menlo,Consolas,monospace;color:#c9d4e3;background:#171a21;padding:1px 4px;border-radius:4px}
.ok{color:#5ad68a}.bad{color:#ff7a7a}.warn{color:#f3c969}
a{color:#9ecbff}.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _fmt_ts(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) + "Z" if ts else "—"


def _short(addr: str | None) -> str:
    return (addr[:4] + "…" + addr[-4:]) if addr and len(addr) > 10 else (addr or "—")


def render_html(st: dict[str, Any]) -> str:
    t, u, r, us = st["topics"], st["users"], st["runs"], st["usage"]
    li = st.get("listener") or {}
    eg = st.get("egress") or {}
    out = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='refresh' content='30'><title>pavuuk · admin</title>"
        f"<style>{_CSS}</style></head><body>",
        f"<h1>pavuuk <span class='sub'>v{_e(st['build']['version'])}</span> · <span class='sub'>{_e(st['account'])}</span></h1>",
        f"<div class='sub'>harness {_e(st['harness'])} · up {int(st['uptime_s'] // 60)} min · "
        f"logged in: <span class='{'ok' if st['logged_in'] else 'bad'}'>{st['logged_in']}</span> · "
        f"active wakes: {st['active_wakes']} · last poll: {_e(_fmt_ts(li.get('last_poll_at')))} · "
        f"polls: {li.get('polls', 0)} · last wake: {_e(_fmt_ts(li.get('last_wake_at')))} · "
        f"<a href='/stats'>JSON</a> · <a href='/health'>health</a> · автообновление 30 с</div>",
        "<div class='cards'>",
        f"<div class='card'><b>{t['total']}</b><span>диалогов всего</span></div>",
        f"<div class='card'><b>{t['active_7d']}</b><span>активных за 7 дней</span></div>",
        f"<div class='card'><b>{t['with_session']}</b><span>с сессией харнесса</span></div>",
        f"<div class='card'><b>{u['total']}</b><span>пользователей</span></div>",
        f"<div class='card'><b>{u['with_notes']}</b><span>файлов заметок</span></div>",
        f"<div class='card'><b>{us['cost_today_usd']:.4f}</b><span>USD сегодня</span></div>",
        f"<div class='card'><b>{us['cost_7d_usd']:.4f}</b><span>USD за 7 дней</span></div>",
        f"<div class='card'><b>{eg.get('connections', 0)}/{eg.get('denied', 0)}</b><span>egress: соединений / отказов</span></div>",
        "</div>",
        f"<div class='sub'>прогоны: {' · '.join(f'{k} {v}' for k, v in r['by_status'].items()) or '—'}"
        f" · egress байты: ↑{(eg.get('bytes_in', 0) or 0) // 1024} КБ ↓{(eg.get('bytes_out', 0) or 0) // 1024} КБ"
        f" · лимиты: {', '.join(f'{k} ${v:g}' for k, v in st['limits']['per_user_usd'].items())} на пользователя; "
        f"{st['limits']['per_run']['calls']} вызовов / ${st['limits']['per_run']['usd']:g} на прогон</div>",
    ]

    out.append(
        "<h2>Пользователи</h2><table><tr><th>имя</th><th>счёт</th><th>реплик</th><th>первое / последнее</th><th>USD всего</th><th>час / день / неделя (использовано из лимита)</th><th>заметки</th></tr>"
    )
    for x in u["items"]:
        w = x.get("windows") or {}
        cells = []
        for name in ("hour", "day", "week"):
            ww = w.get(name) or {}
            cells.append(f"{ww.get('used_usd', 0):.3f}/{ww.get('limit_usd', 0):g}")
        notes = x.get("notes") or {}
        n = (
            f"<span class='ok'>{notes['bytes']} B</span>"
            if notes.get("exists")
            else "<span class='warn'>нет</span>"
        )
        out.append(
            f"<tr><td>{_e(x.get('name') or _short(x['author']))}<br><span class='sub mono'>{_e(_short(x['author']))}</span></td>"
            f"<td class='mono'>{_e(_short(x['author']))}</td><td>{x['messages']}</td>"
            f"<td class='sub'>{_e(_fmt_ts(x['first_seen']))}<br>{_e(_fmt_ts(x['last_seen']))}</td>"
            f"<td>{x.get('cost_usd', 0):.4f}</td><td class='mono'>{' / '.join(cells)}</td><td>{n}</td></tr>"
        )
    if not u["items"]:
        out.append("<tr><td colspan='7' class='sub'>пока никого</td></tr>")
    out.append("</table>")

    out.append(
        "<h2>Диалоги (темы)</h2><table><tr><th>тема</th><th>sid</th><th>реплик в истории</th><th>ходов сессии</th><th>прогонов</th><th>последний статус</th><th>обновлена</th><th>возраст, дн</th></tr>"
    )
    for x in t["items"]:
        flag = "<span class='ok'>●</span>" if x["active"] else "<span class='sub'>○</span>"
        out.append(
            f"<tr><td>{flag} {_e(x.get('title') or '—')}</td><td class='mono'>{_e(x['sid'][:8])}…</td>"
            f"<td>{x.get('message_count', 0)}</td><td>{x.get('session_turns', 0)}</td><td>{x.get('runs', 0)}</td>"
            f"<td>{_e(x.get('last_status') or '—')}</td><td class='sub'>{_e(_fmt_ts(x.get('updated')))}</td>"
            f"<td>{x.get('age_days', 0)}</td></tr>"
        )
    if not t["items"]:
        out.append("<tr><td colspan='8' class='sub'>пока ни одной</td></tr>")
    out.append("</table>")

    out.append(
        "<h2>LLM: по пользователю / модели / статусу</h2><table><tr><th>user</th><th>модель</th><th>статус</th><th>вызовов</th><th>prompt</th><th>completion</th><th>cached</th><th>USD</th></tr>"
    )
    for x in us["by_user_model_status"]:
        out.append(
            f"<tr><td class='mono'>{_e(_short(x['user']))}</td><td>{_e(x['model'])}</td><td>{_e(x['status'])}</td>"
            f"<td>{x['calls']}</td><td>{x.get('prompt_tokens') or 0}</td><td>{x.get('completion_tokens') or 0}</td>"
            f"<td>{x.get('cached_tokens') or 0}</td><td>{x['cost_usd']:.4f}</td></tr>"
        )
    if not us["by_user_model_status"]:
        out.append("<tr><td colspan='8' class='sub'>вызовов ещё не было</td></tr>")
    out.append("</table>")

    out.append(
        "<h2>LLM по дням (14 дней)</h2><table><tr><th>день</th><th>user</th><th>модель</th><th>вызовы</th><th>токены in/out</th><th>USD</th></tr>"
    )
    for x in us["per_day"]:
        out.append(
            f"<tr><td>{_e(x['day'])}</td><td class='mono'>{_e(_short(x['user']))}</td><td>{_e(x['model'])}</td>"
            f"<td>{x['calls']}</td><td>{x.get('prompt_tokens') or 0}/{x.get('completion_tokens') or 0}</td>"
            f"<td>{x['cost_usd']:.4f}</td></tr>"
        )
    if not us["per_day"]:
        out.append("<tr><td colspan='6' class='sub'>—</td></tr>")
    out.append("</table>")

    out.append(
        "<h2>Прогоны по дням</h2><table><tr><th>день</th><th>статус</th><th>штук</th><th>средняя длительность, с</th></tr>"
    )
    for x in r["per_day"]:
        out.append(
            f"<tr><td>{_e(x['day'])}</td><td>{_e(x['status'])}</td><td>{x['n']}</td><td>{(x.get('avg_s') or 0):.1f}</td></tr>"
        )
    if not r["per_day"]:
        out.append("<tr><td colspan='4' class='sub'>—</td></tr>")
    out.append("</table>")

    out.append(
        "<h2>Последние прогоны</h2><table><tr><th>начало</th><th>тема</th><th>user</th><th>харнесс</th><th>статус</th><th>символов</th><th>ошибка</th></tr>"
    )
    for x in r["recent"][:15]:
        out.append(
            f"<tr><td class='sub'>{_e(_fmt_ts(x.get('started')))}</td><td class='mono'>{_e((x.get('sid') or '')[:8])}…</td>"
            f"<td class='mono'>{_e(_short(x.get('user')))}</td><td>{_e(x.get('harness') or '—')}</td>"
            f"<td class='{('ok' if x.get('status') == 'posted' else ('bad' if 'fail' in (x.get('status') or '') or x.get('status') == 'error' else ''))}'>{_e(x.get('status'))}</td>"
            f"<td>{x.get('reply_chars') or ''}</td><td class='sub'>{_e((x.get('error') or '')[:80])}</td></tr>"
        )
    out.append("</table>")

    if eg:
        out.append(
            "<h2>Egress (интернет из песка)</h2><table><tr><th>время</th><th>статус</th><th>host:port</th><th>детали</th></tr>"
        )
        for x in eg.get("recent", [])[-20:][::-1]:
            out.append(
                f"<tr><td class='sub'>{_e(x.get('ts'))}</td><td class='{('bad' if x.get('status') == 'denied' else '')}'>{_e(x.get('status'))}</td><td class='mono'>{_e(x.get('host'))}:{_e(x.get('port'))}</td><td class='sub'>{_e(x.get('detail'))}</td></tr>"
            )
        out.append("</table>")
    out.append(_footer(st["build"]))
    out.append("</body></html>")
    return "".join(out)


REPO_URL = "https://github.com/Montelibero/pavuuk"


def _footer(b: dict[str, str]) -> str:
    commit = (b or {}).get("commit") or "unknown"
    short = commit[:12]
    if commit == "unknown":
        link = _e(short)
    else:
        link = f"<a href='{REPO_URL}/commit/{_e(commit)}'>{_e(short)}</a>"
    return (
        f"<div class='sub' style='margin-top:24px'>pavuuk v{_e(b.get('version'))} · commit {link} · "
        f"собрано {_e(b.get('date'))} · <a href='{REPO_URL}'>{REPO_URL}</a> · "
        f"<a href='/stats'>JSON</a></div>"
    )
