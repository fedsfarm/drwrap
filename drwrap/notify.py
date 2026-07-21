"""Desktop notifications via notify-send, falling back to stderr.

Policy: drwrap is quiet when it works. A bubble is for something the user has
to know — a failure, or a job slow enough that silence would read as a hang.
Success is not news: clips appearing in the media pool is the feedback.

So the only transient channel is ONE bubble shared by every job in flight
(work/work_done). It stays hidden until the burst has run for SLOW_AFTER, and
never stacks: three clips converting is one line, not three bubbles.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
import zlib
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)
_APP = "drwrap"
_enabled = True

# Themed names like "video-x-generic" live in Adwaita/breeze/…, not in
# hicolor, so a notification daemon that only searches hicolor (quickshell,
# bare dunst under systemd, …) draws a broken-image placeholder. An absolute
# file path skips theme lookup entirely, so try those first.
_ICON_CANDIDATES = (
    "/opt/resolve/graphics/DV_Resolve.png",
    "/opt/resolve/graphics/DV_Resolve_2.png",
    "/usr/share/icons/hicolor/256x256/apps/davinci-resolve.png",
    "/usr/share/icons/hicolor/128x128/apps/davinci-resolve.png",
)


@lru_cache(maxsize=1)
def _icon() -> str:
    for p in _ICON_CANDIDATES:
        if Path(p).is_file():
            return p
    return "video-x-generic"


def configure(cfg) -> None:
    """Apply [notify] enabled from config (called once at startup)."""
    global _enabled
    _enabled = bool(getattr(cfg, "notify_enabled", True))


def notify(summary: str, body: str = "", urgency: str = "normal") -> None:
    if not _enabled:
        log.debug("notify (disabled): %s — %s", summary, body)
        return
    if shutil.which("notify-send"):
        try:
            subprocess.run(
                ["notify-send", "-a", _APP, "-u", urgency,
                 "-i", _icon(), summary, body],
                timeout=5, capture_output=True)
            return
        except Exception:
            pass
    log.info("NOTIFY: %s — %s", summary, body)


def _fallback_id(ident: str) -> str:
    """Stable numeric id for servers that accept ids they never handed out."""
    return str(zlib.crc32(ident.encode()) % 900_000 + 1)


# ident -> the id the notification server gave us for that clip's bubble.
# Made-up ids do not work everywhere: quickshell (and others that keep their
# own counter) treat an unknown replaces_id as "new notification", so every
# update stacked another bubble. Ask notify-send for the real id with -p and
# reuse that one.
_ids: dict[str, str] = {}
_ids_lock = threading.Lock()
_IDS_MAX = 256


def _remember(ident: str, nid: str) -> None:
    with _ids_lock:
        if len(_ids) >= _IDS_MAX:  # oldest first; these are per-file, short-lived
            for stale in list(_ids)[:_IDS_MAX // 2]:
                del _ids[stale]
        _ids[ident] = nid


def _post(ident: str, summary: str, body: str = "",
          percent: int | None = None, done: bool = False) -> None:
    """Update an in-place notification (keyed on ident). percent drives the
    server-side progress bar where the daemon supports the value hint (GNOME,
    dunst, mako); done auto-expires the bubble."""
    if not _enabled or not shutil.which("notify-send"):
        log.debug("progress: %s %s (%s%%)", summary, body, percent)
        return
    with _ids_lock:
        nid = _ids.get(ident)
    cmd = ["notify-send", "-a", _APP, "-i", _icon(), "-u", "low", "-p",
           "-r", nid or _fallback_id(ident)]
    if percent is not None:
        cmd += ["-h", f"int:value:{max(0, min(100, percent))}"]
    if done:
        cmd += ["-t", "4000"]
    try:
        res = subprocess.run([*cmd, summary, body], timeout=5,
                             capture_output=True, encoding="utf-8",
                             errors="replace")
    except Exception:
        return
    issued = (res.stdout or "").strip()
    if issued.isdigit():
        _remember(ident, issued)


# ------------------------------------------------------------- work bubble

_WORK = "drwrap:work"
SLOW_AFTER = 3.0      # stay silent until a burst has run this long
OUTCOME_GRACE = 30.0  # how long after a visible burst an outcome may speak

_work_lock = threading.Lock()
_work: dict[str, tuple[str, int | None]] = {}   # ident -> (label, percent)
_work_since = 0.0
_work_shown_at = 0.0


def _render(items: dict[str, tuple[str, int | None]]):
    """The whole burst as one summary/body/percent."""
    label, pct = next(iter(items.values()))
    if len(items) == 1:
        return label, (f"{pct}%" if pct is not None else ""), pct
    live = [p for _, p in items.values() if p is not None]
    avg = int(sum(live) / len(live)) if live else None
    return (f"Converting {len(items)} clips",
            f"{label} {pct}%" if pct is not None else label, avg)


def work(ident: str, label: str, percent: int | None = None) -> None:
    """Report a unit of ongoing work. Silent until the burst has been running
    long enough that saying nothing would look like a hang."""
    now = time.monotonic()
    with _work_lock:
        global _work_since, _work_shown_at
        if not _work:
            _work_since = now
        _work[ident] = (label, percent)
        if not _work_shown_at and now - _work_since < SLOW_AFTER:
            return
        _work_shown_at = now
        rendered = _render(_work)
    _post(_WORK, *rendered)


def work_done(ident: str, final: str | None = None) -> None:
    """Retire a unit of work. Redraws the bubble while others are still
    running, closes it when the last one leaves, says nothing if it was never
    on screen."""
    now = time.monotonic()
    with _work_lock:
        _work.pop(ident, None)
        visible = now - _work_shown_at < OUTCOME_GRACE if _work_shown_at else False
        if not visible:
            if not _work:
                _reset_work()
            return
        rendered = _render(_work) if _work else (final or "Done", "", 100)
        last = not _work
    _post(_WORK, *rendered, done=last)


def outcome(summary: str, body: str = "") -> None:
    """Report how a job ended — but only to a user who was already watching a
    bubble. A conversion nobody noticed does not get a victory lap."""
    with _work_lock:
        if _work or not _work_shown_at:
            return
        if time.monotonic() - _work_shown_at >= OUTCOME_GRACE:
            _reset_work()
            return
        _reset_work()
    _post(_WORK, summary, body, done=True)


def _reset_work() -> None:
    """Caller holds _work_lock."""
    global _work_shown_at, _work_since
    _work_shown_at = 0.0
    _work_since = 0.0
