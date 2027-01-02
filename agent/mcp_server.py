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
import re
import sys
from pathlib import Path
from typing import Any

from content_guard_adapter import guard_episode_content
from orchestrator_skeleton import build_episode_plan
from publish_gate import ALLOWED_CHANNELS, evaluate_publish_request, read_publish_audit
from render_runner import RenderRequest, run_render_episode

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "contracts" / "episode.schema.json"
DEFAULT_AUDIT_LOG = REPO_ROOT / "artifacts" / "publish_audit.jsonl"

SERVER_INFO = {
    "name": "zh-coding-tutorial-agent-factory",
    "version": "0.3.0",
}

SUPPORTED_PROTOCOL_VERSIONS = ["2024-11-05", "2025-03-26", "2025-06-18"]
EPISODE_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")


def load_episode_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def validate_episode_payload(payload: Any, schema: dict[str, Any] | None = None) -> list[str]:
    """Lightweight deterministic validator for EpisodeConfig without external deps."""
    schema = schema or load_episode_schema()
    errors: list[str] = []

    if not isinstance(payload, dict):
        return ["episode must be a JSON object"]

    for field in schema.get("required", []):
        if field not in payload:
            errors.append(f"missing required field: {field}")

    episode_id = payload.get("episode_id")
    if "episode_id" in payload and (not isinstance(episode_id, str) or not episode_id.strip()):
        errors.append("episode_id must be a non-empty string")

    title = payload.get("title")
    if "title" in payload and (not isinstance(title, str) or not title.strip()):
        errors.append("title must be a non-empty string")

    language = payload.get("language")
    if "language" in payload and not isinstance(language, str):
        errors.append("language must be a string")

    aspect_ratio = payload.get("aspect_ratio")
    allowed_ratios = schema.get("properties", {}).get("aspect_ratio", {}).get("enum", [])
    if aspect_ratio is not None and allowed_ratios and aspect_ratio not in allowed_ratios:
        errors.append(f"aspect_ratio must be one of {allowed_ratios}")

    publish_targets = payload.get("publish_targets")
    allowed_targets = (
        schema.get("properties", {})
        .get("publish_targets", {})
        .get("items", {})
        .get("enum", [])
    )
    if publish_targets is not None:
        if not isinstance(publish_targets, list):
            errors.append("publish_targets must be a list")
        else:
            for idx, target in enumerate(publish_targets):
                if allowed_targets and target not in allowed_targets:
                    errors.append(f"publish_targets[{idx}] must be one of {allowed_targets}")

    sections = payload.get("sections")
    if "sections" in payload:
        if not isinstance(sections, list) or len(sections) == 0:
            errors.append("sections must be a non-empty list")
        else:
            for idx, sec in enumerate(sections):
                if not isinstance(sec, dict):
                    errors.append(f"sections[{idx}] must be an object")
                    continue
                for req in ("id", "narration"):
                    if not isinstance(sec.get(req), str) or not sec[req].strip():
                        errors.append(f"sections[{idx}].{req} must be a non-empty string")
                if "code_snippet" in sec and sec["code_snippet"] is not None and not isinstance(sec["code_snippet"], str):
                    errors.append(f"sections[{idx}].code_snippet must be a string")
                if "duration_sec" in sec and sec["duration_sec"] is not None:
                    dur = sec["duration_sec"]
                    if not isinstance(dur, (int, float)) or isinstance(dur, bool) or dur < 1:
                        errors.append(f"sections[{idx}].duration_sec must be a number >= 1")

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


