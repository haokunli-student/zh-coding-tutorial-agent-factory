"""Strict JSON loading for externally supplied payloads.

Python's json module silently keeps the last value when an object repeats
a key, so a config a human reviewed as ``{"title": "safe", ...}`` can carry
a second ``"title"`` later in the file that is what actually renders or
publishes. It also accepts the non-standard NaN/Infinity constants. Both
make the bytes a human approved differ from the values the agent acts on,
so external JSON (stdio requests, episode configs, handoff payloads) is
parsed strictly: duplicate keys and non-finite constants are errors.
"""

from __future__ import annotations

import json
from typing import Any


class StrictJSONError(ValueError):
    """Raised when JSON parses but violates strictness rules."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise StrictJSONError(f"duplicate JSON object key: {key!r}")
        obj[key] = value
    return obj


def _no_constants(name: str) -> Any:
    raise StrictJSONError(f"non-standard JSON constant: {name}")


def loads_strict(text: str) -> Any:
    """json.loads that rejects duplicate keys and NaN/Infinity constants."""
    return json.loads(
        text,
        object_pairs_hook=_no_duplicates,
        parse_constant=_no_constants,
    )
