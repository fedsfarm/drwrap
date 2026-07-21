"""Auto-import into Resolve's media pool via the scripting API.

External scripting is Studio-only (Preferences > System > General >
External scripting using = Local). On Free, or with scripting disabled,
connect() returns None and callers fall back to the ready-folder path.

The API is silent on failure (returns None/False with no message), so every
call is checked and retried once — first calls in a fresh session are flaky.
"""
from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
import time
from pathlib import Path

from .config import Config

log = logging.getLogger(__name__)
_dvr_module = None
# One Resolve handle per thread: scriptapp() is the slow part (fresh socket
# handshake, retries), so long-lived processes (daemon) reuse the handle.
# Thread-local because fusionscript handles aren't documented thread-safe and
# the ingest queue and pool watcher call in from different threads.
_tls = threading.local()


def _load_module(cfg: Config):
    global _dvr_module
    if _dvr_module is not None:
        return _dvr_module
    os.environ.setdefault("RESOLVE_SCRIPT_API", str(cfg.api_dir))
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", str(cfg.lib_path))
    modules = str(cfg.api_dir / "Modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)
    try:
        _dvr_module = importlib.import_module("DaVinciResolveScript")
    except ImportError as e:
        log.debug("DaVinciResolveScript unavailable: %s", e)
        _dvr_module = None
    return _dvr_module


def connect(cfg: Config, retries: int = 3, delay: float = 1.0):
    """Return a live Resolve handle, or None (Free edition / not running /
    external scripting disabled). Reuses this thread's cached handle when it
    still answers; a dead one (Resolve restarted) reconnects transparently."""
    cached = getattr(_tls, "resolve", None)
    if cached is not None:
        try:
            cached.GetProductName()
            return cached
        except Exception:
            _tls.resolve = None
    dvr = _load_module(cfg)
    if dvr is None:
        return None
    for attempt in range(retries):
        try:
            resolve = dvr.scriptapp("Resolve")
        except Exception as e:
            log.debug("scriptapp raised: %s", e)
            resolve = None
        if resolve is not None:
            _tls.resolve = resolve
            return resolve
        time.sleep(delay * (attempt + 1))
    return None


def detect_studio(cfg: Config) -> bool:
    """Best-effort edition detection. A reachable scripting API implies Studio
    with external scripting enabled. Pin [edition] studio in config to skip."""
    forced = cfg.studio_forced
    if forced is not None:
        return forced
    resolve = connect(cfg, retries=1)
    if resolve is None:
        return False
    try:
        return "studio" in (resolve.GetProductName() or "").lower()
    except Exception:
        return True  # reachable API but odd reply — still usable for import


def _find_or_create_bin(media_pool, name: str):
    root = media_pool.GetRootFolder()
    if not name:
        return root
    for sub in root.GetSubFolderList() or []:
        if sub.GetName() == name:
            return sub
    return media_pool.AddSubFolder(root, name) or root


def _tc_to_frames(tc: str, fps: float) -> int:
    """Absolute frame number for a Resolve timecode string. Drop-frame
    timecodes use ';' separators and skip 2 (or 4 at 59.94) frame numbers per
    minute except every tenth minute."""
    drop = ";" in tc
    hh, mm, ss, ff = (int(x) for x in tc.replace(";", ":").split(":"))
    nominal = round(fps)
    total = (hh * 3600 + mm * 60 + ss) * nominal + ff
    if drop:
        skipped = 2 * round(nominal / 30)
        minutes = hh * 60 + mm
        total -= skipped * (minutes - minutes // 10)
    return total


def _clip_timeline_frames(item, tl_fps: float) -> int:
    """How many timeline frames the clip will occupy (its own rate conformed
    to the timeline rate). Unknown/unsettled properties assume one second —
    only used to pick a free track, not to trim anything."""
    try:
        frames = int(float(item.GetClipProperty("Frames") or 0))
        clip_fps = float(item.GetClipProperty("FPS") or 0)
    except (TypeError, ValueError):
        frames, clip_fps = 0, 0.0
    if frames > 0 and clip_fps > 0:
        return max(1, round(frames * tl_fps / clip_fps))
    return max(1, round(tl_fps))


def _free_video_track(tl, start: int, end: int) -> int | None:
    """1-based index of the lowest video track with nothing in [start, end),
    or None when every track is occupied there."""
    for idx in range(1, int(tl.GetTrackCount("video")) + 1):
        items = tl.GetItemListInTrack("video", idx) or []
        if not any(it.GetStart() < end and it.GetEnd() > start for it in items):
            return idx
    return None


def _place_at_playhead(tl, media_pool, items) -> bool:
    """Lay the clips down back-to-back starting at the playhead, on the first
    video track that is free across the whole span (adding a track when none
    is). False on any API refusal so the caller can fall back to appending."""
    try:
        fps = float(tl.GetSetting("timelineFrameRate"))
        rec = _tc_to_frames(tl.GetCurrentTimecode() or "", fps)
    except (TypeError, ValueError) as e:
        log.debug("playhead position unavailable: %s", e)
        return False
    lengths = [_clip_timeline_frames(it, fps) for it in items]
    track = _free_video_track(tl, rec, rec + sum(lengths))
    if track is None:
        if not tl.AddTrack("video"):
            log.debug("AddTrack refused — cannot make a free video track")
            return False
        track = int(tl.GetTrackCount("video"))
    infos, cursor = [], rec
    for item, length in zip(items, lengths, strict=True):
        infos.append({"mediaPoolItem": item, "trackIndex": track,
                      "recordFrame": cursor})
        cursor += length
    if not media_pool.AppendToTimeline(infos):
        log.debug("AppendToTimeline refused clipInfo placement")
        return False
    log.info("placed %d clip(s) at playhead on V%d of '%s'",
             len(items), track, tl.GetName())
    return True


def _append_to_timeline(project, media_pool, items, placement: str) -> bool:
    """Put imported clips on the current timeline. Leaves them in the pool
    (and returns False) if no timeline is open — nowhere to drop them."""
    tl = project.GetCurrentTimeline()
    if tl is None:
        log.warning("no timeline open — clips left in bin, not on timeline")
        return False
    if placement == "playhead":
        if _place_at_playhead(tl, media_pool, items):
            return True
        log.info("playhead placement fell through — appending to timeline end")
    if not media_pool.AppendToTimeline(items):
        log.warning("AppendToTimeline refused %d clip(s)", len(items))
        return False
    log.info("appended %d clip(s) to timeline '%s'", len(items), tl.GetName())
    return True


def import_paths(cfg: Config, paths: list[Path]) -> bool:
    """Import files into the configured bin. True on success. If
    cfg.import_to_timeline, also append them to the current timeline."""
    resolve = connect(cfg)
    if resolve is None:
        return False
    try:
        pm = resolve.GetProjectManager()
        project = pm and pm.GetCurrentProject()
        media_pool = project and project.GetMediaPool()
        if not media_pool:
            log.warning("no open project — cannot import")
            return False
        target = _find_or_create_bin(media_pool, cfg.import_bin)
        media_pool.SetCurrentFolder(target)
        str_paths = [str(p) for p in paths]
        items = media_pool.ImportMedia(str_paths)
        if not items:
            time.sleep(1.5)  # first call in a fresh session sometimes whiffs
            items = media_pool.ImportMedia(str_paths)
        if not items:
            log.warning("ImportMedia returned nothing for %d file(s)", len(paths))
            return False
        log.info("imported %d clip(s) into bin '%s'", len(items), cfg.import_bin)
        if cfg.import_to_timeline:
            _append_to_timeline(project, media_pool, items, cfg.import_placement)
        return True
    except Exception as e:
        log.warning("Resolve import failed: %s", e)
        return False
