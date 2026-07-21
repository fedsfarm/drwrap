"""Configuration: TOML file over sane defaults.

Config file: ~/.config/drwrap/config.toml (override with
$DRWRAP_CONFIG). Every key is optional; defaults below are chosen
for a stock Linux Resolve install.

`drwrap config init` writes an annotated file with every key at its
default; `config path` / `config show` print the resolved path / effective
values.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

CONFIG_ENV = "DRWRAP_CONFIG"
DEFAULT_CONFIG_PATH = "~/.config/drwrap/config.toml"

_PATH_KEYS = {"cache_dir", "watch_folder", "ready_folder", "resolve_bin",
              "api_dir", "lib_path"}


@dataclass
class Config:
    # [edition] studio: true | false | "auto" ("auto" = probe the scripting API;
    # unreachable API is treated as Free, which only means we transcode more).
    studio: object = "auto"

    # [transcode]
    codec: str = "dnxhr"            # "dnxhr" | "prores"
    hwaccel: str = "auto"           # "auto" | "nvdec" | "vaapi" | "none"
    # Pass VP9/AV1 through when Resolve's own NVDEC log says this GPU decodes
    # them, instead of transcoding to an intermediate. Off by default:
    # Blackmagic's table lists VP9 decode for mov only, but no MOV muxer will
    # carry VP9, so the documented pairing cannot be produced or checked.
    # Turn on once you have confirmed such a clip actually plays back.
    gpu_codecs: bool = False
    workers: int = 2
    cache_dir: Path = Path("~/.cache/drwrap")
    cache_max_gb: float = 50.0
    # DNxHR profile: "auto" picks hqx for 10-bit sources, hq otherwise.
    # Pin to lb | sq | hq | hqx | 444 to force one (bigger/smaller, more/less
    # chroma). Ignored when codec = "prores".
    dnxhr_profile: str = "auto"
    # ProRes profile index: 0 proxy, 1 LT, 2 standard, 3 HQ, 4 4444, 5 4444XQ.
    prores_profile: int = 3
    # PCM bit depth for audio muxed alongside video (remux/transcode): 16|24|32.
    audio_bits: int = 16
    # PCM bit depth for standalone audio files converted to WAV: 16|24|32.
    wav_bits: int = 24
    # CFR rate baked in when a VFR source has no measurable average rate.
    vfr_fallback_fps: str = "30000/1001"

    # [watch]
    watch_folder: Path = Path("~/Videos/ResolveDrop")
    # Free edition / failed imports: files land here for a manual drag.
    ready_folder: Path = Path("~/Videos/ResolveIngest")

    # [shim] enabled: true | false | "auto". "auto" disables the XDND shim on
    # Hyprland, whose XDND bridge routes drags by its own surface logic and
    # never delivers to an overlay — there the pool watcher does the work.
    shim_enabled: object = "auto"
    shim_region: str = "full"       # "full" | "media-pool"
    # Armed-state highlight border, ARGB hex (0xAARRGGBB).
    shim_border_color: int = 0xFF2E9AFE

    # [paste] hotkey: native-feeling Ctrl+V. Passively grabs Ctrl+<key> on
    # Resolve's window; imports clipboard file(s) if any, else replays the key
    # to Resolve. Creates no window, so unlike the XDND overlay it is safe on
    # Hyprland.
    keypaste_enabled: bool = True
    keypaste_key: str = "v"         # key combined with Ctrl (single X keysym)

    # [poolwatch] heal codec-broken clips after they land in Resolve (Studio
    # scripting only; inert on Free). Disable to stop the media-pool polling.
    poolwatch_enabled: bool = True
    poolwatch_interval: float = 2.0

    # [notify] desktop notifications via notify-send (falls back to the log).
    notify_enabled: bool = True
    # live conversion feedback: a bubble at 0% the moment a job starts, a
    # progress bar while ffmpeg runs, a "ready (cached)" flash on cache hits
    # (needs notify-send with --replace-id, libnotify >= 0.7.9).
    notify_progress: bool = True

    # [import]
    import_bin: str = "Ingest"
    # append imported clips to the current timeline (paste/drop lands on the
    # timeline, not just the media pool bin).
    import_to_timeline: bool = False
    # Where clips land on the timeline: "playhead" places them at the playhead
    # on the first video track that is free there (adds a track if none is);
    # "end" appends after the last clip like before.
    import_placement: str = "playhead"
    # [launcher]
    resolve_bin: Path = Path("/opt/resolve/bin/resolve")
    api_dir: Path = Path("/opt/resolve/Developer/Scripting")
    lib_path: Path = Path("/opt/resolve/libs/Fusion/fusionscript.so")
    # WM_CLASS substring identifying Resolve's window (shim + Ctrl+V paste).
    window_class: str = "resolve"

    def __post_init__(self):
        for f in fields(self):
            if f.name in _PATH_KEYS:
                setattr(self, f.name, Path(getattr(self, f.name)).expanduser())

    @property
    def studio_forced(self) -> object:
        """True/False if pinned in config, None if "auto"."""
        if isinstance(self.studio, bool):
            return self.studio
        return None


# TOML sections -> flat dataclass fields
_SECTION_MAP = {
    ("edition", "studio"): "studio",
    ("transcode", "codec"): "codec",
    ("transcode", "hwaccel"): "hwaccel",
    ("transcode", "gpu_codecs"): "gpu_codecs",
    ("transcode", "workers"): "workers",
    ("transcode", "cache_dir"): "cache_dir",
    ("transcode", "cache_max_gb"): "cache_max_gb",
    ("transcode", "dnxhr_profile"): "dnxhr_profile",
    ("transcode", "prores_profile"): "prores_profile",
    ("transcode", "audio_bits"): "audio_bits",
    ("transcode", "wav_bits"): "wav_bits",
    ("transcode", "vfr_fallback_fps"): "vfr_fallback_fps",
    ("watch", "folder"): "watch_folder",
    ("watch", "ready_folder"): "ready_folder",
    ("shim", "enabled"): "shim_enabled",
    ("shim", "region"): "shim_region",
    ("shim", "border_color"): "shim_border_color",
    ("paste", "hotkey"): "keypaste_enabled",
    ("paste", "key"): "keypaste_key",
    ("poolwatch", "enabled"): "poolwatch_enabled",
    ("poolwatch", "interval"): "poolwatch_interval",
    ("notify", "enabled"): "notify_enabled",
    ("notify", "progress"): "notify_progress",
    ("import", "bin"): "import_bin",
    ("import", "to_timeline"): "import_to_timeline",
    ("import", "placement"): "import_placement",
    ("launcher", "resolve_bin"): "resolve_bin",
    ("launcher", "api_dir"): "api_dir",
    ("launcher", "lib_path"): "lib_path",
    ("launcher", "window_class"): "window_class",
}


def load(path: str | Path | None = None) -> Config:
    p = Path(path or os.environ.get(CONFIG_ENV, DEFAULT_CONFIG_PATH)).expanduser()
    kwargs = {}
    if p.is_file():
        with open(p, "rb") as fh:
            data = tomllib.load(fh)
        for (section, key), attr in _SECTION_MAP.items():
            if section in data and key in data[section]:
                kwargs[attr] = data[section][key]
    return Config(**kwargs)


def config_path(path: str | Path | None = None) -> Path:
    """The file `load` reads for these arguments (may not exist yet)."""
    return Path(path or os.environ.get(CONFIG_ENV, DEFAULT_CONFIG_PATH)).expanduser()


# --------------------------------------------------------------------- TOML out

# Header comment per section, ordered as they should appear in the file.
_SECTION_ORDER = ["edition", "transcode", "watch", "shim", "paste",
                  "poolwatch", "notify", "import", "launcher"]
_SECTION_DOC = {
    "edition": "Resolve edition. Studio unlocks auto-import + in-place healing.",
    "transcode": "FFmpeg codec pipeline and the on-disk transcode cache.",
    "watch": "Folders the daemon watches / stages converted files into.",
    "shim": "XDND drop-overlay window (X11/XWayland). Off on Hyprland by auto.",
    "paste": "Native Ctrl+<key> clipboard-file paste onto Resolve's window.",
    "poolwatch": "Heal codec-broken clips already imported into the pool.",
    "notify": "Desktop notifications.",
    "import": "Media-pool import target.",
    "launcher": "Resolve binary + scripting API locations.",
}
# Inline comment per (section, key).
_KEY_DOC = {
    ("edition", "studio"): 'true | false | "auto" (probe the scripting API)',
    ("transcode", "codec"): '"dnxhr" | "prores"',
    ("transcode", "hwaccel"): "auto | nvdec | vaapi | none",
    ("transcode", "gpu_codecs"): "pass VP9/AV1 through if the GPU decodes them",
    ("transcode", "dnxhr_profile"): "auto | lb | sq | hq | hqx | 444",
    ("transcode", "prores_profile"): "0 proxy .. 3 HQ .. 5 4444XQ",
    ("transcode", "audio_bits"): "PCM depth for video audio: 16 | 24 | 32",
    ("transcode", "wav_bits"): "PCM depth for audio-only files: 16 | 24 | 32",
    ("transcode", "vfr_fallback_fps"): "CFR rate when source fps is unknown",
    ("watch", "ready_folder"): "staging for Free / failed imports",
    ("shim", "region"): 'full | media-pool (top-left area only)',
    ("shim", "border_color"): "armed-state highlight, 0xAARRGGBB",
    ("paste", "hotkey"): "master on/off for Ctrl+<key> paste",
    ("paste", "key"): "single X keysym combined with Ctrl",
    ("poolwatch", "interval"): "media-pool poll seconds",
    ("notify", "progress"): "progress bar while converting",
    ("import", "placement"): '"playhead" (free track at playhead) | "end"',
}


def _fmt(value: object, section: str, key: str) -> str:
    if section == "shim" and key == "border_color":
        return f"0x{int(value):08X}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return f'"{value}"'


def render_toml(cfg: Config) -> str:
    """Render a Config as an annotated config.toml (every key present)."""
    # invert the section map, preserving declaration order per section
    by_section: dict[str, list[tuple[str, str]]] = {}
    for (section, key), attr in _SECTION_MAP.items():
        by_section.setdefault(section, []).append((key, attr))

    lines = ["# drwrap configuration — every key is optional.",
             "# Generated by `drwrap config init`.", ""]
    for section in _SECTION_ORDER:
        if section in _SECTION_DOC:
            lines.append(f"# {_SECTION_DOC[section]}")
        lines.append(f"[{section}]")
        for key, attr in by_section.get(section, []):
            rendered = _fmt(getattr(cfg, attr), section, key)
            doc = _KEY_DOC.get((section, key))
            lines.append(f"{key} = {rendered}" + (f"  # {doc}" if doc else ""))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def sample_toml() -> str:
    """Annotated config.toml with all defaults."""
    return render_toml(Config())


def write_default(path: str | Path | None = None, force: bool = False) -> Path:
    """Write the annotated default config; refuse to clobber unless force."""
    p = config_path(path)
    if p.exists() and not force:
        raise FileExistsError(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(sample_toml())
    return p
