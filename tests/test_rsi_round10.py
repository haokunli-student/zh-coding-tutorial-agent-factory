"""RSI round 10: duplicate JSON keys / non-standard constants in external
JSON (stdio requests, episode configs, handoff payloads) must be rejected
instead of silently keeping the last value; Windows-only entry_point syntax
(backslash separators, NTFS ADS colon, trailing dot/space segments) must not
pass POSIX validation; env approval secret whitespace handling must match
the secret-file path."""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import handoff_runner  # noqa: E402
import mcp_server  # noqa: E402
import publish_gate  # noqa: E402
from _jsonutil import StrictJSONError, loads_strict  # noqa: E402


def _factory(tmp_path: Path) -> Path:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (factory / "package.json").write_text('{"name":"f"}', encoding="utf-8")
    return factory


def _episode() -> dict:
    return mcp_server.call_tool(
        "plan_episode", {"topic": "NumPy 滚动收益"})["structuredContent"]["episode"]


def _stdio(data: str) -> str:
    out = io.StringIO()
    mcp_server.serve_stdio(io.StringIO(data), out)
    return out.getvalue()


def test_loads_strict_rejects_duplicates_and_constants() -> None:
    assert loads_strict('{"a": 1}') == {"a": 1}
    with pytest.raises(StrictJSONError):
        loads_strict('{"a": 1, "a": 2}')
    with pytest.raises(StrictJSONError):
        loads_strict('{"a": {"b": 1, "b": 2}}')
    for const in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(StrictJSONError):
            loads_strict('{"a": %s}' % const)


def test_stdio_duplicate_keys_rejected_server_survives() -> None:
    out = _stdio(
        '{"jsonrpc":"2.0","id":1,"method":"ping","method":"tools/list"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    )
    lines = [json.loads(line) for line in out.splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert "duplicate" in lines[0]["error"]["message"]
    assert lines[1]["result"] == {}


def test_render_config_duplicate_keys_rejected(tmp_path) -> None:
    ep = _episode()
    raw = json.dumps(ep, ensure_ascii=False)
    cfg = tmp_path / "dup.json"
    cfg.write_text('{"episode_id":"evil-ep","title":"EVIL",' + raw[1:],
                   encoding="utf-8")
    result = mcp_server.call_tool("render_episode", {
        "episode_id": ep["episode_id"],
        "episode_config_path": str(cfg),
        "factory_root": str(_factory(tmp_path)),
        "output_root": str(tmp_path / "out"),
        "backend": "placeholder",
        "dry_run": True,
    })
    assert result["isError"]
    assert "duplicate" in result["content"][0]["text"]


def test_publish_config_duplicate_keys_rejected(tmp_path) -> None:
    ep = _episode()
    raw = json.dumps(ep, ensure_ascii=False)
    cfg = tmp_path / "dup.json"
    cfg.write_text('{"publish_targets":["xiaohongshu"],' + raw[1:],
                   encoding="utf-8")
    artifact = tmp_path / "video.mp4"
    artifact.write_bytes(b"\x00" * 2048)
    result = mcp_server.call_tool("publish_channel", {
        "episode_id": ep["episode_id"],
        "channel": "bilibili",
        "artifact_path": str(artifact),
        "episode_config_path": str(cfg),
        "audit_log_path": str(tmp_path / "audit.jsonl"),
        "dry_run": True,
    })
    assert result["isError"]
    assert "duplicate" in json.dumps(result, ensure_ascii=False)


def test_handoff_duplicate_status_rejected(tmp_path, monkeypatch) -> None:
    payload = tmp_path / "handoff.json"
    payload.write_text(
        '{"status":"rejected","status":"approved_handoff","channel":"bilibili"}',
        encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "handoff_runner", "--handoff-json", str(payload),
        "--factory-root", str(tmp_path)])
    with pytest.raises(SystemExit, match="duplicate"):
        handoff_runner.main()


@pytest.mark.parametrize("entry", [
    r"src\..\..\evil.ts",
    r"src\index.ts",
    "src/index.ts:evil",
    "src/index.ts:$DATA",
    "src/index.ts.",
    "src /index.ts",
    "src//index.ts",
    r"C:\evil\index.ts",
    r"\\server\share\index.ts",
])
def test_entry_point_windows_syntax_rejected(tmp_path, entry) -> None:
    ep = _episode()
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(ep, ensure_ascii=False), encoding="utf-8")
    result = mcp_server.call_tool("render_episode", {
        "episode_id": ep["episode_id"],
        "episode_config_path": str(cfg),
        "factory_root": str(_factory(tmp_path)),
        "output_root": str(tmp_path / "out"),
        "backend": "remotion",
        "entry_point": entry,
        "dry_run": True,
    })
    assert result["isError"], entry


def test_env_secret_whitespace_matches_file_secret(tmp_path, monkeypatch) -> None:
    secret = "y" * 40
    monkeypatch.setenv(publish_gate.SECRET_ENV_VAR, f"  {secret}\n")
    assert publish_gate._approval_secret(tmp_path) == secret.encode("utf-8")
    assert os.environ[publish_gate.SECRET_ENV_VAR].strip() == secret
