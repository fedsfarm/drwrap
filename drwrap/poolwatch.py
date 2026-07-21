"""Media-pool watcher: fix codec-broken clips AFTER they land in Resolve.

DnD interception can be bypassed (compositor DnD quirks, Media Storage
browsing, File > Import). This watcher closes the gap from the other side:
poll the current project's media pool, and when a clip appears whose source
needs work (AAC audio, unsupported video), remux/transcode it and swap the
file under the clip with MediaPoolItem.ReplaceClip() — timeline items follow
automatically. The user's "broken" native drop heals in place a few seconds
later.

Requires Studio external scripting (same as auto-import); inert on Free.
Replacement files go to the ready folder, not the prunable cache, because the
project references them permanently.

ReplaceClip() returning True does not mean the swap stuck: Resolve silently
reverts replaces done while the clip is still conforming, and reports success
for those too. The only trustworthy signal is the pool itself — a heal counts
as done when the original file stops showing up in a scan. Until then the fix
stays in flight and is retried on a backoff instead of every scan.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from pathlib import Path

from . import decide as decide_mod
from . import importer, probe, transcode
from . import notify as notify_mod
from .config import Config
from .notify import notify

log = logging.getLogger(__name__)

RETRY_BASE = 5.0     # first re-replace after a revert
RETRY_MAX = 60.0     # backoff ceiling
FIX_BUDGET = 300.0   # total time to make one clip stick before writing it off
SETTLE = 15.0        # original path absent this long => the swap held


class _Fix:
    """One in-flight heal: the replacement file plus its retry/verify state."""
    __slots__ = ("out", "started", "attempts", "delay", "next_at",
                 "clean_since", "pass_id")

    def __init__(self, out: Path, now: float):
        self.out = out
        self.started = now
        self.attempts = 0
        self.delay = RETRY_BASE
        self.next_at = 0.0
        self.clean_since = 0.0   # first scan that no longer saw the original
        self.pass_id = -1        # scan that last spent a backoff step


class PoolWatcher:
    # How long a clip may present with an empty "Audio Codec" before we
    # accept it really has no audio. Resolve populates clip properties
    # asynchronously after import — with a multi-file drop a fresh clip can
    # read as empty for many seconds, and marking it checked on that first
    # sight would ignore it forever.
    PROPERTY_GRACE = 120.0

    def __init__(self, cfg: Config, interval: float | None = None):
        self.cfg = cfg
        self.interval = interval if interval is not None else cfg.poolwatch_interval
        self._stop = threading.Event()
        self._checked: set[str] = set()     # clip ids seen (good or fixed)
        self._failed: set[str] = set()      # don't retry-storm broken files
        self._pending: dict[str, float] = {} # src path -> first empty-props sight
        self._fixing: dict[str, _Fix] = {}  # src path -> heal in flight
        self._gave_up: set[str] = set()     # src paths Resolve kept reverting
        self._sniffed: dict[str, bool | None] = {}  # src path -> ffprobe verdict
        self._pass = 0                      # scan counter (backoff bookkeeping)
        self._resolve = None

    def start(self):
        threading.Thread(target=self._run, daemon=True,
                         name="poolwatch").start()

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------------

    def _connect(self):
        if self._resolve is None:
            self._resolve = importer.connect(self.cfg, retries=1)
            if self._resolve is not None:
                log.info("pool watcher connected to Resolve")
        return self._resolve

    def _run(self):
        announced = False
        while not self._stop.is_set():
            try:
                if self._connect() is None:
                    if not announced:
                        log.info("pool watcher idle: scripting API not "
                                 "reachable (Free edition or Resolve down)")
                        announced = True
                    self._stop.wait(10)
                    continue
                announced = False
                self._scan()
            except Exception as e:
                log.debug("pool watcher pass failed (%s) — reconnecting", e)
                self._resolve = None
            self._stop.wait(self.interval)

    def _scan(self):
        pm = self._resolve.GetProjectManager()
        project = pm and pm.GetCurrentProject()
        media_pool = project and project.GetMediaPool()
        if not media_pool:
            return
        self._pass += 1
        seen: set[str] = set()   # source files still present unfixed this pass
        for clip in self._walk(media_pool.GetRootFolder()):
            if self._stop.is_set():
                return
            # One misbehaving clip must not abort the pass — the clips after
            # it would never get scanned. Connection loss still surfaces via
            # the folder-level calls above on the next pass.
            try:
                self._check_clip(clip, seen)
            except Exception as e:
                log.debug("pool watcher: clip check failed (%s) — skipping", e)
        self._settle(seen)

    def _settle(self, seen: set[str]):
        """Confirm in-flight heals against what the pass actually saw. The
        original file gone for SETTLE seconds is the real proof a replace took
        — ReplaceClip's return value is not."""
        now = time.monotonic()
        for path_s, fix in list(self._fixing.items()):
            if path_s in seen:
                fix.clean_since = 0.0    # reverted (or a duplicate item)
                continue
            if not fix.clean_since:
                fix.clean_since = now
                continue
            if now - fix.clean_since < SETTLE:
                continue
            self._fixing.pop(path_s, None)
            name = Path(path_s).name
            log.info("pool watcher: %s healed (%d replace%s)", name,
                     fix.attempts, "" if fix.attempts == 1 else "s")
            # Only lands if a conversion bubble was actually on screen — a
            # heal the user never noticed stays unannounced.
            notify_mod.outcome("Clip fixed in place",
                               f"{name} — audio now PCM")

    def _walk(self, folder):
        yield from folder.GetClipList() or []
        for sub in folder.GetSubFolderList() or []:
            yield from self._walk(sub)

    def _clip_id(self, clip, props) -> str:
        try:
            mid = clip.GetMediaId()
            if mid:
                return mid
        except Exception:
            pass
        return f"{props.get('File Path')}|{props.get('Clip Name')}"

    def _check_clip(self, clip, seen: set[str] | None = None):
        props = clip.GetClipProperty()
        if not isinstance(props, dict):
            return
        path_s = props.get("File Path") or ""
        cid = self._clip_id(clip, props)
        if not path_s or cid in self._failed or path_s in self._gave_up:
            return
        path = Path(path_s)
        # our own outputs / already-fixed media: nothing to do
        if (self.cfg.ready_folder in path.parents
                or self.cfg.cache_dir in path.parents):
            self._checked.add(cid)
            return
        # A clip id is only worth remembering while no fix is in flight for
        # its source: a reverted replace re-presents the item under a FRESH
        # id, so an id-keyed skip would let it slip through unhealed.
        fix = self._fixing.get(path_s)
        if fix is None and cid in self._checked:
            return
        if not path.exists():
            log.info("pool watcher: %s source missing (%s) — cannot fix",
                     props.get("Clip Name"), path)
            self._checked.add(cid)
            return

        audio = (props.get("Audio Codec") or "").upper()
        if fix is None and not self._needs_fix(cid, path, props, audio):
            return
        # Still pointing at the original file: broken, or broken again.
        if seen is not None:
            seen.add(path_s)
        self._attempt(clip, cid, path, props, audio)

    def _needs_fix(self, cid: str, path: Path, props: dict, audio: str) -> bool:
        path_s = str(path)
        if audio:
            self._pending.pop(path_s, None)
            # Cheap property check covers the common silent-clip case; full
            # ffprobe only when audio already looks suspect.
            if "AAC" not in audio:
                self._checked.add(cid)
                return False
            return True
        # Empty means "not populated yet" at least as often as "no audio".
        # Stills are audio-less by nature; settle those immediately. For the
        # rest, don't sit out the lag: ffprobe the source file — the ground
        # truth the properties will eventually mirror, available right now.
        if (props.get("Type") or "") == "Still":
            self._checked.add(cid)
            return False
        bad = self._sniff(path)
        if bad is None:
            # unreadable file — wait for the properties after all
            first = self._pending.setdefault(path_s, time.monotonic())
            if time.monotonic() - first < self.PROPERTY_GRACE:
                return False
            self._pending.pop(path_s, None)
            self._checked.add(cid)
            return False
        self._pending.pop(path_s, None)
        if not bad:
            self._checked.add(cid)
            return False
        return True

    def _attempt(self, clip, cid: str, path: Path, props: dict, audio: str):
        """Swap the file under one broken clip. Never trusts the result: the
        fix stays in flight until _settle sees the original file gone."""
        path_s = str(path)
        now = time.monotonic()
        fix = self._fixing.get(path_s)
        if fix is None:
            log.info("pool watcher: %s has %s audio — fixing in place",
                     props.get("Clip Name"), audio or "AAC (probed)")
            # no bubble here: transcode.run posts its own the moment real
            # work starts; a cache hit needs only the completion toast
            try:
                out = self._make_replacement(path)
            except Exception as e:
                log.warning("pool watcher: could not fix %s: %s", path.name, e)
                self._failed.add(cid)
                notify("Codec fix failed", f"{path.name}: {e}",
                       urgency="critical")
                return
            fix = _Fix(out, now)
            self._fixing[path_s] = fix
        elif fix.pass_id == self._pass:
            pass            # already swapping this scan — a duplicate pool
                            # item for the same file needs the swap too
        elif now < fix.next_at:
            return          # backing off; don't fight Resolve every scan
        elif now - fix.started > FIX_BUDGET:
            # Resolve keeps taking the replace back (clip locked, endless
            # conform, …) — stop cycling and tell the user.
            self._fixing.pop(path_s, None)
            self._gave_up.add(path_s)
            log.warning("pool watcher: %s reverted %d replace(s) in %.0fs — "
                        "giving up", path.name, fix.attempts,
                        now - fix.started)
            notify(f"{path.name} needs a re-import",
                   "Resolve keeps undoing the audio fix — re-import the clip "
                   "or restart Resolve", urgency="critical")
            return

        fix.clean_since = 0.0
        ok = clip.ReplaceClip(str(fix.out))
        if fix.pass_id != self._pass:
            # One backoff step per scan even when several pool items point at
            # the same source file — a drop-to-timeline conform can spawn a
            # second item for it, and both need the swap.
            fix.pass_id = self._pass
            fix.attempts += 1
            fix.next_at = now + fix.delay
            fix.delay = min(fix.delay * 2, RETRY_MAX)
        if ok:
            log.info("pool watcher: replaced %s -> %s (attempt %d, verifying)",
                     path.name, fix.out.name, fix.attempts)
        else:
            # Resolve refuses ReplaceClip outright while the clip is still
            # being conformed after import.
            log.info("pool watcher: ReplaceClip refused for %s — retrying",
                     path.name)
        # No bubble for retries: fighting Resolve's conform is drwrap's
        # problem, not the user's. If it never sticks, the budget path above
        # says so once.

    def _sniff(self, path: Path) -> bool | None:
        """ffprobe ground truth for a clip whose Resolve properties haven't
        settled: True = audio needs fixing, False = clip is fine, None =
        unprobeable (fall back to waiting for the properties)."""
        path_s = str(path)
        if path_s in self._sniffed:
            return self._sniffed[path_s]
        try:
            info = probe.probe(path)
        except Exception:
            result = None
        else:
            result = any(not decide_mod._audio_safe(a) for a in info.acodecs)
        self._sniffed[path_s] = result
        return result

    def _make_replacement(self, src: Path) -> Path:
        """Remux/transcode src; return a persistent file for ReplaceClip."""
        info = probe.probe(src)
        # watcher only runs when scripting works => Studio
        decision = decide_mod.decide(info, studio=True,
                                     gpu_codecs=self.cfg.gpu_codecs)
        if not decision.needs_work:
            # Resolve flagged AAC but ffprobe disagrees; trust Resolve and
            # force a remux so the audio is definitely PCM.
            decision = decide_mod.Decision("remux", "forced PCM remux")
        cached = transcode.run(info, decision, self.cfg)

        self.cfg.ready_folder.mkdir(parents=True, exist_ok=True)
        pretty = self.cfg.ready_folder / f"{src.stem}.pcm{cached.suffix}"
        if pretty.exists() and pretty.stat().st_size != cached.stat().st_size:
            pretty = self.cfg.ready_folder / cached.name   # name collision
        if not pretty.exists():
            try:
                pretty.hardlink_to(cached)
            except OSError:
                shutil.copy2(cached, pretty)
        return pretty
