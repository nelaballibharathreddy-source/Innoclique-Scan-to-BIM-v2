"""
Delivery (Phase 11): project and component reports, the delivery package, and saving / reopening a project.

* Project report (HTML, printable to PDF from the browser): storeys, element counts and quantities, door and
  window schedules, rooms, equipment, the scan checks, the drawings the model was built from and its limits.
* Component schedule (CSV): one row per element with its IFC GlobalId, class, size, room, material and the
  drawing, CAD layer, entity and handle it came from.
* Delivery package (ZIP): the IFC model(s), the reports and schedules, the scan check reports, the source
  references (every uploaded file, what it was used for, its SHA-256) and, if asked, the source drawings
  themselves, with a manifest listing every file and its checksum.
* Project file (.innoclique.zip): everything needed to reopen the project on another computer (drawings, CAD and
  IFC files, scans and the work done on them); DWG files go without the DXF copies made from them, which are made
  again when needed. "Open a saved project" unpacks one as a new project.

Packages and project files are built in the background (they can take minutes on a large project) and kept under
data/deliveries/<project id>/, outside the project folder, so building one does not change the project.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
import shutil
import threading
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

from app.services import ifc_export

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
PROJECTS_DIR = DATA_DIR / "projects"
DELIVERIES_DIR = DATA_DIR / "deliveries"
PROJECT_FILE_FORMAT = "innoclique-project"
PROJECT_FILE_VERSION = 1
MANIFEST_NAME = "innoclique-project.json"
STORED = {".pdf", ".dwg", ".e57", ".laz", ".zip", ".png", ".jpg", ".jpeg", ".bin"}
PROJECT_PARTS = ("project.json", "drawings", "models", "scans", "artifacts")
KEEP_JOBS = 2                                # finished jobs kept per project and kind


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slug(text: str, fallback: str = "project") -> str:
    """A file-name-safe version of a project name."""
    text = re.sub(r"[^\w\- .()]+", "-", str(text or ""), flags=re.UNICODE).strip(" .-")
    return re.sub(r"\s+", " ", text)[:80] or fallback


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------------------------------------------
# Component rows (shared by the CSV, the report and the package)
# ---------------------------------------------------------------------------------------------------------------

COMPONENT_COLUMNS = ["GlobalId", "ElementId", "IfcClass", "Name", "Type", "Component", "Level", "Room", "Tag",
                     "Length_mm", "Width_mm", "Height_mm", "Volume_m3", "Material", "SourceDrawing", "CADLayer",
                     "CADEntity", "CADHandle", "DetectedBy", "HeightBasis", "MinimumLOD", "Specification"]


def component_rows(model: dict[str, Any], project_id: str, lod: int) -> list[dict[str, Any]]:
    rooms = ifc_export._rooms_by_storey(model)
    rows = []
    for e in ifc_export.select_elements(model, lod):
        st = e.get("storey") or {}
        dims = e.get("dimensions_mm") or {}
        cad = e.get("cad") or {}
        opening = e.get("opening") or {}
        schedule = opening.get("schedule") or {}
        cls, _ = ifc_export.ifc_class(e, "IFC4")
        if e.get("element_type") in ("door", "window", "opening") and lod < 300:
            cls = "IfcWall"
        elif e.get("element_type") == "opening":
            cls = "(opening: wall above / below)"
        material, _ = ifc_export.material_of(e, cls)
        mesh = e.get("mesh") or {}
        volume = ifc_export.mesh_volume_m3(mesh.get("vertices") or [], mesh.get("faces") or [])
        spec = "; ".join(f"{k}: {v}" for k, v in schedule.items()
                         if k in ("Door type", "Configuration", "Structural opening", "Fire rating", "Size (schedule)",
                                  "Operation", "Frame Material", "Leaf Material"))
        rows.append({
            "GlobalId": ifc_export.stable_guid(project_id, e["element_id"]),
            "ElementId": e["element_id"], "IfcClass": cls, "Name": ifc_export.element_name(e),
            "Type": e.get("element_type"), "Component": e.get("component"),
            "Level": ifc_export.level_text(st.get("base_level_key"), st.get("base_elevation_mm")),
            "Room": ifc_export.room_of(e, rooms) or "", "Tag": opening.get("tag") or "",
            "Length_mm": _num(opening.get("width_mm") or dims.get("length")),
            "Width_mm": _num(opening.get("thickness_mm") or dims.get("thickness")),
            "Height_mm": _num((opening.get("head_mm") - (opening.get("sill_mm") or 0))
                              if opening.get("head_mm") else dims.get("height")),
            "Volume_m3": round(volume, 3) if volume else "", "Material": material,
            "SourceDrawing": e.get("drawing_title") or (e.get("provenance") or {}).get("file") or "",
            "CADLayer": cad.get("layer") or (e.get("provenance") or {}).get("layer") or "",
            "CADEntity": cad.get("entity") or "", "CADHandle": cad.get("handle") or "",
            "DetectedBy": e.get("detected_by") or "", "HeightBasis": e.get("height_status") or "",
            "MinimumLOD": ifc_export.min_lod(e), "Specification": spec,
        })
    return rows


def _num(value: Any) -> Any:
    if isinstance(value, (int, float)) and value:
        return round(float(value), 1)
    return ""


def csv_text(rows: list[dict[str, Any]], columns: list[str]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    return "﻿" + out.getvalue()            # BOM: Excel reads the file as UTF-8


def schedule_rows(model: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    rooms = ifc_export._rooms_by_storey(model)
    rows = []
    for e in model.get("elements") or []:
        if e.get("element_type") != kind:
            continue
        o = e.get("opening") or {}
        st = e.get("storey") or {}
        s = o.get("schedule") or {}
        rows.append({
            "Mark": o.get("tag") or "", "Type": o.get("door_type") or s.get("Door type") or "",
            "Level": ifc_export.level_text(st.get("base_level_key"), st.get("base_elevation_mm")),
            "Room": ifc_export.room_of(e, rooms) or "",
            "Width_mm": _num(o.get("width_mm")), "Height_mm": _num((o.get("head_mm") or 0) - (o.get("sill_mm") or 0)),
            "Sill_mm": _num(o.get("sill_mm")) if o.get("sill_mm") else (0 if o else ""),
            "Leaves": o.get("leaves") or "", "Fire rating": s.get("Fire rating") or "",
            "Configuration": s.get("Configuration") or s.get("Operation") or "",
            "Frame": s.get("Frame Material") or "", "Leaf / glazing": s.get("Leaf Material") or s.get("Glazing") or "",
            "Height from": o.get("height_source") or "", "Source drawing": e.get("drawing_title") or "",
            "GlobalId": ifc_export.stable_guid(model.get("project_id") or "", e["element_id"]),
        })
    rows.sort(key=lambda r: (r["Level"], str(r["Mark"])))
    return rows


SCHEDULE_COLUMNS = ["Mark", "Type", "Level", "Room", "Width_mm", "Height_mm", "Sill_mm", "Leaves", "Fire rating",
                    "Configuration", "Frame", "Leaf / glazing", "Height from", "Source drawing", "GlobalId"]


def room_rows(model: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for room in model.get("rooms") or []:
        st = room.get("storey") or {}
        b = room.get("bounds_mm")
        area = abs(b[2] - b[0]) * abs(b[3] - b[1]) / 1e6 if b else None
        rows.append({"Room": room.get("name") or "",
                     "Level": ifc_export.level_text(st.get("base_level_key"), st.get("base_elevation_mm")),
                     "Size_m": f"{abs(b[2] - b[0]) / 1000:.2f} x {abs(b[3] - b[1]) / 1000:.2f}" if b else "",
                     "Area_m2": round(area, 1) if area else "", "Name from": room.get("source") or "",
                     "Bounds from": room.get("bounds_basis") or "", "Source drawing": room.get("drawing_title") or ""})
    rows.sort(key=lambda r: (r["Level"], r["Room"]))
    return rows


ROOM_COLUMNS = ["Room", "Level", "Size_m", "Area_m2", "Name from", "Bounds from", "Source drawing"]


# ---------------------------------------------------------------------------------------------------------------
# Project report
# ---------------------------------------------------------------------------------------------------------------

def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _table(columns: list[str], rows: list[list[Any]], cls: str = "") -> str:
    if not rows:
        return '<p class="none">None in this model.</p>'
    head = "".join(f"<th>{_e(c)}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{_e(v)}</td>" for v in row) + "</tr>" for row in rows)
    return f'<table class="{cls}"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


def project_report_html(model: dict[str, Any], project: dict[str, Any], *, lod: int = 400,
                        scans: list[dict[str, Any]] | None = None) -> str:
    project_id = project.get("id") or model.get("project_id") or ""
    rows = component_rows(model, project_id, lod)
    elements = ifc_export.select_elements(model, lod)
    storeys = ifc_export._storey_list(model)
    slabs = model.get("slabs") or []

    # quantities by element type
    by_type: dict[str, dict[str, float]] = {}
    for e, row in zip(elements, rows):
        t = str(e.get("element_type") or "other")
        q = by_type.setdefault(t, {"count": 0, "length": 0.0, "volume": 0.0})
        q["count"] += 1
        if t in ("wall", "parapet", "railing") and isinstance(row["Length_mm"], (int, float)):
            q["length"] += row["Length_mm"] / 1000
        if isinstance(row["Volume_m3"], (int, float)):
            q["volume"] += row["Volume_m3"]
    slab_area = {s.get("level_key"): sum(abs(ifc_export._area2(p)) for p in ifc_export._slab_cells(s)) / 1e6
                 for s in slabs}
    floor_area = sum(a for s, a in zip(slabs, slab_area.values()) if (s.get("role") or "floor") == "floor")

    storey_rows = []
    for s in storeys:
        own = [e for e in elements if (e.get("storey") or {}).get("base_level_key") == s["key"]]
        count = lambda t: sum(1 for e in own if e.get("element_type") == t)
        n_rooms = sum(1 for r in model.get("rooms") or [] if (r.get("storey") or {}).get("base_level_key") == s["key"])
        storey_rows.append([ifc_export.level_text(s["key"], s["elevation"]), f"{s['elevation'] / 1000:+.3f}",
                            f"{s['height'] / 1000:.2f}", s.get("title") or "", count("wall"), count("column"),
                            count("door"), count("window"), n_rooms,
                            f"{slab_area[s['key']]:.0f}" if slab_area.get(s["key"]) else ""])
    type_rows = [[t, int(q["count"]), f"{q['length']:.1f}" if q["length"] else "",
                  f"{q['volume']:.1f}" if q["volume"] else ""]
                 for t, q in sorted(by_type.items(), key=lambda kv: -kv[1]["count"])]

    doors = schedule_rows(model, "door")
    windows = schedule_rows(model, "window")
    door_table = _table(["Mark", "Type", "Level", "Room", "Size (mm)", "Fire rating", "Configuration", "Height from"],
                        [[d["Mark"], d["Type"], d["Level"], d["Room"], f"{d['Width_mm']} x {d['Height_mm']}",
                          d["Fire rating"], d["Configuration"], d["Height from"]] for d in doors])
    window_table = _table(["Mark", "Level", "Room", "Size (mm)", "Sill (mm)", "Operation", "Glazing"],
                          [[d["Mark"], d["Level"], d["Room"], f"{d['Width_mm']} x {d['Height_mm']}", d["Sill_mm"],
                            d["Configuration"], d["Leaf / glazing"]] for d in windows])
    room_table = _table(["Room", "Level", "Size (m)", "Area (m²)", "Name from"],
                        [[r["Room"], r["Level"], r["Size_m"], r["Area_m2"], r["Name from"]] for r in room_rows(model)])

    equipment: dict[tuple[str, str], int] = {}
    for e in model.get("elements") or []:
        if e.get("element_type") in ("furniture", "fixture", "equipment"):
            st = e.get("storey") or {}
            k = (str(e.get("component") or "item"), ifc_export.level_text(st.get("base_level_key"),
                                                                           st.get("base_elevation_mm")))
            equipment[k] = equipment.get(k, 0) + 1
    equipment_table = _table(["Component", "Level", "Count", "IFC class"],
                             [[c, lvl, n, ifc_export.ifc_class({"element_type": "furniture", "component": c},
                                                                "IFC4")[0]]
                              for (c, lvl), n in sorted(equipment.items())])

    source = model.get("source") or {}
    used = source.get("files") or []
    excluded = model.get("excluded_plans") or []
    reasons: dict[str, int] = {}
    for x in excluded:
        reasons[x.get("reason") or "not used"] = reasons.get(x.get("reason") or "not used", 0) + 1
    scan_blocks = []
    for scan in scans or []:
        summary = (scan.get("check") or {}).get("summary") or {}
        counts = summary.get("counts") or {}
        if not counts:
            continue
        pipe_sum = summary.get("pipes") or {}
        scan_blocks.append([scan.get("filename"), counts.get("matches", 0), counts.get("deviates", 0),
                            counts.get("missing", 0), counts.get("not_scanned", 0), summary.get("extra_objects", 0),
                            f"{pipe_sum.get('runs', 0)} ({pipe_sum.get('length_m', 0)} m)" if pipe_sum else "—",
                            f"{(summary.get('deviation_mm') or {}).get('median', '')} mm"])
    lod_notes = model.get("lod_notes") or {}
    tiles = [("Storeys", len(storeys)), ("Elements", len(elements)),
             ("Walls", f"{by_type.get('wall', {}).get('length', 0):.0f} m"),
             ("Floor area", f"{floor_area:,.0f} m²"), ("Doors", len(doors)), ("Windows", len(windows)),
             ("Rooms", len(model.get("rooms") or [])),
             ("Equipment and furniture", sum(equipment.values()))]
    generated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    limitations = model.get("limitations") or []

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>{_e(project.get('name'))} · project report</title>
<style>
:root {{ --ink:#0f172a; --muted:#64748b; --line:#e2e8f0; --accent:#0e7490; }}
* {{ box-sizing:border-box; }}
body {{ font:13px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; color:var(--ink); margin:0; background:#f8fafc; }}
main {{ max-width:1100px; margin:0 auto; padding:32px 28px 60px; background:#fff; }}
header {{ border-bottom:3px solid var(--accent); padding-bottom:14px; margin-bottom:22px; }}
h1 {{ font-size:26px; margin:0 0 4px; }} h2 {{ font-size:17px; margin:30px 0 10px; color:var(--accent); }}
.sub {{ color:var(--muted); }}
.tiles {{ display:grid; grid-template-columns:repeat(4,1fr); gap:10px; }}
.tile {{ border:1px solid var(--line); border-radius:8px; padding:10px 12px; }}
.tile b {{ display:block; font-size:20px; }} .tile span {{ color:var(--muted); font-size:12px; }}
table {{ width:100%; border-collapse:collapse; margin:6px 0 10px; font-size:12px; }}
th {{ text-align:left; background:#f1f5f9; font-weight:600; }}
th,td {{ border-bottom:1px solid var(--line); padding:5px 7px; vertical-align:top; }}
.none {{ color:var(--muted); font-style:italic; }}
ul {{ margin:4px 0; padding-left:20px; }} li {{ margin:2px 0; }}
.note {{ background:#f1f5f9; border-left:3px solid var(--accent); padding:8px 12px; margin:10px 0; }}
@media print {{ body {{ background:#fff; }} main {{ padding:0; }} h2 {{ break-after:avoid; }} tr {{ break-inside:avoid; }} }}
</style></head><body><main>
<header><h1>{_e(project.get('name'))}</h1>
<div class="sub">Project report · generated {_e(generated)} by Innoclique · model at LOD {lod} ·
source: {_e(source.get('type') or 'drawings').upper()} · project id {_e(project_id)}</div></header>

<div class="tiles">{''.join(f'<div class="tile"><b>{_e(v)}</b><span>{_e(k)}</span></div>' for k, v in tiles)}</div>
<div class="note">{_e(lod_notes.get(str(lod)) or '')}</div>

<h2>Storeys</h2>
{_table(["Level", "Elevation (m)", "Height (m)", "Plan", "Walls", "Columns", "Doors", "Windows", "Rooms", "Slab area (m²)"], storey_rows)}

<h2>Elements and quantities (LOD {lod})</h2>
{_table(["Element type", "Count", "Length (m)", "Volume (m³)"], type_rows)}
<p class="sub">Lengths and volumes are measured from the model's geometry. Slab thickness is {('as drawn' if any(s.get('thickness_mm') for s in slabs) else f'not on the drawings ({ifc_export.DEFAULT_SLAB_MM:.0f} mm assumed in the IFC export)')}.</p>

<h2>Door schedule ({len(doors)})</h2>
{door_table}
<h2>Window schedule ({len(windows)})</h2>
{window_table}
<h2>Rooms ({len(model.get('rooms') or [])})</h2>
{room_table}
<h2>Equipment and furniture</h2>
{equipment_table}

<h2>Scan checks</h2>
{_table(["Scan", "Match", "Off position / size", "Not found", "Outside scanned area", "Not in the model", "Pipes found", "Median distance"], scan_blocks) if scan_blocks else '<p class="none">No scan has been checked against this model yet.</p>'}

<h2>Source drawings</h2>
<p>The model was built from {len(used)} file(s):</p>
<ul>{''.join(f'<li>{_e(f)}</li>' for f in used) or '<li class="none">none listed</li>'}</ul>
{('<p>' + str(len(excluded)) + ' other drawing(s) were not used for the 3D model:</p><ul>' + ''.join(f'<li>{n} × {_e(r)}</li>' for r, n in reasons.items()) + '</ul>') if excluded else ''}

<h2>What the model is based on, and its limits</h2>
<ul>{''.join(f'<li>{_e(x)}</li>' for x in limitations) or '<li class="none">none recorded</li>'}</ul>
<h2>Levels of development</h2>
<ul>{''.join(f'<li><b>LOD {k}</b>: {_e(v)}</li>' for k, v in sorted(lod_notes.items()))}</ul>
</main></body></html>
"""


