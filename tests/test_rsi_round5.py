"""RSI round 5 regression tests: packaging, manifest drift, type guards."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import mcp_server  # noqa: E402
import props_adapter  # noqa: E402
import publish_gate  # noqa: E402
from orchestrator_skeleton import build_batch_plan  # noqa: E402


def test_package_import_works() -> None:
    # pyproject console script is agent.mcp_server:serve_stdio
    proc = subprocess.run(
        [sys.executable, "-c", "import agent.mcp_server; print(agent.mcp_server.SERVER_INFO['version'])"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == mcp_server.SERVER_INFO["version"]


def test_manifest_matches_server_tools() -> None:
    manifest = json.loads((AGENT_DIR / "tools_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == mcp_server.SERVER_INFO["version"]
    server_tools = {t["name"]: t for t in mcp_server.tool_definitions()}
    manifest_tools = {t["name"]: t for t in manifest["tools"]}
    assert set(manifest_tools) == set(server_tools)
    for name, tool in server_tools.items():
        server_params = set(tool["inputSchema"].get("properties", {}))
        manifest_params = set(manifest_tools[name]["input_schema"].get("properties", {}))
        assert manifest_params == server_params, name
        assert tool["inputSchema"].get("additionalProperties") is False, name


def test_props_publish_targets_type_guard() -> None:
    props = props_adapter.build_factory_input_props(
        {"episode_id": "e", "publish_targets": "bilibili", "sections": []})
    assert props["publishTargets"] == []
    props = props_adapter.build_factory_input_props(
        {"episode_id": "e", "publish_targets": ["bilibili", 42], "sections": []})
    assert props["publishTargets"] == ["bilibili"]


def test_batch_duplicate_episode_ids_surfaced() -> None:
    batch = build_batch_plan(["NumPy 教程", "NumPy 教程", "Pandas 教程"])
    assert batch["count"] == 3
    assert len(batch["duplicate_episode_ids"]) == 1


def test_publish_direct_api_type_guard(tmp_path) -> None:
    result = publish_gate.evaluate_publish_request(
        episode_id=123, channel=None, artifact_path_raw=str(tmp_path / "x.mp4"),
        audit_log_path=tmp_path / "a.jsonl")
    assert result["status"] == "validation_failed"
