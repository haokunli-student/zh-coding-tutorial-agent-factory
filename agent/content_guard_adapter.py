"""Deterministic pre-render and pre-publish content guard for episode configs.

Mirrors the safety/quality gate intent of `tools/weixin-channels/content_guard.py`
in `zh-coding-tutorial-factory` as a pure, side-effect-free checker.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}\b")),
    ("cookie_header", re.compile(r"(?i)\b(?:cookie|sessionid|csrftoken)\s*[:=]\s*[^\s;]{8,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("credential_assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|secret|password|passwd|密码)\s*[:=]\s*['\"]?[^\s'\";,]{8,}")),
)

DEFAULT_BANNED_TERMS: tuple[str, ...] = (
    "保证暴富",
    "稳赚不赔",
    "内幕消息",
    "刷量",
    "代刷",
    "保證暴富",
    "穩賺不賠",
    "內幕消息",
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_NON_WORD_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]")


# Cyrillic/Greek lookalikes that evade ASCII credential patterns
# (e.g. "аpi_key" with a Cyrillic а). Mapped before pattern matching.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d", "ԝ": "w",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "Х": "X",
    "ο": "o", "ν": "v", "ρ": "p", "τ": "t", "χ": "x",
})


def _normalize_for_scan(text: str) -> str:
    """NFKC-fold fullwidth/compatibility forms, strip zero-width/format
    chars and map homoglyphs so pattern matching cannot be evaded by
    visually identical spellings (ｓｋ－…, １００％有效, аpi_key)."""
    return _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text)).translate(_CONFUSABLES)


def _squash_for_banned(text: str) -> str:
    """Remove whitespace/punctuation so 稳。赚。不。赔 still matches 稳赚不赔."""
    return _NON_WORD_RE.sub("", _normalize_for_scan(text))

ABSOLUTE_PROMISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"100%\s*(?:有效|盈利|通过|中标)"),
    re.compile(r"(?:绝对|必定|一定)(?:涨停|翻倍|暴涨)"),
)


_MAX_SCAN_DEPTH = 32
_MAX_SCAN_ITEMS = 20_000
_MAX_SCAN_CHARS = 2_000_000


def _collect_text_fields(episode: dict[str, Any]) -> tuple[list[tuple[str, str]], bool]:
    """Every string in the payload, recursively (bounded), keys included.

    Secrets hide in extra fields (notes, metadata, section ids) and in dict
    keys, not just title/narration/code, and extra fields flow into render
    props. Returns (items, truncated): when a bound is hit the caller must
    fail closed, otherwise padding the payload would silently push a secret
    past the scan budget.
    """
    items: list[tuple[str, str]] = []
    total_chars = 0
    truncated = False

    def walk(value: Any, path: str, depth: int) -> None:
        nonlocal total_chars, truncated
        if depth > _MAX_SCAN_DEPTH or len(items) >= _MAX_SCAN_ITEMS or total_chars >= _MAX_SCAN_CHARS:
            truncated = True
            return
        if isinstance(value, str):
            items.append((path, value))
            total_chars += len(value)
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(k, str):
                    walk(k, f"{path}.<key>" if path else "<key>", depth + 1)
                # Never echo a raw key into the report field path: the key
                # itself may be a pasted secret, and violations are logged.
                seg = (
                    k
                    if isinstance(k, str)
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", k)
                    and not any(pat.search(_normalize_for_scan(k)) for _, pat in SECRET_PATTERNS)
                    else "<key>"
                )
                walk(v, f"{path}.{seg}" if path else seg, depth + 1)
        elif isinstance(value, (list, tuple)):
            for idx, v in enumerate(value):
                walk(v, f"{path}[{idx}]", depth + 1)

    walk(episode, "", 0)
    return items, truncated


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
    if isinstance(title, str) and re.search(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]", title):
        warnings.append(
            {
                "code": "TITLE_CONTROL_CHARS",
                "field": "title",
                "message": "title contains control/bidi/zero-width characters",
            }
        )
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

    # Caller terms extend the defaults; they can never disable them.
    # Cap caller terms: matching is terms x fields, so an unbounded list
    # (or unbounded term length) is a quadratic-time DoS via one tool call.
    extra = tuple(
        t.strip()[:200]
        for t in list(banned_terms or ())[:1000]
        if isinstance(t, str) and t.strip()
    )
    terms = tuple(dict.fromkeys(DEFAULT_BANNED_TERMS + extra))
    squashed_terms = tuple((term, _squash_for_banned(term)) for term in terms)
    max_title_len = max(1, min(int(max_title_len), 100_000))
    max_narration_chars = max(1, min(int(max_narration_chars), 1_000_000))

    text_fields, scan_truncated = _collect_text_fields(episode)
    if scan_truncated:
        violations.append(
            {
                "code": "SCAN_TRUNCATED",
                "field": "episode",
                "message": "episode payload exceeds content-guard scan bounds "
                           "(depth/items/chars); refusing to pass unscanned content",
            }
        )
    for field, raw_text in text_fields:
        text = _normalize_for_scan(raw_text)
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

        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw_text):
            violations.append(
                {
                    "code": "LONE_SURROGATE",
                    "field": field,
                    "message": "text contains lone surrogate characters (invalid Unicode)",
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

        squashed = _squash_for_banned(text)
        for term, squashed_term in squashed_terms:
            if term in text or (squashed_term and squashed_term in squashed):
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

    # zh-CN episodes whose narration has no Chinese at all are usually
    # untranslated template placeholders.
    if episode.get("language") == "zh-CN" and isinstance(sections, list):
        narrations = [
            sec["narration"] for sec in sections
            if isinstance(sec, dict) and isinstance(sec.get("narration"), str) and sec["narration"].strip()
        ]
        if narrations and not any("一" <= ch <= "鿿" for n in narrations for ch in n):
            warnings.append(
                {
                    "code": "NARRATION_NOT_CHINESE",
                    "field": "sections",
                    "message": "language is zh-CN but no narration contains Chinese characters",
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
