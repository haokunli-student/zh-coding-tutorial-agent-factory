"""Deterministic pre-render and pre-publish content guard for episode configs.

Mirrors the safety/quality gate intent of `tools/weixin-channels/content_guard.py`
in `zh-coding-tutorial-factory` as a pure, side-effect-free checker.
"""

from __future__ import annotations

import re
from typing import Any

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}\b")),
    ("cookie_header", re.compile(r"(?i)\b(?:cookie|sessionid|csrftoken)\s*[:=]\s*[^\s;]{8,}")),
)

DEFAULT_BANNED_TERMS: tuple[str, ...] = (
    "保证暴富",
    "稳赚不赔",
    "内幕消息",
    "刷量",
    "代刷",
)

ABSOLUTE_PROMISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"100%\s*(?:有效|盈利|通过|中标)"),
    re.compile(r"(?:绝对|必定|一定)(?:涨停|翻倍|暴涨)"),
)


def _collect_text_fields(episode: dict[str, Any]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    title = episode.get("title")
    if isinstance(title, str):
        items.append(("title", title))

    sections = episode.get("sections")
    if isinstance(sections, list):
        for idx, sec in enumerate(sections):
            if not isinstance(sec, dict):
                continue
            narration = sec.get("narration")
            if isinstance(narration, str):
                items.append((f"sections[{idx}].narration", narration))
            snippet = sec.get("code_snippet")
            if isinstance(snippet, str):
                items.append((f"sections[{idx}].code_snippet", snippet))
    return items


def guard_episode_content(
    episode: Any,
    *,
    strict: bool = False,
    max_title_len: int = 80,
    max_narration_chars: int = 4000,
    banned_terms: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Check episode metadata, narrations, and code snippets for safety & hygiene."""
    violations: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    if not isinstance(episode, dict):
        violations.append(
            {
                "code": "INVALID_EPISODE_TYPE",
                "field": "episode",
                "message": "episode must be a JSON object",
            }
        )
        return {
            "passed": False,
            "strict": strict,
            "violations": violations,
            "warnings": warnings,
            "stats": {"total_narration_chars": 0, "section_count": 0},
        }

    title = episode.get("title")
    if isinstance(title, str) and len(title.strip()) > max_title_len:
        warnings.append(
            {
                "code": "TITLE_TOO_LONG",
                "field": "title",
                "message": f"title length ({len(title.strip())}) exceeds recommended {max_title_len} chars",
            }
        )

    sections = episode.get("sections")
    section_count = len(sections) if isinstance(sections, list) else 0
    total_narration_chars = 0

    terms = tuple(t.strip() for t in (banned_terms if banned_terms is not None else DEFAULT_BANNED_TERMS) if t and t.strip())

    for field, text in _collect_text_fields(episode):
        if field.endswith(".narration"):
            total_narration_chars += len(text)
            if len(text) > max_narration_chars:
                warnings.append(
                    {
                        "code": "NARRATION_TOO_LONG",
                        "field": field,
                        "message": f"{field} length ({len(text)}) exceeds {max_narration_chars} chars",
                    }
                )

        for secret_code, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                violations.append(
                    {
                        "code": "SECRET_EXPOSURE",
                        "field": field,
                        "message": f"Potential secret/credential pattern ({secret_code}) detected",
                    }
                )

        for term in terms:
            if term in text:
                violations.append(
                    {
                        "code": "BANNED_TERM",
                        "field": field,
                        "message": f"Banned term detected: {term}",
                    }
                )

        for pat in ABSOLUTE_PROMISE_PATTERNS:
            if pat.search(text):
                warnings.append(
                    {
                        "code": "ABSOLUTE_CLAIM",
                        "field": field,
                        "message": f"Absolute/unverified claim matched: {pat.pattern}",
                    }
                )

    passed = len(violations) == 0 and (not strict or len(warnings) == 0)
    return {
        "passed": passed,
        "strict": strict,
        "violations": violations,
        "warnings": warnings,
        "stats": {
            "total_narration_chars": total_narration_chars,
            "section_count": section_count,
        },
    }
