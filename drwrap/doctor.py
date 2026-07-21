"""`drwrap doctor` — plain-language health check. Every ✗ comes with a fix."""
from __future__ import annotations

import os
import shutil

from . import config as config_mod
from . import transcode
from .config import Config


class _Report:
    def __init__(self):
        self.problems = 0

    def ok(self, msg: str) -> None:
        print(f"  ✓ {msg}")

    def info(self, msg: str, hint: str = "") -> None:
        print(f"  • {msg}" + (f" — {hint}" if hint else ""))

    def bad(self, msg: str, fix: str) -> None:
        self.problems += 1
        print(f"  ✗ {msg}\n      fix: {fix}")


def run_doctor(cfg: Config) -> int:
    r = _Report()
    print("checking your setup...\n")

    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool):
            r.ok(f"{tool} installed")
        else:
            r.bad(f"{tool} missing",
                  "sudo apt install ffmpeg   (Arch: sudo pacman -S ffmpeg)")

    try:
        import Xlib  # noqa: F401
        r.ok("python-xlib installed")
    except ImportError:
        r.bad("python-xlib missing (drag-and-drop + Ctrl+V need it)",
              "pipx inject drwrap python-xlib")

    if cfg.resolve_bin.exists():
        r.ok("DaVinci Resolve found")
    else:
        r.bad(f"DaVinci Resolve not found at {cfg.resolve_bin}",
              "install Resolve, or set [launcher] resolve_bin in the config "
              "(drwrap config init)")

    if os.environ.get("DISPLAY"):
        r.ok("graphical session reachable")
    else:
        r.info("no graphical session", "watch folder + CLI still work")

    from .daemon import daemon_running
    if daemon_running():
        r.ok("converter running — drops are being handled")
    else:
        r.info("converter not running",
               "it starts with `drwrap`; for always-on run: drwrap setup")

    from . import importer
    if importer.detect_studio(cfg):
        r.ok("Resolve scripting reachable — clips import automatically")
    else:
        r.info("Resolve scripting not reachable (free edition, Resolve "
               "closed, or External Scripting ≠ Local)",
               f"converted clips wait in {cfg.ready_folder} for a manual drag")

    from . import setup_cmd
    adopted = setup_cmd.adopted_entries()
    if adopted:
        r.ok("Resolve's own launcher goes through drwrap "
             f"({', '.join(p.name for p in adopted)})")
    elif setup_cmd.find_resolve_desktops():
        r.info("Resolve's own launcher opens Resolve directly (drops from it "
               "are not converted)",
               "wrap it too: drwrap setup --adopt")

    p = config_mod.config_path()
    r.info("config", str(p) if p.is_file()
           else "built-in defaults (create one: drwrap config init)")
    n, gb = transcode.cache_status(cfg)
    r.info("cache", f"{n} file(s), {gb:.1f} GB of {cfg.cache_max_gb:g} GB")

    print()
    if r.problems:
        print(f"{r.problems} problem(s) found — each has a fix line above.")
        return 1
    print("All good. Open Resolve and drag files in.")
    return 0
