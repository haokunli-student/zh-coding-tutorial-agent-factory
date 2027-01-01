"""Minimal orchestrator skeleton for zh-coding-tutorial-agent-factory.

Produces a deterministic JSON plan & execution handoff without invoking
browser publishers unless explicitly approved.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def build_episode_plan(topic: str, aspect_ratio: str = "16:9") -> dict[str, Any]:
    slug = "-".join(topic.lower().strip().split()) or "episode"
    return {
        "episode_id": f"ep-{slug[:40]}",
        "title": topic.strip(),
        "language": "zh-CN",
        "aspect_ratio": aspect_ratio,
        "publish_targets": ["bilibili", "weixin-channels", "xiaohongshu"],
        "sections": [
            {"id": "hook", "narration": f"Intro & problem framing: {topic}", "duration_sec": 20},
            {"id": "core", "narration": "Step-by-step code walkthrough & edge cases.", "duration_sec": 90},
            {"id": "recap", "narration": "Summary & reproducible takeaway.", "duration_sec": 20},
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Plan a coding tutorial episode for Agent execution.")
    parser.add_argument("--topic", required=True, help="Tutorial topic")
    parser.add_argument("--aspect-ratio", default="16:9", choices=["16:9", "9:16", "3:4"])
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without triggering external tools")
    args = parser.parse_args()

    plan = build_episode_plan(args.topic, args.aspect_ratio)
    payload = {
        "mode": "dry-run" if args.dry_run else "handoff",
        "requires_human_approval_for_publish": True,
        "episode": plan,
        "next_steps": [
            "Validate episode against contracts/episode.schema.json",
            "Run content_guard.py from zh-coding-tutorial-factory",
            "Render via Remotion pipeline",
        ],
    }

    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
