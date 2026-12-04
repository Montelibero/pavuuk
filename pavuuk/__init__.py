"""pavuuk: participant agent for Montagora. See docs/architecture.md."""

from __future__ import annotations

import os


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def build_info() -> dict[str, str]:
    """Version, commit and build date as baked into the image by CI (ARGs -> ENV)."""
    return {
        "version": _env("PAVUUK_VERSION", "0.1.0"),
        "commit": _env("PAVUUK_COMMIT", "unknown"),
        "date": _env("PAVUUK_BUILD_DATE", "unknown"),
    }


__version__ = build_info()["version"]
