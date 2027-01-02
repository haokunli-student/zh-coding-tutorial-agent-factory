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
import math
import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

try:
    from .placeholder_media import PLACEHOLDER_MARKER
except ImportError:  # direct script execution (python agent/mcp_server.py)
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


_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf"}


def _walk_moov(f, moov_start: int, moov_size: int, moov_header_size: int = 8) -> dict[str, Any]:
    """Extract mvhd duration, tkhd dimensions, track handler types (vide/soun)
    and stsd codec fourccs from inside moov (bounded recursive walk).

    Tracks are tracked per-trak (handler + codec together) so the degraded
    container-only probe can reject a video track whose stsd declares a
    codec target channels refuse (vp09/mjpeg), instead of passing it just
    because ffprobe is unavailable.
    """
    info: dict[str, Any] = {"track_types": [], "codecs": [], "tracks": []}
    budget = [10000]  # total boxes visited across the moov walk

    def walk(start: int, end: int, depth: int, track: dict[str, Any] | None) -> None:
        if depth > 6:
            return
        f.seek(start)
        while f.tell() + 8 <= end:
            budget[0] -= 1
            if budget[0] < 0:
                return
            box_start = f.tell()
            try:
                parsed = _read_box_header(f, end)
            except ValueError:
                return
            if parsed is None:
                return
            box_size, box_type, header_size = parsed
            payload_start = box_start + header_size
            payload_len = box_size - header_size
            if box_type == b"trak":
                child_track: dict[str, Any] = {}
                walk(payload_start, box_start + box_size, depth + 1, child_track)
                if child_track and len(info["tracks"]) < 64:
                    info["tracks"].append(child_track)
            elif box_type in _CONTAINER_BOXES:
                walk(payload_start, box_start + box_size, depth + 1, track)
            elif box_type == b"mvhd":
                f.seek(payload_start)
                duration = _parse_mvhd(f.read(min(payload_len, 120)))
                if duration is not None:
                    info["duration_sec"] = duration
            elif box_type == b"tkhd":
                f.seek(payload_start)
                dims = _parse_tkhd(f.read(min(payload_len, 200)))
                if dims and "width" not in info:
                    info["width"], info["height"] = dims
                if dims and track is not None:
                    track.setdefault("width", dims[0])
                    track.setdefault("height", dims[1])
            elif box_type == b"hdlr":
                # Handler type must lie inside this box; a truncated hdlr
                # previously read the next box's bytes as a fake handler.
                if payload_len >= 12:
                    f.seek(payload_start + 8)  # version/flags + pre_defined
                    handler = f.read(4).decode("latin1")
                    if len(info["track_types"]) < 64:
                        info["track_types"].append(handler)
                    if track is not None:
                        track.setdefault("handler", handler)
            elif box_type == b"stsd":
                # version/flags + entry_count + first entry header; an
                # entry_count of 0 declares no codec at all.
                if payload_len >= 16:
                    f.seek(payload_start + 4)
                    entry_count = struct.unpack(">I", f.read(4))[0]
                    entry = f.read(8)
                    if entry_count >= 1 and len(entry) == 8:
                        codec = entry[4:8].decode("latin1")
                        if len(info["codecs"]) < 64:
                            info["codecs"].append(codec)
                        if track is not None:
                            track.setdefault("codec", codec)
            f.seek(box_start + box_size)

    # moov_header_size: a 64-bit largesize moov has a 16-byte header;
    # starting the walk at +8 misparses the whole track tree.
    walk(moov_start + moov_header_size, moov_start + moov_size, 0, None)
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
                if len(boxes) >= 1000:
                    # A real MP4 has a handful of top-level boxes; millions
                    # of 8-byte boxes would blow up memory and the report.
                    errors.append("MP4 has implausibly many top-level boxes (>1000)")
                    break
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
                    # Brand sits after the (possibly 16-byte largesize)
                    # header, and must lie inside the ftyp box itself.
                    if box_size - header_size >= 4:
                        f.seek(box_start + header_size)
                        brand = f.read(4)
                        major_brand = brand.decode("latin1")
                        if brand not in KNOWN_MAJOR_BRANDS:
                            warnings.append(f"unusual ftyp major brand: {major_brand!r}")
                    else:
                        errors.append("ftyp box too small to declare a major brand")
                if box_type == b"moov":
                    moov_info = _walk_moov(f, box_start, box_size, header_size)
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
    if "moov" in boxes:
        # A real MP4 declares tracks; an empty/crafted moov must not pass,
        # especially in degraded (no-ffprobe) mode.
        if "vide" not in moov_info.get("track_types", []):
            errors.append("MP4 moov declares no video track (hdlr 'vide' missing)")
        if duration is None:
            errors.append("MP4 mvhd duration missing or unparseable")
        elif duration == 0 and "moof" in boxes:
            warnings.append("fragmented MP4: mvhd duration is 0; duration taken from ffprobe")
        elif duration < MIN_DURATION_SEC:
            errors.append(f"container duration {duration:.2f}s is below {MIN_DURATION_SEC:.0f}s minimum")
        if not moov_info.get("width") or not moov_info.get("height"):
            errors.append("MP4 tkhd dimensions missing or zero")
        # Codec declared in stsd is knowable without ffprobe: a video
        # track declaring vp09/mjpeg/etc. must not pass degraded mode
        # when the ffprobe layer would have rejected the same file.
        for track in moov_info.get("tracks", []):
            codec = track.get("codec")
            if track.get("handler") == "vide" and codec:
                if codec in ("vp08", "vp09", "mjpeg", "jpeg", "png ", "gif ", "mp4a", "sowt", "twos"):
                    errors.append(
                        f"MP4 video track codec {codec!r} is not accepted by target "
                        "channels (expected h264; re-render with --codec h264)")
                elif codec not in ("avc1", "avc3", "hev1", "hvc1", "av01", "mp4v", "encv"):
                    warnings.append(f"unusual MP4 video track codec {codec!r}; h264 is safest")
            if track.get("handler") == "soun" and codec and codec not in (
                    "mp4a", "ac-3", "ec-3", "Opus", "opus", "fLaC", "enca"):
                warnings.append(f"unusual MP4 audio track codec {codec!r}; aac is safest")
    if placeholder:
        warnings.append("artifact carries placeholder-render metadata; it is not real episode content")

    return {
        "boxes": boxes,
        "major_brand": major_brand,
        "duration_sec": duration,
        "width": moov_info.get("width"),
        "height": moov_info.get("height"),
        "track_types": moov_info.get("track_types", []),
        "codecs": moov_info.get("codecs", []),
        "tracks": moov_info.get("tracks", []),
        "placeholder_detected": placeholder,
        "errors": errors,
        "warnings": warnings,
    }


