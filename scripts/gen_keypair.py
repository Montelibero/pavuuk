"""Generate the agent's Stellar keypair into .env.

Scans random keypairs and keeps those whose public key ends with one of the
"readable" four-letter suffixes below. The best hit (highest-priority word,
then most letters overall) is written to .env. The secret is never printed;
only public keys appear in the output.

Usage:
    uv run python scripts/gen_keypair.py --write           # auto-pick
    uv run python scripts/gen_keypair.py --write --word PAVU
    uv run python scripts/gen_keypair.py --count 500000    # dry run
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from stellar_sdk import Keypair

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"

# Priority order: the first word that gets a hit wins.
WORDS = [
    # project / theme
    "PAVU",
    "PAUK",
    "PAVK",
    "KUZY",
    "GORA",
    "MONT",
    "AINY",
    "UNIO",
    "SPDR",
    "CLAW",
    # agent-y
    "PIPI",
    "PIII",
    "AGNT",
    "CHAT",
    "ECHO",
    "IDEA",
    "MIND",
    "WISE",
    "SAGE",
    "NEUR",
    "BUBB",
    "BWRA",
    "SAND",
    "HIVE",
    "NEST",
    "SYNC",
    "FLOW",
    "LOOP",
    "POLL",
    "WAKE",
    "OPEN",
    "CODE",
    "REST",
    "HTTP",
    "JSON",
    "YAML",
    "TOML",
    "GRPC",
    "NATS",
    "DOCK",
    "PODS",
    "KUBE",
    "HELM",
    "BASH",
    "GREP",
    "CURL",
    "TMUX",
    "SUDO",
    "ROOT",
    "USER",
    "HOME",
    "PATH",
    "STEL",
    "LUMN",
    "QBIT",
    "ATOM",
    "NOVA",
    "VEGA",
    "LUNA",
    "STAR",
    # fun
    "SOLO",
    "HERO",
    "YODA",
    "JEDI",
    "WALL",
    "EVIE",
    "HALO",
    "GOLD",
    "CASH",
    "LUCK",
    "LOVE",
    "LIFE",
    "HOPE",
    "FREE",
    "EASY",
    "GOOD",
    "NICE",
    "COOL",
    "KIWI",
    "PENG",
    "DODO",
    "PUMA",
    "LYNX",
    "TIGR",
    "WOLF",
    "BEAR",
    "FROG",
    "TOAD",
    "CROW",
    "DUCK",
    "SWAN",
    "MOTH",
    "WASP",
    "CRAB",
    "OKPI",
    "BUNN",
    "HAWK",
    "EAGL",
    "ROOK",
    "PAWN",
    "KING",
    "ODIN",
    "THOR",
    "LOKI",
    "ZEUS",
    "ATLA",
    "TITA",
    "COSM",
    "MAGI",
    "RUNE",
    "AURA",
    "SOUL",
    "DOZE",
    "NAPS",
    "FAST",
    "TURT",
    "ROSE",
    "LILY",
    "IRIS",
    "LOTU",
]
assert all(len(w) == 4 and w.isalpha() for w in WORDS), "suffixes must be 4 letters"


def scan(count: int, words: set[str]) -> dict[str, list[Keypair]]:
    hits: dict[str, list[Keypair]] = {}
    t0 = time.time()
    chunk = 250_000
    done = 0
    while done < count:
        n = min(chunk, count - done)
        for _ in range(n):
            kp = Keypair.random()
            suffix = kp.public_key[-4:]
            if suffix in words:
                hits.setdefault(suffix, []).append(kp)
        done += n
        rate = done / max(time.time() - t0, 1e-6)
        print(
            f"  scanned {done:,} ({rate:,.0f} keys/s), hits: {sum(len(v) for v in hits.values())}",
            file=sys.stderr,
        )
    return hits


def letters(pub: str) -> int:
    return sum(c.isalpha() for c in pub)


def write_env(secret: str) -> None:
    lines = []
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line.startswith("STELLAR_SECRET="):
            line = f"STELLAR_SECRET={secret}"
        lines.append(line)
    ENV_PATH.write_text("\n".join(lines) + "\n")
    os.chmod(ENV_PATH, 0o600)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=3_000_000)
    ap.add_argument("--word", help="only look for this suffix (must be in WORDS)")
    ap.add_argument("--write", action="store_true", help="write the chosen key to .env")
    ap.add_argument("--show", type=int, default=30, help="how many hits to list")
    args = ap.parse_args()

    words = [args.word] if args.word else WORDS
    if args.word and args.word not in WORDS:
        print(f"--word must be one of the known suffixes, got {args.word}", file=sys.stderr)
        return 2

    hits = scan(args.count, set(words))
    if not hits:
        print("no hits; raise --count", file=sys.stderr)
        return 1

    ordered = [w for w in words if w in hits]
    best_word = ordered[0]
    chosen = sorted(hits[best_word], key=lambda kp: (-letters(kp.public_key), kp.public_key))[0]

    # Round-trip check before storing anything.
    if Keypair.from_secret(chosen.secret).public_key != chosen.public_key:
        print("round-trip check failed, refusing to write", file=sys.stderr)
        return 3

    print("\nHits (public keys only), by priority:")
    shown = 0
    for w in ordered:
        for kp in hits[w]:
            if shown >= args.show:
                break
            mark = "*" if kp.public_key == chosen.public_key else " "
            print(f" {mark} {w}  {kp.public_key}  letters={letters(kp.public_key)}")
            shown += 1

    print(f"\nChosen: {chosen.public_key}  (…{best_word})")
    if args.write:
        write_env(chosen.secret)
        print(f"Wrote {ENV_PATH.relative_to(ROOT)} (mode 600); secret not printed.")
    else:
        print("Dry run; pass --write to store it in .env.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
