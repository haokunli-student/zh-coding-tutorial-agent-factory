"""RSI round 6 verification: stdio subprocess e2e, boundaries, null alignment."""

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


def test_null_fields_rejected_like_schema() -> None:
    base = {"episode_id": "ep-1", "title": "t", "language": "zh-CN",
            "sections": [{"id": "s", "narration": "中文"}]}
    assert mcp_server.validate_episode_payload(dict(base, aspect_ratio=None))
    assert mcp_server.validate_episode_payload(dict(base, publish_targets=None))
    bad = dict(base, sections=[{"id": "s", "narration": "中文",
                                "duration_sec": None, "code_snippet": None}])
    assert len(mcp_server.validate_episode_payload(bad)) == 2


def test_schema_max_boundaries() -> None:
    payload = {"episode_id": "ep-1", "title": "x" * 200, "language": "zh-CN",
               "sections": [{"id": f"s{i}", "narration": "中文", "duration_sec": 3600}
                            for i in range(200)]}
    assert mcp_server.validate_episode_payload(payload) == []
    payload["sections"][0]["duration_sec"] = 3600.1
    assert mcp_server.validate_episode_payload(payload)


def test_stdio_subprocess_end_to_end(tmp_path) -> None:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(AGENT_DIR / "mcp_server.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdin is not None and proc.stdout is not None

    def rpc(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    try:
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"}})
        assert init["result"]["protocolVersion"] == "2025-03-26"
        plan = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "plan_episode",
                               "arguments": {"topic": "Pandas 分组聚合"}}})
        episode = plan["result"]["structuredContent"]["episode"]
        cfg = tmp_path / "ep.json"
        cfg.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
        render = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": "render_episode", "arguments": {
                          "episode_id": episode["episode_id"],
                          "episode_config_path": str(cfg),
                          "factory_root": str(factory),
                          "output_root": str(tmp_path / "renders"),
                          "backend": "placeholder"}}})
        render_sc = render["result"]["structuredContent"]
        assert render_sc["status"] == "succeeded"
        publish = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                       "params": {"name": "publish_channel", "arguments": {
                           "episode_id": episode["episode_id"], "channel": "bilibili",
                           "artifact_path": render_sc["artifacts"]["video_path"],
                           "episode_config_path": str(cfg),
                           "audit_log_path": str(tmp_path / "audit.jsonl"),
                           "dry_run": True}}})
        publish_sc = publish["result"]["structuredContent"]
        assert publish_sc["status"] == "dry_run_passed"
        assert "expected_approval_token" not in publish_sc
        assert Path(publish_sc["token_file"]).is_file()
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=15) == 0
