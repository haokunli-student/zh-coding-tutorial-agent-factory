"""Approval-gated publish validator, audit ledger, and dry-run planner.

Mirrors the upstream publishing adapters in `zh-coding-tutorial-factory`
without executing live browser automation or reading session cookies.

Approval model (tightened in RSI round 1):
- Tokens are HMACs keyed by a server-side secret (env
  ``ZH_TUTORIAL_APPROVAL_SECRET`` or a 0600 secret file in the approval state
  dir), so a caller who knows every input still cannot recompute a token.
- ``dry_run`` does NOT return the token by default. It issues an
  ``approval_id`` and delivers the token via a 0600 file in
  ``<state_dir>/approvals/`` for the human operator. ``reveal_token=True``
  restores the old inline delivery for trusted local callers and is
  audit-logged.
- Tokens are single-use and expire (default 30 min); replay and expiry are
  distinct statuses. The token binds episode_id, channel, artifact SHA-256
  and the episode payload hash (not the artifact path: identical bytes at a
  new path are the same reviewed content).
- Publishing requires an episode config (content guard) unless the caller
  explicitly passes ``allow_unguarded=True``, which is audit-logged.
- Every request runs the media probe (see media_probe.py): fake/undersized/
  non-MP4 artifacts fail validation before any token is issued or consumed.
"""

from __future__ import annotations

import contextlib
import math
import stat
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    from ._jsonutil import StrictJSONError, loads_strict
    from .content_guard_adapter import guard_episode_content
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from _jsonutil import StrictJSONError, loads_strict
    from content_guard_adapter import guard_episode_content
try:
    from .media_probe import probe_media
except ImportError:  # direct script execution (python agent/mcp_server.py)
    from media_probe import probe_media

ALLOWED_CHANNELS: tuple[str, ...] = ("bilibili", "weixin-channels", "xiaohongshu")
EPISODE_ID_PATTERN = re.compile(r"^[a-z0-9_-]{1,64}$")
# Windows reserved device names: pattern-valid ids like "con"/"nul"/"com1"
# cannot be directories on the operator's Windows machine, so render/publish
# would fail deep inside mkdir instead of at validation time.
WINDOWS_RESERVED_IDS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)


def is_valid_episode_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(EPISODE_ID_PATTERN.match(value))
        and value not in WINDOWS_RESERVED_IDS
    )
DEFAULT_APPROVAL_TTL_SEC = 1800
SECRET_ENV_VAR = "ZH_TUTORIAL_APPROVAL_SECRET"
MAX_EPISODE_CONFIG_BYTES = 8 * 1024 * 1024
# Bounds so dry_run spam / hand-placed state cannot grow without limit:
# pending records kept (oldest dropped), approvals.json load cap, and
# single-generation audit rotation threshold.
MAX_APPROVAL_RECORDS = 1000
MAX_APPROVALS_STATE_BYTES = 8 * 1024 * 1024
MAX_AUDIT_LOG_BYTES = 16 * 1024 * 1024

