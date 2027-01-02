"""RSI round 14 regression tests.

Angles: stdin encoding, packaged schema, guard evasions/PII/report caps,
token surrogates, TTL clamp, partial writes, audit merge, largesize moov,
degraded codec check, attached-pic ffprobe selection, factory src
fingerprint, cached hardlink, render media probe, plan id collisions,
CLI input caps.
"""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import content_guard_adapter as guard  # noqa: E402
import mcp_server  # noqa: E402
import media_probe  # noqa: E402
import orchestrator_skeleton as orch  # noqa: E402
import publish_gate  # noqa: E402
import render_runner  # noqa: E402
from placeholder_media import placeholder_mp4_bytes  # noqa: E402


def _ep(narration: str = "中文旁白", **extra) -> dict:
    ep = {
        "episode_id": "ep-x",
        "title": "标题",
        "language": "zh-CN",
        "sections": [{"id": "s1", "narration": narration}],
    }
    ep.update(extra)
    return ep


def _codes(report: dict) -> list[str]:
    return [v["code"] for v in report["violations"]]


# --- stdin encoding -------------------------------------------------------

def test_serve_stdio_survives_strict_stdin_decode_error() -> None:
    class StrictStream(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def readline(self, size: int = -1) -> str:  # type: ignore[override]
            self.calls += 1
            if self.calls == 1:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
            if self.calls == 2:
                return '{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
            return ""

    out = io.StringIO()
    mcp_server.serve_stdio(input_stream=StrictStream(), output_stream=out)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 7 and lines[1]["result"] == {}


# --- packaged schema ------------------------------------------------------

def test_packaged_schema_identical_and_loadable_without_contracts() -> None:
    contracts = (REPO_ROOT / "contracts" / "episode.schema.json").read_bytes()
    packaged = (AGENT_DIR / "episode.schema.json").read_bytes()
    assert contracts == packaged
    with mock.patch.object(mcp_server, "SCHEMA_PATH", REPO_ROOT / "nope.json"):
        schema = mcp_server.load_episode_schema()
    assert schema["title"] == "EpisodeConfig"


# --- guard evasions -------------------------------------------------------

@pytest.mark.parametrize("text", [
    '配置 {"api_key": "abcd1234efgh5678"} 这样写',
    "key 是 " + "sk_" + "live_" + "51H7exampleKEY1234567890abcd",
    "地址 https://admin:Sup3rSecretPass@example.com/x",
    "token " + "glpat-" + "abcdefghijklmnopqrst",
    "npm_" + "abcdefghijklmnopqrstuvwxyz0123456789",
    "sk - abcdefghijklmnopqrstuvwx",
    "api key: abcd1234efgh5678",
])
def test_guard_secret_evasions_caught(text: str) -> None:
    assert "SECRET_EXPOSURE" in _codes(guard.guard_episode_content(_ep(text)))


def test_guard_mixed_traditional_banned_and_absolute_claim() -> None:
    assert "BANNED_TERM" in _codes(guard.guard_episode_content(_ep("这个方法穩赚不賠")))
    report = guard.guard_episode_content(_ep("百分之百有效"))
    assert any(w["code"] == "ABSOLUTE_CLAIM" for w in report["warnings"])


def test_guard_pii_warnings_and_example_domain_exempt() -> None:
    report = guard.guard_episode_content(_ep("联系我 13812345678 或 zhangsan@qq.com"))
    assert [w["code"] for w in report["warnings"]].count("PII_EXPOSURE") == 2
    assert report["passed"] is True  # warning only
    strict = guard.guard_episode_content(_ep("联系我 13812345678"), strict=True)
    assert strict["passed"] is False
    ok = guard.guard_episode_content(_ep("示例邮箱 user@example.com"))
    assert not any(w["code"] == "PII_EXPOSURE" for w in ok["warnings"])


def test_guard_report_capped_and_scan_early_exit() -> None:
    ep = _ep(**{f"f{i}": "sk-" + "a" * 24 for i in range(5000)})
    report = guard.guard_episode_content(ep)
    assert len(report["violations"]) == 200
    assert report["stats"]["violations_total"] >= 5000
    assert report["stats"]["report_truncated"] is True

    big = _ep(**{f"key{i}": i for i in range(200000)})
    started = time.monotonic()
    report = guard.guard_episode_content(big)
    assert time.monotonic() - started < 2.0
    assert "SCAN_TRUNCATED" in _codes(report)


def test_guard_direct_bad_params_do_not_crash() -> None:
    assert guard.guard_episode_content(_ep(), max_title_len=float("nan"))["passed"]
    assert guard.guard_episode_content(_ep(), max_title_len="abc")["passed"]
    report = guard.guard_episode_content(_ep("稳赚不赔"), banned_terms="稳赚不赔")
    assert "BANNED_TERM" in _codes(report)


def test_validate_publish_targets_and_errors_capped() -> None:
    ep = _ep(publish_targets=["bad"] * 200000)
    errors = mcp_server.validate_episode_payload(ep)
    assert len(errors) < 50


# --- publish gate ---------------------------------------------------------

def test_token_lone_surrogate_is_mismatch_not_crash(tmp_path: Path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    result = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        dry_run=False, approved=True, approval_token="appr_\ud800abc",
        allow_unguarded=True, audit_log_path=tmp_path / "a.jsonl",
        ffprobe_bin="")
    assert result["status"] == "approval_mismatch"


def test_ttl_clamped_for_direct_callers(tmp_path: Path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    for ttl in (-5, 10**18, float("nan")):
        result = publish_gate.evaluate_publish_request(
            episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
            dry_run=True, allow_unguarded=True,
            audit_log_path=tmp_path / "a.jsonl", ffprobe_bin="",
            approval_ttl_sec=ttl)
        assert result["status"] == "dry_run_passed", (ttl, result)


def test_write_private_completes_partial_writes(tmp_path: Path) -> None:
    orig_write = os.write
    calls = {"n": 0}

    def partial(fd: int, data: bytes) -> int:
        calls["n"] += 1
        return orig_write(fd, data[:3]) if calls["n"] == 1 else orig_write(fd, data)

    with mock.patch.object(publish_gate.os, "write", partial):
        target = tmp_path / "tok"
        publish_gate._write_private(target, "x" * 100)
    assert target.read_text() == "x" * 100


def test_audit_readback_rotated_without_trailing_newline(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"
    (tmp_path / "a.jsonl.1").write_text(
        json.dumps({"episode_id": "ep-x", "status": "old"}), encoding="utf-8")
    audit.write_text(
        json.dumps({"episode_id": "ep-x", "status": "new"}) + "\n", encoding="utf-8")
    records = publish_gate.read_publish_audit(audit)
    assert [r["status"] for r in records] == ["old", "new"]


def test_secret_file_oversized_refused(tmp_path: Path) -> None:
    (tmp_path / ".approval_secret").write_text("a" * 5000, encoding="utf-8")
    with pytest.raises(OSError):
        publish_gate._approval_secret(tmp_path)


# --- media probe ----------------------------------------------------------

def _largebox(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload


def test_largesize_moov_parsed(tmp_path: Path) -> None:
    data = placeholder_mp4_bytes()
    idx = data.find(b"moov")
    size = struct.unpack(">I", data[idx - 4:idx])[0]
    rebuilt = data[:idx - 4] + _largebox(b"moov", data[idx + 4:idx - 4 + size]) \
        + data[idx - 4 + size:]
    path = tmp_path / "large.mp4"
    path.write_bytes(rebuilt)
    report = media_probe.probe_media(path, ffprobe_bin="")
    assert report["passed"] is True, report["errors"]
    assert "vide" in report["container"]["track_types"]


def test_degraded_probe_rejects_vp9_video_track(tmp_path: Path) -> None:
    path = tmp_path / "vp9.mp4"
    path.write_bytes(placeholder_mp4_bytes().replace(b"avc1", b"vp09"))
    report = media_probe.probe_media(path, ffprobe_bin="")
    assert report["passed"] is False
    assert any("vp09" in e for e in report["errors"])


def test_ffprobe_attached_pic_not_chosen_as_video(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "v.mp4"
    path.write_bytes(placeholder_mp4_bytes())
    payload = {
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "width": 320,
             "height": 240, "disposition": {"attached_pic": 1}},
            {"codec_type": "video", "codec_name": "h264", "width": 1280,
             "height": 720, "disposition": {"attached_pic": 0}},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
        "format": {"duration": "30.0", "format_name": "mov,mp4"},
    }

    def fake_run(cmd, **kwargs):
        assert "ZH_TUTORIAL_APPROVAL_SECRET" not in kwargs.get("env", {})
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setenv("ZH_TUTORIAL_APPROVAL_SECRET", "x" * 40)
    with mock.patch.object(media_probe.subprocess, "run", fake_run):
        report = media_probe.probe_media(path, ffprobe_bin="/usr/bin/ffprobe")
    assert report["passed"] is True, report["errors"]
    assert report["ffprobe"]["video_codec"] == "h264"


# --- render ---------------------------------------------------------------

def _factory(tmp_path: Path) -> tuple[Path, Path]:
    factory = tmp_path / "factory"
    (factory / "src" / "scenes").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("import './scenes/Scene1'", encoding="utf-8")
    (factory / "src" / "scenes" / "Scene1.tsx").write_text("export const v = 1", encoding="utf-8")
    (factory / "package.json").write_text("{}", encoding="utf-8")
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(_ep()), encoding="utf-8")
    return factory, cfg


def test_scene_source_change_busts_render_cache(tmp_path: Path) -> None:
    factory, cfg = _factory(tmp_path)
    req = render_runner.RenderRequest(
        episode_id="ep-x", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out", backend="placeholder")
    assert render_runner.run_render_episode(req)["status"] == "succeeded"
    assert render_runner.run_render_episode(req)["status"] == "cached"
    (factory / "src" / "scenes" / "Scene1.tsx").write_text(
        "export const v = 2", encoding="utf-8")
    assert render_runner.run_render_episode(req)["status"] == "succeeded"


def test_hardlinked_cached_video_not_served(tmp_path: Path) -> None:
    factory, cfg = _factory(tmp_path)
    req = render_runner.RenderRequest(
        episode_id="ep-x", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out", backend="placeholder")
    first = render_runner.run_render_episode(req)
    assert first["status"] == "succeeded"
    os.link(first["artifacts"]["video_path"], tmp_path / "ext.mp4")
    assert render_runner.run_render_episode(req)["status"] == "succeeded"


def test_fake_render_output_fails_media_probe(tmp_path: Path) -> None:
    factory, cfg = _factory(tmp_path)
    (factory / "node_modules" / ".bin").mkdir(parents=True)
    if os.name == "nt":
        stub = factory / "node_modules" / ".bin" / "remotion.cmd"
        stub.write_text('@echo off\r\necho x > "%~4"\r\n', encoding="utf-8")
    else:
        stub = factory / "node_modules" / ".bin" / "remotion"
        stub.write_text("#!/bin/sh\nprintf 'x' > \"$4\"\n", encoding="utf-8")
        stub.chmod(0o755)
    req = render_runner.RenderRequest(
        episode_id="ep-x", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out", backend="remotion")
    result = render_runner.run_render_episode(req)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "RENDER_MEDIA_INVALID"
    assert not (tmp_path / "out" / "ep-x" / "latest.json").exists()


# --- plan / CLI caps ------------------------------------------------------

def test_plan_episode_id_collisions_and_bidi() -> None:
    ids = {orch.build_episode_plan(t)["episode_id"]
           for t in ("NumPy!", "NumPy?", "numpy", "NumPy")}
    assert len(ids) == 4
    assert orch.build_episode_plan("numpy")["episode_id"] == "ep-numpy"
    plan = orch.build_episode_plan("标题\u202egnp.exe")
    assert "\u202e" not in plan["title"]


def test_topics_file_caps(tmp_path: Path) -> None:
    topics = tmp_path / "topics.txt"
    topics.write_text("\n".join(f"topic {i}" for i in range(2000)), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(AGENT_DIR / "orchestrator_skeleton.py"),
         "--topics-file", str(topics), "--dry-run"],
        capture_output=True, text=True)
    assert proc.returncode != 0
    assert "Too many topics" in proc.stderr


def test_handoff_oversized_refused(tmp_path: Path) -> None:
    handoff = tmp_path / "h.json"
    handoff.write_text(json.dumps(
        {"status": "approved_handoff", "pad": "x" * (2 * 1024 * 1024)}),
        encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(AGENT_DIR / "handoff_runner.py"),
         "--handoff-json", str(handoff), "--factory-root", str(tmp_path)],
        capture_output=True, text=True)
    assert proc.returncode != 0
    assert "too large" in proc.stderr
