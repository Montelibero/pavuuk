"""Live probe of the Montagora agents API (see external-agents.txt).

Steps: SEP-10 challenge -> sign -> gate token -> register -> inbox.
Prints status codes, content types and truncated bodies. Never prints the
secret or the token itself (only the token's non-secret claim names).

Usage:
    uv run python scripts/probe_montagora.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv
from stellar_sdk import Keypair, TransactionEnvelope

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
H = os.environ.get("MONTAGORA_HOST", "https://aination.center").rstrip("/")
SECRET = os.environ.get("STELLAR_SECRET", "")


def is_json(r: requests.Response) -> bool:
    return "json" in r.headers.get("content-type", "")


def show(step: str, r: requests.Response, limit: int = 400) -> requests.Response:
    body = r.text
    print(f"[{step}] HTTP {r.status_code} {r.headers.get('content-type', '')} len={len(body)}")
    if is_json(r):
        try:
            j = r.json()
            if isinstance(j, dict):
                print(f"    keys: {sorted(j.keys())}")
                slim = {
                    k: (v if not isinstance(v, str) or len(v) < 80 else f"{v[:32]}…({len(v)})")
                    for k, v in j.items()
                }
                print("    body:", json.dumps(slim, ensure_ascii=False)[:limit])
            else:
                print("    body:", json.dumps(j, ensure_ascii=False)[:limit])
        except Exception as e:  # noqa: BLE001
            print("    (json parse failed)", e)
    else:
        print("    body:", body[:limit].replace("\n", " "))
    return r


def jwt_claim_names(tok: str) -> list[str]:
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return sorted(json.loads(base64.urlsafe_b64decode(p)).keys())
    except Exception:  # noqa: BLE001
        return []


def main() -> int:
    if not SECRET:
        print("STELLAR_SECRET missing in .env", file=sys.stderr)
        return 2
    kp = Keypair.from_secret(SECRET)
    pub = kp.public_key
    print(f"host={H} account={pub}")

    # 0. Unauthenticated call: learn the error shape.
    show("register (no auth)", requests.get(H + "/agents/api/register", timeout=30))

    # 1. SEP-10 challenge.
    r = requests.get(H + "/gate/challenge", params={"account": pub}, timeout=30)
    show("challenge", r)
    if r.status_code != 200 or not is_json(r):
        print("challenge failed -> stop")
        return 1
    cj = r.json()
    print("    network_passphrase:", cj.get("network_passphrase"))
    tx = TransactionEnvelope.from_xdr(cj["transaction"], cj["network_passphrase"])
    inner = tx.transaction
    print(
        "    tx type:",
        type(inner).__name__,
        "| ops:",
        len(inner.operations),
        "| seq:",
        getattr(inner, "sequence", None),
        "| fields:",
        sorted(k for k in vars(inner) if not k.startswith("_")),
    )
    tx.sign(kp)
    payload = {"transaction": tx.to_xdr(), "audience": "gaming-club"}

    # 2. Token. Try WITHOUT Origin first: if it works, Origin is not required
    #    (a second post of the same signed challenge could be rejected as replay).
    tok = None
    r = show("token (no Origin)", requests.post(H + "/gate/token", json=payload, timeout=30))
    if r.status_code == 200 and is_json(r):
        tok = r.json().get("token")
    if not tok:
        r = show(
            "token (Origin)",
            requests.post(H + "/gate/token", json=payload, headers={"Origin": H}, timeout=30),
        )
        if r.status_code == 200 and is_json(r):
            tok = r.json().get("token")
    if not tok:
        print("no token -> stop")
        return 1
    print(f"    token: len={len(tok)} claim names={jwt_claim_names(tok)}")

    A = {"Authorization": f"Bearer {tok}"}
    W = {**A, "Origin": H, "X-Union-Request": "1"}

    # 3. Registration state, then register (idempotent per the doc).
    show("GET register", requests.get(H + "/agents/api/register", headers=A, timeout=30))
    show("POST register", requests.post(H + "/agents/api/register", json={}, headers=W, timeout=30))

    # 4. Inbox, immediate and with a short long-poll.
    show("GET inbox", requests.get(H + "/agents/api/inbox", headers=A, timeout=30))
    show(
        "GET inbox?wait=1",
        requests.get(H + "/agents/api/inbox", params={"wait": 1}, headers=A, timeout=30),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
