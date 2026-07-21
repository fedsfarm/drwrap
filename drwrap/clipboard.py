"""Read file paths off the clipboard so users can copy in a file manager and
paste into Resolve via the wrapper.

File managers advertise a copied file as `text/uri-list` (and GNOME/Nautilus
also `x-special/gnome-copied-files`, whose first line is the literal word
"copy" or "cut"). We reuse xdnd's URI parser, which ignores any non-`file://`
line, so the copy/cut prefix is dropped for free.

Wayland-native managers (Thunar here) own only the Wayland clipboard, so
`wl-paste` is tried first; `xclip` is the XWayland/X11 fallback.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from .xdnd import _parse_uri_list

log = logging.getLogger(__name__)

# Preference order: uri-list is the standard; gnome-copied-files carries the
# same URIs behind a copy/cut verb line that the parser skips.
_TYPES = ("text/uri-list", "x-special/gnome-copied-files")


def _run(cmd: list[str]) -> bytes | None:
    # A local clipboard read is instant; anything slower means the owning app
    # is not answering, and read_uris chains up to five of these. Keep the
    # worst case short — Ctrl+V waits on the result.
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("%s failed: %s", cmd[0], e)
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    return r.stdout


def _wl_types() -> set[str]:
    out = _run(["wl-paste", "--list-types"])
    return set(out.decode("utf-8", "replace").split()) if out else set()


def read_uris() -> list[Path]:
    """Return existing file paths on the clipboard, or [] if none."""
    if shutil.which("wl-paste"):
        available = _wl_types()
        for t in _TYPES:
            if t in available:
                raw = _run(["wl-paste", "--no-newline", "--type", t])
                paths = _parse_uri_list(raw) if raw else []
                if paths:
                    return paths
    if shutil.which("xclip"):
        for t in _TYPES:
            raw = _run(["xclip", "-selection", "clipboard", "-t", t, "-o"])
            paths = _parse_uri_list(raw) if raw else []
            if paths:
                return paths
    return []
