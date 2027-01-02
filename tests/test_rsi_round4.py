"""RSI round 4 regression tests: evasion variants and media/track validation."""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import content_guard_adapter as guard  # noqa: E402
import media_probe  # noqa: E402
import publish_gate  # noqa: E402
import render_runner  # noqa: E402
from placeholder_media import placeholder_mp4_bytes  # noqa: E402


def _ep(**over):
    ep = {"episode_id": "ep-1", "title": "教程", "language": "zh-CN",
          "sections": [{"id": "s", "narration": "中文旁白"}]}
    ep.update(over)
    return ep


def test_guard_evasion_variants() -> None:
    assert not guard.guard_episode_content(_ep(title="稳\u200b赚\u200b不\u200b赔"))["passed"]
    assert not guard.guard_episode_content(_ep(title="稳。赚。不。赔"))["passed"]
    assert not guard.guard_episode_content(_ep(title="穩賺不賠"))["passed"]
    assert not guard.guard_episode_content(_ep(notes="sk-\u200b" + "a" * 30))["passed"]
    # normal text mentioning stability/profit separately still passes
    assert guard.guard_episode_content(_ep(title="稳定赚钱不赔本的方法"))["passed"]


def _box(t: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), t) + payload


def test_crafted_container_fails_even_degraded(tmp_path) -> None:
    crafted = tmp_path / "c.mp4"
    crafted.write_bytes(
        _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
        + _box(b"moov", _box(b"mvhd", b"\x00" * 100))
        + _box(b"mdat", b"\x00" * 20000))
    assert media_probe.probe_media(crafted)["passed"] is False
    degraded = media_probe.probe_media(crafted, ffprobe_bin="")
    assert degraded["passed"] is False
    assert any("video track" in e for e in degraded["errors"])


def test_real_mp4_container_track_info(tmp_path) -> None:
    real = tmp_path / "r.mp4"
    real.write_bytes(placeholder_mp4_bytes())
    report = media_probe.probe_media(real, ffprobe_bin="")
    assert report["passed"] is True, report
    assert "vide" in report["container"]["track_types"]
    assert report["container"]["width"] == 320


def test_symlink_artifact_render_rejected(tmp_path, monkeypatch) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(_ep(episode_id="ep-r")), encoding="utf-8")
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(placeholder_mp4_bytes())
    monkeypatch.setattr(
        render_runner, "build_render_command",
        lambda req, stage, props_path=None: [
            sys.executable, "-c",
            "import os,sys,pathlib; os.symlink(sys.argv[2], pathlib.Path(sys.argv[1],'video.mp4'))",
            str(stage), str(secret)])
    result = render_runner.run_render_episode(render_runner.RenderRequest(
        episode_id="ep-r", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out"))
    assert result["status"] == "failed"
    assert result["error"]["code"] == "RENDER_ARTIFACT_SYMLINK"


def test_token_bound_to_channel(tmp_path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(_ep(episode_id="ep-x")), encoding="utf-8")
    dry = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=True, reveal_token=True,
        audit_log_path=tmp_path / "a.jsonl")
    cross = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="xiaohongshu", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=dry["expected_approval_token"], audit_log_path=tmp_path / "a.jsonl")
    assert cross["status"] == "approval_mismatch"
    # failed cross-channel attempt must not consume the token
    ok = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=dry["expected_approval_token"], audit_log_path=tmp_path / "a.jsonl")
    assert ok["status"] == "approved_handoff"
