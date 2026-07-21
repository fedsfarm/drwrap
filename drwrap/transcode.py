"""FFmpeg execution with a content-hash cache.

Cache key = sha1(abspath | mtime_ns | size | recipe), so re-dropping the same
file is instant and edits to the source produce a new cache entry. Output is
written to a temp name and renamed into place (atomic; a crashed job never
leaves a half-file that looks valid).
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from . import notify as notify_mod
from .config import Config
from .decide import Decision
from .probe import MediaInfo

log = logging.getLogger(__name__)

# Minimum seconds between progress-notification updates. The bubble itself
# appears at 0% the moment a job starts, so short jobs still give feedback.
PROGRESS_AFTER = 1.5

# Codecs NVDEC/VAAPI can accelerate on the input side.
_HW_DECODABLE = {"h264", "hevc", "av1", "vp9", "vp8", "mpeg2video"}


class TranscodeError(RuntimeError):
    pass


def _hwaccel_flags(cfg: Config, m: MediaInfo) -> list[str]:
    mode = cfg.hwaccel
    if mode == "auto":
        if m.vcodec not in _HW_DECODABLE:
            return []
        if os.path.exists("/dev/nvidia0"):
            mode = "nvdec"
        elif os.path.exists("/dev/dri/renderD128"):
            mode = "vaapi"
        else:
            return []
    if mode == "nvdec":
        return ["-hwaccel", "nvdec"]
    if mode == "vaapi":
        return ["-hwaccel", "vaapi", "-hwaccel_device", "/dev/dri/renderD128"]
    return []


def _pcm(bits: int) -> str:
    return f"pcm_s{bits if bits in (16, 24, 32) else 16}le"


def _dnxhr_vargs(d: Decision, cfg: Config) -> list[str]:
    profile = cfg.dnxhr_profile
    if profile == "auto":
        profile = "hqx" if d.ten_bit else "hq"
    # hqx and 444 carry 10-bit; the rest are 8-bit 4:2:2 (444 is 4:4:4).
    if profile == "444":
        pix = "yuv444p10le"
    elif profile == "hqx" or d.ten_bit:
        pix = "yuv422p10le"
    else:
        pix = "yuv422p"
    return ["-c:v", "dnxhd", "-profile:v", f"dnxhr_{profile}", "-pix_fmt", pix]


# Codecs the MOV muxer will not carry, verified against ffmpeg: VP9, AV1 and
# opus are all rejected outright ("Could not write header (incorrect codec
# parameters ?)"), which used to fail the whole remux. MP4 takes all of them.
_MOV_REJECTS_VIDEO = {"vp9", "av1"}
_MOV_REJECTS_AUDIO = {"opus"}


def remux_container(m: MediaInfo, copy_audio: bool) -> str:
    """Pick a wrapper that can actually hold these streams."""
    if m.vcodec in _MOV_REJECTS_VIDEO:
        return ".mp4"
    if copy_audio and any(a in _MOV_REJECTS_AUDIO for a in m.acodecs):
        return ".mp4"
    return ".mov"


def build_recipe(d: Decision, m: MediaInfo, cfg: Config) -> tuple[list[str], str]:
    """Return (output-side ffmpeg args, output extension)."""
    if d.action == "remux":
        # Copy the video essence. Audio is copied too when it already decodes
        # in the target wrapper (opus out of a .mkv is the common case) and
        # converted to PCM only when it genuinely cannot be read.
        acodec = "copy" if d.copy_audio else _pcm(cfg.audio_bits)
        return (["-map", "0:v:0", "-map", "0:a?", "-dn", "-sn",
                 "-c:v", "copy", "-c:a", acodec,
                 "-fps_mode", "cfr"], remux_container(m, d.copy_audio))

    if d.action == "audio_convert":
        return (["-vn", "-c:a", _pcm(cfg.wav_bits)], ".wav")

    if d.action == "image_convert":
        return (["-frames:v", "1", "-update", "1"], ".png")

    if d.action == "transcode":
        rate = str(d.target_fps) if d.target_fps else cfg.vfr_fallback_fps
        if cfg.codec == "prores":
            vargs = ["-c:v", "prores_ks", "-profile:v", str(cfg.prores_profile),
                     "-pix_fmt", "yuv422p10le"]
        else:
            vargs = _dnxhr_vargs(d, cfg)
        return (["-map", "0:v:0", "-map", "0:a?", "-dn", "-sn", *vargs,
                 "-c:a", _pcm(cfg.audio_bits), "-fps_mode", "cfr",
                 "-r", rate], ".mov")

    raise ValueError(f"no recipe for action {d.action}")


def cache_path(src: Path, recipe: list[str], ext: str, cfg: Config) -> Path:
    st = src.stat()
    key = f"{src.resolve()}|{st.st_mtime_ns}|{st.st_size}|{' '.join(recipe)}"
    digest = hashlib.sha1(key.encode()).hexdigest()
    return cfg.cache_dir / f"{src.stem}-{digest[:16]}{ext}"


def _run_ffmpeg(cmd: list[str], src: Path, duration: float,
                cfg: Config) -> subprocess.CompletedProcess:
    """Run ffmpeg; when the source duration is known, stream `-progress`
    output into a desktop progress notification (updated in place)."""
    if not (cfg.notify_progress and cfg.notify_enabled and duration > 0):
        return subprocess.run(cmd, capture_output=True,
                              encoding="utf-8", errors="replace")
    cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            encoding="utf-8", errors="replace")
    # Drain stderr concurrently: a failing ffmpeg can flood it and fill the
    # pipe while we're blocked reading progress lines from stdout.
    err_buf: list[str] = []
    err_reader = threading.Thread(target=lambda: err_buf.append(proc.stderr.read()),
                                  daemon=True)
    err_reader.start()
    last = time.monotonic()
    for line in proc.stdout:
        key, _, val = line.strip().partition("=")
        # out_time_us and out_time_ms are both microseconds (ffmpeg quirk)
        if key not in ("out_time_us", "out_time_ms") or not val.isdigit():
            continue
        now = time.monotonic()
        if now - last < PROGRESS_AFTER:
            continue
        last = now
        pct = min(99, int(int(val) / 1e6 / duration * 100))
        notify_mod.work(str(src), f"Converting {src.name}", pct)
    err_reader.join(timeout=10)
    stderr = err_buf[0] if err_buf else ""
    proc.wait()
    proc.stdout.close()
    proc.stderr.close()
    if proc.returncode == 0:
        notify_mod.work_done(str(src), f"Converted {src.name}")
    # failure: run() closes the bubble (it may retry in software first)
    return subprocess.CompletedProcess(cmd, proc.returncode, "", stderr)


def run(m: MediaInfo, d: Decision, cfg: Config) -> Path:
    """Execute the decision; return the file Resolve should import."""
    if not d.needs_work:
        return m.path

    live = cfg.notify_progress and cfg.notify_enabled and m.duration > 0
    recipe, ext = build_recipe(d, m, cfg)
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    out = cache_path(m.path, recipe, ext, cfg)
    if out.exists() and out.stat().st_size > 0:
        # instant — the caller's completion notify is feedback enough
        log.info("cache hit: %s", out.name)
        os.utime(out)  # keep LRU pruning honest
        return out
    if live:
        notify_mod.work(str(m.path), f"Converting {m.path.name}", 0)

    tmp = out.with_name(".part-" + out.name)  # keeps ext so ffmpeg picks the muxer
    hw = _hwaccel_flags(cfg, m) if d.action == "transcode" else []
    base = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error"]

    for attempt_hw in ([hw, []] if hw else [[]]):
        # -xerror on the accelerated attempt only. When the GPU cannot decode
        # this codec, ffmpeg logs the failure per packet and walks the entire
        # file before giving up — 52s to fail on a 4K AV1 clip that software
        # encodes in 13s. Aborting on the first decode error makes the
        # fallback instant. Never applied to the software run, where a single
        # recoverable glitch should not sink an otherwise fine transcode.
        guard = ["-xerror"] if attempt_hw else []
        cmd = [*base, *guard, *attempt_hw, "-i", str(m.path), *recipe, str(tmp)]
        log.info("ffmpeg %s -> %s", d.action, out.name)
        log.debug("cmd: %s", " ".join(cmd))
        proc = _run_ffmpeg(cmd, m.path, m.duration, cfg)
        if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.rename(out)
            return out
        tmp.unlink(missing_ok=True)
        if attempt_hw:
            log.warning("hw-accelerated decode failed, retrying in software")
        else:
            if live:
                # the caller reports the failure; just drop the work bubble
                notify_mod.work_done(str(m.path))
            raise TranscodeError(
                f"ffmpeg failed on {m.path.name}: {proc.stderr.strip()[-400:]}")
    raise TranscodeError(f"ffmpeg failed on {m.path.name}")


def cache_status(cfg: Config) -> tuple[int, float]:
    files = list(cfg.cache_dir.glob("*")) if cfg.cache_dir.is_dir() else []
    files = [f for f in files if f.is_file()]
    return len(files), sum(f.stat().st_size for f in files) / 1e9


def prune(cfg: Config, clear: bool = False) -> int:
    """Delete oldest entries until under cache_max_gb (or everything)."""
    if not cfg.cache_dir.is_dir():
        return 0
    files = sorted((f for f in cfg.cache_dir.glob("*") if f.is_file()),
                   key=lambda f: f.stat().st_mtime)
    removed = 0
    if clear:
        for f in files:
            f.unlink(missing_ok=True)
            removed += 1
        return removed
    total = sum(f.stat().st_size for f in files)
    limit = cfg.cache_max_gb * 1e9
    for f in files:
        if total <= limit:
            break
        total -= f.stat().st_size
        f.unlink(missing_ok=True)
        removed += 1
    return removed
