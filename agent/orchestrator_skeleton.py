"""Minimal orchestrator skeleton for zh-coding-tutorial-agent-factory.

Supports single-topic and batch planning with deterministic JSON handoff output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

try:
    from ._console import ensure_utf8_stdio
except ImportError:  # direct script execution
    from _console import ensure_utf8_stdio


def _make_episode_id(topic: str) -> str:
    clean = topic.strip()
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:6]
    if ascii_slug:
        prefix = f"ep-{ascii_slug[:36].rstrip('-')}"
        # Append a short hash whenever slugification is lossy (non-ASCII,
        # uppercase, punctuation, truncation): "NumPy!", "NumPy?" and
        # "numpy" previously all became ep-numpy and shared one render
        # directory/cache. Pure lowercase slugs keep their stable id.
        if not re.fullmatch(r"[a-z0-9]+(?:[ -][a-z0-9]+)*", clean) or len(ascii_slug) > 36:
            return f"{prefix}-{digest}"
        return prefix
    return f"ep-{digest}"


def build_episode_plan(topic: str, aspect_ratio: str = "16:9") -> dict[str, Any]:
    # Collapse whitespace/newlines so a pasted topic cannot inject line breaks
    # into the title or narration template.
    # Also collapse C0/C1/DEL control chars: an ESC in a pasted topic would
    # otherwise reach the title/narration and terminal-escape any log view.
    # Also strip bidi/zero-width format chars: U+202E in a title is a
    # display-spoofing primitive in every downstream listing.
    clean_topic = re.sub(
        r"[\s\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+",
        " ", topic).strip()
    return {
        "episode_id": _make_episode_id(clean_topic),
        "title": clean_topic,
        "language": "zh-CN",
        "aspect_ratio": aspect_ratio,
        "publish_targets": ["bilibili", "weixin-channels", "xiaohongshu"],
        "sections": [
            {
                "id": "hook",
                "narration": f"这一集我们来聊「{clean_topic}」。先看一个最容易踩的坑，再给出正确写法。",
                "duration_sec": 20,
            },
            {
                "id": "core",
                "narration": "接下来一步步拆代码：先讲清原理，再逐行走一遍实现，最后把边界情况和常见报错过一遍。",
                "duration_sec": 90,
            },
            {
                "id": "recap",
                "narration": "最后总结一下：记住这三个要点，照着视频里的代码自己复现一遍，就能真正掌握。",
                "duration_sec": 20,
            },
        ],
    }


def build_batch_plan(topics: list[str], aspect_ratio: str = "16:9") -> dict[str, Any]:
    """Build plans for multiple topics and summarize total estimated duration."""
    episodes: list[dict[str, Any]] = []
    total_duration_sec = 0
    for topic in topics:
        clean = topic.strip()
        if not clean:
            continue
        plan = build_episode_plan(clean, aspect_ratio=aspect_ratio)
        est_sec = sum(int(s.get("duration_sec", 0)) for s in plan.get("sections", []))
        total_duration_sec += est_sec
        episodes.append(plan)

    seen: set[str] = set()
    duplicate_ids: list[str] = []
    for ep in episodes:
        if ep["episode_id"] in seen and ep["episode_id"] not in duplicate_ids:
            duplicate_ids.append(ep["episode_id"])
        seen.add(ep["episode_id"])
    return {
        "count": len(episodes),
        "aspect_ratio": aspect_ratio,
        "total_estimated_duration_sec": total_duration_sec,
        "duplicate_episode_ids": duplicate_ids,
        "episodes": episodes,
    }


def main() -> None:
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Plan one or more coding tutorial episodes for Agent execution.")
    parser.add_argument("--topic", help="Single tutorial topic")
    parser.add_argument("--topics-file", type=Path, help="Optional newline-delimited topics file for batch planning")
    parser.add_argument("--aspect-ratio", default="16:9", choices=["16:9", "9:16", "3:4"])
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without triggering external tools")
    args = parser.parse_args()

    mode = "dry-run" if args.dry_run else "handoff"
    if args.topics_file:
        try:
            # Bounded input: a 200k-line topics file previously produced a
            # 150MB JSON plan in one shot.
            if args.topics_file.stat().st_size > 1024 * 1024:
                parser.error("Topics file too large (limit 1MiB).")
            topics = [line.strip() for line in args.topics_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        except (OSError, UnicodeDecodeError) as exc:
            parser.error(f"Cannot read topics file: {exc}")
        if len(topics) > 1000:
            parser.error(f"Too many topics: {len(topics)} (limit 1000).")
        if any(len(t) > 200 for t in topics):
            parser.error("Each topic must be at most 200 chars (it becomes the episode title).")
        payload: dict[str, Any] = {
            "mode": mode,
            "requires_human_approval_for_publish": True,
            "batch": build_batch_plan(topics, args.aspect_ratio),
        }
    elif args.topic:
        if len(args.topic.strip()) > 200:
            parser.error("Topic must be at most 200 chars (it becomes the episode title).")
        plan = build_episode_plan(args.topic, args.aspect_ratio)
        payload = {
            "mode": mode,
            "requires_human_approval_for_publish": True,
            "episode": plan,
            "next_steps": [
                "Validate episode against contracts/episode.schema.json",
                "Run guard_content / content_guard.py",
                "Render via render_episode (placeholder or remotion)",
                "Dry-run publish_channel and verify approval_token before handoff",
            ],
        }
    else:
        parser.error("Either --topic or --topics-file is required.")

    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
