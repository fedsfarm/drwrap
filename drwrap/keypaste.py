"""Native-feeling Ctrl+V: passively grab Ctrl+V on Resolve's X window and, when
the OS clipboard holds file(s), import them; otherwise replay the key so
Resolve's own paste keeps working.

Why this is safe where the XDND overlay isn't: it creates NO window, so there
is nothing to render as a black rectangle — it runs fine on Hyprland.

Mechanics: a Sync passive grab freezes the keyboard on Ctrl+V until we call
XAllowEvents. If a file is on the clipboard we consume the key (AsyncKeyboard)
and ingest; otherwise we ReplayKeyboard, which re-delivers the untouched press
to Resolve — no synthetic event (Qt ignores those). The grab is scoped to
Resolve's top-level window, so every other app's Ctrl+V is untouched.

That freeze is server-wide, not app-wide: between the press and AllowEvents
NO application receives keyboard input. So the press path does no work that
can block — the clipboard answer is prepared by a background thread (reading
it spawns wl-paste/xclip and can stall for seconds on an unresponsive
clipboard owner) and the handler only looks it up, under a try/finally that
thaws the keyboard on every exit path.
"""
from __future__ import annotations

import logging
import select
import threading
import time
from pathlib import Path

from Xlib import XK, X, display, error
from Xlib.ext import xfixes

from .clipboard import read_uris

log = logging.getLogger(__name__)

TICK = 1.0
# Swallow Ctrl+V repeats within this window: key autorepeat (and accidental
# double-taps) would otherwise paste the same file many times.
REPEAT_GUARD = 0.6
# Longest a key press may wait for an in-flight clipboard refresh. The
# keyboard is frozen for that whole time, so it buys correctness for a
# copy-then-immediately-paste at a cost the user cannot feel.
CLIP_WAIT = 0.15
# CapsLock (Lock) and NumLock (Mod2) must be OR'd into the grab so Ctrl+V fires
# regardless of their state.
_LOCKS = (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask)


