"""Ingest orchestration: probe -> decide -> transcode -> import (or ready folder).

This is the one entry point used by the CLI, the XDND shim, and the watch
folder. Studio: transcoded output is imported straight into the media pool
via the scripting API. Free (no API), or when the import fails: output is
staged in the ready folder for a manual drag.
"""
from __future__ import annotations

import logging
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import decide as decide_mod
from . import importer, probe, transcode
from . import notify as notify_mod
from .config import Config
from .notify import notify

log = logging.getLogger(__name__)


@dataclass
class IngestReport:
    imported: list[Path] = field(default_factory=list)
    ready: list[Path] = field(default_factory=list)    # Free / failed-import fallback
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    # Edition detection opens a scripting connection; surface the answer so
    # callers can report it without paying for a second probe.
    studio: bool = False


def _process_one(path: Path, cfg: Config,
                 studio: bool) -> tuple[Path, Path | None, str]:
    """Return (source, output-or-None, note)."""
    try:
        info = probe.probe(path)
    except probe.ProbeError as e:
        return path, None, f"probe failed: {e}"
    decision = decide_mod.decide(info, studio, gpu_codecs=cfg.gpu_codecs)
    log.info("%s: %s (%s)", path.name, decision.action, decision.reason)
    if not decision.needs_work:
        return path, path, "passthrough"
    try:
        out = transcode.run(info, decision, cfg)
        return path, out, decision.action
    except transcode.TranscodeError as e:
        return path, None, str(e)


def ingest(paths: list[Path], cfg: Config, dry_run: bool = False) -> IngestReport:
    report = IngestReport()
    paths = [Path(p).expanduser() for p in paths]
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files.extend(sorted(q for q in p.rglob("*") if q.is_file()
                                and not q.name.startswith(".")))
        elif p.is_file():
            files.append(p)
        else:
            report.skipped.append((p, "not found"))
    if not files:
        return report

    studio = importer.detect_studio(cfg)
    report.studio = studio

    if dry_run:
        for f in files:
            try:
                info = probe.probe(f)
                d = decide_mod.decide(info, studio, gpu_codecs=cfg.gpu_codecs)
                streams = (f"{info.vcodec or info.kind}"
                           f"/{','.join(info.acodecs) or '-'}"
                           + (" vfr" if info.vfr else ""))
                report.skipped.append((f, f"{streams} -> {d.action}: {d.reason}"))
            except probe.ProbeError as e:
                report.failed.append((f, str(e)))
        return report

    outputs: list[Path] = []
    sources: list[Path] = []
    with ThreadPoolExecutor(max_workers=max(1, cfg.workers)) as pool:
        for src, out, note in pool.map(
                lambda f: _process_one(f, cfg, studio), files):
            if out is None:
                report.failed.append((src, note))
                notify("Ingest failed", f"{src.name}: {note}", urgency="critical")
            else:
                outputs.append(out)
                sources.append(src)

    if not outputs:
        return report

    def clips(n: int) -> str:
        return "1 clip" if n == 1 else f"{n} clips"

    if studio and importer.import_paths(cfg, outputs):
        report.imported = outputs
        # Quiet unless the user watched it work: the clips showing up in the
        # media pool already say this.
        notify_mod.outcome("Imported into Resolve",
                           f"{clips(len(outputs))} in {cfg.import_bin}")
        return report

    # Free edition (or import failed): stage in the ready folder.
    cfg.ready_folder.mkdir(parents=True, exist_ok=True)
    for out in outputs:
        dest = cfg.ready_folder / out.name
        if out.parent != cfg.ready_folder:
            if out.parent == cfg.cache_dir:
                # keep the cache entry; hard-link when possible, else copy
                dest.unlink(missing_ok=True)
                try:
                    dest.hardlink_to(out)
                except OSError:
                    shutil.copy2(out, dest)
            else:
                dest = out  # passthrough source stays where it is
        report.ready.append(dest)

    # Both of these need the user to do something, so both always speak.
    if studio:
        notify("Converted, but Resolve would not take them",
               f"{clips(len(report.ready))} waiting in {cfg.ready_folder}",
               urgency="critical")
    else:
        notify("Ready to drag into Resolve",
               f"{clips(len(report.ready))} in {cfg.ready_folder}")
    return report
