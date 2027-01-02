"""Runner skeleton for the `render_episode` tool.

Implements:
- Deterministic idempotency hashing over normalized episode spec + render params
- Per-episode file locking (`.lock`) to avoid concurrent staging/latest.json races
- Atomic staging directory (`*.tmp`) promotion into `<output_root>/<episode_id>/<run_id>/`
- Retention pruning for old succeeded and `.failed` run directories
- Cross-platform process-group timeout termination (POSIX session/PGID, Windows taskkill / CTRL_BREAK_EVENT)
- Multi-artifact collection (`video.mp4`, optional `cover.png`) + `render_manifest.json`
- Pluggable render backend (`placeholder` for zero-dep tests, `remotion` for CLI rendering)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    from ._jsonutil import StrictJSONError, loads_strict
    from .media_probe import probe_media
    from .props_adapter import build_factory_input_props, validate_factory_entrypoint
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from _jsonutil import StrictJSONError, loads_strict
    from media_probe import probe_media
    from props_adapter import build_factory_input_props, validate_factory_entrypoint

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
    keep_succeeded: int = 3
    keep_failed: int = 3
    keep_dry_run: int = 3
    require_entrypoint: bool = False
    lock_timeout_sec: float = 5.0


class RenderLockError(RuntimeError):
    """Raised when a per-episode render lock cannot be acquired in time."""


def resolve_dimensions(aspect_ratio: str, resolution: str) -> tuple[int, int]:
    key = (aspect_ratio, resolution)
    if key not in RESOLUTION_DIMENSIONS:
        raise ValueError(f"Unsupported aspect_ratio/resolution combination: {key}")
    return RESOLUTION_DIMENSIONS[key]


_AGENT_DIR = Path(__file__).resolve().parent
# Agent-side files whose changes alter render output/props.
_AGENT_SOURCE_FILES = ("render_runner.py", "props_adapter.py", "placeholder_media.py")
# Factory-side files whose changes alter render output. The entry point is
# hashed separately (caller-chosen); whole-tree hashing would be unbounded.
_FACTORY_SOURCE_FILES = (
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "remotion.config.ts", "remotion.config.js", "remotion.config.mjs",
    "tsconfig.json",
)
_MAX_FINGERPRINT_BYTES = 8 * 1024 * 1024


def _file_fingerprint(path: Path) -> dict[str, Any] | None:
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if not path.is_file():
        return None
    if size > _MAX_FINGERPRINT_BYTES:
        return {"bytes": size, "sha256": None, "oversized": True}
    return {"bytes": size, "sha256": _sha256_file(path)}


_MAX_FINGERPRINT_FILES = 2000
_MAX_FINGERPRINT_TOTAL_BYTES = 64 * 1024 * 1024
_FINGERPRINT_TREES = ("src", "public")
_FINGERPRINT_SKIP_DIRS = {"node_modules", ".git", "__pycache__", "dist", "out"}


def _tree_fingerprint(root: Path) -> dict[str, Any]:
    """Bounded recursive fingerprint of a factory source tree.

    The entry point imports scene components; hashing only the entry file
    meant editing src/scenes/*.tsx silently served the stale cached video.
    Walk is bounded (file count + total hashed bytes), symlinks are never
    followed, and overflow is recorded so count/size changes still bust
    the cache even when content hashing is capped.
    """
    files: dict[str, Any] = {}
    total_bytes = 0
    overflow = 0
    if not root.is_dir() or root.is_symlink():
        return files
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _FINGERPRINT_SKIP_DIRS
            and not (Path(dirpath) / d).is_symlink()
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if len(files) >= _MAX_FINGERPRINT_FILES or total_bytes >= _MAX_FINGERPRINT_TOTAL_BYTES:
                overflow += 1
                continue
            fp = _file_fingerprint(path)
            if fp is None:
                continue
            total_bytes += fp.get("bytes", 0)
            files[rel] = fp
    if overflow:
        files["__overflow__"] = {"files": overflow}
    return files


def source_fingerprint(req: RenderRequest) -> dict[str, Any]:
    """Hash render-relevant source so a factory/agent code change busts cache."""
    factory: dict[str, Any] = {}
    for name in _FACTORY_SOURCE_FILES:
        fp = _file_fingerprint(req.factory_root / name)
        if fp is not None:
            factory[name] = fp
    entry = _file_fingerprint(req.factory_root / req.entry_point)
    if entry is not None:
        factory[f"entry:{req.entry_point}"] = entry
    for tree in _FINGERPRINT_TREES:
        tree_fp = _tree_fingerprint(req.factory_root / tree)
        if tree_fp:
            factory[f"tree:{tree}"] = tree_fp
    agent = {}
    for name in _AGENT_SOURCE_FILES:
        fp = _file_fingerprint(_AGENT_DIR / name)
        if fp is not None:
            agent[name] = fp
    return {"factory": factory, "agent": agent}


def compute_idempotency_key(episode_payload: dict[str, Any], req: RenderRequest) -> str:
    """Deterministic SHA-256 key over episode spec, render params, and the
    factory/agent source fingerprint (code changes must not hit stale cache)."""
    canonical = {
        "episode": episode_payload,
        "aspect_ratio": req.aspect_ratio,
        "resolution": req.resolution,
        "fps": req.fps,
        "backend": req.backend,
        "entry_point": req.entry_point,
        "composition_id": req.composition_id,
        "source": source_fingerprint(req),
    }
    # ensure_ascii: lone surrogates in extra config fields must hash, not crash.
    raw = json.dumps(canonical, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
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


def _pid_alive(pid: int) -> bool:
    # Corrupt lock files can carry absurd pids; os.kill/OpenProcess would
    # raise OverflowError on them and crash the lock-reclaim path.
    if pid <= 0 or pid > 2**31 - 1:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() != 87  # ERROR_INVALID_PARAMETER = no such pid
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextlib.contextmanager
def _episode_lock(episode_dir: Path, timeout_sec: float) -> Iterator[None]:
    lock_path = episode_dir / ".render.lock"
    deadline = time.monotonic() + timeout_sec
    fd: int | None = None
    lock_inode: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, f"{os.getpid()}\n{int(time.time())}\n".encode("ascii"))
            lock_inode = os.fstat(fd).st_ino
            break
        except FileExistsError:
            reclaim = False
            try:
                with lock_path.open("rb") as lock_fp:
                    pid = int(lock_fp.read(64).decode("ascii").splitlines()[0].strip())
                reclaim = not _pid_alive(pid)
            except (OSError, ValueError, IndexError, UnicodeDecodeError):
                # Empty/corrupt lock: a holder writes its PID immediately, so
                # an old unreadable lock means a crash between create/write.
                with contextlib.suppress(OSError):
                    reclaim = time.time() - lock_path.stat().st_mtime > 30
            if reclaim:
                # Atomic rename: exactly one contender wins the reclaim, so
                # two processes cannot both delete each other's fresh lock.
                trash = episode_dir / f".render.lock.stale.{os.getpid()}.{os.urandom(3).hex()}"
                try:
                    os.rename(lock_path, trash)
                except OSError:
                    pass
                else:
                    with contextlib.suppress(OSError):
                        trash.unlink()
                    continue
            if time.monotonic() >= deadline:
                raise RenderLockError(f"Timed out acquiring lock for {episode_dir}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        # Only remove the lock if it is still the one we created.
        with contextlib.suppress(OSError):
            if lock_inode is None or lock_path.stat().st_ino == lock_inode:
                lock_path.unlink()


_RUN_DIR_RE = re.compile(r"^\d{8}T\d{12}Z-[0-9a-f]{4}(\.failed|\.dryrun)?$")

# Mirror of publish_gate.WINDOWS_RESERVED_IDS (kept local to avoid importing
# the publish gate into the render path; a regression test asserts equality).
_WINDOWS_RESERVED_IDS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)

_MAX_POINTER_JSON_BYTES = 1024 * 1024


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a small JSON-object pointer/manifest file, or None.

    Corrupt state must never brick rendering: a latest.json/manifest that
    contains a list/string/number, or an unbounded hand-placed file, is
    treated as absent instead of raising AttributeError / loading whole.
    """
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > _MAX_POINTER_JSON_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _latest_run_id(episode_dir: Path) -> str | None:
    pointer = _read_json_dict(episode_dir / "latest.json")
    run_id = pointer.get("run_id") if pointer else None
    return run_id if isinstance(run_id, str) else None


_STAGE_DIR_RE = re.compile(r"^\.\d{8}T\d{12}Z-[0-9a-f]{4}\.tmp$")
_LATEST_TMP_RE = re.compile(r"^\.latest\.\d{8}T\d{12}Z-[0-9a-f]{4}\.tmp$")


def _sweep_stale_stage_dirs(episode_dir: Path) -> None:
    """Remove crash/interrupt residue. Caller must hold the episode lock,
    so no live render can own a stage dir; pattern-matching only, foreign
    entries and symlinks are left untouched."""
    entries: list[Path] = []
    with contextlib.suppress(OSError):
        entries = list(episode_dir.iterdir())
    for entry in entries:
        if entry.is_symlink():
            continue
        if _STAGE_DIR_RE.match(entry.name) and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        elif _LATEST_TMP_RE.match(entry.name) and entry.is_file():
            with contextlib.suppress(OSError):
                entry.unlink()

def _classify_run_dir(entry: Path) -> str | None:
    """succeeded / failed / dry_run for real run dirs; None = not ours, never prune."""
    if entry.is_symlink() or not entry.is_dir():
        return None
    m = _RUN_DIR_RE.match(entry.name)
    if not m:
        return None
    suffix = m.group(1)
    if suffix == ".failed":
        return "failed"
    if suffix == ".dryrun":
        return "dry_run"
    # Legacy dry-run dirs (pre-RSI) have no suffix; classify by manifest so
    # they never count against the succeeded retention quota.
    manifest = _read_json_dict(entry / "render_manifest.json")
    if manifest is not None and manifest.get("status") == "dry_run":
        return "dry_run"
    return "succeeded"


def prune_episode_runs(
    episode_dir: Path,
    *,
    keep_succeeded: int = 3,
    keep_failed: int = 3,
    keep_dry_run: int = 3,
) -> list[str]:
    """Prune old run directories per class, keeping the latest.json target.

    Only directories matching the run-id pattern are ever removed; foreign
    files/dirs and symlinks inside the episode dir are left untouched.
    Dry-run dirs have their own quota and never evict real renders.
    """
    removed: list[str] = []
    latest_run_id = _latest_run_id(episode_dir)

    buckets: dict[str, list[Path]] = {"succeeded": [], "failed": [], "dry_run": []}
    for entry in episode_dir.iterdir():
        kind = _classify_run_dir(entry)
        if kind is not None:
            buckets[kind].append(entry)
    for dirs in buckets.values():
        dirs.sort(key=lambda p: p.name, reverse=True)

    kept_ok = 0
    for d in buckets["succeeded"]:
        if d.name == latest_run_id or kept_ok < keep_succeeded:
            kept_ok += 1
            continue
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    for d in buckets["failed"][keep_failed:]:
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    for d in buckets["dry_run"][keep_dry_run:]:
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    return removed


def _clear_rename_target(path: Path) -> None:
    """Remove a pre-existing rename target (incl. symlink) without following it."""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        with contextlib.suppress(OSError):
            path.unlink()
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _terminate_process_group(proc: subprocess.Popen[bytes], grace_sec: float) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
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
    # Search latest first, then older succeeded runs (idempotency must hit
    # even if a different render became latest, or latest.json was deleted).
    latest_run_id = _latest_run_id(episode_dir)
    candidates: list[str] = []
    if latest_run_id:
        candidates.append(latest_run_id)
    candidates += sorted(
        (d.name for d in episode_dir.iterdir()
         if _classify_run_dir(d) == "succeeded" and d.name != latest_run_id),
        reverse=True,
    )
    for cand in candidates:
        hit = _cached_run_if_matches(episode_dir, cand, idempotency_key)
        if hit is not None:
            return hit
    return None


def _cached_run_if_matches(episode_dir: Path, run_id: str, idempotency_key: str) -> dict[str, Any] | None:
    if not _RUN_DIR_RE.match(run_id) or run_id.endswith((".failed", ".dryrun")):
        return None
    run_dir = episode_dir / run_id
    if run_dir.is_symlink():
        return None
    manifest_path = run_dir / "render_manifest.json"
    video_path = run_dir / "video.mp4"
    if not video_path.is_file() or video_path.is_symlink():
        return None
    with contextlib.suppress(OSError):
        # Hard link: external inode can mutate after the integrity check,
        # same reason fresh renders reject linked artifacts.
        if video_path.stat().st_nlink > 1:
            return None
    manifest = _read_json_dict(manifest_path)
    if manifest is None:
        return None
    if manifest.get("status") != "succeeded" or manifest.get("idempotency_key") != idempotency_key:
        return None
    # Integrity: a truncated/corrupted cached video must not be served.
    actual_bytes = video_path.stat().st_size
    if actual_bytes == 0:
        return None
    recorded_bytes = manifest.get("video_bytes")
    if isinstance(recorded_bytes, int) and recorded_bytes != actual_bytes:
        return None
    recorded_sha = manifest.get("video_sha256")
    if isinstance(recorded_sha, str) and recorded_sha and _sha256_file(video_path) != recorded_sha:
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


def _build_render_env(backend: str = "remotion") -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "USERPROFILE", "TMP", "TEMP", "SystemRoot", "COMSPEC", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["CI"] = "true"
    env["REMOTION_TELEMETRY"] = "0"
    if backend == "placeholder":
        env["PYTHONPATH"] = str(_AGENT_DIR)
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
                "from placeholder_media import placeholder_mp4_bytes; "
                "out = pathlib.Path(sys.argv[1]); "
                "out.mkdir(parents=True, exist_ok=True); "
                "(out / 'video.mp4').write_bytes(placeholder_mp4_bytes()); "
                "print('rendered placeholder video.mp4', flush=True)"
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


def _collect_artifacts_and_metrics(run_dir: Path, props_path: Path, *, include_video: bool) -> tuple[dict[str, str], dict[str, Any]]:
    artifacts: dict[str, str] = {
        "manifest_path": str(run_dir / "render_manifest.json"),
        "props_path": str(props_path),
    }
    log_path = run_dir / "render.log"
    if log_path.is_file():
        artifacts["log_path"] = str(log_path)

    metrics: dict[str, Any] = {}
    if include_video:
        video_path = run_dir / "video.mp4"
        artifacts["video_path"] = str(video_path)
        metrics["video_bytes"] = video_path.stat().st_size
        metrics["video_sha256"] = _sha256_file(video_path)

    cover_path = run_dir / "cover.png"
    if cover_path.is_file() and not cover_path.is_symlink() \
            and cover_path.stat().st_nlink <= 1 and cover_path.stat().st_size > 0:
        artifacts["cover_path"] = str(cover_path)
        metrics["cover_bytes"] = cover_path.stat().st_size
        metrics["cover_sha256"] = _sha256_file(cover_path)

    return artifacts, metrics


def run_render_episode(req: RenderRequest, cwd: Path | None = None) -> dict[str, Any]:
    started_monotonic = time.monotonic()
    started_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_id = f"{started_at}-{os.urandom(2).hex()}"

    if not re.fullmatch(r"[a-z0-9_-]{1,64}", req.episode_id) or req.episode_id in _WINDOWS_RESERVED_IDS:
        raise ValueError(f"Invalid episode_id: {req.episode_id!r}")
    if req.timeout_sec <= 0 or req.stall_timeout_sec <= 0 or req.lock_timeout_sec < 0:
        raise ValueError("timeout_sec/stall_timeout_sec must be > 0 and lock_timeout_sec >= 0")
    if req.keep_succeeded < 0 or req.keep_failed < 0 or req.keep_dry_run < 0:
        raise ValueError("keep_* retention counts must be >= 0")
    base_cwd = (cwd or Path.cwd()).resolve()
    output_root = _resolve_within(base_cwd, req.output_root)
    episode_dir = output_root / req.episode_id
    if episode_dir.is_symlink():
        raise ValueError(f"episode_dir is a symlink, refusing to write through it: {episode_dir}")
    try:
        episode_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "status": "failed", "episode_id": req.episode_id, "run_id": run_id,
            "idempotency_key": None,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None, "artifacts": {}, "metrics": {},
            "error": {"code": "RENDER_SETUP_ERROR",
                      "message": f"Cannot create episode dir {episode_dir}: {exc}",
                      "recoverable": True},
        }
    if episode_dir.is_symlink():  # raced creation
        raise ValueError(f"episode_dir is a symlink, refusing to write through it: {episode_dir}")

    try:
        config_size = req.episode_config_path.stat().st_size
    except OSError:
        config_size = 0  # read below produces the structured failure
    if config_size > _MAX_FINGERPRINT_BYTES:
        return {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": None,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None,
            "artifacts": {},
            "metrics": {},
            "error": {"code": "EPISODE_CONFIG_TOO_LARGE",
                      "message": f"Episode config too large: {config_size} bytes "
                                 f"(limit {_MAX_FINGERPRINT_BYTES})",
                      "recoverable": True},
        }
    try:
        episode_payload = loads_strict(req.episode_config_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, StrictJSONError) as exc:
        return {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": None,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None,
            "artifacts": {},
            "metrics": {},
            "error": {"code": "EPISODE_CONFIG_UNREADABLE",
                      "message": f"Cannot read episode config {req.episode_config_path}: {exc}",
                      "recoverable": True},
        }
    if not isinstance(episode_payload, dict):
        # Publish path already rejects non-object configs; render must too,
        # instead of AttributeError deep in props/idempotency code.
        return {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": None,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None,
            "artifacts": {},
            "metrics": {},
            "error": {"code": "EPISODE_CONFIG_INVALID",
                      "message": "Episode config must contain a JSON object",
                      "recoverable": True},
        }
    idem_key = compute_idempotency_key(episode_payload, req)

    try:
        lock_ctx = _episode_lock(episode_dir, req.lock_timeout_sec)
        with lock_ctx:
            _sweep_stale_stage_dirs(episode_dir)
            if not req.overwrite and not req.dry_run:
                cached = _find_cached_run(episode_dir, idem_key)
                if cached is not None:
                    video_path: Path = cached["video_path"]
                    artifacts, metrics = _collect_artifacts_and_metrics(
                        cached["run_dir"],
                        cached["run_dir"] / "episode.props.json",
                        include_video=True,
                    )
                    metrics["video_bytes"] = video_path.stat().st_size
                    metrics["video_sha256"] = _sha256_file(video_path)
                    return {
                        "status": "cached",
                        "episode_id": req.episode_id,
                        "run_id": cached["run_id"],
                        "idempotency_key": idem_key,
                        "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
                        "exit_code": 0,
                        "artifacts": artifacts,
                        "metrics": metrics,
                        "error": None,
                    }

            final_dir = episode_dir / run_id
            stage_dir = episode_dir / f".{run_id}.tmp"
            if stage_dir.is_symlink() or (stage_dir.exists() and not stage_dir.is_dir()):
                stage_dir.unlink()
            elif stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            stage_dir.mkdir(parents=True, exist_ok=False)
            if stage_dir.resolve().parent != episode_dir.resolve():
                raise ValueError(f"stage dir escapes episode dir: {stage_dir}")

            factory_props = build_factory_input_props(
                episode_payload,
                aspect_ratio=req.aspect_ratio,
                resolution=req.resolution,
                fps=req.fps,
            )
            props_path = stage_dir / "episode.props.json"
            props_path.write_text(
                json.dumps(factory_props, ensure_ascii=True, indent=2) + "\n",
                encoding="utf-8",
            )

            entry_errors = validate_factory_entrypoint(req.factory_root, req.entry_point) if req.require_entrypoint else []
            try:
                if entry_errors:
                    raise FileNotFoundError("; ".join(entry_errors))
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
                    "props_path": str(episode_dir / f"{run_id}.failed" / "episode.props.json"),
                    "exit_code": None,
                    "command": None,
                    "error": error_obj,
                }
                (stage_dir / "render_manifest.json").write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                failed_dir = episode_dir / f"{run_id}.failed"
                _clear_rename_target(failed_dir)
                stage_dir.rename(failed_dir)
                pruned = prune_episode_runs(episode_dir, keep_succeeded=req.keep_succeeded, keep_failed=req.keep_failed, keep_dry_run=req.keep_dry_run)
                artifacts, metrics = _collect_artifacts_and_metrics(
                    failed_dir, failed_dir / "episode.props.json", include_video=False
                )
                return {
                    "status": "failed",
                    "episode_id": req.episode_id,
                    "run_id": run_id,
                    "idempotency_key": idem_key,
                    "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
                    "exit_code": None,
                    "artifacts": artifacts,
                    "metrics": metrics,
                    "pruned_runs": pruned,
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
                    "props_path": str(episode_dir / f"{run_id}.dryrun" / "episode.props.json"),
                    "command": cmd,
                    "factory_root": str(req.factory_root.resolve()),
                }
                (stage_dir / "render_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                dryrun_dir = episode_dir / f"{run_id}.dryrun"
                _clear_rename_target(dryrun_dir)
                stage_dir.rename(dryrun_dir)
                pruned = prune_episode_runs(episode_dir, keep_succeeded=req.keep_succeeded, keep_failed=req.keep_failed, keep_dry_run=req.keep_dry_run)
                artifacts, metrics = _collect_artifacts_and_metrics(
                    dryrun_dir, dryrun_dir / "episode.props.json", include_video=False
                )
                return {
                    "status": "dry_run",
                    "episode_id": req.episode_id,
                    "run_id": run_id,
                    "idempotency_key": idem_key,
                    "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
                    "exit_code": 0,
                    "artifacts": artifacts,
                    "metrics": metrics,
                    "pruned_runs": pruned,
                    "error": None,
                }

            popen_kwargs: dict[str, Any] = {
                "cwd": str(req.factory_root.resolve()),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "env": _build_render_env(req.backend),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True

            timed_out = False
            stalled = False
            exit_code: int | None = None
            last_output_at = time.monotonic()

            log_bytes_written = 0
            log_truncated = False
            MAX_LOG_BYTES = 10 * 1024 * 1024
            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as exc:
                log_path.write_text(f"failed to launch render command: {exc}\n", encoding="utf-8")
                proc = None  # type: ignore[assignment]
                exit_code = None
                timed_out = stalled = False
            if proc is not None:
                with log_path.open("wb") as log_fp:
                    assert proc.stdout is not None
                    # Reader thread: os.set_blocking is POSIX-only, so a direct
                    # read() blocks forever on Windows and timeout/stall checks
                    # would never run while the child is silent.
                    chunks: queue.Queue[bytes | None] = queue.Queue()
                    def _reader() -> None:
                        assert proc.stdout is not None
                        try:
                            while True:
                                data = proc.stdout.read(65536)
                                if not data:
                                    break
                                chunks.put(data)
                        except (OSError, ValueError):
                            pass
                        finally:
                            chunks.put(None)
                    threading.Thread(target=_reader, daemon=True).start()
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
                            try:
                                chunk = chunks.get(timeout=0.1)
                            except queue.Empty:
                                if proc.poll() is not None:
                                    break
                                continue
                            if chunk is None:
                                break
                            # Cap the log; keep draining so the child never
                            # blocks on a full pipe.
                            if log_bytes_written < MAX_LOG_BYTES:
                                piece = chunk[: MAX_LOG_BYTES - log_bytes_written]
                                log_fp.write(piece)
                                log_bytes_written += len(piece)
                                if len(piece) < len(chunk) and not log_truncated:
                                    log_fp.write(b"\n[render.log truncated at 10MiB]\n")
                                    log_truncated = True
                                log_fp.flush()
                            last_output_at = time.monotonic()
                    finally:
                        exit_code = proc.poll()
                        if exit_code is None:
                            _terminate_process_group(proc, req.grace_kill_sec)
                            exit_code = proc.wait()

            video_stage_path = stage_dir / "video.mp4"
            def _linked(path: Path) -> bool:
                if path.is_symlink():
                    return True
                with contextlib.suppress(OSError):
                    # Hard link: same inode as a file outside the run dir;
                    # it can be mutated after probing, like a symlink target.
                    return path.is_file() and path.stat().st_nlink > 1
                return False
            artifact_symlink = _linked(video_stage_path) or _linked(stage_dir / "cover.png")
            # A zero exit code plus a non-empty file is not a video: a
            # 1-byte/corrupt output previously became latest.json and the
            # idempotency cache. Container-probe before promotion; the
            # publish gate still runs the full ffprobe layer.
            media_errors: list[str] = []
            if (not timed_out) and (not stalled) and exit_code == 0 \
                    and not artifact_symlink and video_stage_path.is_file():
                media_errors = probe_media(video_stage_path, ffprobe_bin="")["errors"]
            render_ok = (
                (not timed_out) and (not stalled) and (exit_code == 0)
                and not artifact_symlink
                and not media_errors
                and video_stage_path.is_file() and video_stage_path.stat().st_size > 0
            )

            status = "succeeded" if render_ok else ("timed_out" if (timed_out or stalled) else "failed")
            error_obj = None
            if not render_ok:
                error_obj = {
                    "code": (
                        "RENDER_ARTIFACT_SYMLINK" if artifact_symlink
                        else "RENDER_MEDIA_INVALID" if media_errors
                        else "RENDER_STALLED" if stalled
                        else "RENDER_TIMEOUT" if timed_out
                        else "RENDER_FAILED"
                    ),
                    "message": (
                        "Render produced a symlinked artifact; refusing to publish through it"
                        if artifact_symlink
                        else "Render output failed media probe: " + "; ".join(media_errors)
                        if media_errors
                        else f"Render exited with code={exit_code}, timed_out={timed_out}, stalled={stalled}"
                    ),
                    "recoverable": True,
                }

            target_dir = final_dir if render_ok else (episode_dir / f"{run_id}.failed")
            manifest = {
                "status": status,
                "episode_id": req.episode_id,
                "run_id": run_id,
                "idempotency_key": idem_key,
                "backend": req.backend,
                "props_path": str(target_dir / "episode.props.json"),
                "exit_code": exit_code,
                "command": cmd,
                "video_bytes": video_stage_path.stat().st_size if render_ok else None,
                "video_sha256": _sha256_file(video_stage_path) if render_ok else None,
                "error": error_obj,
            }
            (stage_dir / "render_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            _clear_rename_target(target_dir)
            stage_dir.rename(target_dir)

            artifacts, metrics = _collect_artifacts_and_metrics(
                target_dir, target_dir / "episode.props.json", include_video=render_ok
            )

            if render_ok:
                latest_payload = {"run_id": run_id, "idempotency_key": idem_key, "video_path": artifacts["video_path"]}
                tmp_latest = episode_dir / f".latest.{run_id}.tmp"
                tmp_latest.write_text(json.dumps(latest_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tmp_latest.replace(episode_dir / "latest.json")

            pruned = prune_episode_runs(episode_dir, keep_succeeded=req.keep_succeeded, keep_failed=req.keep_failed, keep_dry_run=req.keep_dry_run)

            return {
                "status": status,
                "episode_id": req.episode_id,
                "run_id": run_id,
                "idempotency_key": idem_key,
                "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
                "exit_code": exit_code,
                "artifacts": artifacts,
                "metrics": metrics,
                "pruned_runs": pruned,
                "error": error_obj,
            }
    except OSError as exc:
        # Disk full / read-only fs / permission errors mid-render: structured
        # failure (stage residue is swept by the next run under the lock),
        # not an exception escaping the tool. KeyboardInterrupt still raises.
        return {
            "status": "failed", "episode_id": req.episode_id, "run_id": run_id,
            "idempotency_key": idem_key,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None, "artifacts": {}, "metrics": {},
            "error": {"code": "RENDER_FS_ERROR", "message": str(exc),
                      "recoverable": True},
        }
    except RenderLockError as exc:
        error_obj = {"code": "RENDER_LOCK_TIMEOUT", "message": str(exc), "recoverable": True}
        return {
            "status": "failed",
            "episode_id": req.episode_id,
            "run_id": run_id,
            "idempotency_key": idem_key,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "exit_code": None,
            "artifacts": {},
            "metrics": {},
            "error": error_obj,
        }