# ---------------------------------------------------------------------------------------------------------------
# Background jobs (delivery package, project file)
# ---------------------------------------------------------------------------------------------------------------

_JOBS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


def _job_dir(project_id: str, job_id: str) -> Path:
    return DELIVERIES_DIR / project_id / job_id


def _save_status(job: dict[str, Any]) -> None:
    path = _job_dir(job["project_id"], job["id"]) / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(job, indent=1), encoding="utf-8")
    for attempt in range(20):
        try:
            tmp.replace(path)
            return
        except PermissionError:                 # Windows: a reader has the file open
            time.sleep(0.05 * (attempt + 1))
    tmp.unlink(missing_ok=True)


def job_status(project_id: str, job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        live = _JOBS.get(job_id)
        if live is not None and live["project_id"] == project_id:
            return dict(live)
    path = _job_dir(project_id, job_id) / "status.json"
    if not path.is_file():
        return None
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if job.get("state") == "running":           # the server stopped while it ran
        job["state"] = "failed"
        job["error"] = "Stopped before it finished (the server was restarted). Start it again."
    return job


def list_jobs(project_id: str, kind: str | None = None) -> list[dict[str, Any]]:
    folder = DELIVERIES_DIR / project_id
    jobs = []
    if folder.is_dir():
        for child in folder.iterdir():
            job = job_status(project_id, child.name) if child.is_dir() else None
            if job and (kind is None or job.get("kind") == kind):
                jobs.append(job)
    jobs.sort(key=lambda j: j.get("started_at") or "", reverse=True)
    return jobs


def _prune(project_id: str, kind: str) -> None:
    finished = [j for j in list_jobs(project_id, kind) if j.get("state") != "running"]
    for job in finished[KEEP_JOBS:]:
        shutil.rmtree(_job_dir(project_id, job["id"]), ignore_errors=True)


def start_job(kind: str, project_id: str, folder: Path, options: dict[str, Any],
              work: Callable[[dict[str, Any], Callable[[str, float], None]], Path]) -> dict[str, Any]:
    with _LOCK:
        for job in _JOBS.values():
            if job["project_id"] == project_id and job["kind"] == kind and job["state"] == "running":
                return dict(job)
        job = {"id": uuid4().hex[:12], "kind": kind, "project_id": project_id, "state": "running",
               "started_at": now(), "finished_at": None, "progress": 0.0, "detail": "Starting...",
               "options": options, "file": None, "size_bytes": None, "error": None, "summary": None}
        _JOBS[job["id"]] = job
    _prune(project_id, kind)
    _save_status(job)

    last = [0.0]

    def step(detail: str, fraction: float) -> None:
        with _LOCK:
            job["detail"] = detail
            job["progress"] = round(max(0.0, min(1.0, fraction)), 3)
        if time.time() - last[0] > 1.0:
            last[0] = time.time()
            _save_status(dict(job))

    def run() -> None:
        try:
            out = work(job, step)
            with _LOCK:
                job.update(state="done", progress=1.0, detail="Ready", file=out.name,
                           size_bytes=out.stat().st_size, finished_at=now())
        except Exception as exc:              # noqa: BLE001 - reported to the user
            traceback.print_exc()
            with _LOCK:
                job.update(state="failed", error=str(exc) or exc.__class__.__name__, finished_at=now())
        _save_status(dict(job))
        with _LOCK:
            _JOBS.pop(job["id"], None)

    threading.Thread(target=run, name=f"{kind}-{job['id']}", daemon=True).start()
    return dict(job)


def job_file(project_id: str, job_id: str) -> Path | None:
    job = job_status(project_id, job_id)
    if not job or job.get("state") != "done" or not job.get("file"):
        return None
    path = _job_dir(project_id, job_id) / job["file"]
    return path if path.is_file() else None


# ---------------------------------------------------------------------------------------------------------------
# Delivery package
# ---------------------------------------------------------------------------------------------------------------

def _uploaded_files(folder: Path, project: dict[str, Any]) -> list[dict[str, Any]]:
    """Every file the client uploaded (not the DXF copies made from DWG files)."""
    out = []
    for record in project.get("drawings") or []:
        out.append({"kind": "PDF drawing", "filename": record.get("filename"),
                    "path": folder / "drawings" / str(record.get("stored_filename"))})
    for record in project.get("models") or []:
        if record.get("generated_from") == "scan":
            continue                                  # made here from the scan (the scan is listed with the scans)
        stored = record.get("converted_from") or record.get("stored_filename")
        out.append({"kind": f"{str(record.get('model_type') or 'model').upper()} model"
                    if not record.get("converted_from") else "DWG drawing",
                    "filename": record.get("filename"), "path": folder / "models" / str(stored)})
    return [f for f in out if f["filename"]]


def source_references(folder: Path, project: dict[str, Any], model: dict[str, Any]) -> list[dict[str, Any]]:
    source_files = set((model.get("source") or {}).get("files") or [])
    plans = {s.get("drawing_title") for s in model.get("storeys") or []}
    schedules = set()
    for e in model.get("elements") or []:
        sheet = ((e.get("opening") or {}).get("schedule") or {}).get("Schedule sheet")
        if sheet:
            schedules.add(sheet)
    excluded = {x.get("drawing_title"): x.get("reason") for x in model.get("excluded_plans") or []}
    element_count: dict[str, int] = {}
    for e in model.get("elements") or []:
        title = e.get("drawing_title")
        if title:
            element_count[title] = element_count.get(title, 0) + 1
    rows = []
    for f in _uploaded_files(folder, project):
        name = f["filename"]
        if name in plans:
            use = "3D model: storey plan"
        elif name in schedules:
            use = "3D model: door / window schedule"
        elif name in source_files:
            use = "3D model"
        elif name in excluded:
            use = f"not used: {excluded[name]}"
        else:
            use = "reference (not used for the 3D model)"
        rows.append({**f, "used_for": use, "elements": element_count.get(name, 0),
                     "used": use.startswith("3D model"), "exists": f["path"].is_file(),
                     "size_bytes": f["path"].stat().st_size if f["path"].is_file() else None})
    return rows


SOURCE_COLUMNS = ["File", "Kind", "Used for", "Elements read from it", "Size (bytes)", "SHA-256", "In this package"]


def scan_pipes(folder: Path, scans: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """The pipes found by the latest finished scan check that looked for them: (pipes, fittings, scan file name)."""
    best = None
    for scan in scans or []:
        check = scan.get("check") or {}
        if check.get("state") != "done" or not ((check.get("summary") or {}).get("pipes") or {}).get("runs"):
            continue
        if best is None or str(check.get("finished_at") or "") > str((best.get("check") or {}).get("finished_at") or ""):
            best = scan
    if best is None:
        return [], [], None
    try:
        result = json.loads((folder / "artifacts" / "scan_check" / str(best.get("id")) / "result.json")
                            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], [], None
    return result.get("pipes") or [], result.get("fittings") or [], best.get("filename")


def build_package(folder: Path, project: dict[str, Any], model: dict[str, Any], options: dict[str, Any],
                  out_dir: Path, step: Callable[[str, float], None], scans: list[dict[str, Any]]) -> Path:
    project_id = project.get("id") or model.get("project_id") or ""
    name = slug(project.get("name") or "project")
    lod = int(options.get("lod") or 400)
    schemas = [s for s in (options.get("schemas") or ["IFC4"]) if s in ifc_export.SCHEMAS] or ["IFC4"]
    rooms = bool(options.get("rooms", True))
    furniture = bool(options.get("furniture", True))
    sources = options.get("sources") or "used"            # used | all | none
    pipes, fittings, pipe_source = scan_pipes(folder, scans) if options.get("pipes", True) else ([], [], None)
    root = f"{name} - delivery LOD {lod}"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name} - delivery LOD {lod}.zip"
    tmp = target.with_suffix(".partial")
    manifest_files: list[dict[str, Any]] = []
    summaries: dict[str, Any] = {}

    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        def put_text(arcname: str, text: str, what: str) -> None:
            data = text.encode("utf-8")
            z.writestr(f"{root}/{arcname}", data)
            manifest_files.append({"path": arcname, "what": what, "size_bytes": len(data),
                                   "sha256": hashlib.sha256(data).hexdigest()})

        for i, schema in enumerate(schemas):
            step(f"Writing the IFC model ({schema})", 0.05 + 0.3 * i / len(schemas))
            text, summary = ifc_export.export_ifc(model, project_name=project.get("name") or name,
                                                  project_id=project_id, lod=lod, schema=schema, rooms=rooms,
                                                  furniture=furniture, file_name=f"{name}-LOD{lod}-{schema}.ifc",
                                                  pipes=pipes, fittings=fittings, pipe_source=pipe_source)
            summaries[schema] = summary
            put_text(f"model/{name}-LOD{lod}-{schema}.ifc", text, f"BIM model, {schema}, LOD {lod}")

        if any((e.get("detected_by") == "scan") for e in model.get("elements") or []):
            from app.services import usd_export
            step("Writing the OpenUSD scene", 0.36)
            put_text(f"model/{name}.usda", usd_export.export_usda(model, project_name=project.get("name") or name),
                     "OpenUSD scene: every element a separate object (NVIDIA Omniverse, Isaac Sim, Blender, Unreal)")
            put_text("reports/quantity-takeoff.csv",
                     csv_text(usd_export.quantity_rows(model), ["category", "component", "count", "length_m", "height_m"]),
                     "quantity take-off by category and component (open in Excel)")
            notes = [{"mark": e.get("mark"), "category": e.get("category"), "name": e.get("name"),
                      "status": (e.get("scan_support") or {}).get("status"),
                      "measured_share": (e.get("scan_support") or {}).get("measured_share"),
                      "how": (e.get("provenance") or {}).get("method")}
                     for e in model.get("elements") or [] if e.get("scan_support")]
            notes.sort(key=lambda r: (r["measured_share"] if r["measured_share"] is not None else 1.0))
            put_text("reports/review-notes.csv",
                     csv_text(notes, ["mark", "category", "name", "status", "measured_share", "how"]),
                     "review notes: what each element is, and how much of it was measured or inferred")
        step("Writing the reports", 0.4)
        report = project_report_html(model, project, lod=lod, scans=scans)
        put_text("reports/project-report.html", report, "project report (open in a browser; print to PDF)")
        put_text("reports/components.csv", csv_text(component_rows(model, project_id, lod), COMPONENT_COLUMNS),
                 "component schedule: every element with its IFC GlobalId and source")
        put_text("reports/door-schedule.csv", csv_text(schedule_rows(model, "door"), SCHEDULE_COLUMNS),
                 "door schedule")
        put_text("reports/window-schedule.csv", csv_text(schedule_rows(model, "window"), SCHEDULE_COLUMNS),
                 "window schedule")
        put_text("reports/rooms.csv", csv_text(room_rows(model), ROOM_COLUMNS), "rooms")

        for scan in scans:
            result_dir = folder / "artifacts" / "scan_check" / str(scan.get("id"))
            stem = slug(Path(str(scan.get("filename") or scan.get("id"))).stem, "scan")
            for fname, label in (("report.html", "scan validation report"), ("elements.csv", "scan check by element"),
                                 ("pipes.csv", "pipes found in the scan")):
                path = result_dir / fname
                if path.is_file():
                    data = path.read_bytes()
                    arc = f"scan-checks/{stem}-{fname}"
                    z.writestr(f"{root}/{arc}", data)
                    manifest_files.append({"path": arc, "what": f"{label}: {scan.get('filename')}",
                                           "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})

        step("Listing the source drawings", 0.5)
        refs = source_references(folder, project, model)
        include = [r for r in refs if r["exists"] and (sources == "all" or (sources == "used" and r["used"]))]
        total = sum(r["size_bytes"] or 0 for r in include) or 1
        done = 0
        rows = []
        for r in refs:
            digest = ""
            if r["exists"] and (r["used"] or r in include):
                digest = sha256(r["path"])
            packed = r in include
            if packed:
                step(f"Adding {r['filename']}", 0.5 + 0.45 * done / total)
                arc = f"sources/files/{r['filename']}"
                suffix = Path(r["filename"]).suffix.lower()
                z.write(r["path"], f"{root}/{arc}",
                        compress_type=zipfile.ZIP_STORED if suffix in STORED else zipfile.ZIP_DEFLATED)
                manifest_files.append({"path": arc, "what": f"source: {r['used_for']}", "size_bytes": r["size_bytes"],
                                       "sha256": digest})
                done += r["size_bytes"] or 0
            rows.append({"File": r["filename"], "Kind": r["kind"], "Used for": r["used_for"],
                         "Elements read from it": r["elements"] or "", "Size (bytes)": r["size_bytes"] or "",
                         "SHA-256": digest, "In this package": "yes" if packed else "no"})
        put_text("sources/source-files.csv", csv_text(rows, SOURCE_COLUMNS),
                 "every uploaded file: what it was used for, its checksum, whether it is in this package")

        step("Writing the manifest", 0.97)
        manifest = {
            "format": "innoclique-delivery", "version": 1, "project": {"id": project_id, "name": project.get("name")},
            "generated_at": now(), "generator": f"{ifc_export.APP_NAME} {ifc_export.APP_VERSION}",
            "lod": lod, "ifc": summaries, "options": {"schemas": schemas, "rooms": rooms, "furniture": furniture,
                                                       "sources": sources},
            "model": {"source": (model.get("source") or {}).get("type"), "elements": len(model.get("elements") or []),
                      "storeys": len(model.get("storeys") or []), "rooms": len(model.get("rooms") or [])},
            "files": manifest_files,
        }
        z.writestr(f"{root}/manifest.json", json.dumps(manifest, indent=1, ensure_ascii=False))
        z.writestr(f"{root}/README.txt", _readme(project, lod, schemas, summaries, sources))
    tmp.replace(target)
    return target


def _readme(project: dict[str, Any], lod: int, schemas: list[str], summaries: dict[str, Any], sources: str) -> str:
    lines = [
        f"{project.get('name')} - BIM delivery package (LOD {lod})",
        f"Made by Innoclique on {datetime.now(timezone.utc).strftime('%d %b %Y %H:%M UTC')}.",
        "",
        "model/       the BIM model as IFC (" + ", ".join(schemas) + ")",
        "reports/     project report (open project-report.html in a browser; File > Print to save a PDF),",
        "             component schedule, door and window schedules, rooms (CSV, open in Excel)",
        "scan-checks/ scan validation reports, when a site scan was checked against the model",
        "sources/     source-files.csv: every uploaded drawing, what it was used for and its SHA-256",
        "             files/: " + ({"used": "the drawings the model was built from",
                                    "all": "every uploaded drawing and model file",
                                    "none": "(not included in this package)"}[sources]),
        "manifest.json  every file in the package with its size and SHA-256 checksum",
        "",
        "Opening the IFC model",
        "- Revit: File > Open > IFC (or Insert > Link IFC to coordinate with your own model). Revit 2022 and",
        "  later read IFC4; use the IFC2X3 file with older versions. Walls, slabs, columns, doors, windows,",
        "  stairs, railings and rooms come in as their Revit categories; equipment as mechanical / electrical",
        "  equipment or plumbing fixtures (IFC4), furniture as furniture.",
        "- Archicad, Tekla, Navisworks, Solibri, BIMcollab Zoom, BIMvision and other IFC viewers open either file.",
        "- Each element keeps a stable GlobalId, the same in every export of this project, and carries the",
        "  property set Innoclique_Source: the drawing, CAD layer, entity and handle it was read from.",
        "",
        "What was written:",
    ]
    for schema, s in summaries.items():
        by = ", ".join(f"{n} {c[3:]}" for c, n in list(s["by_class"].items())[:10])
        lines.append(f"- {schema}: {s['products']} objects on {s['storeys']} storeys ({by})")
    lines += ["", "The model is generated from the drawings: check the project report's limits section before using",
              "it for construction. Sizes the drawings do not give (slab thickness, some heights) are assumed and",
              "marked as such in each element's properties."]
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------------------------------------------
# Project file: save and reopen
# ---------------------------------------------------------------------------------------------------------------

def _project_members(folder: Path, project: dict[str, Any]) -> list[Path]:
    """The files that make up the project, without regenerable copies (DXF made from DWG) and temporary files."""
    converted = {str(m.get("stored_filename")) for m in project.get("models") or [] if m.get("converted_from")}
    out = []
    for part in PROJECT_PARTS:
        base = folder / part
        if base.is_file():
            out.append(base)
            continue
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(folder)
            if rel.parts[0] == "models" and path.name in converted:
                continue
            if path.suffix in (".tmp", ".partial") or ".tmp" in path.suffixes or path.name == "model.json" \
                    and rel.parts[:2] == ("artifacts", "scan_check"):
                continue
            out.append(path)
    return out


def save_project(folder: Path, project: dict[str, Any], out_dir: Path, step: Callable[[str, float], None]) -> Path:
    members = _project_members(folder, project)
    total = sum(p.stat().st_size for p in members) or 1
    name = slug(project.get("name") or "project")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name}.innoclique.zip"
    tmp = target.with_suffix(".partial")
    converted = [m for m in project.get("models") or [] if m.get("converted_from")]
    manifest = {"format": PROJECT_FILE_FORMAT, "version": PROJECT_FILE_VERSION, "saved_at": now(),
                "generator": f"{ifc_export.APP_NAME} {ifc_export.APP_VERSION}",
                "project": {"id": project.get("id"), "name": project.get("name"),
                            "project_type": project.get("project_type"), "created_at": project.get("created_at")},
                "counts": {"drawings": len(project.get("drawings") or []), "models": len(project.get("models") or []),
                           "scans": len(project.get("scans") or []), "files": len(members)},
                "notes": ([f"{len(converted)} DWG file(s) are saved without the DXF copies made from them; "
                           "they are converted again when the model is regenerated."] if converted else [])}
    done = 0
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        z.writestr(MANIFEST_NAME, json.dumps(manifest, indent=1, ensure_ascii=False))
        for path in members:
            rel = path.relative_to(folder).as_posix()
            step(f"Saving {rel}", 0.02 + 0.96 * done / total)
            z.write(path, rel, compress_type=zipfile.ZIP_STORED if path.suffix.lower() in STORED
                    else zipfile.ZIP_DEFLATED)
            done += path.stat().st_size
    tmp.replace(target)
    return target


class ProjectFileError(ValueError):
    pass


def open_project(archive: Path, projects_dir: Path = PROJECTS_DIR) -> dict[str, Any]:
    """Unpack a saved project file as a new project; returns its project.json."""
    try:
        z = zipfile.ZipFile(archive)
    except zipfile.BadZipFile:
        raise ProjectFileError("This is not an Innoclique project file (not a ZIP archive).") from None
    with z:
        names = z.namelist()
        if MANIFEST_NAME not in names or "project.json" not in names:
            raise ProjectFileError("This ZIP is not an Innoclique project file: it has no innoclique-project.json "
                                   "(save one with 'Save project file' under the 3D model).")
        manifest = json.loads(z.read(MANIFEST_NAME).decode("utf-8"))
        if manifest.get("format") != PROJECT_FILE_FORMAT:
            raise ProjectFileError("This ZIP is not an Innoclique project file.")
        if int(manifest.get("version") or 0) > PROJECT_FILE_VERSION:
            raise ProjectFileError("This project file was saved by a newer version of Innoclique.")
        project = json.loads(z.read("project.json").decode("utf-8"))
        old_id = str(project.get("id") or "")
        new_id = str(uuid4())
        target = projects_dir / new_id
        partial = projects_dir.parent / "tmp" / f"{new_id}.partial"     # outside the list of projects
        partial.mkdir(parents=True)
        try:
            for info in z.infolist():
                name = info.filename
                if info.is_dir() or name == MANIFEST_NAME:
                    continue
                parts = Path(name).parts
                if (name.startswith(("/", "\\")) or ".." in parts or ":" in name or not parts
                        or parts[0] not in PROJECT_PARTS):
                    continue                    # only the project's own folders, nothing outside them
                dest = partial.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 4 * 1024 * 1024)
            existing = set()
            for other in projects_dir.iterdir():
                try:
                    existing.add(json.loads((other / "project.json").read_text("utf-8")).get("name"))
                except (OSError, ValueError):
                    pass
            project["saved_from"] = {"project_id": old_id, "created_at": project.get("created_at"),
                                     "saved_at": manifest.get("saved_at")}
            project["id"] = new_id
            project["created_at"] = datetime.now(timezone.utc).isoformat()
            if project.get("name") in existing:
                project["name"] = f"{project.get('name')} (opened {datetime.now().strftime('%d %b %H:%M')})"
            (partial / "project.json").write_text(json.dumps(project, indent=2, ensure_ascii=False), "utf-8")
            status = partial / "artifacts" / "auto_model_status.json"
            if status.is_file() and old_id:
                status.write_text(status.read_text("utf-8").replace(old_id, new_id), "utf-8")
            shutil.move(str(partial), str(target))
        except Exception:
            shutil.rmtree(partial, ignore_errors=True)
            raise
    return project
