"""Adapter translating contracts/episode.schema.json into factory Remotion inputProps."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any


def build_factory_input_props(
    episode: dict[str, Any],
    *,
    aspect_ratio: str = "16:9",
    resolution: str = "1080p",
    fps: int = 30,
) -> dict[str, Any]:
    """Convert normalized EpisodeConfig into factory/Remotion inputProps."""
    sections_raw = episode.get("sections")
    sections: list[dict[str, Any]] = []
    total_duration_sec = 0.0

    if isinstance(sections_raw, list):
        for idx, sec in enumerate(sections_raw):
            if not isinstance(sec, dict):
                continue
            dur = sec.get("duration_sec")
            if isinstance(dur, (int, float)) and not isinstance(dur, bool):
                try:
                    duration = float(dur)
                except OverflowError:
                    duration = 20.0
                if not math.isfinite(duration) or duration < 1:
                    duration = 20.0
                duration = min(duration, 3600.0)
            else:
                duration = 20.0
            total_duration_sec += duration
            sections.append(
                {
                    "id": str(sec.get("id") or f"sec-{idx + 1}"),
                    "narration": str(sec.get("narration") or ""),
                    "codeSnippet": sec.get("code_snippet") if isinstance(sec.get("code_snippet"), str) else "",
                    "durationSec": duration,
                }
            )

    return {
        "episodeId": episode.get("episode_id", ""),
        "title": episode.get("title", ""),
        "language": episode.get("language", "zh-CN"),
        "render": {
            "aspectRatio": aspect_ratio,
            "resolution": resolution,
            "fps": fps,
            "estimatedDurationSec": total_duration_sec,
        },
        "publishTargets": (
            [t for t in episode["publish_targets"] if isinstance(t, str)]
            if isinstance(episode.get("publish_targets"), list) else []
        ),
        "sections": sections,
        "sourceEpisode": episode,
    }


def validate_factory_entrypoint(
    factory_root: Path, entry_point: str, *, require_exists: bool = True
) -> list[str]:
    """Check entry_point stays inside factory_root (and exists, if required)."""
    errors: list[str] = []
    if entry_point.startswith("-"):
        errors.append(f"entry_point must not look like a CLI flag: {entry_point}")
        return errors
    # Windows-only path syntax must not slip through POSIX validation:
    # backslash separators escape differently per-OS, and a colon means an
    # NTFS alternate data stream (src/index.ts:evil reads a hidden stream,
    # not the reviewed file). Legitimate entry points use forward slashes.
    if "\\" in entry_point or ":" in entry_point:
        errors.append(
            "entry_point must use forward slashes and contain no ':' "
            f"(no backslash separators or NTFS ADS): {entry_point}")
        return errors
    if any(not seg or (seg not in {".", ".."} and seg != seg.rstrip(". "))
           for seg in entry_point.split("/")):
        # Windows strips trailing dots/spaces per segment, so src/index.ts.
        # and src/index.ts are the same file there but different here.
        errors.append(
            f"entry_point has an empty or trailing dot/space segment: {entry_point}")
        return errors
    resolved_root = factory_root.resolve()
    candidate = (resolved_root / entry_point).resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        errors.append(f"entry_point escapes factory_root: {entry_point}")
    elif require_exists and not candidate.is_file():
        errors.append(f"entry_point not found under factory_root: {entry_point}")
    return errors
