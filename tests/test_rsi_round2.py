"""RSI round 2 regression tests: adversarial input handling."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import content_guard_adapter as guard  # noqa: E402
import handoff_runner  # noqa: E402
import mcp_server  # noqa: E402


def _ep(**over):
    ep = {
        "episode_id": "ep-1", "title": "NumPy 教程", "language": "zh-CN",
        "sections": [{"id": "s1", "narration": "中文旁白", "duration_sec": 10}],
    }
    ep.update(over)
    return ep


def test_schema_bounds() -> None:
    assert mcp_server.validate_episode_payload(_ep()) == []
    cases = [
        _ep(episode_id="BAD ID!!"),
        _ep(language=""),
        _ep(language="not a tag"),
        _ep(title="x" * 201),
        _ep(publish_targets=["bilibili", "bilibili"]),
        _ep(sections=[{"id": "s", "narration": "n", "duration_sec": float("nan")}]),
        _ep(sections=[{"id": "s", "narration": "n", "duration_sec": float("inf")}]),
        _ep(sections=[{"id": "s", "narration": "n", "duration_sec": 10**400}]),
        _ep(sections=[{"id": "s", "narration": "n"}, {"id": "s", "narration": "n2"}]),
        _ep(sections=[{"id": f"s{i}", "narration": "n"} for i in range(201)]),
        _ep(sections=[{"id": "Bad Id", "narration": "n"}]),
    ]
    for payload in cases:
        assert mcp_server.validate_episode_payload(payload), payload


def test_malformed_jsonrpc_never_kills_server() -> None:
    lines = [
        "{not json",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1]}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "x"}),
        json.dumps([{"jsonrpc": "2.0", "id": 3, "method": "ping"}]),
        json.dumps("just a string"),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": 42}),
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}),
    ]
    out = io.StringIO()
    mcp_server.serve_stdio(input_stream=io.StringIO("\n".join(lines) + "\n"), output_stream=out)
    responses = [json.loads(x) for x in out.getvalue().splitlines()]
    assert responses[-1] == {"jsonrpc": "2.0", "id": 5, "result": {}}
    codes = [r["error"]["code"] for r in responses if "error" in r]
    assert codes == [-32700, -32602, -32602, -32600, -32600, -32600]


def test_oversized_line_rejected_and_server_continues(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "MAX_LINE_BYTES", 64)
    lines = ["x" * 200, json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"})]
    out = io.StringIO()
    mcp_server.serve_stdio(input_stream=io.StringIO("\n".join(lines) + "\n"), output_stream=out)
    responses = [json.loads(x) for x in out.getvalue().splitlines()]
    assert responses[0]["error"]["code"] == -32600
    assert responses[1]["id"] == 9


def test_strict_booleans_and_unknown_args() -> None:
    r = mcp_server.call_tool("publish_channel", {
        "episode_id": "ep-1", "channel": "bilibili", "artifact_path": "/tmp/v.mp4",
        "approved": "false"})
    assert r["isError"] and "approved" in r["content"][0]["text"]
    r = mcp_server.call_tool("publish_channel", {
        "episode_id": "ep-1", "channel": "bilibili", "artifact_path": "/tmp/v.mp4",
        "dryrun": False})
    assert r["isError"] and "unknown" in r["content"][0]["text"]
    r = mcp_server.call_tool("guard_content", {"episode": _ep(), "strict": 1})
    assert r["isError"]


def test_guard_recursive_secrets_and_banned_union() -> None:
    assert not guard.guard_episode_content(_ep(notes="api_key=abcd1234efgh5678"))["passed"]
    assert not guard.guard_episode_content(_ep(meta={"aws": "AKIAIOSFODNN7EXAMPLE"}))["passed"]
    assert not guard.guard_episode_content(
        _ep(sections=[{"id": "s", "narration": "-----BEGIN PRIVATE KEY-----"}]))["passed"]
    # caller cannot disable default banned terms; whitespace evasion caught
    assert not guard.guard_episode_content(_ep(title="稳赚不赔"), banned_terms=[])["passed"]
    assert not guard.guard_episode_content(_ep(title="稳 赚 不 赔"))["passed"]
    # zh-CN with English-only narration warns (fails strict)
    english = _ep(sections=[{"id": "s", "narration": "English only narration"}])
    report = guard.guard_episode_content(english, strict=True)
    assert not report["passed"]
    assert any(w["code"] == "NARRATION_NOT_CHINESE" for w in report["warnings"])


def test_render_arg_injection_and_mismatch(tmp_path) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(_ep()), encoding="utf-8")
    base = {"episode_id": "ep-1", "episode_config_path": str(cfg),
            "factory_root": str(factory), "output_root": str(tmp_path / "out")}
    r = mcp_server.call_tool("render_episode", dict(base, composition_id="--props=/etc/passwd"))
    assert r["isError"] and "composition_id" in r["content"][0]["text"]
    r = mcp_server.call_tool("render_episode", dict(base, entry_point="../outside.ts"))
    assert r["isError"] and "escapes" in r["content"][0]["text"]
    r = mcp_server.call_tool("render_episode", dict(base, episode_id="ep-other"))
    assert r["isError"] and "does not match" in r["content"][0]["text"]
    r = mcp_server.call_tool("render_episode", dict(base, fps=30.0))
    assert r["isError"] and "fps" in r["content"][0]["text"]


def test_audit_path_must_be_jsonl(tmp_path) -> None:
    r = mcp_server.call_tool("publish_channel", {
        "episode_id": "ep-1", "channel": "bilibili", "artifact_path": "/tmp/v.mp4",
        "audit_log_path": str(tmp_path / "authorized_keys")})
    assert r["isError"] and ".jsonl" in r["content"][0]["text"]


def test_handoff_never_echoes_token() -> None:
    cmd = handoff_runner.build_handoff_command(
        {"channel": "bilibili", "approval_id": "apv_1",
         "approval_token": "appr_shouldnotappear", "artifacts": {"path": "/tmp/v.mp4"}},
        Path("/tmp"))
    assert "appr_shouldnotappear" not in " ".join(cmd)


def test_plan_topic_cap_and_guard_report() -> None:
    r = mcp_server.call_tool("plan_episode", {"topic": "x" * 201})
    assert r["isError"]
    r = mcp_server.call_tool("plan_episode", {"topic": "稳赚不赔的量化策略"})
    assert r["structuredContent"]["guard_report"]["passed"] is False
