"""Runner skeleton for the `render_episode` tool.

Implements:
- Deterministic idempotency hashing over normalized episode spec + render params
- Atomic staging directory (`*.tmp`) promotion into `<output_root>/<episode_id>/<run_id>/`
- Cross-platform process-group timeout termination (POSIX session/PGID, Windows CREATE_NEW_PROCESS_GROUP)
- Bounded `render.log` output and `render_manifest.json` metadata
- Pluggable render backend (`placeholder` for zero-dep tests, `remotion` for CLI rendering)
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RESOLUTION_DIMENSIONS: dict[tuple[str, str], tuple[int, int]] = {
    ("16:9", "1080p"): (1920, 1080),
    ("16:9", "720p"): (1280, 720),
    ("9:16", "1080p"): (1080, 1920),
    ("9:16", "720p"): (720, 1280),
    ("3:4", "1080p"): (1080, 1440),
    ("3:4", "720p"): (720, 960),
}


@dataclass(frozen=True)
class RenderRequest:
    episode_id: str
    episode_config_path: Path
    factory_root: Path
    output_root: Path = Path("artifacts/renders")
    aspect_ratio: str = "16:9"
    resolution: str = "1080p"
    fps: int = 30
    dry_run: bool = False
    overwrite: bool = False
    timeout_sec: int = 900
    stall_timeout_sec: int = 180
    grace_kill_sec: float = 10.0
    backend: str = "placeholder"
    entry_point: str = "src/index.ts"
    composition_id: str = "TutorialEpisode"
    remotion_concurrency: int | None = None


def resolve_dimensions(aspect_ratio: str, resolution: str) -> tuple[int, int]:
    key = (aspect_ratio, resolution)
    if key not in RESOLUTION_DIMENSIONS:
        raise ValueError(f"Unsupported aspect_ratio/resolution combination: {key}")
    return RESOLUTION_DIMENSIONS[key]


def compute_idempotency_key(episode_payload: dict[str, Any], req: RenderRequest) -> str:
    """Compute a deterministic SHA-256 idempotency key for a render request."""
    canonical = {
        "episode": episode_payload,
        "aspect_ratio": req.aspect_ratio,
        "resolution": req.resolution,
        "fps": req.fps,
        "backend": req.backend,
        "entry_point": req.entry_point,
        "composition_id": req.composition_id,
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_within(base: Path, candidate: Path) -> Path:
    resolved_base = base.resolve()
    resolved_cand = (resolved_base / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    return resolved_cand


def _terminate_process_group(proc: subprocess.Popen[bytes], grace_sec: float) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return

    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)

    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass


def _find_cached_run(episode_dir: Path, idempotency_key: str) -> dict[str, Any] | None:
    latest_pointer = episode_dir / "latest.json"
    if not latest_pointer.exists():
        return None
    try:
        latest = json.loads(latest_pointer.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    run_id = latest.get("run_id")
    if not run_id:
        return None
    run_dir = episode_dir / run_id
    manifest_path = run_dir / "render_manifest.json"
    video_path = run_dir / "video.mp4"
    if not (manifest_path.exists() and video_path.exists()):
        return None

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    if manifest.get("idempotency_key") != idempotency_key:
        return None
    return {
        "run_id": run_id,
        "run_dir": run_dir,
        "manifest_path": manifest_path,
        "video_path": video_path,
        "manifest": manifest,
    }


def _resolve_remotion_bin(factory_root: Path) -> list[str]:
    bin_name = "remotion.cmd" if os.name == "nt" else "remotion"
    local_bin = factory_root / "node_modules" / ".bin" / bin_name
    if local_bin.is_file():
        return [str(local_bin)]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--no-install", "remotion"]
    raise FileNotFoundError("Neither local node_modules/.bin/remotion nor npx was found.")


def _build_render_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "USERPROFILE", "TMP", "TEMP", "SystemRoot", "COMSPEC", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["CI"] = "true"
    env["REMOTION_TELEMETRY"] = "0"
    return env


def build_render_command(
    req: RenderRequest,
    stage_dir: Path,
    props_path: Path | None = None,
) -> list[str]:
    """Build the underlying Remotion/factory render command."""
    if req.backend == "placeholder":
        return [
            sys.executable,
            "-c",
            (
                "import pathlib, sys; "
                "out = pathlib.Path(sys.argv[1]); "
                "out.mkdir(parents=True, exist_ok=True); "
                "(out / 'video.mp4').write_bytes(b'REMOTION_PLACEHOLDER_MP4'); "
                "print('rendered video.mp4', flush=True)"
            ),
            str(stage_dir),
        ]

    if req.backend != "remotion":
        raise ValueError(f"Unsupported render backend: {req.backend}")

    width, height = resolve_dimensions(req.aspect_ratio, req.resolution)
    output_mp4 = stage_dir / "video.mp4"
    cmd = [
        *_resolve_remotion_bin(req.factory_root),
        "render",
        req.entry_point,
        req.composition_id,
        str(output_mp4),
        "--fps",
        str(req.fps),
        "--width",
        str(width),
        "--height",
        str(height),
        "--codec",
        "h264",
        "--log",
        "verbose",
    ]
    if props_path is not None:
        cmd.extend(["--props", str(props_path)])
    if req.remotion_concurrency is not None:
        cmd.extend(["--concurrency", str(req.remotion_concurrency)])
    return cmd


def run_render_episode(req: RenderRequest, cwd: Path | None = None) -> dict[str, Any]:
    started_monotonic = time.monotonic()
    started_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{started_at}-{os.urandom(2).hex()}"

    base_cwd = (cwd or Path.cwd()).resolve()
    output_root = _resolve_within(base_cwd, req.output_root)
    episode_dir = output_root / req.episode_id
    episode_dir.mkdir(parents=True, exist_ok=True)

    episode_payload = json.loads(req.episode_config_path.read_text(encoding="utf-8"))
    idem_key = compute_idempotency_key(episode_payload, req)

    if not req.overwrite and not req.dry_run:
        cached = _find_cached_run(episode_dir, idem_key)
        if cached is not None:
            video_path: Path = cached["video_path"]
            return {
                "status": "cached",
                "episode_id": req.episode_id,
                "run_id": cached["run_id"],
                "idempotency_key": idem_key,
                "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
                "exit_code": 0,
                "artifacts": {
                    "video_path": str(video_path),
                    "manifest_path": str(cached["manifest_path"]),
                },
                "metrics": {
                    "video_bytes": video_path.stat().st_size,
                    "video_sha256": _sha256_file(video_path),
                },
                "error": None,
            }

    final_dir = episode_dir / run_id
    stage_dir = episode_dir / f".{run_id}.tmp"
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)

    props_path = stage_dir / "episode.props.json"
    props_path.write_text(
        json.dumps(episode_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    try:
        cmd = build_render_command(req, stage_dir, props_path=props_path)
    except (FileNotFoundError, ValueError) as exc:
        error_obj = {
            "code": "RENDER_SETUP_ERROR",
            "message": str(exc),
            "recoverable": False,
        }
        manifest = {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": idem_key,
            "backend": req.backend,
            "props_path": str(props_path),
            "exit_code": None,
            "command": None,
            "error": error_obj,
        }
        (stage_dir / "render_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        failed_dir = episode_dir / f"{run_id}.failed"
        if failed_dir.exists():
            shutil.rmtree(failed_dir, ignore_errors=True)
        stage_dir.rename(failed_dir)
        return {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": idem_key,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None,
            "artifacts": {
                "manifest_path": str(failed_dir / "render_manifest.json"),
                "props_path": str(failed_dir / "episode.props.json"),
            },
            "metrics": {},
            "error": error_obj,
        }

    log_path = stage_dir / "render.log"

    if req.dry_run:
        manifest = {
            "status": "dry_run",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": idem_key,
            "backend": req.backend,
            "props_path": str(props_path),
            "command": cmd,
            "factory_root": str(req.factory_root.resolve()),
        }
        (stage_dir / "render_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stage_dir.rename(final_dir)
        return {
            "status": "dry_run",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": idem_key,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": 0,
            "artifacts": {
                "manifest_path": str(final_dir / "render_manifest.json"),
                "props_path": str(final_dir / "episode.props.json"),
            },
            "metrics": {},
            "error": None,
        }

    popen_kwargs: dict[str, Any] = {
        "cwd": str(req.factory_root.resolve()),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "env": _build_render_env(),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    timed_out = False
    stalled = False
    exit_code: int | None = None
    last_output_at = time.monotonic()

    with log_path.open("wb") as log_fp:
        proc = subprocess.Popen(cmd, **popen_kwargs)
        assert proc.stdout is not None
        if hasattr(os, "set_blocking"):
            os.set_blocking(proc.stdout.fileno(), False)

        try:
            while True:
                now = time.monotonic()
                if now - started_monotonic > req.timeout_sec:
                    timed_out = True
                    _terminate_process_group(proc, req.grace_kill_sec)
                    break
                if now - last_output_at > req.stall_timeout_sec:
                    stalled = True
                    _terminate_process_group(proc, req.grace_kill_sec)
                    break

                chunk = proc.stdout.read(4096)
                if chunk:
                    log_fp.write(chunk)
                    log_fp.flush()
                    last_output_at = now
                elif proc.poll() is not None:
                    rest = proc.stdout.read()
                    if rest:
                        log_fp.write(rest)
                        log_fp.flush()
                    break
                else:
                    time.sleep(0.1)
        finally:
            exit_code = proc.poll()
            if exit_code is None:
                _terminate_process_group(proc, req.grace_kill_sec)
                exit_code = proc.wait()

    video_stage_path = stage_dir / "video.mp4"
    render_ok = (not timed_out) and (not stalled) and (exit_code == 0) and video_stage_path.exists() and video_stage_path.stat().st_size > 0

    status = "succeeded" if render_ok else ("timed_out" if (timed_out or stalled) else "failed")
    error_obj = None
    if not render_ok:
        error_obj = {
            "code": "RENDER_STALLED" if stalled else ("RENDER_TIMEOUT" if timed_out else "RENDER_FAILED"),
            "message": f"Render exited with code={exit_code}, timed_out={timed_out}, stalled={stalled}",
            "recoverable": True,
        }

    manifest = {
        "status": status,
        "episode_id": req.episode_id,
        "run_id": run_id,
        "idempotency_key": idem_key,
        "backend": req.backend,
        "props_path": str(props_path),
        "exit_code": exit_code,
        "command": cmd,
        "error": error_obj,
    }
    (stage_dir / "render_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Promote staging dir atomically; failed runs are kept under a suffixed dir for inspection.
    target_dir = final_dir if render_ok else (episode_dir / f"{run_id}.failed")
    if target_dir.exists():
        shutil.rmtree(target_dir, ignore_errors=True)
    stage_dir.rename(target_dir)

    artifacts: dict[str, str] = {
        "manifest_path": str(target_dir / "render_manifest.json"),
        "log_path": str(target_dir / "render.log"),
        "props_path": str(target_dir / "episode.props.json"),
    }
    metrics: dict[str, Any] = {}

    if render_ok:
        video_final = target_dir / "video.mp4"
        artifacts["video_path"] = str(video_final)
        metrics = {
            "video_bytes": video_final.stat().st_size,
            "video_sha256": _sha256_file(video_final),
        }
        latest_payload = {"run_id": run_id, "idempotency_key": idem_key, "video_path": str(video_final)}
        tmp_latest = episode_dir / f".latest.{run_id}.tmp"
        tmp_latest.write_text(json.dumps(latest_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_latest.replace(episode_dir / "latest.json")

    return {
        "status": status,
        "episode_id": req.episode_id,
        "run_id": run_id,
        "idempotency_key": idem_key,
        "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
        "exit_code": exit_code,
        "artifacts": artifacts,
        "metrics": metrics,
        "error": error_obj,
    }
