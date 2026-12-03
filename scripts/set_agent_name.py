"""Set the agent's display name on its Stellar account: manageData Name = <name>.

The Montagora console takes an agent's name only from this BSN tag (plain key `Name`, UTF-8 value,
as other accounts do on mainnet). The entry locks the 0.5 XLM data-entry reserve plus the fee.

Usage:
    uv run python scripts/set_agent_name.py Pavuuk
    uv run python scripts/set_agent_name.py --clear        # remove the tag (refunds the reserve)
"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from stellar_sdk import Keypair, Network, Server, TransactionBuilder
from stellar_sdk.exceptions import BaseHorizonError

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
HORIZON = os.environ.get("STELLAR_HORIZON", "https://horizon.stellar.org")


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    clear = "--clear" in argv
    if clear:
        value = None
    elif len(args) == 1:
        value = args[0].encode("utf-8")
        if not (1 <= len(value) <= 64):
            print("name must be 1..64 bytes", file=sys.stderr)
            return 2
    else:
        print(__doc__)
        return 2
    secret = os.environ.get("STELLAR_SECRET", "")
    if not secret:
        print("STELLAR_SECRET missing in .env", file=sys.stderr)
        return 2

    kp = Keypair.from_secret(secret)
    server = Server(HORIZON)
    acc = server.load_account(kp.public_key)
    print(f"account {kp.public_key} seq={acc.sequence} horizon={HORIZON}")

    tx = (
        TransactionBuilder(
            source_account=acc, network_passphrase=Network.PUBLIC_NETWORK_PASSPHRASE, base_fee=100
        )
        .append_manage_data_op("Name", value)
        .set_timeout(60)
        .build()
    )
    tx.sign(kp)
    try:
        resp = server.submit_transaction(tx)
    except BaseHorizonError as e:
        print("submit failed:", e, file=sys.stderr)
        return 1
    print(f"submitted: hash={resp.get('hash')} ledger={resp.get('ledger')}")

    raw = server.accounts().account_id(kp.public_key).call()
    data = (raw or {}).get("data") or {}
    if "Name" in data:
        print("Name now:", base64.b64decode(data["Name"]).decode("utf-8", "replace"))
    else:
        print("Name now: (unset)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
