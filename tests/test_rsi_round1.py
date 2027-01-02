"""RSI round 1 regression tests: known-issue fixes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import media_probe  # noqa: E402
import publish_gate  # noqa: E402
import render_runner  # noqa: E402
from orchestrator_skeleton import build_episode_plan  # noqa: E402
from placeholder_media import placeholder_mp4_bytes  # noqa: E402


def _cfg(tmp_path: Path, episode_id: str = "ep-x") -> Path:
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps({
        "episode_id": episode_id, "title": "NumPy 教程", "language": "zh-CN",
        "sections": [{"id": "s1", "narration": "中文旁白讲解向量化"}],
    }, ensure_ascii=False), encoding="utf-8")
    return cfg


def test_plan_narration_is_chinese() -> None:
    plan = build_episode_plan("NumPy 向量化滚动收益")
    for sec in plan["sections"]:
        assert any("一" <= ch <= "鿿" for ch in sec["narration"]), sec
    assert "Intro" not in plan["sections"][0]["narration"]


def test_media_probe_rejects_fake_and_accepts_real(tmp_path) -> None:
    fake = tmp_path / "fake.mp4"
    fake.write_bytes(b"\x00" * 1024)
    report = media_probe.probe_media(fake)
    assert report["passed"] is False

    big_fake = tmp_path / "big_fake.mp4"
    big_fake.write_bytes(b"\x00" * (64 * 1024))
    assert media_probe.probe_media(big_fake)["passed"] is False

    real = tmp_path / "real.mp4"
    real.write_bytes(placeholder_mp4_bytes())
    report = media_probe.probe_media(real)
    assert report["passed"] is True, report
    assert any("placeholder" in w for w in report["warnings"])


def test_media_probe_degraded_without_ffprobe_is_explicit(tmp_path) -> None:
    real = tmp_path / "real.mp4"
    real.write_bytes(placeholder_mp4_bytes())
    report = media_probe.probe_media(real, ffprobe_bin="")
    assert report["passed"] is True
    assert report["degraded"] is True
    assert report["method"] == "container_only"
    assert any("NOT verified" in w for w in report["warnings"])


def test_publish_fake_media_fails_before_token(tmp_path) -> None:
    fake = tmp_path / "v.mp4"
    fake.write_bytes(b"\x00" * 1024)
    r = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(fake),
        episode_config_path_raw=str(_cfg(tmp_path)), dry_run=True,
        audit_log_path=tmp_path / "a.jsonl")
    assert r["status"] == "validation_failed"
    assert "expected_approval_token" not in r and "approval_id" not in r


def test_token_not_returned_by_default_and_single_use(tmp_path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    cfg = _cfg(tmp_path)
    dry = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=True,
        audit_log_path=tmp_path / "a.jsonl")
    assert dry["status"] == "dry_run_passed"
    assert "expected_approval_token" not in dry
    token = Path(dry["token_file"]).read_text(encoding="utf-8").strip()
    assert token.startswith("appr_")
    assert token not in (tmp_path / "a.jsonl").read_text(encoding="utf-8")

    ok = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=token, audit_log_path=tmp_path / "a.jsonl")
    assert ok["status"] == "approved_handoff"
    assert "approval_token" not in ok  # never echo the token back

    replay = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=token, audit_log_path=tmp_path / "a.jsonl")
    assert replay["status"] == "approval_replayed"


def test_token_expiry_and_artifact_change(tmp_path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    cfg = _cfg(tmp_path)
    dry = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=True, reveal_token=True,
        approval_ttl_sec=60, audit_log_path=tmp_path / "a.jsonl", _now_epoch=1_000_000)
    token = dry["expected_approval_token"]
    expired = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=token, audit_log_path=tmp_path / "a.jsonl", _now_epoch=1_000_000 + 61)
    assert expired["status"] == "approval_expired"

    dry2 = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=True, reveal_token=True,
        audit_log_path=tmp_path / "a.jsonl")
    mutated = bytearray(placeholder_mp4_bytes())
    mutated[-10] ^= 0xFF  # flip a media byte after review; container stays valid
    art.write_bytes(bytes(mutated))
    changed = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=False, approved=True,
        approval_token=dry2["expected_approval_token"], audit_log_path=tmp_path / "a.jsonl")
    assert changed["status"] == "approval_mismatch"


def test_publish_requires_config_unless_allow_unguarded(tmp_path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    r = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        dry_run=True, audit_log_path=tmp_path / "a.jsonl")
    assert r["status"] == "validation_failed"
    r2 = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        dry_run=True, allow_unguarded=True, audit_log_path=tmp_path / "a.jsonl")
    assert r2["status"] == "dry_run_passed" and r2["guard_skipped"] is True


def test_idempotency_key_includes_factory_source(tmp_path) -> None:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "package.json").write_text('{"name":"f","version":"1"}', encoding="utf-8")
    (factory / "src" / "index.ts").write_text("export {};", encoding="utf-8")
    cfg = _cfg(tmp_path)
    req = render_runner.RenderRequest(
        episode_id="ep-x", episode_config_path=cfg, factory_root=factory)
    payload = json.loads(cfg.read_text(encoding="utf-8"))
    key1 = render_runner.compute_idempotency_key(payload, req)
    (factory / "src" / "index.ts").write_text("export const x = 1;", encoding="utf-8")
    assert render_runner.compute_idempotency_key(payload, req) != key1


def test_dry_run_dirs_do_not_evict_real_renders(tmp_path) -> None:
    ep = tmp_path / "ep-x"
    ep.mkdir()
    real = ep / "20261231T000000000000Z-cccc"
    real.mkdir()
    (real / "video.mp4").write_bytes(placeholder_mp4_bytes())
    (real / "render_manifest.json").write_text(json.dumps({"status": "succeeded"}))
    for suffix in ("aaaa", "bbbb"):
        d = ep / f"20270101T000000000000Z-{suffix}.dryrun"
        d.mkdir()
        (d / "render_manifest.json").write_text(json.dumps({"status": "dry_run"}))
    legacy = ep / "20270102T000000000000Z-dddd"  # legacy dry-run, no suffix
    legacy.mkdir()
    (legacy / "render_manifest.json").write_text(json.dumps({"status": "dry_run"}))
    foreign = ep / "my-notes"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("important")

    removed = render_runner.prune_episode_runs(ep, keep_succeeded=1, keep_failed=1, keep_dry_run=1)
    assert real.exists(), removed
    assert (foreign / "keep.txt").exists()
    dry_dirs = [p for p in ep.iterdir() if p.name.endswith(".dryrun") or p == legacy]
    assert len([p for p in dry_dirs if p.exists()]) == 1
