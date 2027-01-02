"""RSI round 11: crash/interrupt stage-dir residue must be swept under the
episode lock; manifest props_path must point at the final run dir, not the
renamed-away stage dir; hard-linked artifacts are rejected like symlinks;
filesystem errors (disk full / read-only) return structured failures."""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import render_runner as rr  # noqa: E402


def _request(tmp_path: Path) -> rr.RenderRequest:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    cfg = {
        "episode_id": "ep1", "title": "标题", "language": "zh-CN",
        "sections": [{"id": "s1", "narration": "中文旁白", "duration_sec": 5}],
    }
    config = tmp_path / "ep.json"
    config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return rr.RenderRequest(
        episode_id="ep1", episode_config_path=config, factory_root=factory,
        output_root=tmp_path / "out", backend="placeholder",
    )


def test_stale_stage_dirs_swept_under_lock(tmp_path: Path) -> None:
    req = _request(tmp_path)
    episode_dir = tmp_path / "out" / "ep1"
    stale = episode_dir / ".20200101T000000000000Z-abcd.tmp"
    stale.mkdir(parents=True)
    (stale / "video.mp4").write_bytes(b"x" * 1000)
    latest_tmp = episode_dir / ".latest.20200101T000000000000Z-abcd.tmp"
    latest_tmp.write_text("{}", encoding="utf-8")
    foreign = episode_dir / ".keep-me.tmp"
    foreign.mkdir()
    result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "succeeded"
    assert not stale.exists()
    assert not latest_tmp.exists()
    assert foreign.exists()  # foreign entries untouched


def test_manifest_props_path_points_at_final_dir(tmp_path: Path) -> None:
    req = _request(tmp_path)
    result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "succeeded"
    manifest = json.loads(
        Path(result["artifacts"]["manifest_path"]).read_text(encoding="utf-8"))
    assert Path(manifest["props_path"]).is_file()
    assert ".tmp" not in manifest["props_path"]


def test_hardlinked_artifact_rejected(tmp_path: Path) -> None:
    req = _request(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")

    def fake_cmd(req_, stage, props_path=None):
        return [sys.executable, "-c",
                f"import os; os.link({str(secret)!r}, {str(stage / 'video.mp4')!r})"]

    with mock.patch.object(rr, "build_render_command", fake_cmd):
        result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "RENDER_ARTIFACT_SYMLINK"


def test_disk_full_returns_structured_failure(tmp_path: Path) -> None:
    req = _request(tmp_path)
    orig_write = Path.write_text

    def boom(self, *args, **kwargs):
        if self.name == "episode.props.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_write(self, *args, **kwargs)

    with mock.patch.object(Path, "write_text", boom):
        result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "RENDER_FS_ERROR"
    # Residue from the failed run is swept by the next successful run.
    result2 = rr.run_render_episode(req, cwd=tmp_path)
    assert result2["status"] == "succeeded"
    episode_dir = tmp_path / "out" / "ep1"
    assert not [e for e in episode_dir.iterdir() if e.name.endswith(".tmp")]


def test_readonly_episode_dir_structured(tmp_path: Path) -> None:  # setup-phase code kept for compat
    req = _request(tmp_path)
    orig_mkdir = Path.mkdir

    def boom(self, *args, **kwargs):
        if self.name == "ep1":
            raise OSError(errno.EROFS, "Read-only file system")
        return orig_mkdir(self, *args, **kwargs)

    with mock.patch.object(Path, "mkdir", boom):
        result = rr.run_render_episode(req, cwd=tmp_path)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "RENDER_SETUP_ERROR"
