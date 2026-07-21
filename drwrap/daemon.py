"""Daemon wiring: shim + watch folder feeding a debounced ingest queue.

Drops and watch-folder pickups arrive as bursts of single files; the queue
debounces for a moment so one multi-file drop becomes one transcode batch and
one ImportMedia call.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import queue
import signal
import socket
import subprocess
import tempfile
import threading
from pathlib import Path

from .config import Config
from .ingest import ingest
from .notify import notify
from .poolwatch import PoolWatcher
from .watchfolder import WatchFolder

log = logging.getLogger(__name__)
DEBOUNCE = 1.0


class AlreadyRunning(RuntimeError):
    """Another drwrap daemon holds the single-instance lock."""


def _lock_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(base) / "drwrap-daemon.lock"


def _try_lock():
    """Take the single-instance lock; None if a daemon already holds it.
    The flock dies with its process, so a crashed daemon never leaves a
    stale lock behind. Stacked daemons were the classic footgun (each one
    ingests every drop) — this makes them impossible."""
    fh = open(_lock_path(), "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _sock_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(base) / "drwrap-daemon.sock"


def hand_off(paths) -> bool:
    """Send paths to a running daemon over its control socket; True when the
    daemon took them. The daemon holds a warm Resolve connection, so this is
    seconds faster than a short-lived CLI process doing the ingest itself."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2.0)
            s.connect(str(_sock_path()))
            s.sendall(json.dumps({"cmd": "ingest",
                                  "paths": [str(p) for p in paths]},
                                 ensure_ascii=False).encode() + b"\n")
            return s.recv(16).startswith(b"ok")
    except (OSError, ValueError):
        return False


def daemon_running() -> bool:
    fh = _try_lock()
    if fh is None:
        return True
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()
    return False


def _on_hyprland() -> bool:
    """True on a Hyprland session. Checked via several independent signals
    because a detached launch context (systemd --user, nohup) can strip the
    session env: if ANY signal fires we must keep the XDND shim off, since its
    overlay maps as an opaque black rectangle over Resolve there and never
    receives a drop anyway."""
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return True
    if "hyprland" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower():
        return True
    try:
        return subprocess.run(["pgrep", "-x", "Hyprland"],
                              capture_output=True).returncode == 0
    except OSError:
        return False


class Daemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.q: queue.Queue[Path] = queue.Queue()
        self._stop = threading.Event()
        self.shim = None
        self.watch = None
        self.pool = None
        self.keypaste = None
        self._lockfh = None
        self._sock = None

    def enqueue(self, paths):
        for p in paths:
            self.q.put(Path(p))

    def start(self):
        self._lockfh = _try_lock()
        if self._lockfh is None:
            raise AlreadyRunning(_lock_path())

        self.watch = WatchFolder(self.cfg.watch_folder, self.enqueue)
        self.watch.start()

        shim_on = self.cfg.shim_enabled
        if shim_on == "auto":
            on_hyprland = _on_hyprland()
            shim_on = not on_hyprland
            if on_hyprland:
                log.info("Hyprland detected — XDND shim off (its XDND bridge "
                         "bypasses overlays); pool watcher handles drops")
        if shim_on and os.environ.get("DISPLAY"):
            try:
                from .xdnd import DropShim
                self.shim = DropShim(self.enqueue, region=self.cfg.shim_region,
                                     resolve_class=self.cfg.window_class,
                                     border_color=self.cfg.shim_border_color)
                self.shim.start()
            except ImportError as e:
                log.warning("XDND shim unavailable (%s) — watch folder only", e)
        elif shim_on:
            log.warning("no $DISPLAY — XDND shim disabled, watch folder only")

        if self.cfg.poolwatch_enabled:
            self.pool = PoolWatcher(self.cfg)
            self.pool.start()

        # Native Ctrl+V paste. No window, so safe on every compositor incl.
        # Hyprland; only needs an X display (Resolve is XWayland).
        if self.cfg.keypaste_enabled and os.environ.get("DISPLAY"):
            try:
                from .keypaste import KeyPaste
                self.keypaste = KeyPaste(self.enqueue,
                                         resolve_class=self.cfg.window_class,
                                         key=self.cfg.keypaste_key)
                self.keypaste.start()
            except ImportError as e:
                log.warning("Ctrl+V paste unavailable (%s)", e)

        self._start_socket()
        threading.Thread(target=self._consume, daemon=True,
                         name="ingest-queue").start()
        log.info("daemon up: watch=%s shim=%s keypaste=%s poolwatch=%s",
                 self.cfg.watch_folder, "on" if self.shim else "off",
                 "on" if self.keypaste else "off",
                 "on" if self.pool else "off")

    def _start_socket(self):
        """Control socket: `drwrap paste` (and friends) hand file lists to
        this process instead of paying a cold Resolve connection themselves.
        The flock guarantees we're the only live daemon, so a leftover socket
        file from a crash is safe to unlink."""
        sp = _sock_path()
        try:
            sp.unlink(missing_ok=True)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sp))
        except OSError as e:
            log.warning("control socket unavailable (%s) — `drwrap paste` "
                        "will ingest in-process", e)
            return
        srv.listen(4)
        srv.settimeout(1.0)
        self._sock = srv
        threading.Thread(target=self._serve, daemon=True,
                         name="control-sock").start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(2.0)
                    req = json.loads(conn.makefile("rb").readline() or b"{}")
                    if req.get("cmd") == "ingest" and req.get("paths"):
                        self.enqueue(req["paths"])
                        conn.sendall(b"ok\n")
                    else:
                        conn.sendall(b"err\n")
                except (OSError, ValueError) as e:
                    log.debug("control socket request failed: %s", e)
        self._sock.close()
        _sock_path().unlink(missing_ok=True)

    def stop(self):
        self._stop.set()
        if self.shim:
            self.shim.stop()
        if self.keypaste:
            self.keypaste.stop()
        if self.watch:
            self.watch.stop()
        if self.pool:
            self.pool.stop()
        if self._lockfh:
            try:
                fcntl.flock(self._lockfh, fcntl.LOCK_UN)
                self._lockfh.close()
            except OSError:
                pass
            self._lockfh = None

    def run_forever(self):
        self.start()
        signal.signal(signal.SIGTERM, lambda *_: self.stop())
        try:
            while not self._stop.is_set():
                self._stop.wait(3600)
        except KeyboardInterrupt:
            self.stop()

    def _consume(self):
        while not self._stop.is_set():
            try:
                first = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            batch = [first]
            # debounce: swallow the rest of the burst
            while True:
                try:
                    batch.append(self.q.get(timeout=DEBOUNCE))
                except queue.Empty:
                    break
            batch = list(dict.fromkeys(batch))
            log.info("ingesting batch of %d", len(batch))
            try:
                ingest(batch, self.cfg)
            except Exception as e:
                log.exception("ingest batch failed")
                notify("Ingest error", str(e), urgency="critical")


def launch(cfg: Config, resolve_args: list[str]) -> int:
    """Component A: export scripting env, start Resolve + daemon, tear down
    when Resolve exits."""
    env = os.environ.copy()
    env.setdefault("RESOLVE_SCRIPT_API", str(cfg.api_dir))
    env.setdefault("RESOLVE_SCRIPT_LIB", str(cfg.lib_path))
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [env.get("PYTHONPATH"), str(cfg.api_dir / "Modules")]))

    # Resolve renames its main thread to "GUI Thread", so match the full
    # binary path instead of the comm name.
    already_running = subprocess.run(
        ["pgrep", "-f", str(cfg.resolve_bin)],
        capture_output=True).returncode == 0

    daemon = Daemon(cfg)
    try:
        daemon.start()
    except AlreadyRunning:
        daemon = None  # e.g. the systemd service — reuse it
        log.info("background converter already running — reusing it")

    if already_running:
        if daemon is None:
            log.info("Resolve and the converter are already running — "
                     "nothing to do")
            return 0
        log.info("Resolve already running — attaching converter only "
                 "(Ctrl+C to stop)")
        try:
            while True:
                signal.pause()
        except KeyboardInterrupt:
            daemon.stop()
        return 0

    if not cfg.resolve_bin.exists():
        log.error("DaVinci Resolve not found at %s — install it, or set "
                  "[launcher] resolve_bin in the config (drwrap config init). "
                  "`drwrap doctor` checks everything.", cfg.resolve_bin)
        if daemon:
            daemon.stop()
        return 1

    from .setup_cmd import is_set_up
    if not is_set_up():
        log.info("tip: run `drwrap setup` once for an app-menu launcher and "
                 "an always-on converter")

    log.info("launching %s", cfg.resolve_bin)
    proc = subprocess.Popen([str(cfg.resolve_bin), *resolve_args], env=env)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
    if daemon:
        daemon.stop()
        from .transcode import prune
        removed = prune(cfg)
        if removed:
            log.info("pruned %d cache file(s)", removed)
    return proc.returncode or 0
