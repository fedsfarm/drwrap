"""ffprobe wrapper: classify a file and extract the fields the decision tree needs."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".mkv", ".mxf", ".avi", ".webm", ".mts",
              ".m2ts", ".ts", ".wmv", ".flv", ".3gp", ".mpg", ".mpeg", ".vob"}
AUDIO_EXTS = {".wav", ".aif", ".aiff", ".mp3", ".flac", ".ac3", ".m4a", ".aac",
              ".ogg", ".opus", ".wma", ".caf"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dpx", ".exr", ".psd",
              ".tga", ".cin", ".j2k", ".jp2", ".dng", ".cr2", ".crm", ".nef",
              ".arw", ".heic", ".heif", ".avif", ".jxl", ".webp", ".bmp", ".gif"}


class ProbeError(RuntimeError):
    pass


@dataclass
class MediaInfo:
    path: Path
    kind: str                       # "video" | "audio" | "image" | "other"
    vcodec: str | None = None
    acodecs: list[str] = field(default_factory=list)
    pix_fmt: str | None = None
    width: int = 0
    height: int = 0
    avg_fps: Fraction | None = None
    r_fps: Fraction | None = None
    vfr: bool = False
    duration: float = 0.0
    bit_depth: int = 8

    @property
    def ext(self) -> str:
        return self.path.suffix.lower()


def _frac(s: str | None) -> Fraction | None:
    if not s or s in ("0/0", "N/A"):
        return None
    try:
        f = Fraction(s)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _pix_fmt_depth(pix_fmt: str | None) -> int:
    if not pix_fmt:
        return 8
    for marker, depth in (("16", 16), ("14", 14), ("12", 12), ("10", 10)):
        if marker in pix_fmt:
            return depth
    return 8


def probe(path: str | Path) -> MediaInfo:
    path = Path(path)
    ext = path.suffix.lower()

    # Stills: skip ffprobe for formats we already know how to handle. HEIC and
    # friends still get probed-free treatment by extension in decide.py.
    if ext in IMAGE_EXTS:
        return MediaInfo(path=path, kind="image")

    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, timeout=60,
            encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise ProbeError("ffprobe not found — install ffmpeg") from None
    except subprocess.TimeoutExpired:
        raise ProbeError(f"ffprobe timed out on {path}") from None
    if out.returncode != 0:
        raise ProbeError(f"ffprobe failed on {path}: {out.stderr.strip()}")

    data = json.loads(out.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    vstreams = [s for s in streams if s.get("codec_type") == "video"
                and s.get("disposition", {}).get("attached_pic", 0) != 1]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]

    info = MediaInfo(
        path=path,
        kind="other",
        acodecs=[s.get("codec_name", "unknown") for s in astreams],
        duration=float(fmt.get("duration") or 0.0),
    )

    if vstreams:
        v = vstreams[0]
        info.vcodec = v.get("codec_name")
        info.pix_fmt = v.get("pix_fmt")
        info.width = int(v.get("width") or 0)
        info.height = int(v.get("height") or 0)
        info.avg_fps = _frac(v.get("avg_frame_rate"))
        info.r_fps = _frac(v.get("r_frame_rate"))
        info.bit_depth = _pix_fmt_depth(info.pix_fmt)
        # Single-frame "video" (covers embedded stills in odd containers)
        if int(v.get("nb_frames") or 2) <= 1 and not astreams:
            info.kind = "image"
        else:
            info.kind = "video"
            # VFR heuristic: container/base rate disagreeing with the measured
            # average by >0.5% means variable frame rate (phones, OBS, screen
            # recordings). Missing avg rate counts as VFR: bake to CFR.
            if info.avg_fps is None:
                info.vfr = True
            elif info.r_fps is not None:
                ratio = float(info.avg_fps / info.r_fps)
                info.vfr = abs(1.0 - ratio) > 0.005
    elif astreams:
        info.kind = "audio"

    return info
