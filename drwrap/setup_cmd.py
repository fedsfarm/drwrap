"""`drwrap setup` — one-shot desktop integration.

Installs an app-menu launcher and a systemd --user service so the converter
is always on and Resolve "just works" no matter how it is opened. Idempotent;
`--remove` undoes it (config and converted files are kept).

Optionally it also *adopts* Resolve's own app-menu entry: a same-named copy in
~/.local/share/applications shadows the system one (XDG precedence), so the
launcher everyone already clicks goes through drwrap. Nothing under /usr is
touched, and `--remove` deletes the copy.
"""
from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import config as config_mod
from .config import Config

APPS_DIR = Path("~/.local/share/applications").expanduser()
UNIT_DIR = Path("~/.config/systemd/user").expanduser()
DESKTOP_FILE = APPS_DIR / "drwrap.desktop"
UNIT_FILE = UNIT_DIR / "drwrap.service"
# Installed by the AUR package; setup then only needs to enable the service.
SYSTEM_DESKTOP = Path("/usr/share/applications/drwrap.desktop")
SYSTEM_UNIT = Path("/usr/lib/systemd/user/drwrap.service")

# Marker keys written into an adopted entry so removal never eats a file that
# is not ours, and a backup of anything we shadowed.
ADOPT_KEY = "X-DRwrap-Adopted"
ORIGIN_KEY = "X-DRwrap-Origin"
BACKUP_SUFFIX = ".drwrap-bak"

XDG_APP_DIRS = (
    Path("/usr/share/applications"),
    Path("/usr/local/share/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
)
RESOLVE_DESKTOP_NAMES = (
    "DaVinciResolve.desktop",
    "com.blackmagicdesign.resolve.desktop",
    "davinci-resolve.desktop",
    "resolve.desktop",
)


def _command() -> str:
    """Absolute command that runs drwrap, valid in .desktop and systemd."""
    exe = shutil.which("drwrap")
    if exe:
        return exe
    # Running from a checkout: keep the repo on PYTHONPATH.
    repo = Path(__file__).resolve().parent.parent
    return f"/usr/bin/env PYTHONPATH={repo} {sys.executable} -m drwrap"


def _icon() -> str:
    for p in ("/opt/resolve/graphics/DV_Resolve.png",
              "/opt/resolve/graphics/DV_Resolve_2.png"):
        if Path(p).exists():
            return p
    return "video-x-generic"


def _desktop_text(cmd: str) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=DaVinci Resolve (wrapped)\n"
        "GenericName=Video Editor\n"
        "Comment=DaVinci Resolve with automatic media conversion\n"
        f"Exec={cmd}\n"
        f"Icon={_icon()}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Video;AudioVideoEditing;\n"
        "Keywords=video;editor;resolve;davinci;\n"
        "StartupWMClass=resolve\n")


def _unit_text(cmd: str) -> str:
    return (
        "[Unit]\n"
        "Description=drwrap — DaVinci Resolve media converter\n"
        "After=graphical-session.target\n"
        "PartOf=graphical-session.target\n"
        "\n"
        "[Service]\n"
        f"ExecStart={cmd} daemon\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "\n"
        "[Install]\n"
        "WantedBy=graphical-session.target\n")


def find_resolve_desktops() -> list[Path]:
    """System .desktop files that start Resolve directly (ours excluded)."""
    hits: list[Path] = []
    for d in XDG_APP_DIRS:
        for name in RESOLVE_DESKTOP_NAMES:
            p = d / name
            if p.is_file() and p not in hits and not _is_adopted(p):
                hits.append(p)
    if hits:
        return hits
    # Unknown file name: find it by what it runs.
    for d in XDG_APP_DIRS:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.desktop")):
            if p.name == "drwrap.desktop":
                continue
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            if "/resolve/bin/resolve" in text and ADOPT_KEY not in text:
                hits.append(p)
    return hits


def _rewrite_exec(value: str, cmd: str, rewrapping: bool = False) -> str:
    """`/opt/resolve/bin/resolve %u` -> `<cmd> launch %u` (field codes kept).

    rewrapping: the value already goes through drwrap, so drop the old wrapper
    instead of stacking a second one on top of it.
    """
    try:
        parts = shlex.split(value)
    except ValueError:
        parts = value.split()
    rest = parts[1:]
    if rewrapping and "launch" in rest:
        rest = rest[rest.index("launch") + 1:]
    tail = " ".join(rest)
    return f"{cmd} launch{' ' + tail if tail else ''}"


def adopted_text(src_text: str, cmd: str, origin: Path) -> str:
    """Resolve's entry with every Exec= routed through drwrap, plus markers.

    Action groups ([Desktop Action new-window] etc.) get the same treatment, so
    right-click menu items are wrapped too.
    """
    out: list[str] = []
    rewrapping = f"{ADOPT_KEY}=true" in src_text
    for line in src_text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key in ("Exec", "TryExec", ADOPT_KEY, ORIGIN_KEY):
            if key == "Exec":
                out.append("Exec=" + _rewrite_exec(
                    line.split("=", 1)[1], cmd, rewrapping))
            # TryExec pointing at the raw binary would hide the entry when
            # Resolve moves; drwrap itself is the thing that must exist.
            elif key == "TryExec":
                out.append(f"TryExec={shlex.split(cmd)[0]}")
            continue
        out.append(line)
    out.append(f"{ADOPT_KEY}=true")
    out.append(f"{ORIGIN_KEY}={origin}")
    return "\n".join(out).rstrip("\n") + "\n"


