"""Adapter translating contracts/episode.schema.json into factory Remotion inputProps."""

from __future__ import annotations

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
            duration = float(dur) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else 20.0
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
        "publishTargets": list(episode.get("publish_targets") or []),
        "sections": sections,
        "sourceEpisode": episode,
    }


def validate_factory_entrypoint(factory_root: Path, entry_point: str) -> list[str]:
    """Check that the declared Remotion entry point exists inside factory_root."""
    resolved_root = factory_root.resolve()
    candidate = (resolved_root / entry_point).resolve()
    errors: list[str] = []
    if candidate != resolved_root and resolved_root not in candidate.parents:
        errors.append(f"entry_point escapes factory_root: {entry_point}")
    elif not candidate.is_file():
        errors.append(f"entry_point not found under factory_root: {entry_point}")
    return errors
