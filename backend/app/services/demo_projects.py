"""
Ready-made example projects that come with Innoclique (backend/demo_projects/<name>/).

Each one is a project folder as the server keeps it (project.json, artifacts/, scans/index.json) with its 3D
model and its scan checks already made, so the whole Scan to BIM result (the model, the scan's points, the
pipes and the check's colours) shows on any computer straight away, without the drawings it was made from.

When the server starts, each example not installed before is copied into data/projects once. A project with
the same id that is already there (the original on the computer it came from) is left as it is, and an
example the user deletes stays deleted: data/demo_projects_installed.json lists the ones already done (delete
that file to get them back). A scan whose record names a "sample_file" gets that file from samples/scans-and-photos,
so the example can be checked again without carrying a second copy of the scan.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from uuid import UUID

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEMO_DIR = BACKEND_DIR / "demo_projects"
DATA_DIR = BACKEND_DIR / "data"
PROJECTS_DIR = DATA_DIR / "projects"
MARKER = DATA_DIR / "demo_projects_installed.json"
SAMPLES_DIR = BACKEND_DIR.parent / "samples" / "scans-and-photos"


def _read_marker(marker: Path) -> set[str]:
    try:
        return set(json.loads(marker.read_text(encoding="utf-8")).get("installed", []))
    except (OSError, ValueError, AttributeError):
        return set()


def _write_marker(marker: Path, done: set[str]) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({
        "installed": sorted(done),
        "note": "Ready-made example projects already copied into data/projects (each only once). "
                "Delete this file and restart Innoclique to get a deleted example back.",
    }, indent=2), encoding="utf-8")


def _add_sample_scans(folder: Path, samples_dir: Path) -> None:
    index = folder / "scans" / "index.json"
    try:
        scans: list[dict[str, Any]] = json.loads(index.read_text(encoding="utf-8")).get("scans", [])
    except (OSError, ValueError):
        return
    for scan in scans:
        sample = scan.get("sample_file")
        stored = folder / "scans" / str(scan.get("stored_filename", ""))
        if sample and scan.get("stored_filename") and not stored.is_file() and (samples_dir / sample).is_file():
            shutil.copyfile(samples_dir / sample, stored)


def install(projects_dir: Path = PROJECTS_DIR, marker: Path = MARKER, demo_dir: Path = DEMO_DIR,
            samples_dir: Path = SAMPLES_DIR) -> list[str]:
    """Copy in every example not installed before; returns the names of the ones copied now."""
    if not demo_dir.is_dir():
        return []
    done = _read_marker(marker)
    before = set(done)
    copied: list[str] = []
    projects_dir.mkdir(parents=True, exist_ok=True)
    for source in sorted(p for p in demo_dir.iterdir() if (p / "project.json").is_file()):
        try:
            project = json.loads((source / "project.json").read_text(encoding="utf-8"))
            project_id = str(UUID(str(project["id"])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"[Innoclique] Example project {source.name} skipped: {exc}")
            continue
        if project_id in done:
            continue
        target = projects_dir / project_id
        if not target.exists():
            # copied beside data/projects first, so a half-copied example never shows as a project
            staging = projects_dir.parent / "tmp" / f"example-{project_id}"
            shutil.rmtree(staging, ignore_errors=True)
            staging.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, staging)
            _add_sample_scans(staging, samples_dir)
            staging.rename(target)
            copied.append(str(project.get("name") or project_id))
        done.add(project_id)
    if done != before:
        _write_marker(marker, done)
    return copied