class KeyPaste:
    def __init__(self, on_paste, resolve_class: str = "resolve",
                 key: str = "v"):
        self.on_paste = on_paste
        self.resolve_class = resolve_class.lower()
        self.key = key or "v"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.d = None
        self.root = None
        self.resolve_win = None
        self.keycode = None
        self._have_xfixes = False
        self._last_fire = 0.0
        # clipboard verdict, kept current off the event loop
        self._clip_lock = threading.Lock()
        self._clip_paths: list[Path] = []
        self._clip_dirty = threading.Event()
        self._clip_fresh = threading.Event()

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="keypaste")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._clip_dirty.set()   # wake the refresher so it can exit

    # ------------------------------------------------------------- setup

    def _connect(self) -> bool:
        try:
            self.d = display.Display()
        except Exception as e:
            log.warning("Ctrl+V paste disabled: cannot open X display (%s)", e)
            return False
        self.root = self.d.screen().root
        keysym = XK.string_to_keysym(self.key)
        self.keycode = self.d.keysym_to_keycode(keysym) if keysym else 0
        if not self.keycode:
            log.warning("Ctrl+%s paste disabled: no keycode for '%s'",
                        self.key.upper(), self.key)
            return False
        self.d.set_error_handler(lambda *_: None)
        # Clipboard owner changes are the only thing that can change the
        # verdict, so they drive the refresh — nothing polls, nothing spawns
        # a subprocess while idle.
        self._have_xfixes = False
        if self.d.has_extension("XFIXES"):
            try:
                self.d.xfixes_query_version()
                self.d.xfixes_select_selection_input(
                    self.root, self.d.intern_atom("CLIPBOARD"),
                    xfixes.XFixesSetSelectionOwnerNotifyMask)
                self._have_xfixes = True
            except Exception as e:
                log.debug("clipboard owner notifications unavailable: %s", e)
        if not self._have_xfixes:
            log.info("no XFIXES clipboard notifications — polling the "
                     "clipboard every %.0fs instead", TICK)
        return True

    def _find_resolve(self):
        """Largest viewable top-level whose WM_CLASS contains 'resolve'."""
        best, best_area = None, 0
        try:
            stack = list(self.root.query_tree().children)
        except error.XError:
            return None
        budget = 400
        while stack and budget:
            budget -= 1
            w = stack.pop()
            try:
                cls = w.get_wm_class()
                if cls and self.resolve_class in (c.lower() for c in cls):
                    if w.get_attributes().map_state == X.IsViewable:
                        g = w.get_geometry()
                        if g.width * g.height > best_area:
                            best, best_area = w, g.width * g.height
                    continue
                if cls is None:
                    stack.extend(w.query_tree().children)
            except error.XError:
                continue
        return best

    def _grab(self, win):
        # owner_events=False so the grabbed Ctrl+V is delivered to US (the
        # grabbing client) and consumed, never to Resolve. We deliberately do
        # NOT select KeyPressMask on Resolve's window: that would hand us a
        # copy of EVERY keystroke Resolve receives (key events are not
        # exclusive), and any of them would fire a paste.
        for m in _LOCKS:
            try:
                win.grab_key(self.keycode, X.ControlMask | m, False,
                             X.GrabModeAsync, X.GrabModeSync)
            except error.XError as e:
                log.debug("grab_key failed (mod 0x%x): %s", m, e)
        self.d.flush()

    def _ungrab(self, win):
        if win is None:
            return
        for m in _LOCKS:
            try:
                win.ungrab_key(self.keycode, X.ControlMask | m)
            except error.XError:
                pass
        self.d.flush()

    def _rebind(self):
        """(Re)establish the grab if Resolve's window appeared or changed.
        Resolve raises transient top-levels (splash, dialogs) that win the
        largest-window vote for a moment, so the old grab is dropped first —
        otherwise grabs pile up on windows nobody types into."""
        new = self._find_resolve()
        if new is None:
            self.resolve_win = None
            return
        if self.resolve_win is None or new.id != self.resolve_win.id:
            self._ungrab(self.resolve_win)
            self.resolve_win = new
            self._grab(new)
            self._clip_dirty.set()
            log.info("Ctrl+V paste armed on Resolve window 0x%x", new.id)

    # ------------------------------------------------------------- events

    def _thaw(self, when, mode=X.ReplayKeyboard):
        """Release the server-wide keyboard freeze the Sync grab started.
        Every exit path out of a key press must reach this: a missed
        AllowEvents leaves EVERY application without keyboard input until
        this process dies."""
        try:
            self.d.allow_events(mode, when)
            self.d.flush()
            return True
        except Exception:
            log.exception("AllowEvents failed — forcing the keyboard thawed")
            try:
                self.d.allow_events(X.AsyncKeyboard, X.CurrentTime)
                self.d.flush()
            except Exception:
                pass
            return False

    def _clipboard_files(self) -> list[Path]:
        """The last known clipboard verdict. Waits briefly for a refresh that
        is already in flight (copy, then paste right away), never for one it
        would have to start itself."""
        if self._clip_dirty.is_set() or not self._clip_fresh.is_set():
            self._clip_fresh.wait(CLIP_WAIT)
        with self._clip_lock:
            return list(self._clip_paths)

    def _refresh_clipboard(self):
        """Read the clipboard off the event loop. Blocking here is harmless;
        blocking in _on_keypress is not."""
        while not self._stop.is_set():
            if not self._clip_dirty.wait(TICK):
                continue
            self._clip_dirty.clear()
            if self._stop.is_set():
                return
            try:
                paths = read_uris()
            except Exception as e:
                log.debug("clipboard read failed: %s", e)
                paths = []
            with self._clip_lock:
                self._clip_paths = paths
            self._clip_fresh.set()

    def _on_keypress(self, ev):
        # The keyboard is frozen for the whole X server from here until
        # _thaw. Nothing in this path may block on a subprocess, a socket, or
        # a lock held elsewhere.
        thawed = False
        try:
            # Defensive: only Ctrl+V. With owner_events=False + no
            # KeyPressMask selection we should only ever see the grabbed key,
            # but never paste on anything else.
            if ev.detail != self.keycode or not (ev.state & X.ControlMask):
                return
            paths = self._clipboard_files()
            if not paths:
                return          # no file copied: Resolve gets its own Ctrl+V
            # Consume: Resolve never sees this Ctrl+V.
            thawed = self._thaw(ev.time, X.AsyncKeyboard)
            now = time.monotonic()
            if now - self._last_fire < REPEAT_GUARD:
                return  # autorepeat / double-tap — one press, one paste
            self._last_fire = now
            log.info("Ctrl+V: ingesting %d clipboard file(s)", len(paths))
            self.on_paste(paths)
        except Exception:
            log.exception("clipboard paste ingest failed")
        finally:
            if not thawed:
                self._thaw(ev.time)
            # The paste may have been a cut, or the source may have gone
            # away; re-read so the next press decides on current data.
            self._clip_fresh.clear()
            self._clip_dirty.set()

    def _run(self):
        if not self._connect():
            return
        threading.Thread(target=self._refresh_clipboard, daemon=True,
                         name="keypaste-clipboard").start()
        self._clip_dirty.set()
        fd = self.d.fileno()
        last = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last >= TICK:
                last = now
                try:
                    self._rebind()
                except Exception:
                    log.debug("rebind failed", exc_info=True)
                if not self._have_xfixes:
                    # Without owner-change events the cached verdict would go
                    # stale and Ctrl+V would quietly stop ingesting.
                    self._clip_dirty.set()
            try:
                select.select([fd], [], [], TICK)
                while self.d.pending_events():
                    ev = self.d.next_event()
                    if isinstance(ev, xfixes.SelectionNotify):
                        self._clip_fresh.clear()
                        self._clip_dirty.set()
                    elif ev.type == X.KeyPress:
                        self._on_keypress(ev)
                    elif ev.type == X.DestroyNotify:
                        self.resolve_win = None
            except Exception as e:
                log.warning("keypaste loop error: %s", e)
                # An error mid-press must not leave the server frozen.
                self._thaw(X.CurrentTime, X.AsyncKeyboard)
                time.sleep(1)
        try:
            self._ungrab(self.resolve_win)
            self._thaw(X.CurrentTime, X.AsyncKeyboard)
            self.d.close()
        except Exception:
            pass
