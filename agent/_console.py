"""Console encoding hardening for CLI entry points.

Windows consoles default to a legacy codepage (cp1252 on en-US runners,
GBK on Chinese Windows); printing Chinese plan/handoff JSON there raises
UnicodeEncodeError. Every CLI main() calls ensure_utf8_stdio() first.
"""

from __future__ import annotations

import sys


def ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 (replace on error), best effort.

    Streams without reconfigure (pytest capture, StringIO, pipes wrapped by
    embedders) are left untouched; they already handle str correctly.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
