"""Watch-folder ingest (compositor-independent, no X11 required).

Files dropped/saved into the watch folder are ingested automatically. Uses
inotifywait when available, otherwise polls. Waits for file size to go stable
before ingesting so half-copied files are never picked up.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

_IGNORE_SUFFIXES = (".part", ".crdownload", ".tmp", ".download")


def _stable(path: Path, checks: int = 2, interval: float = 1.0) -> bool:
    try:
        last = path.stat().st_size
    except OSError:
        return False
    for _ in range(checks):
        time.sleep(interval)
        try:
            now = path.stat().st_size
        except OSError:
            return False
        if now != last or now == 0:
            last = now
            return _stable(path, checks, interval) if now else False
    return True


def _wanted(path: Path) -> bool:
    return (path.is_file() and not path.name.startswith(".")
            and not path.name.lower().endswith(_IGNORE_SUFFIXES))


class WatchFolder:
    def __init__(self, folder: Path, on_files):
        self.folder = folder
        self.on_files = on_files          # callable(list[Path])
        self._stop = threading.Event()
        self._seen: set[Path] = set()
        self._thread: threading.Thread | None = None

    def start(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        self._seen = {p for p in self.folder.iterdir() if p.is_file()}
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="watchfolder")
        self._thread.start()
        log.info("watching %s", self.folder)

    def stop(self):
        self._stop.set()

    def _handle(self, path: Path):
        if not _wanted(path) or path in self._seen:
            return
        if not _stable(path):
            return
        self._seen.add(path)
        log.info("watch folder pickup: %s", path.name)
        self.on_files([path])

    def _run(self):
        if shutil.which("inotifywait"):
            self._run_inotify()
        else:
            self._run_poll()

    def _run_inotify(self):
        cmd = ["inotifywait", "-m", "-q", "-e", "close_write", "-e", "moved_to",
               "--format", "%w%f", str(self.folder)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True,
                                bufsize=1)
        try:
            while not self._stop.is_set():
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        log.warning("inotifywait exited; falling back to polling")
                        return self._run_poll()
                    continue
                self._handle(Path(line.strip()))
        finally:
            proc.terminate()

    def _run_poll(self, interval: float = 2.0):
        while not self._stop.is_set():
            try:
                for p in self.folder.iterdir():
                    self._handle(p)
            except OSError as e:
                log.warning("watch poll error: %s", e)
            self._stop.wait(interval)