def _entry_name(p: Path) -> str:
    """The Name= of a .desktop entry, for talking to the user."""
    try:
        for line in p.read_text(errors="replace").splitlines():
            if line.startswith("Name="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return p.stem


def _is_adopted(p: Path) -> bool:
    try:
        return f"{ADOPT_KEY}=true" in p.read_text(errors="replace")
    except OSError:
        return False


def adopted_entries() -> list[Path]:
    """Entries in the user's app dir that drwrap put there by adoption."""
    if not APPS_DIR.is_dir():
        return []
    return [p for p in sorted(APPS_DIR.glob("*.desktop"))
            if p.name != DESKTOP_FILE.name and _is_adopted(p)]


def adopt(cmd: str, sources: list[Path] | None = None) -> list[Path]:
    """Shadow each system Resolve entry with a drwrap-routed copy."""
    written: list[Path] = []
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    for src in (sources if sources is not None else find_resolve_desktops()):
        dst = APPS_DIR / src.name
        if dst.exists() and not _is_adopted(dst):
            backup = dst.with_suffix(dst.suffix + BACKUP_SUFFIX)
            shutil.copy2(dst, backup)
            print(f"  saved your existing entry as {backup}")
        dst.write_text(adopted_text(src.read_text(errors="replace"), cmd, src))
        written.append(dst)
    if written:
        _refresh_menu()
    return written


def unadopt() -> list[Path]:
    """Delete adopted copies, restoring any entry they shadowed."""
    removed: list[Path] = []
    for p in adopted_entries():
        p.unlink()
        removed.append(p)
        backup = p.with_suffix(p.suffix + BACKUP_SUFFIX)
        if backup.exists():
            backup.rename(p)
            print(f"  restored your own {p}")
    if removed:
        _refresh_menu()
    return removed


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):  # closed / replaced streams
        return False


def _ask_yes_no(question: str, default: bool = False) -> bool:
    if not _interactive():
        return default
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{question} {suffix} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


def is_set_up() -> bool:
    return (DESKTOP_FILE.exists() or SYSTEM_DESKTOP.exists()
            or UNIT_FILE.exists() or SYSTEM_UNIT.exists())


def _systemctl(*args: str) -> bool:
    if not shutil.which("systemctl"):
        return False
    return subprocess.run(["systemctl", "--user", *args],
                          capture_output=True).returncode == 0


def _refresh_menu() -> None:
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(APPS_DIR)],
                       capture_output=True)


def run_setup(cfg: Config, remove: bool = False,
              adopt_resolve: bool | None = None) -> int:
    """adopt_resolve: True/False force, None asks (and answers No if piped)."""
    if remove:
        _systemctl("disable", "--now", "drwrap.service")
        for f in (UNIT_FILE, DESKTOP_FILE):
            if f.exists():
                f.unlink()
                print(f"removed {f}")
        for f in unadopt():
            print(f"removed {f} (Resolve's own launcher is back)")
        _systemctl("daemon-reload")
        _refresh_menu()
        print("Setup undone. Kept (delete yourself if unwanted):")
        print(f"  config:          {config_mod.config_path()}")
        print(f"  converted clips: {cfg.ready_folder}  (projects may use them!)")
        print(f"  cache:           {cfg.cache_dir}")
        return 0

    cmd = _command()

    # 1. App-menu launcher.
    if SYSTEM_DESKTOP.exists():
        print(f"✓ launcher already installed ({SYSTEM_DESKTOP})")
    else:
        APPS_DIR.mkdir(parents=True, exist_ok=True)
        DESKTOP_FILE.write_text(_desktop_text(cmd))
        _refresh_menu()
        print("✓ app menu: “DaVinci Resolve (wrapped)”")

    # 2. Adopt Resolve's own menu entry, so the icon users already click is
    #    wrapped too (a user-level copy shadows the system file).
    already = adopted_entries()
    sources = find_resolve_desktops()
    if adopt_resolve is None and already:
        adopt_resolve = True  # refresh what is already adopted, don't re-ask
    if adopt_resolve is None:
        if not sources:
            adopt_resolve = False
        elif not _interactive():
            # `curl … | sh` and other unattended runs: never silently take over
            # an entry the user did not ask us to touch.
            print("• left Resolve's own launcher alone (nobody to ask) — wrap "
                  "it too with: drwrap setup --adopt")
            adopt_resolve = False
        else:
            names = ", ".join(f"“{_entry_name(p)}”" for p in sources)
            print(f"\nFound Resolve's own launcher: {names}")
            adopt_resolve = _ask_yes_no(
                "Route it through drwrap too, so any way you open Resolve is "
                "wrapped?", default=True)
    if adopt_resolve and not sources and not already:
        print("• no DaVinci Resolve .desktop entry found — nothing to adopt")
    elif adopt_resolve:
        for p in adopt(cmd, sources or None):
            print(f"✓ adopted: {_entry_name(p)} ({p})")
    elif already:
        for p in unadopt():
            print(f"✓ un-adopted: {p}")
    print()

    # 3. Always-on converter (systemd --user).
    if not SYSTEM_UNIT.exists():
        UNIT_DIR.mkdir(parents=True, exist_ok=True)
        UNIT_FILE.write_text(_unit_text(cmd))
    if not shutil.which("systemctl"):
        print(f"• no systemd — start the converter yourself: {cmd} daemon")
    elif _systemctl("daemon-reload") and _systemctl(
            "enable", "--now", "drwrap.service"):
        from .daemon import daemon_running
        if daemon_running():
            print("✓ background converter: on (starts with every login)")
        else:
            print("✓ background converter: enabled (active from next login)")
    else:
        print("• could not enable drwrap.service — try: "
              "systemctl --user enable --now drwrap.service")

    # 4. Config file to edit later (optional).
    p = config_mod.config_path()
    if not p.is_file():
        config_mod.write_default()
        print(f"✓ config written: {p}")

    print("\nDone. Open Resolve however you like — dropped clips just work.")
    print("Undo anytime: drwrap setup --remove")
    return 0
