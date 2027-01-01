"""Zero-dependency stdio MCP (JSON-RPC 2.0) server skeleton for episode planning.

Exposes:
- `plan_episode`: builds a structured episode plan matching `contracts/episode.schema.json`.
- `validate_episode_schema`: validates an episode JSON payload against `contracts/episode.schema.json`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from orchestrator_skeleton import build_episode_plan

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "contracts" / "episode.schema.json"

SERVER_INFO = {
    "name": "zh-coding-tutorial-agent-factory",
    "version": "0.1.0",
}

SUPPORTED_PROTOCOL_VERSIONS = ["2024-11-05", "2025-03-26", "2025-06-18"]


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
    ]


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
        raw_args = params.get("arguments")
        arguments = {} if raw_args is None else raw_args
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
            }
        result = call_tool(name=name, arguments=arguments)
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
