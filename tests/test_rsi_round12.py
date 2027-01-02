"""RSI round 12: corrupt latest.json/manifest must not brick rendering;
non-object render config is a structured failure; secret rotation
invalidates pending tokens; approval state/token files/audit log bounded."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import mcp_server  # noqa: E402
import publish_gate as pg  # noqa: E402
import render_runner as rr  # noqa: E402


def _factory(tmp_path: Path) -> Path:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (factory / "package.json").write_text('{"name":"f"}', encoding="utf-8")
    return factory


def _request(tmp_path: Path, config_text: str, episode_id: str = "ep1") -> rr.RenderRequest:
    config = tmp_path / "ep.json"
    config.write_text(config_text, encoding="utf-8")
    return rr.RenderRequest(
        episode_id=episode_id, episode_config_path=config,
        factory_root=_factory(tmp_path), output_root=tmp_path / "out",
        backend="placeholder", require_entrypoint=False,
    )


GOOD_CFG = json.dumps({"episode_id": "ep1", "title": "t", "sections": []})


@pytest.mark.parametrize("content", ["[]", '"x"', "123", '{"run_id": ["a"]}', '{"run_id": 123}'])
def test_corrupt_latest_pointer_does_not_crash(tmp_path: Path, content: str) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    (ep / "latest.json").write_text(content, encoding="utf-8")
    assert rr.prune_episode_runs(ep) == []
    assert rr._find_cached_run(ep, "k") is None


def test_corrupt_manifest_does_not_crash(tmp_path: Path) -> None:
    ep = tmp_path / "ep"
    run = ep / "20270102T000000000000Z-ab12"
    run.mkdir(parents=True)
    (run / "render_manifest.json").write_text("[]", encoding="utf-8")
    (run / "video.mp4").write_bytes(b"x" * 100)
    assert rr._classify_run_dir(run) == "succeeded"
    assert rr._cached_run_if_matches(ep, run.name, "k") is None


def test_oversized_pointer_files_ignored(tmp_path: Path) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    (ep / "latest.json").write_text('{"run_id":"' + "x" * 2_000_000 + '"}', encoding="utf-8")
    assert rr._latest_run_id(ep) is None
    assert rr.prune_episode_runs(ep) == []


def test_render_still_works_with_corrupt_latest(tmp_path: Path) -> None:
    req = _request(tmp_path, GOOD_CFG)
    ep_dir = tmp_path / "out" / "ep1"
    ep_dir.mkdir(parents=True)
    (ep_dir / "latest.json").write_text("[]", encoding="utf-8")
    result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "succeeded"


@pytest.mark.parametrize("content", ["[]", '"x"', "123", "null", "true"])
def test_render_non_object_config_structured(tmp_path: Path, content: str) -> None:
    result = rr.run_render_episode(_request(tmp_path, content), cwd=tmp_path)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "EPISODE_CONFIG_INVALID"


def test_render_reserved_episode_id_rejected(tmp_path: Path) -> None:
    assert rr._WINDOWS_RESERVED_IDS == pg.WINDOWS_RESERVED_IDS
    with pytest.raises(ValueError):
        rr.run_render_episode(_request(tmp_path, GOOD_CFG, episode_id="con"), cwd=tmp_path)


def _issue(state: Path, now: float, ttl: int = 600):
    return pg._issue_approval(
        state_dir=state, episode_id="ep1", channel="bilibili",
        artifact_sha256="a" * 64, episode_digest="b" * 64,
        ttl_sec=ttl, now_epoch=now,
    )


def _consume(state: Path, token: str, now: float):
    return pg._consume_approval(
        state_dir=state, token=token, episode_id="ep1", channel="bilibili",
        artifact_sha256="a" * 64, episode_digest="b" * 64, now_epoch=now,
    )


def test_secret_rotation_invalidates_pending_token(tmp_path: Path, monkeypatch) -> None:
    state = tmp_path / "state"
    state.mkdir()
    now = time.time()
    monkeypatch.setenv(pg.SECRET_ENV_VAR, "A" * 40)
    _, token, _ = _issue(state, now)
    monkeypatch.setenv(pg.SECRET_ENV_VAR, "B" * 40)
    assert _consume(state, token, now)[0] == "mismatch"
    monkeypatch.setenv(pg.SECRET_ENV_VAR, "A" * 40)
    assert _consume(state, token, now)[0] == "ok"


def test_orphan_token_files_swept(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    now = time.time()
    aid1, _, _ = _issue(state, now, ttl=60)
    aid2, _, _ = _issue(state, now + 8 * 86400, ttl=60)
    files = {f.name for f in (state / "approvals").iterdir()}
    assert files == {f"{aid2}.token"}
    assert aid1 not in json.loads((state / "approvals.json").read_text())


def test_approval_records_capped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pg, "MAX_APPROVAL_RECORDS", 10)
    state = tmp_path / "state"
    state.mkdir()
    now = time.time()
    for i in range(15):
        _issue(state, now + i)
    records = json.loads((state / "approvals.json").read_text())
    assert len(records) == 10
    assert len(list((state / "approvals").iterdir())) == 10


def test_oversized_approvals_state_fail_closed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pg, "MAX_APPROVALS_STATE_BYTES", 100)
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.json").write_text('{"x":"' + "y" * 500 + '"}', encoding="utf-8")
    assert pg._load_approvals(state) == {}


def test_audit_rotation_and_readback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pg, "MAX_AUDIT_LOG_BYTES", 300)
    audit = tmp_path / "audit.jsonl"
    for i in range(6):
        pg.append_publish_audit(audit, {"episode_id": "ep1", "status": f"s{i}", "pad": "y" * 80})
    assert (tmp_path / "audit.jsonl.1").is_file()
    records = pg.read_publish_audit(audit, limit=50)
    statuses = [r["status"] for r in records]
    assert statuses[-1] == "s5"
    assert len(statuses) >= 2  # rotated generation still readable


def test_read_audit_invalid_limit(tmp_path: Path) -> None:
    assert pg.read_publish_audit(tmp_path / "a.jsonl", limit="5") == []
    assert pg.read_publish_audit(tmp_path / "a.jsonl", limit=True) == []


def test_call_tool_non_dict_arguments() -> None:
    result = mcp_server.call_tool("plan_episode", [])  # type: ignore[arg-type]
    assert result["isError"] is True
