"""Zero-dependency stdio MCP (JSON-RPC 2.0) server skeleton for episode planning.

Exposes:
- `plan_episode`: builds a structured episode plan matching `contracts/episode.schema.json`.
- `validate_episode_schema`: validates an episode JSON payload against `contracts/episode.schema.json`.
- `guard_content`: runs deterministic pre-render/pre-publish safety & hygiene checks.
- `render_episode`: validates, guards, and runs an episode render via `render_runner.py`.
- `publish_channel`: validates artifacts/guard and enforces explicit human approval & dry-run checks.
- `get_publish_readback`: read-only query over the local JSONL publish audit ledger.
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from typing import Any

try:
    from ._console import ensure_utf8_stdio
    from ._jsonutil import StrictJSONError, loads_strict
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from _console import ensure_utf8_stdio
    from _jsonutil import StrictJSONError, loads_strict
try:
    from .content_guard_adapter import guard_episode_content
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from content_guard_adapter import guard_episode_content
try:
    from .orchestrator_skeleton import build_episode_plan
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from orchestrator_skeleton import build_episode_plan
try:
    from .publish_gate import (
        ALLOWED_CHANNELS,
        MAX_EPISODE_CONFIG_BYTES,
        evaluate_publish_request,
        is_valid_episode_id,
        read_publish_audit,
    )
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from publish_gate import (
        ALLOWED_CHANNELS,
        MAX_EPISODE_CONFIG_BYTES,
        evaluate_publish_request,
        is_valid_episode_id,
        read_publish_audit,
    )
try:
    from .props_adapter import validate_factory_entrypoint
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from props_adapter import validate_factory_entrypoint
try:
    from .render_runner import RenderRequest, run_render_episode
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from render_runner import RenderRequest, run_render_episode

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "contracts" / "episode.schema.json"
# Packaged copy (kept byte-identical by a regression test): a pip-installed
# wheel has no contracts/ tree, and the console script must still work.
PACKAGED_SCHEMA_PATH = Path(__file__).resolve().parent / "episode.schema.json"
# In a repo checkout the audit ledger lives with the repo; installed into
# site-packages it must not write there (often read-only), so use cwd.
DEFAULT_AUDIT_LOG = (
    REPO_ROOT / "artifacts" / "publish_audit.jsonl"
    if SCHEMA_PATH.is_file()
    else Path("artifacts") / "publish_audit.jsonl"
)

SERVER_INFO = {
    "name": "zh-coding-tutorial-agent-factory",
    "version": "0.3.0",
}

SUPPORTED_PROTOCOL_VERSIONS = ["2024-11-05", "2025-03-26", "2025-06-18"]
EPISODE_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")


def load_episode_schema() -> dict[str, Any]:
    path = SCHEMA_PATH if SCHEMA_PATH.is_file() else PACKAGED_SCHEMA_PATH
    return json.loads(path.read_text(encoding="utf-8"))


LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{2,4})?$")
SECTION_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")
MAX_TITLE_LEN = 200
MAX_SECTIONS = 200
MAX_NARRATION_LEN = 20000
MAX_CODE_SNIPPET_LEN = 50000
MAX_DURATION_SEC = 3600


def validate_episode_payload(payload: Any, schema: dict[str, Any] | None = None) -> list[str]:
    """Lightweight deterministic validator for EpisodeConfig without external deps.

    Mirrors contracts/episode.schema.json, including bounds the schema cannot
    express in this subset (finite numbers, duplicate section ids).
    """
    schema = schema or load_episode_schema()
    errors: list[str] = []

    if not isinstance(payload, dict):
        return ["episode must be a JSON object"]

    for field in schema.get("required", []):
        if field not in payload:
            errors.append(f"missing required field: {field}")

    episode_id = payload.get("episode_id")
    if "episode_id" in payload and not is_valid_episode_id(episode_id):
        errors.append(
            "episode_id must match ^[a-z0-9_-]{1,64}$ and not be a Windows "
            "reserved device name (con/prn/aux/nul/com0-9/lpt0-9)"
        )

    title = payload.get("title")
    if isinstance(title, str) and any(0xD800 <= ord(ch) <= 0xDFFF for ch in title):
        errors.append("title must not contain lone surrogate characters")
    if "title" in payload and (not isinstance(title, str) or not title.strip()):
        errors.append("title must be a non-empty string")
    elif isinstance(title, str) and len(title) > MAX_TITLE_LEN:
        errors.append(f"title must be at most {MAX_TITLE_LEN} chars")

    language = payload.get("language")
    if "language" in payload and (
        not isinstance(language, str) or not LANGUAGE_PATTERN.match(language)
    ):
        errors.append("language must be a language tag like zh-CN")

    aspect_ratio = payload.get("aspect_ratio")
    allowed_ratios = schema.get("properties", {}).get("aspect_ratio", {}).get("enum", [])
    if "aspect_ratio" in payload and allowed_ratios and aspect_ratio not in allowed_ratios:
        errors.append(f"aspect_ratio must be one of {allowed_ratios}")

    publish_targets = payload.get("publish_targets")
    allowed_targets = (
        schema.get("properties", {})
        .get("publish_targets", {})
        .get("items", {})
        .get("enum", [])
    )
    if "publish_targets" in payload:
        if not isinstance(publish_targets, list):
            errors.append("publish_targets must be a list")
        else:
            if len(publish_targets) > 32:
                # Unbounded lists produced unbounded error reports (200k
                # entries -> 200k errors) through one tool call.
                errors.append("publish_targets must contain at most 32 items")
            seen_targets: set[Any] = set()
            for idx, target in enumerate(publish_targets[:32]):
                if allowed_targets and target not in allowed_targets:
                    errors.append(f"publish_targets[{idx}] must be one of {allowed_targets}")
                elif target in seen_targets:
                    errors.append(f"publish_targets[{idx}] duplicates an earlier target")
                seen_targets.add(target) if isinstance(target, str) else None

    sections = payload.get("sections")
    if "sections" in payload:
        if not isinstance(sections, list) or len(sections) == 0:
            errors.append("sections must be a non-empty list")
        elif len(sections) > MAX_SECTIONS:
            errors.append(f"sections must contain at most {MAX_SECTIONS} items")
        else:
            seen_ids: set[str] = set()
            for idx, sec in enumerate(sections):
                if not isinstance(sec, dict):
                    errors.append(f"sections[{idx}] must be an object")
                    continue
                sec_id = sec.get("id")
                if not isinstance(sec_id, str) or not SECTION_ID_PATTERN.match(sec_id):
                    errors.append(f"sections[{idx}].id must match ^[a-z0-9_-]{{1,64}}$")
                elif sec_id in seen_ids:
                    errors.append(f"sections[{idx}].id duplicates an earlier section id")
                else:
                    seen_ids.add(sec_id)
                narration = sec.get("narration")
                if isinstance(narration, str) and any(0xD800 <= ord(ch) <= 0xDFFF for ch in narration):
                    errors.append(f"sections[{idx}].narration must not contain lone surrogate characters")
                if not isinstance(narration, str) or not narration.strip():
                    errors.append(f"sections[{idx}].narration must be a non-empty string")
                elif len(narration) > MAX_NARRATION_LEN:
                    errors.append(f"sections[{idx}].narration must be at most {MAX_NARRATION_LEN} chars")
                if "code_snippet" in sec:
                    if not isinstance(sec["code_snippet"], str):
                        errors.append(f"sections[{idx}].code_snippet must be a string")
                    elif len(sec["code_snippet"]) > MAX_CODE_SNIPPET_LEN:
                        errors.append(f"sections[{idx}].code_snippet must be at most {MAX_CODE_SNIPPET_LEN} chars")
                if "duration_sec" in sec:
                    dur = sec["duration_sec"]
                    if (
                        isinstance(dur, bool)
                        or not isinstance(dur, (int, float))
                        or (isinstance(dur, float) and not math.isfinite(dur))
                        or dur < 1
                        or dur > MAX_DURATION_SEC
                    ):
                        errors.append(f"sections[{idx}].duration_sec must be a finite number in [1, {MAX_DURATION_SEC}]")

    if len(errors) > 200:
        errors = errors[:200] + [f"... and {len(errors) - 200} more validation errors (truncated)"]
    return errors


def tool_definitions() -> list[dict[str, Any]]:
    schema = load_episode_schema()
    return [
        {
            "name": "plan_episode",
            "description": "Generate a structured episode configuration matching contracts/episode.schema.json.",
            "inputSchema": {
                "type": "object",
                "required": ["topic"],
                "additionalProperties": False,
                "properties": {
                    "topic": {"type": "string", "description": "Tutorial topic"},
                    "aspect_ratio": {
                        "type": "string",
                        "enum": ["16:9", "9:16", "3:4"],
                        "default": "16:9",
                    },
                },
            },
        },
        {
            "name": "validate_episode_schema",
            "description": "Validate an episode JSON payload against contracts/episode.schema.json.",
            "inputSchema": {
                "type": "object",
                "required": ["episode"],
                "additionalProperties": False,
                "properties": {
                    "episode": schema,
                },
            },
        },
        {
            "name": "guard_content",
            "description": "Run deterministic safety, secret, and copy hygiene checks on an episode config.",
            "inputSchema": {
                "type": "object",
                "required": ["episode"],
                "additionalProperties": False,
                "properties": {
                    "episode": schema,
                    "strict": {"type": "boolean", "default": False},
                    "max_title_len": {"type": "integer", "minimum": 10, "maximum": 500, "default": 80},
                    "max_narration_chars": {"type": "integer", "minimum": 100, "maximum": 50000, "default": 4000},
                    "banned_terms": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "render_episode",
            "description": "Validate, guard, and render video/artifacts via render_runner.py.",
            "inputSchema": {
                "type": "object",
                "required": ["episode_id", "episode_config_path", "factory_root"],
                "additionalProperties": False,
                "properties": {
                    "episode_id": {"type": "string", "pattern": "^[a-z0-9_-]{1,64}$"},
                    "episode_config_path": {"type": "string"},
                    "factory_root": {"type": "string"},
                    "output_root": {"type": "string", "default": "artifacts/renders"},
                    "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "3:4"], "default": "16:9"},
                    "resolution": {"type": "string", "enum": ["720p", "1080p"], "default": "1080p"},
                    "fps": {"type": "integer", "enum": [24, 30, 60], "default": 30},
                    "dry_run": {"type": "boolean", "default": False},
                    "overwrite": {"type": "boolean", "default": False},
                    "guard_strict": {"type": "boolean", "default": False},
                    "skip_guard": {"type": "boolean", "default": False},
                    "require_entrypoint": {"type": "boolean", "default": False},
                    "keep_succeeded": {"type": "integer", "minimum": 1, "maximum": 50, "default": 3},
                    "keep_failed": {"type": "integer", "minimum": 0, "maximum": 50, "default": 3},
                    "keep_dry_run": {"type": "integer", "minimum": 0, "maximum": 50, "default": 3},
                    "timeout_sec": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 900},
                    "stall_timeout_sec": {"type": "integer", "minimum": 10, "maximum": 1800, "default": 180},
                    "backend": {"type": "string", "enum": ["placeholder", "remotion"], "default": "placeholder"},
                    "entry_point": {"type": "string", "default": "src/index.ts"},
                    "composition_id": {"type": "string", "default": "TutorialEpisode"},
                    "remotion_concurrency": {"type": "integer", "minimum": 1, "maximum": 64},
                },
            },
        },
        {
            "name": "publish_channel",
            "description": "Dry-run validate and enforce explicit human approval gate before channel publishing.",
            "inputSchema": {
                "type": "object",
                "required": ["episode_id", "channel", "artifact_path"],
                "additionalProperties": False,
                "properties": {
                    "episode_id": {"type": "string", "pattern": "^[a-z0-9_-]{1,64}$"},
                    "channel": {"type": "string", "enum": list(ALLOWED_CHANNELS)},
                    "artifact_path": {"type": "string"},
                    "episode_config_path": {"type": "string"},
                    "audit_log_path": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": True},
                    "approved": {"type": "boolean", "default": False},
                    "approval_token": {"type": "string"},
                    "guard_strict": {"type": "boolean", "default": False},
                    "reveal_token": {"type": "boolean", "default": False},
                    "allow_unguarded": {"type": "boolean", "default": False},
                    "approval_ttl_sec": {"type": "integer", "minimum": 60, "maximum": 86400, "default": 1800},
                },
            },
        },
        {
            "name": "get_publish_readback",
            "description": "Read-only query over the local JSONL publish audit ledger.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "episode_id": {"type": "string"},
                    "channel": {"type": "string", "enum": list(ALLOWED_CHANNELS)},
                    "audit_log_path": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                },
            },
        },
    ]


def _err(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def _check_unknown_args(name: str, arguments: dict[str, Any], allowed: set[str]) -> dict[str, Any] | None:
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        return _err(f"Invalid arguments for {name}: unknown field(s) {unknown}.")
    return None


def _bool_arg(arguments: dict[str, Any], key: str, default: bool) -> bool | None:
    """Strict boolean: 'false'/0/1 are rejected, never truthiness-coerced."""
    value = arguments.get(key, default)
    return value if isinstance(value, bool) else None


def _audit_path_arg(arguments: dict[str, Any]) -> Path | None:
    """Audit log path; must end in .jsonl so it cannot append into other files."""
    raw = arguments.get("audit_log_path")
    if raw is None:
        return DEFAULT_AUDIT_LOG
    if not isinstance(raw, str) or not raw.strip() or not raw.strip().endswith(".jsonl"):
        return None
    path = Path(raw.strip())
    if path.is_symlink():
        return None
    return path.resolve()


def _handle_guard_content(arguments: dict[str, Any]) -> dict[str, Any]:
    unknown = _check_unknown_args(
        "guard_content", arguments,
        {"episode", "strict", "max_title_len", "max_narration_chars", "banned_terms"})
    if unknown:
        return unknown
    if "episode" not in arguments:
        return _err("Invalid arguments: 'episode' is required.")

    strict = _bool_arg(arguments, "strict", False)
    if strict is None:
        return _err("Invalid strict: expected a boolean.")
    max_title_len = arguments.get("max_title_len", 80)
    if isinstance(max_title_len, bool) or not isinstance(max_title_len, int) or not (10 <= max_title_len <= 500):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid max_title_len: expected integer in [10, 500]."}]}

    max_narration_chars = arguments.get("max_narration_chars", 4000)
    if isinstance(max_narration_chars, bool) or not isinstance(max_narration_chars, int) or not (100 <= max_narration_chars <= 50000):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid max_narration_chars: expected integer in [100, 50000]."}]}

    banned_terms = arguments.get("banned_terms")
    if banned_terms is not None and (
        not isinstance(banned_terms, list)
        or len(banned_terms) > 1000
        or not all(isinstance(t, str) and len(t) <= 200 for t in banned_terms)
    ):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid banned_terms: expected a list of at most 1000 strings of at most 200 chars."}]}

    report = guard_episode_content(
        arguments.get("episode"),
        strict=strict,
        max_title_len=max_title_len,
        max_narration_chars=max_narration_chars,
        banned_terms=banned_terms,
    )
    return {
        "isError": not report["passed"],
        "structuredContent": report,
        "content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False, indent=2)}],
    }


def _handle_publish_channel(arguments: dict[str, Any]) -> dict[str, Any]:
    unknown = _check_unknown_args(
        "publish_channel", arguments,
        {"episode_id", "channel", "artifact_path", "episode_config_path", "audit_log_path",
         "dry_run", "approved", "approval_token", "guard_strict", "reveal_token",
         "allow_unguarded", "approval_ttl_sec"})
    if unknown:
        return unknown
    bools: dict[str, bool] = {}
    for key, default in (("dry_run", True), ("approved", False), ("guard_strict", False),
                         ("reveal_token", False), ("allow_unguarded", False)):
        value = _bool_arg(arguments, key, default)
        if value is None:
            return _err(f"Invalid {key}: expected a boolean.")
        bools[key] = value
    episode_id = arguments.get("episode_id")
    channel = arguments.get("channel")
    artifact_path = arguments.get("artifact_path")

    if not is_valid_episode_id(episode_id):
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid arguments: 'episode_id' must match ^[a-z0-9_-]{1,64}$."}],
        }
    if not isinstance(channel, str) or channel not in ALLOWED_CHANNELS:
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Invalid channel: expected one of {list(ALLOWED_CHANNELS)}."}],
        }
    if not isinstance(artifact_path, str) or not artifact_path.strip():
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid arguments: 'artifact_path' must be a non-empty string."}],
        }

    episode_config_path = arguments.get("episode_config_path")
    if episode_config_path is not None and (not isinstance(episode_config_path, str) or not episode_config_path.strip()):
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid episode_config_path: expected a non-empty string."}],
        }

    approval_token = arguments.get("approval_token")
    if approval_token is not None and not isinstance(approval_token, str):
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid approval_token: expected a string."}],
        }

    audit_path = _audit_path_arg(arguments)
    if audit_path is None:
        return _err("Invalid audit_log_path: expected a path ending in .jsonl.")

    approval_ttl_sec = arguments.get("approval_ttl_sec", 1800)
    if isinstance(approval_ttl_sec, bool) or not isinstance(approval_ttl_sec, int) or not (60 <= approval_ttl_sec <= 86400):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid approval_ttl_sec: expected integer in [60, 86400]."}]}

    report = evaluate_publish_request(
        episode_id=episode_id,
        channel=channel,
        artifact_path_raw=artifact_path.strip(),
        dry_run=bools["dry_run"],
        approved=bools["approved"],
        approval_token=approval_token,
        episode_config_path_raw=episode_config_path.strip() if isinstance(episode_config_path, str) else None,
        guard_strict=bools["guard_strict"],
        audit_log_path=audit_path,
        reveal_token=bools["reveal_token"],
        allow_unguarded=bools["allow_unguarded"],
        approval_ttl_sec=approval_ttl_sec,
    )
    is_error = report["status"] in {
        "validation_failed", "approval_required", "approval_mismatch",
        "approval_replayed", "approval_expired",
    }
    return {
        "isError": is_error,
        "structuredContent": report,
        "content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False, indent=2)}],
    }


def _handle_get_publish_readback(arguments: dict[str, Any]) -> dict[str, Any]:
    unknown = _check_unknown_args(
        "get_publish_readback", arguments,
        {"episode_id", "channel", "audit_log_path", "limit"})
    if unknown:
        return unknown
    episode_id = arguments.get("episode_id")
    if episode_id is not None and not is_valid_episode_id(episode_id):
        return _err("Invalid episode_id: must match ^[a-z0-9_-]{1,64}$.")
    channel = arguments.get("channel")
    if channel is not None and channel not in ALLOWED_CHANNELS:
        return _err(f"Invalid channel: expected one of {list(ALLOWED_CHANNELS)}.")
    limit = arguments.get("limit", 50)
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid limit: expected integer in [1, 500]."}]}

    audit_path = _audit_path_arg(arguments)
    if audit_path is None:
        return _err("Invalid audit_log_path: expected a path ending in .jsonl.")

    records = read_publish_audit(
        audit_path,
        episode_id=episode_id if isinstance(episode_id, str) else None,
        channel=channel if isinstance(channel, str) else None,
        limit=limit,
    )
    result = {
        "audit_log_path": str(audit_path),
        "count": len(records),
        "records": records,
    }
    return {
        "structuredContent": result,
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
    }


COMPOSITION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _handle_render_episode(arguments: dict[str, Any]) -> dict[str, Any]:
    unknown = _check_unknown_args(
        "render_episode", arguments,
        {"episode_id", "episode_config_path", "factory_root", "output_root", "aspect_ratio",
         "resolution", "fps", "dry_run", "overwrite", "guard_strict", "skip_guard",
         "require_entrypoint", "keep_succeeded", "keep_failed", "keep_dry_run",
         "timeout_sec", "stall_timeout_sec", "backend", "entry_point", "composition_id",
         "remotion_concurrency"})
    if unknown:
        return unknown
    bools: dict[str, bool] = {}
    for key in ("dry_run", "overwrite", "guard_strict", "skip_guard", "require_entrypoint"):
        value = _bool_arg(arguments, key, False)
        if value is None:
            return _err(f"Invalid {key}: expected a boolean.")
        bools[key] = value
    episode_id = arguments.get("episode_id")
    if not is_valid_episode_id(episode_id):
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid arguments: 'episode_id' must match ^[a-z0-9_-]{1,64}$."}],
        }

    config_raw = arguments.get("episode_config_path")
    factory_raw = arguments.get("factory_root")
    if not isinstance(config_raw, str) or not config_raw.strip() or not isinstance(factory_raw, str) or not factory_raw.strip():
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid arguments: 'episode_config_path' and 'factory_root' are required strings."}],
        }

    config_path = Path(config_raw).resolve()
    factory_root = Path(factory_raw).resolve()
    if not config_path.is_file():
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Episode config file not found: {config_path}"}],
        }
    if not factory_root.is_dir():
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Factory root directory not found: {factory_root}"}],
        }

    try:
        config_size = config_path.stat().st_size
    except OSError as exc:
        return _err(f"Failed to stat episode config: {exc}")
    if config_size > MAX_EPISODE_CONFIG_BYTES:
        # Same cap publish enforces; without it a huge config (e.g. a giant
        # unknown field) is loaded whole and duplicated into props/manifest.
        return _err(
            f"Episode config too large: {config_size} bytes "
            f"(limit {MAX_EPISODE_CONFIG_BYTES}).")
    try:
        episode_payload = loads_strict(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, StrictJSONError) as exc:
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Failed to read episode config JSON: {exc}"}],
        }

    schema_errors = validate_episode_payload(episode_payload)
    if schema_errors:
        result = {
            "status": "validation_failed",
            "episode_id": episode_id,
            "schema_errors": schema_errors,
            "error": {
                "code": "SCHEMA_VALIDATION_FAILED",
                "message": "; ".join(schema_errors),
                "recoverable": True,
            },
        }
        return {
            "isError": True,
            "structuredContent": result,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        }

    if isinstance(episode_payload, dict) and episode_payload.get("episode_id") != episode_id:
        return _err(
            f"episode_config episode_id {episode_payload.get('episode_id')!r} does not "
            f"match render episode_id {episode_id!r}.")

    skip_guard = bools["skip_guard"]
    guard_strict = bools["guard_strict"]
    if not skip_guard:
        guard_report = guard_episode_content(episode_payload, strict=guard_strict)
        if not guard_report["passed"]:
            result = {
                "status": "guard_failed",
                "episode_id": episode_id,
                "guard_report": guard_report,
                "error": {
                    "code": "CONTENT_GUARD_FAILED",
                    "message": f"Guard failed with {len(guard_report['violations'])} violations and {len(guard_report['warnings'])} warnings.",
                    "recoverable": True,
                },
            }
            return {
                "isError": True,
                "structuredContent": result,
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
            }

    aspect_ratio = arguments.get("aspect_ratio", "16:9")
    if aspect_ratio not in {"16:9", "9:16", "3:4"}:
        return {"isError": True, "content": [{"type": "text", "text": f"Invalid aspect_ratio: {aspect_ratio}"}]}

    resolution = arguments.get("resolution", "1080p")
    if resolution not in {"720p", "1080p"}:
        return {"isError": True, "content": [{"type": "text", "text": f"Invalid resolution: {resolution}"}]}

    fps = arguments.get("fps", 30)
    if isinstance(fps, bool) or not isinstance(fps, int) or fps not in {24, 30, 60}:
        return {"isError": True, "content": [{"type": "text", "text": f"Invalid fps: {fps}"}]}

    timeout_sec = arguments.get("timeout_sec", 900)
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not (30 <= timeout_sec <= 3600):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid timeout_sec: expected integer in [30, 3600]."}]}

    stall_timeout_sec = arguments.get("stall_timeout_sec", 180)
    if isinstance(stall_timeout_sec, bool) or not isinstance(stall_timeout_sec, int) or not (10 <= stall_timeout_sec <= 1800):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid stall_timeout_sec: expected integer in [10, 1800]."}]}

    backend = arguments.get("backend", "placeholder")
    if not isinstance(backend, str) or backend not in {"placeholder", "remotion"}:
        return {"isError": True, "content": [{"type": "text", "text": f"Invalid backend: {backend}"}]}

    entry_point = arguments.get("entry_point", "src/index.ts")
    if not isinstance(entry_point, str) or not entry_point.strip():
        return {"isError": True, "content": [{"type": "text", "text": "Invalid entry_point: expected a non-empty string."}]}

    composition_id = arguments.get("composition_id", "TutorialEpisode")
    if not isinstance(composition_id, str) or not COMPOSITION_ID_PATTERN.match(composition_id.strip()):
        return _err("Invalid composition_id: must match ^[A-Za-z0-9_-]{1,128}$ (no CLI-flag-like values).")

    remotion_concurrency = arguments.get("remotion_concurrency")
    if remotion_concurrency is not None:
        if isinstance(remotion_concurrency, bool) or not isinstance(remotion_concurrency, int) or not (1 <= remotion_concurrency <= 64):
            return {"isError": True, "content": [{"type": "text", "text": "Invalid remotion_concurrency: expected integer in [1, 64]."}]}

    keep_succeeded = arguments.get("keep_succeeded", 3)
    if isinstance(keep_succeeded, bool) or not isinstance(keep_succeeded, int) or not (1 <= keep_succeeded <= 50):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid keep_succeeded: expected integer in [1, 50]."}]}

    keep_failed = arguments.get("keep_failed", 3)
    if isinstance(keep_failed, bool) or not isinstance(keep_failed, int) or not (0 <= keep_failed <= 50):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid keep_failed: expected integer in [0, 50]."}]}

    keep_dry_run = arguments.get("keep_dry_run", 3)
    if isinstance(keep_dry_run, bool) or not isinstance(keep_dry_run, int) or not (0 <= keep_dry_run <= 50):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid keep_dry_run: expected integer in [0, 50]."}]}

    output_root_raw = arguments.get("output_root", "artifacts/renders")
    if not isinstance(output_root_raw, str) or not output_root_raw.strip():
        return _err("Invalid output_root: expected a non-empty string.")
    output_root = Path(output_root_raw)
    dry_run = bools["dry_run"]
    overwrite = bools["overwrite"]
    require_entrypoint = bools["require_entrypoint"]
    # Entrypoint containment is always enforced; existence only on request.
    entry_errors = validate_factory_entrypoint(
        factory_root, entry_point.strip(), require_exists=require_entrypoint)
    if entry_errors:
        return _err("; ".join(entry_errors))

    req = RenderRequest(
        episode_id=episode_id,
        episode_config_path=config_path,
        factory_root=factory_root,
        output_root=output_root,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        fps=fps,
        dry_run=dry_run,
        overwrite=overwrite,
        timeout_sec=timeout_sec,
        stall_timeout_sec=stall_timeout_sec,
        backend=backend,
        entry_point=entry_point.strip(),
        composition_id=composition_id.strip(),
        remotion_concurrency=remotion_concurrency,
        keep_succeeded=keep_succeeded,
        keep_failed=keep_failed,
        keep_dry_run=keep_dry_run,
        require_entrypoint=require_entrypoint,
    )
    try:
        result = run_render_episode(req)
    except (OSError, ValueError) as exc:
        # Filesystem setup failures (output_root under a file, permission
        # denied, episode_dir symlink) must surface as a structured tool
        # error, not an exception escaping call_tool.
        result = {
            "status": "failed",
            "episode_id": episode_id,
            "error": {"code": "RENDER_SETUP_ERROR", "message": str(exc),
                      "recoverable": True},
        }
        return {
            "isError": True,
            "structuredContent": result,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        }
    config_aspect = episode_payload.get("aspect_ratio") if isinstance(episode_payload, dict) else None
    if config_aspect and config_aspect != aspect_ratio:
        result["warnings"] = [
            f"episode_config aspect_ratio {config_aspect} differs from render "
            f"aspect_ratio {aspect_ratio}; the render parameter wins"
        ]
    is_error = result.get("status") in {"timed_out", "failed"}
    return {
        "isError": is_error,
        "structuredContent": result,
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _err("Invalid arguments: expected an object.")
    if name == "plan_episode":
        unknown = _check_unknown_args("plan_episode", arguments, {"topic", "aspect_ratio"})
        if unknown:
            return unknown
        topic = arguments.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            return _err("Invalid arguments: 'topic' must be a non-empty string.")
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in topic):
            return _err("Invalid topic: must not contain lone surrogate characters.")
        if len(topic.strip()) > MAX_TITLE_LEN:
            return _err(f"Invalid topic: at most {MAX_TITLE_LEN} chars (it becomes the episode title).")
        aspect_ratio = arguments.get("aspect_ratio", "16:9")
        if aspect_ratio not in {"16:9", "9:16", "3:4"}:
            return _err(f"Invalid aspect_ratio: {aspect_ratio}")
        plan = build_episode_plan(topic=topic, aspect_ratio=aspect_ratio)
        schema_errors = validate_episode_payload(plan)
        result = {
            "valid": len(schema_errors) == 0,
            "schema_errors": schema_errors,
            "guard_report": guard_episode_content(plan),
            "episode": plan,
        }
        return {
            "structuredContent": result,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        }

    if name == "validate_episode_schema":
        unknown = _check_unknown_args("validate_episode_schema", arguments, {"episode"})
        if unknown:
            return unknown
        episode = arguments.get("episode")
        errors = validate_episode_payload(episode)
        result = {
            "valid": len(errors) == 0,
            "errors": errors,
        }
        return {
            "structuredContent": result,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        }

    if name == "guard_content":
        return _handle_guard_content(arguments)

    if name == "render_episode":
        return _handle_render_episode(arguments)

    if name == "publish_channel":
        return _handle_publish_channel(arguments)

    if name == "get_publish_readback":
        return _handle_get_publish_readback(arguments)

    return {
        "isError": True,
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
    }


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params")

    if msg_id is None:
        return None  # notification: never respond
    if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
        # JSON-RPC ids must be string/number/null; echoing an object/array/
        # bool/float id back can wedge strict clients.
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request: id must be a string or integer"}}
    if isinstance(method, str) and method.startswith("notifications/"):
        return None  # never respond, even if a client includes an id
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32600, "message": "Invalid Request: method must be a string"}}
    if params is not None and not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: params must be an object"}}
    params = params or {}

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        version = (
            requested_version
            if requested_version in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tool_definitions()}}

    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: name must be a string and arguments an object"},
            }
        try:
            result = call_tool(name=name, arguments=arguments)
        except Exception as exc:  # never let one tool call kill the stdio server
            result = {"isError": True, "content": [{"type": "text", "text": f"Internal error in {name}: {exc}"}]}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


MAX_LINE_BYTES = 4 * 1024 * 1024


def serve_stdio(input_stream=sys.stdin, output_stream=sys.stdout) -> None:
    ensure_utf8_stdio()
    def emit(payload: dict[str, Any]) -> bool:
        # ensure_ascii: lone surrogates in caller data can never crash the
        # stdout encoding; clients parse \uXXXX escapes transparently.
        try:
            output_stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
            output_stream.flush()
        except (BrokenPipeError, OSError):
            return False  # client went away; exit quietly, no traceback
        return True

    while True:
        try:
            line = input_stream.readline(MAX_LINE_BYTES + 1)
        except (UnicodeDecodeError, OSError):
            # A strict-encoding stdin (or a broken pipe) must not kill the
            # server with a traceback; report and keep serving if possible.
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32700,
                                   "message": "Parse error: input is not valid UTF-8"}}):
                return
            continue
        if not line:
            return
        if len(line) > MAX_LINE_BYTES and not line.endswith("\n"):
            # Oversized line: drain the rest, report, keep serving.
            while True:
                chunk = input_stream.readline(MAX_LINE_BYTES + 1)
                if not chunk or chunk.endswith("\n"):
                    break
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32600,
                                   "message": f"Invalid Request: line exceeds {MAX_LINE_BYTES} bytes"}}):
                return
            continue
        # Some Windows MCP clients prefix the first line with a UTF-8 BOM;
        # strip it instead of answering a parse error for a valid request.
        raw = line.strip().lstrip("\ufeff")
        if not raw:
            continue
        try:
            msg = loads_strict(raw)
        except (json.JSONDecodeError, StrictJSONError, RecursionError) as exc:
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32700, "message": f"Parse error: {exc}"}}):
                return
            continue
        if isinstance(msg, list):
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32600,
                                   "message": "Invalid Request: batch requests are not supported"}}):
                return
            continue
        if not isinstance(msg, dict):
            if not emit({"jsonrpc": "2.0", "id": None,
                         "error": {"code": -32600, "message": "Invalid Request: expected a JSON object"}}):
                return
            continue
        try:
            response = handle_message(msg)
        except (Exception, RecursionError) as exc:  # never kill the server
            response = {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32603, "message": f"Internal error: {exc}"}}
        if response is not None and not emit(response):
            return


if __name__ == "__main__":
    serve_stdio()
