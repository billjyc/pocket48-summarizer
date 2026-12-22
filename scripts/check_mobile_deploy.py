#!/usr/bin/env python3
"""Post-deploy health check for the current mobile production layout."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for path in (ROOT / "src", ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from mobile_prod_preflight import main as preflight_main  # noqa: E402


def main(argv=None) -> int:
    # ``argv is None`` means "invoked from the command line": forward the real
    # process arguments instead of silently dropping them (FIX-04).
    forwarded = list(sys.argv[1:] if argv is None else argv)
    args = ["--mode", "post-deploy", "--strict", *forwarded]
    return preflight_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
