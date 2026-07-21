"""What Resolve can actually decode on this machine, read from its own log.

Resolve enumerates NVDEC's capabilities every time it starts:

    NVDEC decodes H264, chroma 4:2:0, bitdepth 8, upto 4096 x 4096
    NVDEC decodes HEVC, chroma 4:4:4, bitdepth 12, upto 8192 x 8192
    NVDEC decodes VP9, chroma 4:2:0, bitdepth 10, upto 8192 x 8192

That beats guessing from a codec name. Blackmagic's codec list marks H.264,
H.265 and AV1 as "GPU accelerated (Nvidia graphics)" without saying which
GPUs, and the answer moves per generation: AV1 decodes on Ampere and later
but not on Turing, H.264 is 8-bit 4:2:0 everywhere, HEVC gained 4:4:4 in
Turing. The ceilings differ too — H.264 tops out at 4096x4096 where HEVC
reaches 8192x8192.

No log, no NVDEC lines, or a parse failure returns None, and every caller
falls back to the conservative built-in table in decide.py. This can only
ever widen what passes through; it never rejects something the table allows.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

LOG_PATH = Path("~/.local/share/DaVinciResolve/logs/ResolveDebug.txt")
LOG_ENV = "DRWRAP_RESOLVE_LOG"

# "NVDEC decodes H264, chroma 4:2:0, bitdepth 8, upto 4096 x 4096"
_LINE = re.compile(
    r"NVDEC decodes (?P<codec>\w+), *chroma (?P<chroma>[\d:]+), *"
    r"bitdepth (?P<depth>\d+), *upto (?P<w>\d+) *x *(?P<h>\d+)",
    re.IGNORECASE)

# Resolve's spelling -> ffprobe's codec_name.
_CODEC_NAMES = {"h264": "h264", "avc": "h264", "hevc": "hevc", "h265": "hevc",
                "vp9": "vp9", "vp8": "vp8", "av1": "av1", "mpeg2": "mpeg2video",
                "mpeg4": "mpeg4", "vc1": "vc1", "mjpeg": "mjpeg"}

# Only the tail of the log matters — the capability block is written at
# startup, but the file accumulates megabytes of playback chatter after it.
_READ_BYTES = 4 << 20


@dataclass(frozen=True)
class Cap:
    """One decodable (chroma, bit depth) combination and its size ceiling."""
    chroma: str          # "4:2:0" | "4:2:2" | "4:4:4"
    depth: int
    max_w: int
    max_h: int


def _chroma_of(pix_fmt: str | None) -> str:
    """Map an ffprobe pix_fmt to the chroma notation Resolve logs."""
    if not pix_fmt:
        return "4:2:0"
    for marker in ("444", "422", "420", "411", "410"):
        if marker in pix_fmt:
            return ":".join(marker)
    # gray, and RGB variants that carry no subsampling, are full-chroma
    return "4:4:4"


def _log_path() -> Path:
    return Path(os.environ.get(LOG_ENV) or LOG_PATH).expanduser()


def parse(text: str) -> dict[str, list[Cap]]:
    """Extract the NVDEC capability table from Resolve log text."""
    caps: dict[str, list[Cap]] = {}
    for m in _LINE.finditer(text):
        codec = _CODEC_NAMES.get(m["codec"].lower())
        if codec is None:
            continue
        cap = Cap(m["chroma"], int(m["depth"]), int(m["w"]), int(m["h"]))
        entries = caps.setdefault(codec, [])
        if cap not in entries:
            entries.append(cap)
    return caps


def load(path: str | Path | None = None) -> dict[str, list[Cap]] | None:
    """Read the capability table, or None when it cannot be determined."""
    p = Path(path).expanduser() if path is not None else _log_path()
    try:
        # Binary: seeking a text stream to a raw byte offset is undefined, and
        # the tail of a multi-megabyte log lands mid-character often enough to
        # matter. Decode after the seek instead, replacing the partial rune.
        with open(p, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - _READ_BYTES))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError as e:
        log.debug("no Resolve log at %s (%s) — using the built-in table", p, e)
        return None
    caps = parse(text)
    if not caps:
        log.debug("no NVDEC lines in %s — using the built-in table", p)
        return None
    return caps


_cache: dict[str, list[Cap]] | None = None
_cache_loaded = False


def cached() -> dict[str, list[Cap]] | None:
    """load() once per process. The GPU does not change under us."""
    global _cache, _cache_loaded
    if not _cache_loaded:
        _cache = load()
        _cache_loaded = True
        if _cache:
            log.debug("Resolve decodes: %s",
                      ", ".join(sorted(_cache)))
    return _cache


def reset():
    """Drop the cached table (tests)."""
    global _cache, _cache_loaded
    _cache, _cache_loaded = None, False


def decodes(caps: dict[str, list[Cap]] | None, codec: str | None,
            pix_fmt: str | None, depth: int, width: int, height: int) -> bool:
    """True only when the table explicitly covers this stream."""
    if not caps or not codec:
        return False
    chroma = _chroma_of(pix_fmt)
    for cap in caps.get(codec, ()):
        # Exact depth on purpose. Hardware that decodes 12-bit does decode
        # 8-bit, but Resolve enumerates every depth it supports, so matching
        # exactly costs nothing on a real log and cannot over-permit on a
        # sparse one. Guessing wrong here yields a black clip; guessing wrong
        # the other way only spends a transcode.
        if (cap.chroma == chroma and cap.depth == depth
                and (width == 0 or width <= cap.max_w)
                and (height == 0 or height <= cap.max_h)):
            return True
    return False
