"""Remux-vs-transcode decision tree for Resolve on Linux.

Codec matrix source: Blackmagic "Supported Formats and Codecs" 18.5, the
"Rocky Linux 8.6 (CUDA)" section, spot-checked against Resolve 21. Support
there is a (container, codec) pair, not a flat codec list, and the difference
is not academic:

  - ProRes, DNxHR/DNxHD, FFV1: decode on Free and Studio.
  - H.264/H.265: decode Studio-only (Nvidia GPU). Free has no long-GOP decode.
  - VP9 and AV1: both editions, but Nvidia GPU decode — and AV1 needs Ampere
    or later, so the codec name alone does not settle it. See caps.py.
  - Matroska carries only H.264, H.265 and VP9 (plus ProRes and FFV1, which
    list mkv themselves). A .mkv holding anything else needs a rewrap even
    when the codec decodes fine elsewhere.
  - AAC audio: unsupported on Linux in BOTH editions -> always convert to PCM.
  - OPUS decodes in mov and mp4 ONLY. Opus in a .mkv is the single most
    common reason a downloaded file imports silent; rewrapping fixes it
    without touching the audio.
  - PCM/MP3/FLAC/AC3: fine. Everything else (vorbis...) -> PCM.
  - HEIC/HEIF/AVIF/JXL stills: unreliable/unsupported -> convert to PNG.
  - VFR: bake to CFR at ingest (top cause of audio drift / import failures).
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from . import caps as caps_mod
from .probe import MediaInfo

# Decode on Free and Studio (ffprobe reports DNxHR as "dnxhd").
SAFE_VIDEO = {"prores", "dnxhd", "ffv1"}
# Studio-only: long-GOP, decoded via the Nvidia GPU (NVDEC) with limits below.
STUDIO_VIDEO = {"h264", "hevc"}
# Nvidia GPU decode, not edition-gated. OFF by default ([transcode]
# gpu_codecs): Blackmagic's table lists VP9 decode for mov only, yet no MOV
# muxer will carry VP9 — so the documented combination cannot be produced,
# and passing these through unverified risks a black clip where the old
# behaviour merely wasted time. Opt in once a render test confirms playback.
GPU_VIDEO = {"vp9", "av1"}

SAFE_AUDIO = {"mp3", "flac", "ac3"}          # plus any pcm_* below
OPUS_CONTAINERS = {".mov", ".mp4", ".m4v"}   # the only ones that decode opus
BAD_IMAGE_EXTS = {".heic", ".heif", ".avif", ".jxl", ".webp", ".gif"}
# Containers Resolve reads for a limited codec set only.
LIMITED_CONTAINERS = {".mkv", ".webm"}
MKV_VIDEO = {"h264", "hevc", "vp9", "prores", "ffv1"}

STANDARD_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25),
                  Fraction(30000, 1001), Fraction(30), Fraction(50),
                  Fraction(60000, 1001), Fraction(60), Fraction(120)]


@dataclass
class Decision:
    # passthrough | remux | transcode | audio_convert | image_convert
    action: str
    reason: str
    target_fps: Fraction | None = None      # set for transcode
    ten_bit: bool = False
    # remux only: the audio already decodes in the target wrapper, so copy it
    # instead of spending a PCM conversion (and the disk it costs).
    copy_audio: bool = False

    @property
    def needs_work(self) -> bool:
        return self.action != "passthrough"


def _audio_safe(codec: str, ext: str = "") -> bool:
    if codec.startswith("pcm_") or codec in SAFE_AUDIO:
        return True
    # Opus decodes, but only out of mov/mp4. Elsewhere it is a rewrap away
    # from working rather than a re-encode away.
    return codec == "opus" and ext in OPUS_CONTAINERS


def _container_ok(m: MediaInfo) -> bool:
    if m.ext not in LIMITED_CONTAINERS:
        return True
    return m.ext == ".mkv" and m.vcodec in MKV_VIDEO


def _video_decodes(m: MediaInfo, studio: bool, caps,
                   gpu_codecs: bool = False) -> bool:
    """Can Resolve decode this video essence as it stands?"""
    if m.vcodec in SAFE_VIDEO:
        return True
    if m.vcodec in STUDIO_VIDEO:
        if not studio:
            return False
    elif m.vcodec in GPU_VIDEO:
        if not gpu_codecs:
            return False
    else:
        return False

    if caps is not None:
        # Resolve told us exactly what this GPU decodes — believe it.
        return caps_mod.decodes(caps, m.vcodec, m.pix_fmt, m.bit_depth,
                                m.width, m.height)

    # No capability log: keep the conservative built-in assumptions. VP9 and
    # AV1 stay unproven here and get transcoded, exactly as before.
    if m.vcodec in GPU_VIDEO:
        return False
    # Nvidia NVDEC limits: no 10-bit H.264; no 4:2:2/4:4:4 HEVC.
    chroma_ok = not (m.pix_fmt and ("422" in m.pix_fmt or "444" in m.pix_fmt))
    if m.vcodec == "h264":
        return m.bit_depth == 8 and chroma_ok
    return m.bit_depth <= 10 and chroma_ok      # hevc: main/main10 4:2:0


def nearest_standard_rate(fps: Fraction | None) -> Fraction:
    if fps is None or fps <= 0:
        return Fraction(30000, 1001)
    return min(STANDARD_RATES, key=lambda r: abs(float(r) - float(fps)))


def decide(m: MediaInfo, studio: bool, caps=None,
           gpu_codecs: bool = False) -> Decision:
    """Pick the cheapest action that makes `m` importable.

    `caps` is Resolve's own NVDEC table (see caps.py); None means "read it
    from the log", and an unreadable log falls back to the built-in matrix.
    `gpu_codecs` opts VP9/AV1 into passthrough when the table proves this GPU
    decodes them.
    """
    if caps is None:
        caps = caps_mod.cached()

    if m.kind == "image":
        if m.ext in BAD_IMAGE_EXTS:
            return Decision("image_convert",
                            f"{m.ext} does not decode reliably in Resolve/Linux")
        return Decision("passthrough", "still format decodes natively")

    if m.kind == "audio":
        if all(_audio_safe(a, m.ext) for a in m.acodecs) and m.acodecs:
            return Decision("passthrough", "audio codec decodes natively")
        return Decision("audio_convert",
                        f"audio codec {'/'.join(m.acodecs) or 'unknown'} "
                        "unsupported (AAC has no Linux decode)")

    if m.kind != "video":
        return Decision("passthrough", "unknown kind — let Resolve try")

    # vacuously true if silent
    audio_ok = all(_audio_safe(a, m.ext) for a in m.acodecs)
    rate = nearest_standard_rate(m.avg_fps or m.r_fps)
    ten_bit = m.bit_depth >= 10

    if m.vfr:
        return Decision("transcode", "variable frame rate — baking to CFR",
                        target_fps=rate, ten_bit=ten_bit)

    video_ok = _video_decodes(m, studio, caps, gpu_codecs)
    container_ok = _container_ok(m)

    if video_ok and audio_ok and container_ok:
        return Decision("passthrough", "video and audio decode natively")
    if video_ok:
        # Everything decodes; only the wrapper (or the audio) is wrong, so
        # the essence can be copied byte-for-byte instead of re-encoded.
        copy_audio = audio_ok or _audio_copyable(m)
        if audio_ok:
            why = f"{m.ext} cannot carry {m.vcodec} — rewrapping (stream copy)"
        elif copy_audio:
            why = (f"video ok, audio {'/'.join(m.acodecs)} decodes once "
                   "rewrapped — stream copy, no re-encode")
        else:
            why = (f"video ok, audio {'/'.join(m.acodecs)} -> PCM "
                   "(stream-copy video)")
        return Decision("remux", why, copy_audio=copy_audio)
    return Decision("transcode",
                    f"video codec {m.vcodec} not decodable on this edition",
                    target_fps=rate, ten_bit=ten_bit)


def _audio_copyable(m: MediaInfo) -> bool:
    """True when the audio only needs a different wrapper, not a re-encode."""
    return bool(m.acodecs) and all(
        a.startswith("pcm_") or a in SAFE_AUDIO or a == "opus"
        for a in m.acodecs)
