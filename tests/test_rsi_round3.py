"""RSI round 3 regression tests: concurrency, locks, symlinks, resource caps."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import mcp_server  # noqa: E402
import publish_gate  # noqa: E402
import render_runner  # noqa: E402
from placeholder_media import placeholder_mp4_bytes  # noqa: E402


def _cfg(tmp_path: Path, episode_id: str = "ep-x") -> Path:
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps({
        "episode_id": episode_id, "title": "教程", "language": "zh-CN",
        "sections": [{"id": "s1", "narration": "中文旁白"}],
    }, ensure_ascii=False), encoding="utf-8")
    return cfg


def test_deep_nesting_and_surrogate_do_not_kill_server() -> None:
    lines = [
        "[" * 100000,
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"plan_episode",'
        '"arguments":{"topic":"\\ud800abc"}}}',
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
    ]
    out = io.StringIO()
    mcp_server.serve_stdio(input_stream=io.StringIO("\n".join(lines) + "\n"), output_stream=out)
    responses = [json.loads(x) for x in out.getvalue().splitlines()]
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["result"]["isError"] is True
    assert responses[2]["result"] == {}


def test_empty_secret_regenerated_never_empty_key(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / ".approval_secret").write_text("")
    secret = publish_gate._approval_secret(state)
    assert len(secret) >= 32
    assert publish_gate._approval_secret(state) == secret


def test_concurrent_token_consume_exactly_once(tmp_path) -> None:
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    cfg = _cfg(tmp_path)
    dry = publish_gate.evaluate_publish_request(
        episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), dry_run=True, reveal_token=True,
        audit_log_path=tmp_path / "a.jsonl")
    token = dry["expected_approval_token"]
    results: list[str] = []

    def consume() -> None:
        r = publish_gate.evaluate_publish_request(
            episode_id="ep-x", channel="bilibili", artifact_path_raw=str(art),
            episode_config_path_raw=str(cfg), dry_run=False, approved=True,
            approval_token=token, audit_log_path=tmp_path / "a.jsonl")
        results.append(r["status"])

    threads = [threading.Thread(target=consume) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert results.count("approved_handoff") == 1
    assert results.count("approval_replayed") == 7


def test_stale_and_empty_lock_reclaim(tmp_path) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    (ep / ".render.lock").write_text("999999999\n", encoding="ascii")
    with render_runner._episode_lock(ep, timeout_sec=2.0):
        pass
    assert not (ep / ".render.lock").exists()
    # empty lock from a crash between create and PID write, aged >30s
    lock = ep / ".render.lock"
    lock.write_text("")
    old = time.time() - 60
    os.utime(lock, (old, old))
    with render_runner._episode_lock(ep, timeout_sec=2.0):
        pass


def test_concurrent_render_lock_and_log_cap(tmp_path, monkeypatch) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = _cfg(tmp_path, "ep-r")
    monkeypatch.setattr(
        render_runner, "build_render_command",
        lambda req, stage, props_path=None: [
            sys.executable, "-c",
            "import sys,time,pathlib; sys.stdout.write('x'*20000000); "
            "sys.stdout.flush(); time.sleep(1); "
            f"sys.path.insert(0, {str(AGENT_DIR)!r}); "
            "from placeholder_media import placeholder_mp4_bytes; "
            "pathlib.Path(sys.argv[1],'video.mp4').write_bytes(placeholder_mp4_bytes())",
            str(stage)])
    req = render_runner.RenderRequest(
        episode_id="ep-r", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out", lock_timeout_sec=0.2)
    results: list[str] = []
    threads = [threading.Thread(
        target=lambda: results.append(render_runner.run_render_episode(req)["status"]))
        for _ in range(3)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert results.count("succeeded") == 1
    logs = list((tmp_path / "out").rglob("render.log"))
    assert logs and all(p.stat().st_size <= 10 * 1024 * 1024 + 64 for p in logs)


def test_stall_timeout_kills_silent_child(tmp_path, monkeypatch) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = _cfg(tmp_path, "ep-r")
    monkeypatch.setattr(
        render_runner, "build_render_command",
        lambda req, stage, props_path=None: [sys.executable, "-c", "import time; time.sleep(30)"])
    req = render_runner.RenderRequest(
        episode_id="ep-r", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out", timeout_sec=30, stall_timeout_sec=1)
    started = time.monotonic()
    result = render_runner.run_render_episode(req)
    assert result["status"] == "timed_out"
    assert result["error"]["code"] == "RENDER_STALLED"
    assert time.monotonic() - started < 15


def test_episode_dir_symlink_refused_and_missing_config_result(tmp_path) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = _cfg(tmp_path, "ep-r")
    out = tmp_path / "out"
    out.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (out / "ep-r").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        render_runner.run_render_episode(render_runner.RenderRequest(
            episode_id="ep-r", episode_config_path=cfg, factory_root=factory, output_root=out))
    assert list(target.iterdir()) == []

    result = render_runner.run_render_episode(render_runner.RenderRequest(
        episode_id="ep-r", episode_config_path=tmp_path / "nope.json",
        factory_root=factory, output_root=tmp_path / "out2"))
    assert result["status"] == "failed"
    assert result["error"]["code"] == "EPISODE_CONFIG_UNREADABLE"


def test_corrupted_cache_not_served(tmp_path) -> None:
    factory = tmp_path / "factory"
    factory.mkdir()
    cfg = _cfg(tmp_path, "ep-r")
    req = render_runner.RenderRequest(
        episode_id="ep-r", episode_config_path=cfg, factory_root=factory,
        output_root=tmp_path / "out")
    first = render_runner.run_render_episode(req)
    assert first["status"] == "succeeded"
    video = Path(first["artifacts"]["video_path"])
    mutated = bytearray(video.read_bytes())
    mutated[-5] ^= 0xFF  # same size, different bytes
    video.write_bytes(bytes(mutated))
    second = render_runner.run_render_episode(req)
    assert second["status"] == "succeeded"  # re-rendered, not cached
    assert second["run_id"] != first["run_id"]