def _probe_with_ffprobe(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    info: dict[str, Any] = {"errors": errors, "warnings": warnings}
    try:
        # Allowlisted env like the render subprocess: ffprobe must not
        # inherit the approval secret or other operator credentials.
        env = {k: os.environ[k] for k in
               ("PATH", "HOME", "USERPROFILE", "TMP", "TEMP", "SystemRoot", "LANG", "LC_ALL")
               if k in os.environ}
        proc = subprocess.run(
            [
                ffprobe_bin, "-v", "error",
                "-show_entries", "format=duration,size,format_name",
                "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,duration",
                "-show_entries", "stream_disposition=attached_pic",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"ffprobe failed to run: {exc}")
        return info
    if proc.returncode != 0:
        errors.append(f"ffprobe could not parse artifact as media: {proc.stderr.strip()[:200]}")
        return info
    if len(proc.stdout) > 4 * 1024 * 1024:
        errors.append("ffprobe returned implausibly large output")
        return info
    try:
        data = json.loads(proc.stdout)
    except (json.JSONDecodeError, RecursionError):
        errors.append("ffprobe returned unparseable output")
        return info
    if not isinstance(data, dict):
        errors.append("ffprobe returned non-object JSON")
        return info

    streams_raw = data.get("streams")
    streams = (
        [s for s in streams_raw[:256] if isinstance(s, dict)]
        if isinstance(streams_raw, list) else []
    )
    def _is_attached_pic(stream: dict[str, Any]) -> bool:
        disp = stream.get("disposition")
        return isinstance(disp, dict) and disp.get("attached_pic") in (1, True)

    # Cover-art streams are codec_type=video too; the real video stream is
    # the first non-attached-pic one, wherever it sits in stream order.
    video = [s for s in streams
             if s.get("codec_type") == "video" and not _is_attached_pic(s)]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    info["video_streams"] = len(video)
    info["audio_streams"] = len(audio)
    if not video:
        errors.append("ffprobe found no video stream")
    else:
        v = video[0]
        info["video_codec"] = v.get("codec_name")
        if v.get("codec_name") not in ("h264", "hevc", "av1", "mpeg4"):
            errors.append(
                f"video codec {v.get('codec_name')!r} is not accepted by target channels "
                "(expected h264; re-render with --codec h264)"
            )
        elif v.get("codec_name") in ("hevc", "av1"):
            warnings.append(
                f"video codec {v.get('codec_name')} may not be accepted by all channels; h264 is safest"
            )
        width, height = v.get("width"), v.get("height")
        dims_ok = (
            isinstance(width, int) and not isinstance(width, bool) and width > 0
            and isinstance(height, int) and not isinstance(height, bool) and height > 0
        )
        info["width"] = width if dims_ok else None
        info["height"] = height if dims_ok else None
        if not dims_ok:
            errors.append("ffprobe video stream has no valid dimensions")
        elif min(width, height) < LOW_RES_SHORT_SIDE:
            warnings.append(
                f"video resolution {width}x{height} is below {LOW_RES_SHORT_SIDE}p short side"
            )
    if not audio:
        warnings.append("no audio stream (tutorial narration would be silent)")
    else:
        info["audio_codec"] = audio[0].get("codec_name")
        if audio[0].get("codec_name") not in ("aac", "mp3"):
            warnings.append(f"audio codec {audio[0].get('codec_name')!r} may not be accepted by all channels")

    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration_raw = fmt.get("duration")
    try:
        duration = float(duration_raw) if duration_raw is not None else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and not math.isfinite(duration):
        duration = None  # "inf"/"nan" duration must not pass the minimum
    info["duration_sec"] = duration
    info["format_name"] = fmt.get("format_name")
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
