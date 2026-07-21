"""XDND drop shim: an X11 overlay window over Resolve, inside XWayland.

Why this works everywhere: Resolve is a Qt/X11 app, so on any Wayland
compositor it lives in XWayland and all drags reaching it are XDND. A plain
X11 client participating in XDND therefore behaves identically on Hyprland,
KWin, and Mutter — no Wayland protocols touched.

Mechanics:
  * An override-redirect overlay window advertising XdndAware=5 sits over
    Resolve's window but stays UNMAPPED (invisible to clicks and to drag
    sources) until a drag actually exists.
  * Drag detection: XFixes selection-owner notifications on XdndSelection.
    Every XDND drag starts by acquiring that selection.
  * Drags originating from Resolve itself (clip -> timeline etc.) must not be
    intercepted: the owner's PID is checked via the X-Resource extension
    (XID-base heuristic as fallback) and the overlay stays down for them.
  * Drags that don't offer text/uri-list (e.g. text into a Resolve field) are
    released by unmapping on XdndEnter, so the source re-targets Resolve.
  * On drop: XConvertSelection for text/uri-list, parse file paths, send
    XdndFinished, unmap, hand paths to the on_drop callback.
"""
from __future__ import annotations

import logging
import select
import threading
import time
import urllib.parse
from pathlib import Path

from Xlib import X, Xatom, display, error, protocol
from Xlib.ext import res as xres
from Xlib.ext import xfixes

log = logging.getLogger(__name__)

XDND_VERSION = 5
ARM_TIMEOUT = 15.0          # safety: never stay armed longer than this
TICK = 0.5                  # geometry poll / housekeeping interval
BORDER = 3                  # px, armed-state highlight border
BORDER_COLOR = 0xFF2E9AFE   # opaque accent (ARGB)


