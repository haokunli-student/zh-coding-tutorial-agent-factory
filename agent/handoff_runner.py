"""External handoff runner template for consuming `approved_handoff` outside MCP."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

try:
    from ._console import ensure_utf8_stdio
    from ._jsonutil import StrictJSONError, loads_strict
except ImportError:  # direct script execution
    from _console import ensure_utf8_stdio
    from _jsonutil import StrictJSONError, loads_strict


def build_handoff_command(payload: dict[str, Any], factory_root: Path) -> list[str]:
    channel = payload.get("channel", "unknown")
    artifacts = payload.get("artifacts")
    artifact_path = artifacts.get("path", "") if isinstance(artifacts, dict) else ""
    # Never print the approval token: it is single-use and already consumed
    # by the time a handoff payload exists; echoing it only leaks it to logs.
    return [
        "echo",
        f"[HANDOFF] factory={factory_root} channel={channel} "
        f"approval_id={payload.get('approval_id', '')} artifact={artifact_path}",
    ]


def main() -> None:
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Inspect an approved_handoff payload and print external command.")
    parser.add_argument("--handoff-json", required=True, type=Path, help="Path to publish_channel JSON output")
    parser.add_argument("--factory-root", required=True, type=Path, help="Path to zh-coding-tutorial-factory")
    parser.add_argument("--execute", action="store_true", help="Reserved; this template never executes a publish")
    args = parser.parse_args()

    try:
        if args.handoff_json.stat().st_size > 1024 * 1024:
            raise SystemExit("Refusing handoff: handoff JSON too large (limit 1MiB)")
        payload = loads_strict(args.handoff_json.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, StrictJSONError) as exc:
        raise SystemExit(f"Refusing handoff: cannot parse handoff JSON: {exc}")
    if not isinstance(payload, dict):
        raise SystemExit("Refusing handoff: payload must be a JSON object")
    if payload.get("status") != "approved_handoff":
        raise SystemExit(f"Refusing handoff: expected status 'approved_handoff', got {payload.get('status')!r}")

    if args.execute:
        raise SystemExit("--execute is not implemented in this template; wire a real adapter explicitly.")
    cmd = build_handoff_command(payload, args.factory_root.resolve())
    print(json.dumps({"execute": False, "command": cmd}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
