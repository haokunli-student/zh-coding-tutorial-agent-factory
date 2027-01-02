"""RSI round 8 confirmation: Windows reserved episode ids, corrupt approval
state types, special-file (FIFO/dir) hangs, BrokenPipe, handoff malformed
payloads, pre-existing loose file permissions."""

from __future__ import annotations

import hashlib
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


def _ep(episode_id: str) -> dict:
    return {
        "episode_id": episode_id, "title": "标题", "language": "zh-CN",
        "aspect_ratio": "16:9", "publish_targets": [],
        "sections": [{"id": "s1", "narration": "中文旁白内容测试足够长", "duration_sec": 10}],
    }


def test_windows_reserved_episode_ids_rejected():
    for rid in ("con", "prn", "aux", "nul", "com0", "com1", "lpt9"):
        assert mcp_server.validate_episode_payload(_ep(rid)), rid
        assert not publish_gate.is_valid_episode_id(rid)
    # Near-misses stay valid.
    for ok in ("con-1", "console", "ep-con", "com10", "lpt"):
        assert publish_gate.is_valid_episode_id(ok), ok
    # Tool layer rejects before touching the filesystem.
    result = mcp_server.call_tool("publish_channel", {
        "episode_id": "con", "channel": "xiaohongshu", "artifact_path": "x.mp4"})
    assert result.get("isError")


def test_corrupt_approval_state_never_crashes_gate(tmp_path):
    sd = tmp_path
    tok = "appr_" + "a" * 32
    for bad_expires in ("soon", None, [1], True, float("inf"), float("nan")):
        rec = {
            "token_sha256": hashlib.sha256(tok.encode()).hexdigest(),
            "expires_at_epoch": bad_expires, "used_at_epoch": None,
            "episode_id": "ep1", "channel": "xiaohongshu",
            "artifact_sha256": "a", "episode_sha256": "b",
        }
        (sd / "approvals.json").write_text(json.dumps({"apv_1": rec}), encoding="utf-8")
        outcome, _ = publish_gate._consume_approval(
            state_dir=sd, token=tok, episode_id="ep1", channel="xiaohongshu",
            artifact_sha256="a", episode_digest="b", now_epoch=1000.0)
        assert outcome == "expired", bad_expires
        # Prune/save path is type-safe too and drops the corrupt record.
        publish_gate._save_approvals(sd, publish_gate._load_approvals(sd))
        assert publish_gate._load_approvals(sd) == {}


def test_special_files_fail_fast_not_hang(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir()
    (sd / ".approval_secret").mkdir()
    with pytest.raises(OSError, match="not a regular file"):
        publish_gate._approval_secret(sd)

    audit = tmp_path / "audit.jsonl"
    audit.mkdir()
    with pytest.raises(OSError, match="not a regular file"):
        publish_gate.append_publish_audit(audit, {"event": "x"})

    if hasattr(os, "mkfifo"):
        fifo_secret_dir = tmp_path / "state2"
        fifo_secret_dir.mkdir()
        os.mkfifo(fifo_secret_dir / ".approval_secret")
        with pytest.raises(OSError, match="not a regular file"):
            publish_gate._approval_secret(fifo_secret_dir)
        fifo_audit = tmp_path / "fifo.jsonl"
        os.mkfifo(fifo_audit)
        with pytest.raises(OSError, match="not a regular file"):
            publish_gate.append_publish_audit(fifo_audit, {"event": "x"})


def test_preexisting_loose_permissions_tightened(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission bits")
    audit = tmp_path / "audit.jsonl"
    audit.write_text("", encoding="utf-8")
    os.chmod(audit, 0o644)
    publish_gate.append_publish_audit(audit, {"event": "x"})
    assert (audit.stat().st_mode & 0o777) == 0o600

    sd = tmp_path / "state"
    sd.mkdir()
    secret = sd / ".approval_secret"
    secret.write_text("a" * 64, encoding="utf-8")
    os.chmod(secret, 0o644)
    publish_gate._approval_secret(sd)
    assert (secret.stat().st_mode & 0o777) == 0o600


def test_serve_stdio_broken_pipe_exits_quietly():
    class BrokenOut(io.TextIOBase):
        def write(self, s):  # noqa: ANN001, ANN202
            raise BrokenPipeError("closed")

        def flush(self):  # noqa: ANN202
            raise BrokenPipeError("closed")

    # Must return, not raise.
    mcp_server.serve_stdio(
        input_stream=io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n'),
        output_stream=BrokenOut(),
    )


def test_handoff_malformed_payloads_do_not_crash(tmp_path):
    for artifacts in ("oops", [1], 42, None):
        cmd = handoff_runner.build_handoff_command(
            {"channel": "x", "artifacts": artifacts}, tmp_path)
        assert cmd[0] == "echo"


def test_huge_lock_pid_and_audit_limit_bounds(tmp_path):
    import content_guard_adapter as guard
    import render_runner

    assert publish_gate._pid_alive(999999999999999999999) is False
    assert render_runner._pid_alive(999999999999999999999) is False
    audit = tmp_path / "a.jsonl"
    audit.write_text("\n".join(json.dumps({"i": i}) for i in range(5)), encoding="utf-8")
    assert publish_gate.read_publish_audit(audit, limit=0) == []
    assert publish_gate.read_publish_audit(audit, limit=-1) == []
    # Bidi override in a title is flagged, not silently passed.
    ep = _ep("ep1")
    ep["title"] = "abc\u202edef"
    report = guard.guard_episode_content(ep)
    assert any(w["code"] == "TITLE_CONTROL_CHARS" for w in report["warnings"])