CHANNEL_ADAPTER_REFS: dict[str, str] = {
    "bilibili": "scripts/channels_ops.py",
    "weixin-channels": "tools/weixin-channels/web_publisher.py",
    "xiaohongshu": "tools/xiaohongshu/web_publisher.py",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _payload_digest(episode_payload: dict[str, Any] | None) -> str:
    raw = json.dumps(
        episode_payload or {}, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        # os.write may write partially (disk pressure, signals); a single
        # call silently truncated token/state files.
        data = text.encode("utf-8")
        while data:
            written = os.write(fd, data)
            if written <= 0:
                raise OSError(f"short write to {path}")
            data = data[written:]
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _read_secret_text(path: Path) -> str:
    try:
        if path.stat().st_size > 4096:
            raise OSError(f"approval secret file implausibly large, refusing: {path}")
        return path.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError as exc:
        # Corrupt/binary secret file: fail closed as state I/O, never crash
        # the gate with a decode error escaping evaluate_publish_request.
        raise OSError(f"approval secret file is not valid UTF-8: {path}") from exc


def _approval_secret(state_dir: Path) -> bytes:
    env_secret = os.environ.get(SECRET_ENV_VAR)
    if env_secret:
        if len(env_secret.strip()) < 32:
            # Same bar as the secret file: a short env secret would make
            # approval tokens brute-forceable by anyone who knows the inputs.
            raise OSError(
                f"{SECRET_ENV_VAR} is set but shorter than 32 chars; "
                "refusing to key approval tokens with a weak secret"
            )
        # Strip like the secret-file path does, so the same secret supplied
        # via env (often with a trailing newline from a secret manager) keys
        # tokens identically.
        return env_secret.strip().encode("utf-8")
    secret_path = state_dir / ".approval_secret"
    if secret_path.is_symlink():
        raise OSError(f"approval secret path is a symlink, refusing: {secret_path}")
    if secret_path.exists() and not stat.S_ISREG(secret_path.stat().st_mode):
        # Directory/FIFO/device: reading would crash or block forever.
        raise OSError(f"approval secret path is not a regular file, refusing: {secret_path}")
    if secret_path.is_file():
        with contextlib.suppress(OSError):
            os.chmod(secret_path, 0o600)  # tighten pre-existing loose perms
        existing = _read_secret_text(secret_path)
        if len(existing) >= 32:
            return existing.encode("utf-8")
        # Empty/corrupt secret must never become an empty HMAC key.
        secret_path.unlink()
    generated = secrets.token_hex(32)
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(secret_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:  # another process generated it first
        existing = _read_secret_text(secret_path)
        if len(existing) < 32:
            raise OSError("approval secret file is corrupt; remove it and retry")
        return existing.encode("utf-8")
    try:
        os.write(fd, generated.encode("utf-8"))
    finally:
        os.close(fd)
    return generated.encode("utf-8")


def _pid_alive(pid: int) -> bool:
    # Corrupt lock files can carry absurd pids; os.kill/OpenProcess would
    # raise OverflowError on them and crash the lock-reclaim path.
    if pid <= 0 or pid > 2**31 - 1:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() == 5  # access denied: exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True  # unknown: assume alive, never steal on doubt
    return True


def _lock_holder_alive(lock_path: Path) -> bool:
    try:
        with lock_path.open("rb") as f:
            pid = int(f.read(64).decode("ascii").strip())
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    return _pid_alive(pid)

@contextlib.contextmanager
def _state_lock(state_dir: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    """Serialize approval-state read-modify-write so a token cannot be spent twice."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".approvals.lock"
    deadline = time.monotonic() + timeout_sec
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode("ascii"))
            break
        except FileExistsError:
            # Reclaim a lock abandoned by a crashed process. Mtime alone is
            # not enough: a holder paused >60s (SIGSTOP, slow disk) is still
            # inside its critical section, and stealing its lock would let a
            # token be spent twice. Only reclaim when the recorded pid is
            # demonstrably dead (or unreadable).
            with contextlib.suppress(OSError):
                if time.time() - lock_path.stat().st_mtime > 60 and not _lock_holder_alive(lock_path):
                    lock_path.unlink()
                    continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring approval state lock {lock_path}")
            time.sleep(0.02)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            lock_path.unlink()


def _load_approvals(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "approvals.json"
    if not path.is_file():
        return {}
    try:
        if path.stat().st_size > MAX_APPROVALS_STATE_BYTES:
            # Oversized state is corrupt/hostile; fail closed (no token
            # matches) instead of loading it whole on every publish.
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_approvals(state_dir: Path, approvals: dict[str, Any], now_epoch: float | None = None) -> None:
    # Prune long-dead records so the state file stays bounded.
    cutoff = (time.time() if now_epoch is None else now_epoch) - 7 * 24 * 3600

    def _keep(record: Any) -> bool:
        if not isinstance(record, dict):
            return False
        expires = record.get("expires_at_epoch", 0)
        # Corrupt/hand-edited state must never crash the gate: records with
        # a non-numeric or non-finite expiry are dead weight, drop them.
        return (
            isinstance(expires, (int, float))
            and not isinstance(expires, bool)
            and math.isfinite(expires)
            and expires > cutoff
        )

    approvals = {k: v for k, v in approvals.items() if _keep(v)}
    if len(approvals) > MAX_APPROVAL_RECORDS:
        # Dry-run spam must not grow state (and every load/save) without
        # bound; drop oldest first, a just-issued record is newest.
        def _created(item: tuple[str, Any]) -> float:
            created = item[1].get("created_at_epoch", 0)
            return float(created) if isinstance(created, (int, float)) and not isinstance(created, bool) and math.isfinite(created) else 0.0

        approvals = dict(sorted(approvals.items(), key=_created)[-MAX_APPROVAL_RECORDS:])
    tmp = state_dir / f".approvals.{os.getpid()}.tmp"
    # ensure_ascii: hand-placed records with lone surrogates must not crash
    # the save (and with it the whole gate) on encode.
    _write_private(tmp, json.dumps(approvals, ensure_ascii=True, indent=2) + "\n")
    tmp.replace(state_dir / "approvals.json")
    _sweep_token_files(state_dir, approvals)


def _sweep_token_files(state_dir: Path, approvals: dict[str, Any]) -> None:
    """Remove token delivery files whose record is gone or already used.

    Expired/pruned approvals previously left their 0600 token files on
    disk forever. Caller holds the state lock; a live record's file is
    kept, foreign entries and directories are untouched.
    """
    token_dir = state_dir / "approvals"
    try:
        entries = list(token_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if not re.fullmatch(r"apv_[0-9a-f]+\.token", entry.name):
            continue
        approval_id = entry.name[: -len(".token")]
        record = approvals.get(approval_id)
        if record is not None and record.get("used_at_epoch") is None:
            continue
        if entry.is_dir() and not entry.is_symlink():
            continue
        with contextlib.suppress(OSError):
            entry.unlink()


def _issue_approval(
    *,
    state_dir: Path,
    episode_id: str,
    channel: str,
    artifact_sha256: str,
    episode_digest: str,
    ttl_sec: int,
    now_epoch: float,
) -> tuple[str, str, float]:
    """Create a pending approval; return (approval_id, token, expires_at_epoch)."""
    approval_id = f"apv_{secrets.token_hex(8)}"
    expires_at = now_epoch + ttl_sec
    canonical = {
        "approval_id": approval_id,
        "episode_id": episode_id,
        "channel": channel,
        "artifact_sha256": artifact_sha256,
        "episode_sha256": episode_digest,
        "expires_at_epoch": int(expires_at),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    token = "appr_" + hmac.new(_approval_secret(state_dir), raw, hashlib.sha256).hexdigest()[:32]
    with _state_lock(state_dir):
        approvals = _load_approvals(state_dir)
        approvals[approval_id] = {
            **canonical,
            "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "created_at_epoch": int(now_epoch),
            "used_at_epoch": None,
        }
        _save_approvals(state_dir, approvals, now_epoch)
    _write_private(state_dir / "approvals" / f"{approval_id}.token", token + "\n")
    return approval_id, token, expires_at


def _consume_approval(
    *,
    state_dir: Path,
    token: str,
    episode_id: str,
    channel: str,
    artifact_sha256: str,
    episode_digest: str,
    now_epoch: float,
) -> tuple[str, str | None]:
    """Spend a token. Returns (outcome, approval_id); outcome in
    ok / mismatch / replayed / expired."""
    if not isinstance(token, str) or not token.isascii():
        # Issued tokens are ASCII hex; anything else (incl. lone surrogates
        # from JSON \ud800 escapes) is a mismatch, never an encode crash.
        return "mismatch", None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _state_lock(state_dir):
        approvals = _load_approvals(state_dir)
        match_id: str | None = None
        match: dict[str, Any] | None = None
        for approval_id, record in approvals.items():
            if isinstance(record, dict) and hmac.compare_digest(
                str(record.get("token_sha256", "")), token_hash
            ):
                match_id, match = approval_id, record
                break
        if match is None or match_id is None:
            return "mismatch", None
        expires = match.get("expires_at_epoch", 0)
        if (
            isinstance(expires, bool)
            or not isinstance(expires, (int, float))
            or not math.isfinite(expires)
        ):
            return "expired", match_id  # corrupt record: dead, never crash
        # Re-verify the HMAC, not just the stored hash: rotating the
        # approval secret must invalidate pending tokens, otherwise a
        # leaked secret's tokens stay spendable until expiry.
        canonical = {
            "approval_id": match_id,
            "episode_id": match.get("episode_id"),
            "channel": match.get("channel"),
            "artifact_sha256": match.get("artifact_sha256"),
            "episode_sha256": match.get("episode_sha256"),
            "expires_at_epoch": match.get("expires_at_epoch"),
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        expected = "appr_" + hmac.new(_approval_secret(state_dir), raw, hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expected, token):
            return "mismatch", match_id
        if match.get("used_at_epoch") is not None:
            return "replayed", match_id
        expires = match.get("expires_at_epoch", 0)
        if (
            isinstance(expires, bool)
            or not isinstance(expires, (int, float))
            or not math.isfinite(expires)
            or now_epoch > float(expires)
        ):
            return "expired", match_id
        if (
            match.get("episode_id") != episode_id
            or match.get("channel") != channel
            or match.get("artifact_sha256") != artifact_sha256
            or match.get("episode_sha256") != episode_digest
        ):
            return "mismatch", match_id
        match["used_at_epoch"] = int(now_epoch)
        approvals[match_id] = match
        _save_approvals(state_dir, approvals, now_epoch)
    with contextlib.suppress(OSError):
        (state_dir / "approvals" / f"{match_id}.token").unlink()
    return "ok", match_id


def append_publish_audit(audit_log_path: Path, record: dict[str, Any]) -> None:
    """Append an audit event to a JSONL ledger. Never write token values here."""
    audit_log_path.parent.mkdir(parents=True, exist_ok=True)
    if audit_log_path.exists() and not stat.S_ISREG(audit_log_path.stat().st_mode):
        # FIFO/device would block the append (and the whole publish) forever.
        raise OSError(f"audit log path is not a regular file, refusing: {audit_log_path}")
    # Single-generation rotation bounds disk growth; readback checks the
    # rotated file too so recent records survive a rotation boundary.
    with contextlib.suppress(OSError):
        if audit_log_path.stat().st_size >= MAX_AUDIT_LOG_BYTES:
            audit_log_path.replace(audit_log_path.with_name(audit_log_path.name + ".1"))
    entry = {
        **record,
        # Server timestamp last: a record field must never forge it.
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    line = json.dumps(entry, ensure_ascii=True) + "\n"
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(audit_log_path), flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)  # tighten pre-existing loose perms
        data = line.encode("utf-8")
        while data:  # complete the line even on partial writes
            written = os.write(fd, data)
            if written <= 0:
                raise OSError(f"short write to audit log {audit_log_path}")
            data = data[written:]
    finally:
        os.close(fd)


_TOKEN_VALUE_RE = re.compile(r"appr_[0-9a-f]{8,}")


def _redact_record(record: Any, _depth: int = 0) -> Any:
    """Strip token values from audit records (incl. legacy logs) on readback."""
    if _depth > 50:
        # Hand-placed deeply nested audit lines must not RecursionError
        # the readback; the tail beyond this depth is not operator data.
        return "<too deep>"
    if isinstance(record, dict):
        return {
            k: ("<redacted>" if "token" in k.lower() and isinstance(v, str) else _redact_record(v, _depth + 1))
            for k, v in record.items()
        }
    if isinstance(record, list):
        return [_redact_record(v, _depth + 1) for v in record]
    if isinstance(record, str):
        return _TOKEN_VALUE_RE.sub("appr_<redacted>", record)
    return record


def read_publish_audit(
    audit_log_path: Path,
    *,
    episode_id: str | None = None,
    channel: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Read recent publish audit records from JSONL ledger (tokens redacted)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []  # records[-0:] would silently return everything
    # Bounded tail read: audit logs can grow; never load the whole file.
    # Include the rotated generation when the live file is short, so a
    # rotation boundary does not hide the most recent records.
    max_bytes = 4 * 1024 * 1024

    def _tail(path: Path, budget: int) -> str:
        if budget <= 0 or not path.is_file() or path.is_symlink():
            return ""
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - budget))
                return f.read().decode("utf-8-sig", errors="replace")
        except OSError:
            return ""

    raw_main = _tail(audit_log_path, max_bytes)
    raw_rotated = _tail(
        audit_log_path.with_name(audit_log_path.name + ".1"),
        max_bytes - len(raw_main.encode("utf-8", errors="ignore")),
    )
    # A rotated file without a trailing newline (hand-edited/truncated)
    # would otherwise merge its last record with the live file's first,
    # silently losing both on readback.
    if raw_rotated and not raw_rotated.endswith("\n") and raw_main:
        raw_rotated += "\n"
    raw = raw_rotated + raw_main
    if not raw:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(item, dict):
            continue
        if episode_id and item.get("episode_id") != episode_id:
            continue
        if channel and item.get("channel") != channel:
            continue
        records.append(_redact_record(item))
    return records[-limit:]


def _evaluate_publish_request(
    *,
    episode_id: str,
    channel: str,
    artifact_path_raw: str,
    dry_run: bool = True,
    approved: bool = False,
    approval_token: str | None = None,
    episode_config_path_raw: str | None = None,
    guard_strict: bool = False,
    audit_log_path: Path | None = None,
    reveal_token: bool = False,
    allow_unguarded: bool = False,
    approval_ttl_sec: int = DEFAULT_APPROVAL_TTL_SEC,
    approval_state_dir: Path | None = None,
    ffprobe_bin: str | None = None,
    _now_epoch: float | None = None,
) -> dict[str, Any]:
    """Validate artifact/media/guard and enforce the human approval gate."""
    now_epoch = time.time() if _now_epoch is None else _now_epoch
    if not isinstance(now_epoch, (int, float)) or not math.isfinite(now_epoch):
        now_epoch = time.time()
    # Clamp TTL to the MCP-advertised range even for direct callers: a
    # negative TTL issued an already-expired token as dry_run_passed, and
    # an astronomical one overflowed the expiry timestamp formatting.
    if isinstance(approval_ttl_sec, bool) or not isinstance(approval_ttl_sec, (int, float)) \
            or not math.isfinite(approval_ttl_sec):
        approval_ttl_sec = DEFAULT_APPROVAL_TTL_SEC
    approval_ttl_sec = max(60, min(int(approval_ttl_sec), 86400))
    if approval_state_dir is not None:
        state_dir = approval_state_dir
    elif audit_log_path is not None:
        state_dir = audit_log_path.parent
    else:
        state_dir = Path("artifacts")

    errors: list[str] = []
    warnings: list[str] = []
    if not is_valid_episode_id(episode_id):
        errors.append(
            "episode_id must match ^[a-z0-9_-]{1,64}$ and not be a Windows "
            "reserved device name (con/prn/aux/nul/com0-9/lpt0-9)"
        )
    if not isinstance(channel, str) or channel not in ALLOWED_CHANNELS:
        errors.append(f"channel must be one of {list(ALLOWED_CHANNELS)}")

    artifact_path = Path(artifact_path_raw).resolve()
    artifact_exists = artifact_path.is_file()
    artifact_bytes = 0
    artifact_sha256 = ""
    media_probe: dict[str, Any] | None = None
    if not artifact_exists:
        errors.append(f"artifact not found: {artifact_path}")
    else:
        try:
            artifact_bytes = artifact_path.stat().st_size
            artifact_sha256 = _sha256_file(artifact_path) if artifact_bytes else ""
            media_probe = probe_media(artifact_path, ffprobe_bin=ffprobe_bin)
            errors.extend(f"media probe: {e}" for e in media_probe["errors"])
            warnings.extend(f"media probe: {w}" for w in media_probe["warnings"])
        except OSError as exc:
            errors.append(f"artifact unreadable: {exc}")

    episode_payload: dict[str, Any] | None = None
    guard_report: dict[str, Any] | None = None
    guard_skipped = False
    if episode_config_path_raw:
        cfg_path = Path(episode_config_path_raw).resolve()
        if not cfg_path.is_file():
            errors.append(f"episode_config_path not found: {cfg_path}")
        elif cfg_path.stat().st_size > MAX_EPISODE_CONFIG_BYTES:
            errors.append(
                f"episode_config_path too large: {cfg_path.stat().st_size} bytes "
                f"(limit {MAX_EPISODE_CONFIG_BYTES})"
            )
        else:
            try:
                loaded = loads_strict(cfg_path.read_text(encoding="utf-8-sig"))
                if not isinstance(loaded, dict):
                    errors.append("episode_config_path must contain a JSON object")
                else:
                    episode_payload = loaded
                    if loaded.get("episode_id") != episode_id:
                        errors.append(
                            f"episode_config episode_id {loaded.get('episode_id')!r} does not "
                            f"match publish episode_id {episode_id!r}"
                        )
                    guard_report = guard_episode_content(loaded, strict=guard_strict)
                    if not guard_report["passed"]:
                        errors.append(
                            f"content guard failed ({len(guard_report['violations'])} violations, "
                            f"{len(guard_report['warnings'])} warnings)"
                        )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, StrictJSONError) as exc:
                errors.append(f"failed to parse episode_config_path: {exc}")
    elif allow_unguarded:
        guard_skipped = True
        warnings.append("episode_config_path not provided and allow_unguarded=true: content guard skipped")
    else:
        errors.append(
            "episode_config_path is required so the content guard can run "
            "(or pass allow_unguarded=true to explicitly skip it)"
        )

    base: dict[str, Any] = {
        "requires_approval": True,
        "episode_id": episode_id,
        "channel": channel,
        "upstream_adapter": CHANNEL_ADAPTER_REFS.get(channel),
        "artifacts": {
            "path": str(artifact_path),
            "exists": artifact_exists,
            "bytes": artifact_bytes,
            "sha256": artifact_sha256 or None,
        },
        "media_probe": media_probe,
        "guard_report": guard_report,
        "guard_skipped": guard_skipped,
        "warnings": warnings,
    }
    approval_id: str | None = None
    token_revealed = False

    if errors:
        result = {
            **base, "status": "validation_failed", "approved": approved, "dry_run": dry_run,
            "errors": errors,
            "error": {"code": "PUBLISH_VALIDATION_FAILED",
                      "message": "; ".join(errors), "recoverable": True},
        }
    elif dry_run:
        approval_id, token, expires_at = _issue_approval(
            state_dir=state_dir, episode_id=episode_id, channel=channel,
            artifact_sha256=artifact_sha256, episode_digest=_payload_digest(episode_payload),
            ttl_sec=approval_ttl_sec, now_epoch=now_epoch,
        )
        token_revealed = reveal_token
        result = {
            **base, "status": "dry_run_passed", "approved": approved, "dry_run": True,
            "approval_id": approval_id,
            "approval_expires_at": datetime.fromtimestamp(expires_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "token_delivery": "inline_revealed" if reveal_token else "file",
            "token_file": str((state_dir / "approvals" / f"{approval_id}.token").resolve()),
            "errors": [], "error": None,
        }
        if reveal_token:
            result["expected_approval_token"] = token
    elif not approved:
        result = {
            **base, "status": "approval_required", "approved": False, "dry_run": False,
            "errors": [],
            "error": {"code": "APPROVAL_REQUIRED",
                      "message": "Explicit human approval (approved=true) is required before publishing.",
                      "recoverable": True},
        }
    elif not approval_token or not approval_token.strip():
        result = {
            **base, "status": "approval_mismatch", "approved": True, "dry_run": False,
            "errors": ["approval_token is required (run dry_run first; token is delivered via token_file)"],
            "error": {"code": "APPROVAL_TOKEN_MISMATCH",
                      "message": "No approval_token provided.", "recoverable": True},
        }
    else:
        outcome, approval_id = _consume_approval(
            state_dir=state_dir, token=approval_token.strip(),
            episode_id=episode_id, channel=channel,
            artifact_sha256=artifact_sha256, episode_digest=_payload_digest(episode_payload),
            now_epoch=now_epoch,
        )
        if outcome == "ok":
            result = {
                **base, "status": "approved_handoff", "approved": True, "dry_run": False,
                "approval_id": approval_id,
                "handoff": {
                    "mode": "manual_or_external_adapter",
                    "note": "Approval verified and consumed (single-use); invoke upstream publisher outside MCP or via explicit runner.",
                },
                "errors": [], "error": None,
            }
        else:
            status, code, message = {
                "replayed": ("approval_replayed", "APPROVAL_TOKEN_REPLAYED",
                             "Approval token was already consumed; tokens are single-use. Re-run dry_run for a new approval."),
                "expired": ("approval_expired", "APPROVAL_TOKEN_EXPIRED",
                            "Approval token expired. Re-run dry_run for a new approval."),
                "mismatch": ("approval_mismatch", "APPROVAL_TOKEN_MISMATCH",
                             "Provided approval_token does not match a pending approval for this artifact/episode/channel."),
            }[outcome]
            result = {
                **base, "status": status, "approved": True, "dry_run": False,
                "approval_id": approval_id,
                "errors": [message],
                "error": {"code": code, "message": message, "recoverable": True},
            }

    if audit_log_path is not None:
        try:
            append_publish_audit(
            audit_log_path,
            {
                "episode_id": episode_id,
                "channel": channel,
                "status": result["status"],
                "approved": approved,
                "dry_run": dry_run,
                "artifact_path": str(artifact_path),
                "artifact_sha256": artifact_sha256 or None,
                "approval_id": approval_id,
                "approval_token_present": bool(approval_token),
                "token_revealed_inline": token_revealed,
                "guard_skipped": guard_skipped,
                "media_probe_method": (media_probe or {}).get("method"),
                "media_probe_degraded": (media_probe or {}).get("degraded"),
            },
        )
        except OSError as exc:
        # Never mask the actual outcome (a token may already be consumed).
            result["audit_error"] = f"failed to append audit log: {exc}"
    return result


def evaluate_publish_request(**kwargs: Any) -> dict[str, Any]:
    """Public entry: approval-state I/O failures fail closed, never crash."""
    try:
        return _evaluate_publish_request(**kwargs)
    except OSError as exc:
        return {
            "status": "validation_failed",
            "requires_approval": True,
            "approved": bool(kwargs.get("approved", False)),
            "dry_run": bool(kwargs.get("dry_run", True)),
            "episode_id": kwargs.get("episode_id"),
            "channel": kwargs.get("channel"),
            "errors": [f"approval state error: {exc}"],
            "error": {"code": "APPROVAL_STATE_ERROR",
                      "message": f"Approval state I/O failed: {exc}",
                      "recoverable": True},
        }