class DropShim:
    def __init__(self, on_drop, region: str = "full",
                 resolve_class: str = "resolve",
                 border_color: int = BORDER_COLOR):
        self.on_drop = on_drop
        self.region = region
        self.resolve_class = resolve_class.lower()
        self.border_color = border_color
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.d = None
        self.win = None
        self.armed = False
        self.armed_at = 0.0
        self.mapped_rect = None
        self.resolve_win = None
        self.resolve_pid = None

        # per-drag state
        self.src = None
        self.src_version = XDND_VERSION
        self.offers_uris = False
        self.last_time = X.CurrentTime
        self.drag_owner = 0          # XID of live external drag source, else 0
        self.owner_seen_at = 0.0

    # ---------------------------------------------------------------- setup

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="xdnd-shim")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _atom(self, name: str) -> int:
        return self.d.intern_atom(name)

    def _connect(self) -> bool:
        try:
            self.d = display.Display()
        except Exception as e:
            log.warning("shim disabled: cannot open X display (%s)", e)
            return False
        d = self.d
        if not d.has_extension("XFIXES"):
            log.warning("shim disabled: XFIXES extension missing")
            return False
        d.xfixes_query_version()
        self.have_res = d.has_extension("X-Resource")
        self.root = d.screen().root
        self.A = type("Atoms", (), {})()
        for name in ("XdndAware", "XdndEnter", "XdndPosition", "XdndStatus",
                     "XdndLeave", "XdndDrop", "XdndFinished", "XdndSelection",
                     "XdndTypeList", "XdndActionCopy"):
            setattr(self.A, name, self._atom(name))
        self.A.URI_LIST = self._atom("text/uri-list")
        self.A.XDND_DATA = self._atom("XDND_DATA")
        self._xid_mask = d.display.info.resource_id_mask

        # A 32-bit ARGB window with background_pixel=0 is genuinely
        # transparent under a compositor. Without it a mapped, never-painted
        # window renders as an opaque black rectangle over Resolve.
        argb = None
        for depth_info in d.screen().allowed_depths:
            if depth_info.depth == 32:
                for vis in depth_info.visuals:
                    argb = vis.visual_id
                    break
        if argb is None:
            raise RuntimeError("no 32-bit ARGB visual — refusing to create "
                               "an opaque overlay")
        cmap = self.root.create_colormap(argb, X.AllocNone)
        self.win = self.root.create_window(
            0, 0, 1, 1, 0, 32, X.InputOutput, argb,
            background_pixel=0, border_pixel=0, colormap=cmap,
            override_redirect=1,
            event_mask=X.StructureNotifyMask | X.PropertyChangeMask
            | X.ExposureMask)
        self.gc = self.win.create_gc(foreground=self.border_color)
        self.win.change_property(self.A.XdndAware, Xatom.ATOM, 32,
                                 [XDND_VERSION])
        self.win.change_property(self._atom("_NET_WM_NAME"),
                                 self._atom("UTF8_STRING"), 8,
                                 b"drwrap dropzone")
        d.xfixes_select_selection_input(
            self.win, self.A.XdndSelection,
            xfixes.XFixesSetSelectionOwnerNotifyMask
            | xfixes.XFixesSelectionWindowDestroyNotifyMask
            | xfixes.XFixesSelectionClientCloseNotifyMask)
        d.set_error_handler(self._on_x_error)
        d.flush()
        log.info("XDND shim ready on %s", d.get_display_name())
        return True

    def _on_x_error(self, err, request):
        log.debug("X error (ignored): %s", err)

    # ------------------------------------------------------- resolve window

    def _find_resolve(self):
        """Locate Resolve's largest viewable top-level; cache its PID."""
        best = None
        best_area = 0
        try:
            stack = list(self.root.query_tree().children)
        except error.XError:
            return None
        depth_left = 400  # bounded walk
        while stack and depth_left:
            depth_left -= 1
            w = stack.pop()
            try:
                cls = w.get_wm_class()
                if cls and self.resolve_class in (c.lower() for c in cls):
                    attrs = w.get_attributes()
                    if attrs.map_state == X.IsViewable:
                        g = w.get_geometry()
                        if g.width * g.height > best_area:
                            best, best_area = w, g.width * g.height
                    continue
                if cls is None:
                    stack.extend(w.query_tree().children)
            except error.XError:
                continue
        if best is not None and (self.resolve_win is None
                                 or best.id != self.resolve_win.id):
            self.resolve_pid = self._pid_of(best.id)
        return best

    def _resolve_rect(self):
        w = self.resolve_win
        if w is None:
            return None
        try:
            g = w.get_geometry()
            p = self.root.translate_coords(w, 0, 0)
        except error.XError:
            return None
        x, y, width, height = p.x, p.y, g.width, g.height
        if self.region == "media-pool":
            width = int(width * 0.45)
            height = int(height * 0.55)
        return (x, y, max(width, 1), max(height, 1))

    def _pid_of(self, xid: int) -> int | None:
        if not self.have_res:
            return None
        try:
            r = self.d.res_query_client_ids(
                [{"client": xid, "mask": xres.LocalClientPIDMask}])
            for cid in r.ids:
                if cid.spec.mask & xres.LocalClientPIDMask and cid.value:
                    return int(cid.value[0])
        except error.XError:
            pass
        return None

    def _same_client_as_resolve(self, xid: int) -> bool:
        if self.resolve_win is None:
            return False
        pid = self._pid_of(xid)
        if pid is not None and self.resolve_pid is not None:
            return pid == self.resolve_pid
        # Fallback: clients allocate XIDs from disjoint bases.
        mask = self._xid_mask
        return (xid & ~mask) == (self.resolve_win.id & ~mask)

    # ------------------------------------------------------------ arming

    def _arm(self):
        rect = self._resolve_rect()
        if rect is None:
            return
        x, y, w, h = rect
        self.win.configure(x=x, y=y, width=w, height=h,
                           stack_mode=X.Above)
        self.win.map()
        self.win.configure(stack_mode=X.Above)
        self.d.flush()
        self.armed = True
        self.armed_at = time.monotonic()
        self.mapped_rect = rect
        self._no_button_ticks = 0
        self._draw_border()
        log.debug("armed over %s", rect)

    def _draw_border(self):
        """Thin accent frame so the active drop zone is visible (the rest of
        the window is fully transparent)."""
        if not self.armed or not self.mapped_rect:
            return
        _, _, w, h = self.mapped_rect
        try:
            self.win.clear_area(0, 0, 0, 0, 0)
            for rx, ry, rw, rh in ((0, 0, w, BORDER), (0, h - BORDER, w, BORDER),
                                   (0, 0, BORDER, h), (w - BORDER, 0, BORDER, h)):
                self.win.fill_rectangle(self.gc, rx, ry, rw, rh)
            self.d.flush()
        except error.XError:
            pass

    def _disarm(self):
        if self.armed:
            self.win.unmap()
            self.d.flush()
        self.armed = False
        self.src = None
        self.offers_uris = False
        log.debug("disarmed")

    # -------------------------------------------------------------- events

    def _send(self, target_xid: int, msg_atom: int, data5: list[int]):
        try:
            target = self.d.create_resource_object("window", target_xid)
            ev = protocol.event.ClientMessage(
                window=target, client_type=msg_atom, data=(32, data5))
            target.send_event(ev)
            self.d.flush()
        except error.XError as e:
            log.debug("send_event failed: %s", e)

    def _on_owner_change(self, ev):
        owner = getattr(ev, "owner", None)
        owner_id = owner.id if owner else 0
        log.debug("XdndSelection owner -> 0x%x", owner_id)
        if not owner_id:
            self.drag_owner = 0
            self._disarm()
            return
        if self._same_client_as_resolve(owner_id):
            log.debug("drag from Resolve itself — staying down")
            self.drag_owner = 0
            self._disarm()
            return
        # Remember the drag even if Resolve's window isn't located yet;
        # _tick() will arm as soon as it is (fixes the startup race).
        self.drag_owner = owner_id
        self.owner_seen_at = time.monotonic()
        if self.resolve_win is not None:
            self._arm()

    def _on_client_message(self, ev):
        t = ev.client_type
        data = ev.data[1]
        if t == self.A.XdndEnter:
            self.src = data[0]
            self.src_version = min(data[1] >> 24, XDND_VERSION)
            types = [a for a in data[2:5] if a]
            if data[1] & 1:
                types = self._read_type_list(self.src) or types
            self.offers_uris = self.A.URI_LIST in types
            if not self.offers_uris:
                # Not a file drag: get out of the way, let it reach Resolve.
                # Remember the owner so _tick doesn't re-arm for this drag.
                log.debug("drag without text/uri-list — passing through")
                self.drag_owner = 0
                self._disarm()
        elif t == self.A.XdndPosition:
            self.last_time = data[3] or X.CurrentTime
            accept = 1 if self.offers_uris else 0
            self._send(data[0], self.A.XdndStatus,
                       [self.win.id, accept, 0, 0, self.A.XdndActionCopy])
        elif t == self.A.XdndDrop:
            if self.offers_uris and self.src:
                ts = data[2] or self.last_time
                self.win.convert_selection(
                    self.A.XdndSelection, self.A.URI_LIST,
                    self.A.XDND_DATA, ts)
                self.d.flush()
            else:
                self._send(data[0], self.A.XdndFinished,
                           [self.win.id, 0, 0, 0, 0])
                self.drag_owner = 0
                self._disarm()
        elif t == self.A.XdndLeave:
            # Pointer left the overlay; drag may still be alive elsewhere.
            self.src = None
            self.offers_uris = False

    def _read_type_list(self, src_xid: int) -> list[int]:
        try:
            src = self.d.create_resource_object("window", src_xid)
            prop = src.get_full_property(self.A.XdndTypeList, Xatom.ATOM)
            return list(prop.value) if prop else []
        except error.XError:
            return []

    def _on_selection_notify(self, ev):
        src = self.src
        paths: list[Path] = []
        if getattr(ev, "property", 0):
            try:
                prop = self.win.get_full_property(self.A.XDND_DATA,
                                                  X.AnyPropertyType)
                if prop is not None:
                    raw = prop.value
                    if isinstance(raw, str):
                        raw = raw.encode("latin-1")
                    paths = _parse_uri_list(bytes(raw))
                self.win.delete_property(self.A.XDND_DATA)
            except error.XError as e:
                log.warning("failed to read drop data: %s", e)
        if src:
            self._send(src, self.A.XdndFinished,
                       [self.win.id, 1 if paths else 0,
                        self.A.XdndActionCopy if paths else 0, 0, 0])
        self.drag_owner = 0    # drop complete; don't re-arm on this owner
        self._disarm()
        if paths:
            log.info("drop received: %d file(s)", len(paths))
            self.on_drop(paths)

    # ---------------------------------------------------------------- loop

    def _run(self):
        try:
            if not self._connect():
                return
        except Exception as e:
            log.warning("shim disabled: %s", e)
            return
        fd = self.d.fileno()
        last_tick = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_tick >= TICK:
                last_tick = now
                self._tick()
            timeout = max(0.05, TICK - (now - last_tick))
            try:
                select.select([fd], [], [], timeout)
                while self.d.pending_events():
                    self._dispatch(self.d.next_event())
            except Exception as e:
                log.warning("shim event loop error: %s", e)
                time.sleep(1)
        try:
            self.win.destroy()
            self.d.close()
        except Exception:
            pass

    def _dispatch(self, ev):
        # python-xlib clones extension event classes per display, so
        # isinstance against the concrete subclasses never matches; check the
        # shared base class plus the wire sub_code instead.
        if isinstance(ev, xfixes.SelectionNotify):
            if getattr(ev, "sub_code", -1) == xfixes.XFixesSetSelectionOwnerNotify:
                self._on_owner_change(ev)
            else:   # owner window destroyed / owning client closed
                self.drag_owner = 0
                self._disarm()
        elif ev.type == X.ClientMessage:
            self._on_client_message(ev)
        elif ev.type == X.SelectionNotify:
            self._on_selection_notify(ev)
        elif ev.type == X.Expose:
            self._draw_border()

    def _revalidate_resolve(self) -> bool:
        """Cheap check that the cached Resolve window is still alive."""
        w = self.resolve_win
        if w is None:
            return False
        try:
            return w.get_attributes().map_state == X.IsViewable
        except error.XError:
            return False

    def _tick(self):
        if not self._revalidate_resolve():
            try:
                self.resolve_win = self._find_resolve()
            except Exception:
                self.resolve_win = None

        now = time.monotonic()
        if self.drag_owner and now - self.owner_seen_at > ARM_TIMEOUT:
            self.drag_owner = 0    # stale drag (source never let go)

        # Drag-end fallback: some compositors keep XdndSelection owned after
        # the drag, so no disarm event ever arrives. No mouse button held for
        # two consecutive ticks while no drop is mid-flight => drag is over.
        if self.armed and self.src is None:
            try:
                buttons = self.root.query_pointer().mask & 0x1F00
            except error.XError:
                buttons = 0
            if buttons:
                self._no_button_ticks = 0
            else:
                self._no_button_ticks = getattr(self, "_no_button_ticks", 0) + 1
                if self._no_button_ticks >= 2:
                    log.debug("no button held — treating drag as ended")
                    self.drag_owner = 0
                    self._disarm()
                    return

        if self.armed:
            if self.resolve_win is None or not self.drag_owner:
                self._disarm()
                return
            rect = self._resolve_rect()
            if rect and rect != self.mapped_rect:
                x, y, w, h = rect
                self.win.configure(x=x, y=y, width=w, height=h,
                                   stack_mode=X.Above)
                self.d.flush()
                self.mapped_rect = rect
        elif self.drag_owner and self.resolve_win is not None:
            # Drag began before Resolve's window was located (startup race):
            # arm as soon as both exist.
            self._arm()


def _parse_uri_list(data: bytes) -> list[Path]:
    paths = []
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("file://"):
            parsed = urllib.parse.urlparse(line)
            p = Path(urllib.parse.unquote(parsed.path))
            if p.exists():
                paths.append(p)
    return paths
