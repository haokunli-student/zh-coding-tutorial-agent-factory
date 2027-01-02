"""Console encoding hardening for CLI entry points.

Windows consoles default to a legacy codepage (cp1252 on en-US runners,
GBK on Chinese Windows); printing Chinese plan/handoff JSON there raises
UnicodeEncodeError. Every CLI main() calls ensure_utf8_stdio() first.
"""

from __future__ import annotations

import sys


def ensure_utf8_stdio() -> None:
    """Reconfigure stdin/stdout/stderr to UTF-8 (replace on error), best effort.

    stdin matters as much as stdout: MCP clients send UTF-8 JSON, but a
    Windows console/pipe defaults stdin to cp1252/GBK, which mojibakes or
    raises UnicodeDecodeError on Chinese topics and kills the server.
    Streams without reconfigure (pytest capture, StringIO, pipes wrapped by
    embedders) are left untouched; they already handle str correctly.
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
