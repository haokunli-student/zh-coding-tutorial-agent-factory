"""External handoff runner template for consuming `approved_handoff` outside MCP."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def build_handoff_command(payload: dict[str, Any], factory_root: Path) -> list[str]:
    channel = payload.get("channel", "unknown")
    artifact_path = (payload.get("artifacts") or {}).get("path", "")
    token = payload.get("approval_token", "")
    return [
        "echo",
        f"[HANDOFF] factory={factory_root} channel={channel} token={token} artifact={artifact_path}",
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect an approved_handoff payload and print external command.")
    parser.add_argument("--handoff-json", required=True, type=Path, help="Path to publish_channel JSON output")
    parser.add_argument("--factory-root", required=True, type=Path, help="Path to zh-coding-tutorial-factory")
    parser.add_argument("--execute", action="store_true", help="Placeholder flag; keep false for safe review")
    args = parser.parse_args()

    payload = json.loads(args.handoff_json.read_text(encoding="utf-8-sig"))
    if payload.get("status") != "approved_handoff":
        raise SystemExit(f"Refusing handoff: expected status 'approved_handoff', got {payload.get('status')!r}")

    cmd = build_handoff_command(payload, args.factory_root.resolve())
    print(json.dumps({"execute": args.execute, "command": cmd}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
