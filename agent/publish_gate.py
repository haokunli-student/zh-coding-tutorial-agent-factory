"""Approval-gated publish validator & dry-run planner for social channels.

Mirrors the upstream publishing adapters in `zh-coding-tutorial-factory`
(`tools/weixin-channels/web_publisher.py`, `tools/xiaohongshu/web_publisher.py`)
without executing live browser automation or reading session cookies.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from content_guard_adapter import guard_episode_content

ALLOWED_CHANNELS: tuple[str, ...] = ("bilibili", "weixin-channels", "xiaohongshu")
EPISODE_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")

CHANNEL_ADAPTER_REFS: dict[str, str] = {
    "bilibili": "scripts/channels_ops.py",
    "weixin-channels": "tools/weixin-channels/web_publisher.py",
    "xiaohongshu": "tools/xiaohongshu/web_publisher.py",
}


def compute_approval_token(
    *,
    episode_id: str,
    channel: str,
    artifact_path: Path,
    episode_payload: dict[str, Any] | None = None,
) -> str:
    """Deterministic approval token binding episode_id, channel, artifact, and content."""
    artifact_digest = ""
    if artifact_path.is_file():
        h = hashlib.sha256()
        with artifact_path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        artifact_digest = h.hexdigest()

    canonical = {
        "episode_id": episode_id,
        "channel": channel,
        "artifact_path": str(artifact_path.resolve()),
        "artifact_sha256": artifact_digest,
        "episode": episode_payload or {},
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"appr_{hashlib.sha256(raw).hexdigest()[:16]}"


def evaluate_publish_request(
    *,
    episode_id: str,
    channel: str,
    artifact_path_raw: str,
    dry_run: bool = True,
    approved: bool = False,
    approval_token: str | None = None,
    episode_config_path_raw: str | None = None,
    guard_strict: bool = False,
) -> dict[str, Any]:
    """Validate artifacts, content guard, and explicit approval gate for publishing."""
    errors: list[str] = []
    if not EPISODE_ID_PATTERN.match(episode_id):
        errors.append("episode_id must match ^[a-z0-9_-]{1,64}$")
    if channel not in ALLOWED_CHANNELS:
        errors.append(f"channel must be one of {list(ALLOWED_CHANNELS)}")

    artifact_path = Path(artifact_path_raw).resolve()
    artifact_exists = artifact_path.is_file()
    artifact_bytes = artifact_path.stat().st_size if artifact_exists else 0
    if not artifact_exists:
        errors.append(f"artifact not found: {artifact_path}")
    elif artifact_bytes == 0:
        errors.append(f"artifact is empty: {artifact_path}")

    episode_payload: dict[str, Any] | None = None
    guard_report: dict[str, Any] | None = None
    if episode_config_path_raw:
        cfg_path = Path(episode_config_path_raw).resolve()
        if not cfg_path.is_file():
            errors.append(f"episode_config_path not found: {cfg_path}")
        else:
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    errors.append("episode_config_path must contain a JSON object")
                else:
                    episode_payload = loaded
                    guard_report = guard_episode_content(loaded, strict=guard_strict)
                    if not guard_report["passed"]:
                        errors.append(
                            f"content guard failed ({len(guard_report['violations'])} violations, "
                            f"{len(guard_report['warnings'])} warnings)"
                        )
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"failed to parse episode_config_path: {exc}")

    expected_token = compute_approval_token(
        episode_id=episode_id,
        channel=channel,
        artifact_path=artifact_path,
        episode_payload=episode_payload,
    )

    if errors:
        return {
            "status": "validation_failed",
            "requires_approval": True,
            "approved": approved,
            "dry_run": dry_run,
            "episode_id": episode_id,
            "channel": channel,
            "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
            "expected_approval_token": expected_token,
            "artifacts": {
                "path": str(artifact_path),
                "exists": artifact_exists,
                "bytes": artifact_bytes,
            },
            "guard_report": guard_report,
            "errors": errors,
            "error": {
                "code": "PUBLISH_VALIDATION_FAILED",
                "message": "; ".join(errors),
                "recoverable": True,
            },
        }

    if dry_run:
        return {
            "status": "dry_run_passed",
            "requires_approval": True,
            "approved": approved,
            "dry_run": True,
            "episode_id": episode_id,
            "channel": channel,
            "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
            "expected_approval_token": expected_token,
            "artifacts": {
                "path": str(artifact_path),
                "exists": True,
                "bytes": artifact_bytes,
            },
            "guard_report": guard_report,
            "errors": [],
            "error": None,
        }

    if not approved:
        return {
            "status": "approval_required",
            "requires_approval": True,
            "approved": False,
            "dry_run": False,
            "episode_id": episode_id,
            "channel": channel,
            "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
            "expected_approval_token": expected_token,
            "artifacts": {
                "path": str(artifact_path),
                "exists": True,
                "bytes": artifact_bytes,
            },
            "guard_report": guard_report,
            "errors": [],
            "error": {
                "code": "APPROVAL_REQUIRED",
                "message": "Explicit human approval (approved=true) is required before publishing.",
                "recoverable": True,
            },
        }

    if not approval_token or approval_token.strip() != expected_token:
        return {
            "status": "approval_mismatch",
            "requires_approval": True,
            "approved": True,
            "dry_run": False,
            "episode_id": episode_id,
            "channel": channel,
            "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
            "expected_approval_token": expected_token,
            "artifacts": {
                "path": str(artifact_path),
                "exists": True,
                "bytes": artifact_bytes,
            },
            "guard_report": guard_report,
            "errors": ["approval_token does not match expected_approval_token"],
            "error": {
                "code": "APPROVAL_TOKEN_MISMATCH",
                "message": "Provided approval_token does not match the artifact/episode approval token.",
                "recoverable": True,
            },
        }

    return {
        "status": "approved_handoff",
        "requires_approval": True,
        "approved": True,
        "dry_run": False,
        "episode_id": episode_id,
        "channel": channel,
        "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
        "approval_token": approval_token.strip(),
        "artifacts": {
            "path": str(artifact_path),
            "exists": True,
            "bytes": artifact_bytes,
        },
        "guard_report": guard_report,
        "handoff": {
            "mode": "manual_or_external_adapter",
            "note": "Approval verified; invoke upstream publisher outside MCP or via explicit runner.",
        },
        "errors": [],
        "error": None,
    }
