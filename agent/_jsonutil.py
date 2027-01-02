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
            # Do not echo the key: it may itself be a secret pasted as a field name.
            raise StrictJSONError("duplicate JSON object key")
        obj[key] = value
    return obj


def _no_constants(name: str) -> Any:
    raise StrictJSONError(f"non-standard JSON constant: {name}")


def loads_strict(text: str) -> Any:
    """json.loads that rejects duplicate keys and NaN/Infinity constants."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constants,
        )
    except RecursionError as exc:
        raise StrictJSONError("JSON nesting too deep") from exc