def _handle_guard_content(arguments: dict[str, Any]) -> dict[str, Any]:
    if "episode" not in arguments:
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Invalid arguments: 'episode' is required."}],
        }

    strict = bool(arguments.get("strict", False))
    max_title_len = arguments.get("max_title_len", 80)
    if isinstance(max_title_len, bool) or not isinstance(max_title_len, int) or not (10 <= max_title_len <= 500):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid max_title_len: expected integer in [10, 500]."}]}

    max_narration_chars = arguments.get("max_narration_chars", 4000)
    if isinstance(max_narration_chars, bool) or not isinstance(max_narration_chars, int) or not (100 <= max_narration_chars <= 50000):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid max_narration_chars: expected integer in [100, 50000]."}]}

    banned_terms = arguments.get("banned_terms")
    if banned_terms is not None and (
        not isinstance(banned_terms, list) or not all(isinstance(t, str) for t in banned_terms)
    ):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid banned_terms: expected a list of strings."}]}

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
    episode_id = arguments.get("episode_id")
    channel = arguments.get("channel")
    artifact_path = arguments.get("artifact_path")

    if not isinstance(episode_id, str) or not EPISODE_ID_PATTERN.match(episode_id):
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

    audit_raw = arguments.get("audit_log_path")
    audit_path = Path(audit_raw).resolve() if isinstance(audit_raw, str) and audit_raw.strip() else DEFAULT_AUDIT_LOG

    approval_ttl_sec = arguments.get("approval_ttl_sec", 1800)
    if isinstance(approval_ttl_sec, bool) or not isinstance(approval_ttl_sec, int) or not (60 <= approval_ttl_sec <= 86400):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid approval_ttl_sec: expected integer in [60, 86400]."}]}

    report = evaluate_publish_request(
        episode_id=episode_id,
        channel=channel,
        artifact_path_raw=artifact_path.strip(),
        dry_run=bool(arguments.get("dry_run", True)),
        approved=bool(arguments.get("approved", False)),
        approval_token=approval_token,
        episode_config_path_raw=episode_config_path.strip() if isinstance(episode_config_path, str) else None,
        guard_strict=bool(arguments.get("guard_strict", False)),
        audit_log_path=audit_path,
        reveal_token=bool(arguments.get("reveal_token", False)),
        allow_unguarded=bool(arguments.get("allow_unguarded", False)),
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
    episode_id = arguments.get("episode_id")
    channel = arguments.get("channel")
    limit = arguments.get("limit", 50)
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
        return {"isError": True, "content": [{"type": "text", "text": "Invalid limit: expected integer in [1, 500]."}]}

    audit_raw = arguments.get("audit_log_path")
    audit_path = Path(audit_raw).resolve() if isinstance(audit_raw, str) and audit_raw.strip() else DEFAULT_AUDIT_LOG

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


def _handle_render_episode(arguments: dict[str, Any]) -> dict[str, Any]:
    episode_id = arguments.get("episode_id")
    if not isinstance(episode_id, str) or not EPISODE_ID_PATTERN.match(episode_id):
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
        episode_payload = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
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

    skip_guard = bool(arguments.get("skip_guard", False))
    guard_strict = bool(arguments.get("guard_strict", False))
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
    if isinstance(fps, bool) or fps not in {24, 30, 60}:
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
    if not isinstance(composition_id, str) or not composition_id.strip():
        return {"isError": True, "content": [{"type": "text", "text": "Invalid composition_id: expected a non-empty string."}]}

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

    output_root = Path(arguments.get("output_root", "artifacts/renders"))
    dry_run = bool(arguments.get("dry_run", False))
    overwrite = bool(arguments.get("overwrite", False))
    require_entrypoint = bool(arguments.get("require_entrypoint", False))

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
    result = run_render_episode(req)
    is_error = result.get("status") in {"timed_out", "failed"}
    return {
        "isError": is_error,
        "structuredContent": result,
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "plan_episode":
        topic = arguments.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            return {
                "isError": True,
                "content": [{"type": "text", "text": "Invalid arguments: 'topic' must be a non-empty string."}],
            }
        aspect_ratio = arguments.get("aspect_ratio", "16:9")
        allowed = {"16:9", "9:16", "3:4"}
        if aspect_ratio not in allowed:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Invalid aspect_ratio: {aspect_ratio}"}],
            }
        plan = build_episode_plan(topic=topic, aspect_ratio=aspect_ratio)
        schema_errors = validate_episode_payload(plan)
        result = {
            "valid": len(schema_errors) == 0,
            "schema_errors": schema_errors,
            "episode": plan,
        }
        return {
            "structuredContent": result,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        }

    if name == "validate_episode_schema":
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

    if method == "notifications/initialized":
        return None

    if msg_id is None:
        return None

    if method == "initialize":
        requested_version = (msg.get("params") or {}).get("protocolVersion")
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
        params = msg.get("params") or {}
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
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


def serve_stdio(input_stream=sys.stdin, output_stream=sys.stdout) -> None:
    for line in input_stream:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            output_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            output_stream.flush()
            continue

        if not isinstance(msg, dict):
            continue
        response = handle_message(msg)
        if response is not None:
            output_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            output_stream.flush()


if __name__ == "__main__":
    serve_stdio()
