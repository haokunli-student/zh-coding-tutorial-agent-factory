"""Pre-publish media probe: zero-dependency MP4 container checks + ffprobe.

A file merely named ``*.mp4`` (or a 1KB blob of zeros) must never pass the
publish gate. Two layers:

1. Container layer (always, stdlib only): size floor, ``ftyp`` first box with
   a known major brand, top-level box walk with sane sizes, ``moov`` plus
   ``mdat``/``moof`` present, ``mvhd`` duration and ``tkhd`` dimensions when
   parseable.
2. ffprobe layer (when the binary is available): real codec streams, video
   stream present, duration >= 1s, resolution / audio-track hygiene.

When ffprobe is unavailable the result is explicitly ``degraded`` with a
warning stating what was NOT verified; it never silently pretends the codec
layer passed.
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

from placeholder_media import PLACEHOLDER_MARKER

MIN_ARTIFACT_BYTES = 10 * 1024
MIN_DURATION_SEC = 1.0
LOW_RES_SHORT_SIDE = 720

KNOWN_MAJOR_BRANDS = {
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6",
    b"avc1", b"mp41", b"mp42", b"dash", b"M4V ", b"M4A ", b"MSNV",
}


def _read_box_header(f, file_size: int) -> tuple[int, bytes, int] | None:
    """Return (box_size, box_type, header_size) at current offset, or None at EOF."""
    offset = f.tell()
    header = f.read(8)
    if len(header) == 0:
        return None
    if len(header) < 8:
        raise ValueError(f"truncated box header at offset {offset}")
    size32, box_type = struct.unpack(">I4s", header)
    header_size = 8
    if size32 == 1:  # 64-bit largesize
        raw = f.read(8)
        if len(raw) < 8:
            raise ValueError(f"truncated largesize at offset {offset}")
        box_size = struct.unpack(">Q", raw)[0]
        header_size = 16
    elif size32 == 0:  # box extends to EOF (only valid for last box, e.g. mdat)
        box_size = file_size - offset
    else:
        box_size = size32
    if box_size < header_size:
        raise ValueError(f"invalid box size {box_size} for {box_type!r} at offset {offset}")
    if offset + box_size > file_size:
        raise ValueError(
            f"box {box_type.decode('latin1')} at offset {offset} declares {box_size} bytes "
            f"beyond EOF ({file_size})"
        )
    return box_size, box_type, header_size


def _parse_mvhd(payload: bytes) -> float | None:
    if len(payload) < 20:
        return None
    version = payload[0]
    try:
        if version == 1:
            timescale, duration = struct.unpack(">IQ", payload[20:32])
        else:
            timescale, duration = struct.unpack(">II", payload[12:20])
    except struct.error:
        return None
    if timescale == 0:
        return None
    return duration / timescale


def _parse_tkhd(payload: bytes) -> tuple[int, int] | None:
    if len(payload) < 8:
        return None
    width_fixed, height_fixed = struct.unpack(">II", payload[-8:])
    width, height = width_fixed >> 16, height_fixed >> 16
    if width == 0 or height == 0:
        return None
    return width, height


def _walk_moov(f, moov_start: int, moov_size: int) -> dict[str, Any]:
    """Extract mvhd duration / tkhd dimensions from inside moov (bounded)."""
    info: dict[str, Any] = {}
    end = moov_start + moov_size
    f.seek(moov_start + 8)
    while f.tell() + 8 <= end:
        box_start = f.tell()
        try:
            parsed = _read_box_header(f, end)
        except ValueError:
            break
        if parsed is None:
            break
        box_size, box_type, header_size = parsed
        if box_type == b"mvhd":
            payload = f.read(min(box_size - header_size, 120))
            duration = _parse_mvhd(payload)
            if duration is not None:
                info["duration_sec"] = duration
        elif box_type == b"trak":
            trak_end = box_start + box_size
            f.seek(box_start + header_size)
            while f.tell() + 8 <= trak_end:
                inner_start = f.tell()
                try:
                    inner = _read_box_header(f, trak_end)
                except ValueError:
                    break
                if inner is None:
                    break
                inner_size, inner_type, inner_header = inner
                if inner_type == b"tkhd":
                    payload = f.read(min(inner_size - inner_header, 200))
                    dims = _parse_tkhd(payload)
                    if dims and "width" not in info:
                        info["width"], info["height"] = dims
                f.seek(inner_start + inner_size)
        f.seek(box_start + box_size)
    return info


def probe_mp4_container(path: Path) -> dict[str, Any]:
    """Zero-dependency structural MP4 validation."""
    errors: list[str] = []
    warnings: list[str] = []
    file_size = path.stat().st_size
    boxes: list[str] = []
    major_brand: str | None = None
    moov_info: dict[str, Any] = {}
    placeholder = False

    with path.open("rb") as f:
        head = f.read(1024 * 1024)
        placeholder = PLACEHOLDER_MARKER in head
        f.seek(0)
        first = True
        try:
            while f.tell() < file_size:
                box_start = f.tell()
                parsed = _read_box_header(f, file_size)
                if parsed is None:
                    break
                box_size, box_type, header_size = parsed
                boxes.append(box_type.decode("latin1"))
                if first and box_type != b"ftyp":
                    errors.append(
                        f"first MP4 box must be ftyp, got {box_type.decode('latin1')!r} "
                        "(not an MP4 container)"
                    )
                    break
                if box_type == b"ftyp":
                    brand = f.read(4)
                    major_brand = brand.decode("latin1")
                    if brand not in KNOWN_MAJOR_BRANDS:
                        warnings.append(f"unusual ftyp major brand: {major_brand!r}")
                if box_type == b"moov":
                    moov_info = _walk_moov(f, box_start, box_size)
                first = False
                f.seek(box_start + box_size)
        except ValueError as exc:
            errors.append(f"MP4 container structure invalid: {exc}")

    if not errors:
        if "moov" not in boxes:
            errors.append("MP4 container has no moov box (no track metadata)")
        if "mdat" not in boxes and "moof" not in boxes:
            errors.append("MP4 container has no mdat/moof box (no media data)")
    duration = moov_info.get("duration_sec")
    if duration is not None and duration < MIN_DURATION_SEC:
        errors.append(f"container duration {duration:.2f}s is below {MIN_DURATION_SEC:.0f}s minimum")
    if placeholder:
        warnings.append("artifact carries placeholder-render metadata; it is not real episode content")

    return {
        "boxes": boxes,
        "major_brand": major_brand,
        "duration_sec": duration,
        "width": moov_info.get("width"),
        "height": moov_info.get("height"),
        "placeholder_detected": placeholder,
        "errors": errors,
        "warnings": warnings,
    }


def _probe_with_ffprobe(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    info: dict[str, Any] = {"errors": errors, "warnings": warnings}
    try:
        proc = subprocess.run(
            [
                ffprobe_bin, "-v", "error",
                "-show_entries", "format=duration,size,format_name",
                "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,duration",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"ffprobe failed to run: {exc}")
        return info
    if proc.returncode != 0:
        errors.append(f"ffprobe could not parse artifact as media: {proc.stderr.strip()[:200]}")
        return info
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        errors.append("ffprobe returned unparseable output")
        return info

    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    info["video_streams"] = len(video)
    info["audio_streams"] = len(audio)
    if not video:
        errors.append("ffprobe found no video stream")
    else:
        v = video[0]
        info["video_codec"] = v.get("codec_name")
        info["width"] = v.get("width")
        info["height"] = v.get("height")
        if not v.get("width") or not v.get("height"):
            errors.append("ffprobe video stream has no dimensions")
        elif min(v["width"], v["height"]) < LOW_RES_SHORT_SIDE:
            warnings.append(
                f"video resolution {v['width']}x{v['height']} is below {LOW_RES_SHORT_SIDE}p short side"
            )
    if not audio:
        warnings.append("no audio stream (tutorial narration would be silent)")

    duration_raw = (data.get("format") or {}).get("duration")
    try:
        duration = float(duration_raw) if duration_raw is not None else None
    except (TypeError, ValueError):
        duration = None
    info["duration_sec"] = duration
    info["format_name"] = (data.get("format") or {}).get("format_name")
    if duration is None:
        errors.append("ffprobe could not determine media duration")
    elif duration < MIN_DURATION_SEC:
        errors.append(f"media duration {duration:.2f}s is below {MIN_DURATION_SEC:.0f}s minimum")
    return info


def probe_media(path: Path, *, ffprobe_bin: str | None = None) -> dict[str, Any]:
    """Full pre-publish probe. ``ffprobe_bin=""`` forces the degraded path."""
    file_size = path.stat().st_size if path.is_file() else 0
    errors: list[str] = []
    warnings: list[str] = []
    if file_size < MIN_ARTIFACT_BYTES:
        errors.append(
            f"artifact is {file_size} bytes, below {MIN_ARTIFACT_BYTES}-byte minimum for a real video"
        )

    try:
        container = probe_mp4_container(path) if file_size > 0 else {
            "boxes": [], "errors": ["artifact missing or empty"], "warnings": [],
            "placeholder_detected": False,
        }
    except OSError as exc:
        container = {"boxes": [], "errors": [f"artifact unreadable: {exc}"],
                     "warnings": [], "placeholder_detected": False}
    errors.extend(container["errors"])
    warnings.extend(container["warnings"])

    resolved_ffprobe = shutil.which("ffprobe") if ffprobe_bin is None else (ffprobe_bin or None)
    ffprobe_info: dict[str, Any] | None = None
    degraded = resolved_ffprobe is None
    if degraded:
        warnings.append(
            "ffprobe unavailable: container-only probe; codec streams, real duration "
            "and audio track were NOT verified"
        )
    elif not container["errors"]:
        ffprobe_info = _probe_with_ffprobe(path, resolved_ffprobe)
        errors.extend(ffprobe_info["errors"])
        warnings.extend(ffprobe_info["warnings"])

    return {
        "passed": not errors,
        "method": "container_only" if degraded else "container+ffprobe",
        "degraded": degraded,
        "bytes": file_size,
        "min_bytes": MIN_ARTIFACT_BYTES,
        "container": {k: v for k, v in container.items() if k not in ("errors", "warnings")},
        "ffprobe": (
            {k: v for k, v in ffprobe_info.items() if k not in ("errors", "warnings")}
            if ffprobe_info is not None else None
        ),
        "errors": errors,
        "warnings": warnings,
    }
