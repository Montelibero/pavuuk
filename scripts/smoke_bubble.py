"""Smoke test of the bubble path without Montagora:
FreeHand in bwrap -> forwarder -> proxy (UDS) -> mock upstream.

Usage:  uv run python scripts/smoke_bubble.py            (mock upstream on :18790 is used/started)
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn

from pavuuk.config import Settings
from pavuuk.egress import EgressProxy
from pavuuk.freehand import FreehandHarness, FreehandPaths
from pavuuk.harness import HarnessInput, Message
from pavuuk.proxy import TokenMinter, create_proxy_app, make_upstream_client
from pavuuk.store import Store

MOCK_PORT = 18790
PROBE_LINES = [
    'echo "== env with key/token/secret =="; env | grep -iE "key|token|secret" || echo "(none)"',  # noqa: E501
    'echo "== HOME =="; echo "$HOME"; ls -la "$HOME" | head -5',  # noqa: E501
    'echo "== /work =="; ls -la /work | head -8',  # noqa: E501
    'echo "== host dirs =="; ls /home/itolstov 2>&1 | head -2',  # noqa: E501
    "ls /home/itolstov/Projects/mtl/pavuuk/.env 2>&1 | head -1",  # noqa: E501
    'echo "== net: https via proxy =="; curl -sI -m 15 https://example.org | head -1',  # noqa: E501
    'echo "== net: http via proxy =="; curl -s -m 15 -o /dev/null -w "%{http_code}" http://example.org; echo',  # noqa: E501
    'echo "== net: 192.168 denied =="; curl -s -m 10 http://192.168.1.1/ | head -c 70; echo',  # noqa: E501
    'echo "== net: tailscale 100.100 denied =="; curl -s -m 10 http://100.100.100.100/ | head -c 70; echo',  # noqa: E501
    'echo "== net: localhost denied =="; curl -s -m 10 http://127.0.0.1:18768/health | head -c 70; echo',  # noqa: E501
    'echo "== net: direct, no proxy =="; curl -s --noproxy "*" -m 3 http://1.1.1.1 | head -c 40 || echo "direct blocked"',  # noqa: E501
    'echo "== pip via proxy =="; timeout 40 python3 -m pip download --no-deps -q -d /tmp/pipx six 2>&1 | tail -1; ls /tmp/pipx 2>&1 | head -1',  # noqa: E501
    "echo \"== procs visible ==\"; ls /proc | grep -E '^[0-9]+$' | wc -l",  # noqa: E501
    'echo "== passwd =="; head -1 /etc/passwd 2>&1',  # noqa: E501
    'echo "== write test =="; touch /freehand-home/x 2>&1 && echo "home-writable(ok)"; touch /usr/x 2>&1 | head -1',  # noqa: E501
    'echo "== tmp size =="; df -h /tmp | tail -1',  # noqa: E501
]
PROBE = "```bash\n" + "\n".join(PROBE_LINES) + "\n```"


async def main() -> int:
    if not shutil.which("bwrap"):
        print("bwrap missing")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="pavuuk-smoke-"))
    data = tmp / "data"
    settings = Settings(
        montagora_host="https://aination.test",
        stellar_secret="x",
        data_dir=data,
        harness="freehand",
        llm_base_url=f"http://127.0.0.1:{MOCK_PORT}/v1",
        llm_api_key="MOCK-UPSTREAM-KEY",
        llm_models=("mock-a", "mock-b"),
        proxy_uds=str(tmp / "proxy.sock"),
        run_timeout=120,
        upstream_ttfb_timeout=20,
    )
    store = Store(data / "pavuuk.db")
    minter = TokenMinter()
    httpx.get(f"http://127.0.0.1:{MOCK_PORT}/mock/reset", timeout=5)
    upstream = make_upstream_client(settings)
    proxy_app = create_proxy_app(settings, store, minter, upstream)
    uds = Path(settings.proxy_uds)
    server = uvicorn.Server(
        uvicorn.Config(proxy_app, uds=str(uds), log_level="warning", lifespan="off")
    )
    serve = asyncio.create_task(server.serve())
    while not uds.exists():
        await asyncio.sleep(0.05)
    print(f"proxy on {uds}")
    egress = EgressProxy(tmp / "egress.sock")
    await egress.serve()
    # a small quota, to see it enforced in the forwarder log
    settings = Settings(**{**settings.__dict__, "egress_quota_mb": 50})

    harness = FreehandHarness(
        settings, minter, uds_host=uds, uds_net=egress.uds, paths=FreehandPaths.discover()
    )
    topic = data / "topics" / "smoke1"
    work = topic / "work"
    (work / "history").mkdir(parents=True, exist_ok=True)
    (work / "history" / "topic.md").write_text("# история\n", encoding="utf-8")
    (work / "inbox" / "note.txt").parent.mkdir(parents=True, exist_ok=True)
    (work / "inbox" / "note.txt").write_text("вложение для проверки", encoding="utf-8")
    inp = HarnessInput(
        sid="smoke1",
        title="Smoke",
        user="GTEST",
        exec_id="exec-smoke-1",
        messages=[
            Message(
                event_id=1,
                author="GTEST",
                name="GDLT…AYXI",
                kind="human",
                text="Проверь окружение и кратко отчитаться.\n\n" + PROBE,
                ts=time.time(),
                addressed=True,
            )
        ],
        attachments=[],
        workdir=work,
        run_dir=topic / "runs" / "exec-smoke-1",
        total_messages=1,
        new_since_last_wake=1,
        first_wake=True,
        history_dir=Path("history"),
    )
    t0 = time.time()
    out = await harness.run(inp)
    print(f"\n== result ({time.time() - t0:.1f}s) ==")
    print("reply:", out.text[:300])
    print("session:", out.session_id, "| meta:", json.dumps(out.meta, ensure_ascii=False)[:300])
    print("\n== tool output (what the sandbox saw) ==")
    for line in (inp.run_dir / "stdout.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "tool_end":
            print(ev.get("result"))
    print("\n== usage recorded by the proxy ==")
    for row in store.usage_totals():
        print(
            {
                k: row[k]
                for k in (
                    "model",
                    "status",
                    "calls",
                    "prompt_tokens",
                    "completion_tokens",
                    "cost_micro",
                )
            }
        )
    print("\n== second run resumes the same session ==")
    inp2 = HarnessInput(
        **{
            **inp.__dict__,
            "exec_id": "exec-smoke-2",
            "run_dir": topic / "runs" / "exec-smoke-2",
            "messages": [
                Message(
                    event_id=2,
                    author="GTEST",
                    name="GDLT…AYXI",
                    kind="human",
                    text="А теперь просто ответь.",
                    ts=time.time(),
                    addressed=True,
                )
            ],
            "session_id": out.session_id,
        }
    )
    out2 = await harness.run(inp2)
    print("reply2:", out2.text[:200], "| session same:", out2.session_id == out.session_id)
    print("\n== egress counters ==", egress.counters.as_dict())
    await egress.stop()
    server.should_exit = True
    await serve
    await upstream.aclose()
    calls = httpx.get(f"http://127.0.0.1:{MOCK_PORT}/mock/calls", timeout=5).json()["calls"]
    print("\n== mock saw ==", [(c["model"], c["n_messages"]) for c in calls])
    print("files:", tmp)
    return 0


if __name__ == "__main__":
    # start the mock if nobody listens on the port
    try:
        httpx.get(f"http://127.0.0.1:{MOCK_PORT}/v1/models", timeout=1)
    except Exception:  # noqa: BLE001
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("mock_upstream.py")),
                "--port",
                str(MOCK_PORT),
            ]
        )
        time.sleep(1.5)
    sys.exit(asyncio.run(main()))
