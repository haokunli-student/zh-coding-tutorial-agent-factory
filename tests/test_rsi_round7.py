"""RSI round 7 confirmation: guard scan-budget bypass, Unicode normalization,
audit timestamp forgery, MCP id validation, weak env secret, stale-lock
holder liveness, oversized episode config."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import content_guard_adapter as guard  # noqa: E402
import mcp_server  # noqa: E402
import publish_gate  # noqa: E402

SECRET = "sk-" + "A" * 30


def _ep(**kw):
    base = {"episode_id": "ep1", "title": "标题", "language": "zh-CN",
            "sections": [{"id": "s1", "narration": "中文旁白内容测试"}]}
    base.update(kw)
    return base


def test_guard_nfkc_and_homoglyph_evasion() -> None:
    assert not guard.guard_episode_content(_ep(notes="ｓｋ－" + "Ａ" * 30))["passed"]
    assert not guard.guard_episode_content(_ep(notes="аpi_key = abcdefgh12345678"))["passed"]
    report = guard.guard_episode_content(_ep(notes="１００％有效"))
    assert any(w["code"] == "ABSOLUTE_CLAIM" for w in report["warnings"])


def test_guard_scan_budget_cannot_be_padded_past() -> None:
    # Secret beyond the old 200k-char budget is now actually scanned.
    assert not guard.guard_episode_content(_ep(notes="x" * 210_000, extra=SECRET))["passed"]
    # Beyond the new budget later fields go unscanned: fail closed.
    report = guard.guard_episode_content(_ep(notes="x" * 2_100_000, extra=SECRET))
    assert not report["passed"]
    assert any(v["code"] == "SCAN_TRUNCATED" for v in report["violations"])


def test_guard_scans_dict_keys_and_deep_nesting() -> None:
    assert not guard.guard_episode_content(_ep(extra={SECRET: "v"}))["passed"]
    assert not guard.guard_episode_content(_ep(extra={"稳赚不赔": "v"}))["passed"]
    nested = SECRET
    for i in range(12):
        nested = {f"k{i}": nested}
    assert not guard.guard_episode_content(_ep(extra=nested))["passed"]
    many = {f"f{i}": "ok" for i in range(2100)}
    many["zz"] = SECRET
    assert not guard.guard_episode_content(_ep(extra=many))["passed"]


def test_audit_recorded_at_cannot_be_forged(tmp_path) -> None:
    log = tmp_path / "audit.jsonl"
    publish_gate.append_publish_audit(
        log, {"episode_id": "ep1", "recorded_at": "1999-01-01T00:00:00Z"})
    (record,) = publish_gate.read_publish_audit(log)
    assert record["recorded_at"] != "1999-01-01T00:00:00Z"


def test_mcp_id_validation() -> None:
    for bad_id in ({"x": 1}, [1], True, 1.5):
        resp = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
        assert resp["id"] is None and resp["error"]["code"] == -32600
    # notifications/* never gets a response, with or without an id
    # (some MCP clients include one; erroring can break the handshake).
    assert mcp_server.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "notifications/initialized"}) is None
    assert mcp_server.handle_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_weak_env_secret_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(publish_gate.SECRET_ENV_VAR, "short")
    with pytest.raises(OSError, match="shorter than 32"):
        publish_gate._approval_secret(tmp_path)
    monkeypatch.setenv(publish_gate.SECRET_ENV_VAR, "x" * 32)
    assert publish_gate._approval_secret(tmp_path) == b"x" * 32


def test_stale_lock_only_reclaimed_when_holder_dead(tmp_path) -> None:
    lock = tmp_path / ".approvals.lock"
    old = time.time() - 3600
    lock.write_text(str(os.getpid()), encoding="ascii")
    os.utime(lock, (old, old))
    with pytest.raises(TimeoutError):
        with publish_gate._state_lock(tmp_path, timeout_sec=0.3):
            pass
    lock.write_text("999999", encoding="ascii")
    os.utime(lock, (old, old))
    with publish_gate._state_lock(tmp_path, timeout_sec=2):
        pass


def test_oversized_episode_config_rejected(tmp_path) -> None:
    cfg = tmp_path / "big.json"
    cfg.write_text(json.dumps({"episode_id": "ep1", "pad": "x" * 9_000_000}),
                   encoding="utf-8")
    result = publish_gate.evaluate_publish_request(
        episode_id="ep1", channel="bilibili",
        artifact_path_raw=str(tmp_path / "no.mp4"),
        episode_config_path_raw=str(cfg), dry_run=True,
        approval_state_dir=tmp_path / "state")
    assert result["status"] == "validation_failed"
    assert any("too large" in e for e in result["errors"])


def test_cli_chinese_output_survives_cp1252_console(tmp_path) -> None:
    """Windows CI regression: cp1252 stdout + Chinese JSON must not crash."""
    import subprocess

    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    proc = subprocess.run(
        [sys.executable, str(AGENT_DIR / "orchestrator_skeleton.py"),
         "--topic", "NumPy 向量化", "--dry-run"],
        capture_output=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    payload = json.loads(proc.stdout.decode("utf-8"))
    assert "这一集我们来聊" in payload["episode"]["sections"][0]["narration"]

    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps(
        {"status": "approved_handoff", "channel": "bilibili",
         "approval_id": "apv_x", "artifacts": {"path": "中文路径/video.mp4"}},
        ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(AGENT_DIR / "handoff_runner.py"),
         "--handoff-json", str(handoff), "--factory-root", str(tmp_path)],
        capture_output=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "中文路径" in proc.stdout.decode("utf-8")
