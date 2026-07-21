"""CLI: drwrap [launch] {setup,doctor,daemon,ingest,paste,probe,cache,config}"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import config as config_mod
from . import transcode


def _setup_logging(verbose: bool):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S")


def cmd_launch(cfg, args):
    from .daemon import launch
    return launch(cfg, args.resolve_args)


def cmd_daemon(cfg, args):
    from .daemon import AlreadyRunning, Daemon
    try:
        Daemon(cfg).run_forever()
    except AlreadyRunning:
        print("background converter already running — nothing to do")
    return 0


def cmd_setup(cfg, args):
    from .setup_cmd import run_setup
    return run_setup(cfg, remove=args.remove, adopt_resolve=args.adopt)


def cmd_doctor(cfg, args):
    from .doctor import run_doctor
    return run_doctor(cfg)


def cmd_ingest(cfg, args):
    from .ingest import ingest
    report = ingest([Path(p) for p in args.files], cfg, dry_run=args.dry_run)
    if args.dry_run:
        from . import caps as caps_mod
        caps = caps_mod.cached()
        edition = ("Studio (scriptable)" if report.studio
                   else "Free / not reachable")
        print(f"edition: {edition}")
        print("GPU decode: " + (", ".join(sorted(caps)) if caps
                                else "unknown (no Resolve log) — built-in table"))
    for p, note in report.skipped:
        print(f"  plan   {p.name}: {note}")
    for p in report.imported:
        print(f"  imported   {p}")
    for p in report.ready:
        print(f"  ready      {p}")
    for p, why in report.failed:
        print(f"  FAILED     {p}: {why}", file=sys.stderr)
    return 1 if report.failed else 0


def cmd_paste(cfg, args):
    """Ingest whatever files are on the clipboard (copy in a file manager,
    then trigger this — bind it to a hotkey)."""
    from .clipboard import read_uris
    from .daemon import hand_off
    from .ingest import ingest
    from .notify import notify
    paths = read_uris()
    if not paths:
        msg = "clipboard has no file(s) — copy files in your file manager first"
        print(msg, file=sys.stderr)
        notify("Nothing to paste", msg, urgency="critical")
        return 1
    # A running daemon already holds a warm Resolve connection — handing the
    # paths over is seconds faster than connecting from this fresh process.
    if hand_off(paths):
        # no bubble: the daemon speaks if the ingest is slow or goes wrong
        print(f"sent {len(paths)} file(s) to the background converter")
        return 0
    report = ingest(paths, cfg)
    for p in report.imported:
        print(f"  imported   {p}")
    for p in report.ready:
        print(f"  ready      {p}")
    for p, why in report.failed:
        print(f"  FAILED     {p}: {why}", file=sys.stderr)
    return 1 if report.failed else 0


def cmd_cache(cfg, args):
    if args.op == "status":
        n, gb = transcode.cache_status(cfg)
        print(f"{cfg.cache_dir}: {n} file(s), {gb:.2f} GB "
              f"(limit {cfg.cache_max_gb} GB)")
    elif args.op == "prune":
        print(f"removed {transcode.prune(cfg)} file(s)")
    elif args.op == "clear":
        print(f"removed {transcode.prune(cfg, clear=True)} file(s)")
    return 0


def cmd_config(cfg, args):
    if args.op == "path":
        print(config_mod.config_path(args.config))
    elif args.op == "show":
        print(config_mod.render_toml(cfg), end="")
    elif args.op == "init":
        try:
            p = config_mod.write_default(args.config, force=args.force)
        except FileExistsError as e:
            print(f"{e} already exists (use --force to overwrite)",
                  file=sys.stderr)
            return 1
        print(f"wrote {p}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="drwrap",
        description="Makes DaVinci Resolve on Linux just work: drag-and-drop, "
                    "codecs, clipboard paste.",
        epilog="First time? Run `drwrap setup` once — then open Resolve like "
               "you always do.")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-c", "--config", help="config file path")
    # No subcommand -> launch (the everyday path). Advanced verbs below.
    ap.set_defaults(fn=cmd_launch, resolve_args=[])
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("launch", help="open Resolve + auto-convert drops (default)")
    p.add_argument("resolve_args", nargs="*", help="passed through to resolve")
    p.set_defaults(fn=cmd_launch)

    p = sub.add_parser("setup",
                       help="one-time: app-menu launcher + always-on converter")
    p.add_argument("--remove", action="store_true",
                   help="undo setup (keeps config + converted files)")
    p.add_argument("--adopt", dest="adopt", action="store_true", default=None,
                   help="route Resolve's own launcher through drwrap without "
                        "asking")
    p.add_argument("--no-adopt", dest="adopt", action="store_false",
                   help="leave Resolve's own launcher alone (undo a previous "
                        "--adopt)")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("doctor", help="check that everything works, with fixes")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("daemon", help="auto-convert only (Resolve already open)")
    p.set_defaults(fn=cmd_daemon)

    p = sub.add_parser("ingest", help="transcode + import files right now")
    p.add_argument("files", nargs="+")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="show the codec decision instead of converting")
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("paste", help="ingest file(s) copied to the clipboard")
    p.set_defaults(fn=cmd_paste)

    p = sub.add_parser("cache", help="transcode cache maintenance")
    p.add_argument("op", nargs="?", default="status",
                   choices=["status", "prune", "clear"])
    p.set_defaults(fn=cmd_cache)

    p = sub.add_parser("config", help="write / show the config file")
    p.add_argument("op", choices=["init", "show", "path"],
                   help="init: write annotated defaults; show: effective "
                        "values; path: resolved file location")
    p.add_argument("-f", "--force", action="store_true",
                   help="overwrite an existing file (init only)")
    p.set_defaults(fn=cmd_config)

    args = ap.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = config_mod.load(args.config)
    from . import notify
    notify.configure(cfg)
    return args.fn(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
