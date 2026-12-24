"""
CAD / BIM models uploaded to a project (IFC, DXF) and the building model built from them.

Source priority for the 3D model: IFC (a complete BIM model) > DXF floor plans > PDF
drawings. When a project has IFC or DXF models, its PDF plans are not used for the 3D
model (they would duplicate the same building in another frame); the model says so.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from app.services import height_verification_ledger as ledger_service

IMPORTED_DIR = "imported"
IMPORTER_VERSION = 17            # bump when the readers change, so stored imports are refreshed
SCHEDULE_VERSION = 1             # bump when the schedule reader changes
MODEL_TYPES = {".ifc": "ifc", ".dxf": "dxf"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cad_sheet_role(title: str | None) -> tuple[str, str]:
    """
    What a CAD file is, from its sheet title: "floor_plan" (a storey), "roof_plan" (sets the roof level),
    "services" (a piping / plumbing / MEP drawing: its pipes go on the floor it is drawn for) or "reference"
    (sections, elevations, details, schedules, finishes, site, signage...: kept, not modelled).
    A file whose name says nothing either way is read as a floor plan.
    """
    from app.services.auto_pipeline import NOT_A_FLOOR_PLAN
    from app.services.cad_import import is_roof_plan
    from app.services.cad_pipes import is_services_title

    text = re.sub(r"[_\-.]+", " ", title or "")
    if is_services_title(text):
        if re.search(r"SECTION|ELEVATION|DETAIL|SCHEDULE|LEGEND|SCHEMATIC|DIAGRAM|ISOMETRIC", text, re.IGNORECASE):
            return "reference", "a services schematic, diagram or detail, not a plan"
        return "services", "services (piping) drawing"
    other = NOT_A_FLOOR_PLAN.search(text)
    if other:
        return "reference", f"a {other.group(0).lower()} sheet, not a floor plan"
    if is_roof_plan(text):
        return "roof_plan", "roof plan"
    return "floor_plan", "floor plan"


def _bbox(element: dict[str, Any]) -> tuple[float, float, float, float]:
    xs = [v[0] for v in element["mesh"]["vertices"]]
    ys = [v[1] for v in element["mesh"]["vertices"]]
    return min(xs), min(ys), max(xs), max(ys)


# A model built from a laser scan (scan_model.build) is stored as its finished elements (JSON).
SCAN_MODEL_TYPE = "scanmodel"


def model_records(project: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in project.get("models") or [] if m.get("model_type") in (*MODEL_TYPES.values(), SCAN_MODEL_TYPE)]


def import_project_models(folder: Path, project: dict[str, Any],
                          on_progress: Callable[[str, float], None] | None = None) -> list[dict[str, Any]]:
    """
    Import every uploaded model whose file changed since its last import; returns one line per model.
    on_progress(detail, fraction) reports how far the step is (DWG conversion, then reading the plans).
    """
    from app.services.cad_convert import convert_waiting_dwgs
    from app.services.cad_import import is_roof_plan, quick_slab_level

    def report(detail: str, fraction: float) -> None:
        if on_progress:
            on_progress(detail, fraction)

    results: list = []
    out_dir = Path(folder) / "artifacts" / IMPORTED_DIR
    records = model_records(project)
    roles = {r["id"]: cad_sheet_role(r["filename"]) for r in records if r["model_type"] == "dxf"}
    plans = [r for r in records if roles.get(r["id"], ("model",))[0] not in ("reference", "services")]
    services = [r for r in records if roles.get(r["id"], ("model",))[0] == "services"]
    # Door and window schedules are read too (their sizes, heights and specifications), not modelled.
    from app.services import schedules as schedule_reader

    schedule_sheets = [r for r in records if r["model_type"] == "dxf" and roles.get(r["id"], ("model",))[0] == "reference"
                       and schedule_reader.schedule_kind(r["filename"])] if plans else []
    # DWGs are converted now, and only the sheets the model uses (other reference sheets stay DWG).
    waiting = sum(1 for r in plans + schedule_sheets
                  if r.get("converted_from") and not (Path(folder) / "models" / r["stored_filename"]).is_file())
    waiting += sum(1 for r in services
                   if r.get("converted_from") and not (Path(folder) / "models" / r["stored_filename"]).is_file())
    share = 0.4 if waiting else 0.0             # of the step's bar: converting, then reading
    unconverted = convert_waiting_dwgs(
        folder, plans + schedule_sheets + services,
        lambda done, total, name: report(f"Converting DWG to DXF: {done} of {total} plan and schedule sheet(s) done"
                                         + (f" (latest: {name})" if name else "") + ", several at once...",
                                         share * done / max(total, 1)))
    tops = _storey_tops(folder, [r for r in plans if r["id"] not in unconverted], quick_slab_level, is_roof_plan)
    jobs: list = []
    for record in records:
        source = Path(folder) / "models" / record["stored_filename"]
        target = out_dir / f"{record['id']}.json"
        role, why = roles.get(record["id"], ("model", ""))
        if role == "services":
            continue                                  # read below, after the plans
        if role == "reference":
            target.unlink(missing_ok=True)            # an import from before the sheets were sorted
            if record in schedule_sheets:
                continue                              # read below, after the plans
            results.append({"model_id": record["id"], "title": record["filename"], "status": "reference",
                            "notes": [f"{record['filename']}: {why}; kept as a reference sheet, not modelled."]})
            continue
        if record["id"] in unconverted:
            target.unlink(missing_ok=True)
            results.append({"model_id": record["id"], "title": record["filename"], "status": "failed",
                            "notes": [unconverted[record["id"]]]})
            continue
        sha = _sha256(source)
        top = tops.get(record["id"])
        if target.is_file():
            previous = json.loads(target.read_text("utf-8"))
            if (previous.get("source_sha256") == sha and previous.get("importer_version") == IMPORTER_VERSION
                    and previous.get("top_mm_hint") == top):
                results.append({"model_id": record["id"], "title": record["filename"], "status": "kept",
                                "notes": previous.get("notes", [])})
                continue
        twin = _imported_twin(folder, record, source, sha, top, is_roof_plan)
        if twin is not None:                      # the same plan read before in another upload of the set
            ledger_service.save_json_atomic(target, twin)
            results.append({"model_id": record["id"], "title": record["filename"], "status": "imported",
                            "notes": twin.get("notes", []), "seconds": 0.0, "reused": True})
            continue
        results.append(None)                      # filled in below, in this order
        jobs.append((len(results) - 1, record, sha, target,
                     (record["model_type"], str(source), record["id"], record["filename"], top,
                      is_roof_plan(record["filename"]))))

    # Each file is read on its own, so several are imported at once (in worker processes).
    if jobs:
        report(f"Reading {len(jobs)} CAD plan(s)...", share)
    outcomes = _import_all(
        [job[4] for job in jobs],
        lambda done, total, title, seconds: report(
            f"Reading the CAD plans: {done} of {total} done (latest: {title}, {seconds:.0f} s)",
            share + (1 - share) * done / max(total, 1)))
    for (index, record, sha, target, _), outcome in zip(jobs, outcomes):
        if not outcome.get("ok"):         # a damaged or unsupported file must not stop the other models
            results[index] = {"model_id": record["id"], "title": record["filename"], "status": "failed",
                              "notes": [outcome.get("reason") or "import failed"], "seconds": outcome.get("seconds")}
            continue
        imported = outcome["model"]
        imported["source_sha256"] = sha
        imported["importer_version"] = IMPORTER_VERSION
        ledger_service.save_json_atomic(target, imported)
        results[index] = {"model_id": record["id"], "title": record["filename"], "status": "imported",
                          "notes": imported.get("notes", []), "seconds": outcome.get("seconds")}
    if services:
        report(f"Reading {len(services)} piping / services drawing(s)...", 1.0)
    for record in services:
        results.append(_read_services_sheet(folder, record, out_dir, unconverted.get(record["id"])))
    if schedule_sheets:
        report(f"Reading {len(schedule_sheets)} door / window schedule sheet(s)...", 1.0)
    for record in schedule_sheets:
        results.append(_read_schedule_sheet(folder, record, out_dir, unconverted.get(record["id"])))
    return results


SERVICES_VERSION = 1             # bump when cad_pipes changes, so services drawings are read again


def _read_services_sheet(folder: Path, record: dict[str, Any], out_dir: Path, failure: str | None) -> dict[str, Any]:
    """Read (or reuse) one piping / services drawing; stored beside the imports as <id>.json (source_type services)."""
    import time

    from app.services import cad_pipes

    target = out_dir / f"{record['id']}.json"
    if failure:
        target.unlink(missing_ok=True)
        return {"model_id": record["id"], "title": record["filename"], "status": "failed", "notes": [failure]}
    source = Path(folder) / "models" / record["stored_filename"]
    sha = _sha256(source)
    if target.is_file():
        previous = json.loads(target.read_text("utf-8"))
        if previous.get("source_sha256") == sha and previous.get("services_version") == SERVICES_VERSION:
            return {"model_id": record["id"], "title": record["filename"], "status": "kept",
                    "notes": previous.get("notes", [])}
    t0 = time.time()
    try:
        sheet = cad_pipes.read_services_dxf(source)
    except Exception as exc:                      # a damaged drawing must not stop the model
        target.unlink(missing_ok=True)
        return {"model_id": record["id"], "title": record["filename"], "status": "failed",
                "notes": [f"{record['filename']}: could not be read as a services drawing ({type(exc).__name__}: {exc})"]}
    notes = [f"{record['filename']}: services drawing, {len(sheet['pipes'])} pipe run(s) read "
             f"({sheet['level_note']})."] + [f"{record['filename']}: {n}" for n in sheet["notes"]]
    stored = {"source_type": "services", "model_id": record["id"], "title": record["filename"], **sheet,
              "notes": notes, "source_sha256": sha, "services_version": SERVICES_VERSION}
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_service.save_json_atomic(target, stored)
    return {"model_id": record["id"], "title": record["filename"], "status": "imported", "notes": notes,
            "seconds": round(time.time() - t0, 1)}


def _storey_for_sheet(sheet: dict[str, Any], storeys: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The storey a services drawing is drawn for: the same printed level, else the floor named in both titles."""
    if not storeys:
        return None
    base = sheet.get("base_mm")
    if base is not None:
        near = min(storeys, key=lambda s: abs(float(s.get("base_elevation_mm") or 0) - base))
        if abs(float(near.get("base_elevation_mm") or 0) - base) <= 150:
            return near
    words = lambda t: set(re.findall(r"[A-Z]{3,}", (t or "").upper())) - {"DWG", "DXF", "PLAN", "FLOOR", "LAYOUT",  # noqa: E731
                                                                         "PIPING", "PLUMBING", "MEP", "DRAWING"}
    mine = words(sheet.get("title"))
    scored = sorted(storeys, key=lambda s: -len(mine & words(s.get("drawing_title"))))
    if mine & words(scored[0].get("drawing_title")):
        return scored[0]
    return None


def services_pipes(models: list[dict[str, Any]], storeys: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The pipes of every services drawing, on the storey each is drawn for."""
    from app.services import cad_pipes

    elements, notes = [], []
    for sheet in models:
        if sheet.get("source_type") != "services":
            continue
        storey = _storey_for_sheet(sheet, storeys)
        if storey is None:
            notes.append(f"{sheet['title']}: its floor could not be matched to a plan (no level printed, or none "
                         "the same); its pipes are not in the model.")
            continue
        found = cad_pipes.pipe_elements(sheet, storey, model_id=sheet["model_id"], title=sheet["title"])
        runs = [e for e in found if e["element_type"] == "pipe"]
        assumed = sum(1 for e in runs if e["height_status"] == "assumed_typical")
        notes.append(f"Pipes from {sheet['title']} on {storey.get('base_level_key')}: {len(runs)} run(s), "
                     f"{len(found) - len(runs)} elbow(s) / tee(s) inferred where they meet; sizes and centre-line levels "
                     f"from the labels on the drawing" + (f" ({assumed} with a typical size or level assumed)" if assumed else "")
                     + ".")
        elements += found
    return elements, notes


def _read_schedule_sheet(folder: Path, record: dict[str, Any], out_dir: Path, failure: str | None) -> dict[str, Any]:
    """Read (or reuse) one schedule sheet; the result is stored beside the imports as <id>.schedule.json."""
    import time
    from app.services import schedules as schedule_reader

    line = {"model_id": record["id"], "title": record["filename"], "status": "reference"}
    target = out_dir / f"{record['id']}.schedule.json"
    if failure:
        target.unlink(missing_ok=True)
        return {**line, "notes": [f"{record['filename']}: schedule sheet not read ({failure})."]}
    source = Path(folder) / "models" / record["stored_filename"]
    started = time.perf_counter()
    try:
        sha = _sha256(source)
        sheet = None
        if target.is_file():
            previous = json.loads(target.read_text("utf-8"))
            if previous.get("source_sha256") == sha and previous.get("schedule_version") == SCHEDULE_VERSION:
                sheet = previous
        if sheet is None:
            sheet = schedule_reader.read_schedule_sheet(source, record["filename"])
            sheet.update(source_sha256=sha, schedule_version=SCHEDULE_VERSION, model_id=record["id"])
            out_dir.mkdir(parents=True, exist_ok=True)
            ledger_service.save_json_atomic(target, sheet)
    except Exception as exc:                  # a schedule that cannot be read leaves typical heights
        target.unlink(missing_ok=True)
        return {**line, "notes": [f"{record['filename']}: schedule sheet could not be read ({type(exc).__name__})."]}
    listed = [f"{len(sheet.get('doors') or {})} doors" if sheet.get("doors") else None,
              f"{len(sheet.get('windows') or {})} windows" if sheet.get("windows") else None]
    listed = [x for x in listed if x]
    return {**line, "seconds": round(time.perf_counter() - started, 1),
            "notes": [f"{record['filename']}: schedule sheet read ({', '.join(listed) or 'nothing listed'}); "
                      "its sizes, heights and specifications are given to the plans' tagged doors and windows."]}


def load_schedules(folder: Path, project: dict[str, Any]) -> dict[str, Any]:
    """The door and window schedules read for this project, merged."""
    from app.services import schedules as schedule_reader

    out_dir = Path(folder) / "artifacts" / IMPORTED_DIR
    sheets = []
    for record in model_records(project):
        path = out_dir / f"{record['id']}.schedule.json"
        if path.is_file():
            try:
                sheets.append(json.loads(path.read_text("utf-8")))
            except ValueError:
                continue
    return schedule_reader.merge(sheets) if sheets else {}


MAX_IMPORT_WORKERS = 6


def _renamed(value, old: str, new: str):
    """Every string in a JSON value with the file name `old` replaced by `new` (once per string)."""
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_renamed(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _renamed(item, old, new) for key, item in value.items()}
    return value


def _imported_twin(folder: Path, record: dict[str, Any], source: Path, sha: str, top, is_roof) -> dict[str, Any] | None:
    """
    The same plan already read in any project (the same drawing set uploaded again; same reader version, same storey
    top), with this upload's model id and file name; None if there is none. A plan that came as a DWG is matched by
    its DWG (the converter writes a slightly different DXF each time), a DXF by its own bytes. Reading a plan takes
    minutes on a slow computer; this takes a moment.
    """
    dwg = Path(folder) / "models" / record["converted_from"] if record.get("converted_from") else None
    by_dwg = dwg is not None and dwg.is_file()
    key = dwg if by_dwg else source
    try:
        size = key.stat().st_size
        own = key.resolve()
    except OSError:
        return None
    digest = None
    for other in Path(folder).parent.glob("*/models/*.dwg" if by_dwg else "*/models/*.dxf"):
        try:
            if other.stat().st_size != size or other.resolve() == own:
                continue
        except OSError:
            continue
        stored = other.parent.parent / "artifacts" / IMPORTED_DIR / f"{other.stem}.json"
        if not stored.is_file():
            continue
        try:
            text = stored.read_text("utf-8")
            previous = json.loads(text)
        except (OSError, ValueError):
            continue
        if (previous.get("importer_version") != IMPORTER_VERSION or previous.get("top_mm_hint") != top
                or previous.get("source_type") != "dxf"
                or bool(is_roof(previous.get("title") or "")) != bool(is_roof(record["filename"]))):
            continue
        if by_dwg:
            digest = digest or _sha256(key)
            if _sha256(other) != digest:
                continue
        elif previous.get("source_sha256") != sha:
            continue
        old_id, old_title = previous.get("model_id"), previous.get("title") or ""
        if not old_id:
            continue
        try:
            model = json.loads(text.replace(old_id, record["id"]))
        except ValueError:
            continue
        if old_title and old_title != record["filename"]:
            model = _renamed(model, old_title, record["filename"])
        model["model_id"], model["title"], model["source_sha256"] = record["id"], record["filename"], sha
        return model
    return None


def _import_one(job) -> dict:
    """Import one IFC or DXF file (picklable for a worker process), with the seconds it took."""
    import time

    started = time.monotonic()
    outcome = _import_file(job)
    outcome["seconds"] = round(time.monotonic() - started, 1)
    print(f"[models] read {job[3]} in {outcome['seconds']:.0f} s" + ("" if outcome.get("ok") else " (failed)"), flush=True)
    return outcome


def _import_file(job) -> dict:
    model_type, source, model_id, title, top, roof = job
    try:
        if model_type == SCAN_MODEL_TYPE:            # already read from the scan: its elements as they are
            return {"ok": True, "model": json.loads(Path(source).read_text("utf-8"))}
        if model_type == "ifc":
            # IfcOpenShell is loaded only for IFC files: where Windows blocks its DLL (Smart App Control), the
            # DXF / DWG plans still import, and only the IFC file reports why it could not be read.
            try:
                from app.services.ifc_import import import_ifc
            except ImportError as exc:
                return {"ok": False, "reason": f"IFC files cannot be read on this computer ({exc})"}
            return {"ok": True, "model": import_ifc(Path(source), model_id=model_id, title=title)}
        from app.services.cad_import import import_dxf
        return {"ok": True, "model": import_dxf(Path(source), model_id=model_id, title=title, top_mm=top, roof_plan=roof)}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def _import_all(jobs: list, on_done: Callable[[int, int, str, float], None] | None = None) -> list[dict]:
    """Import files in parallel worker processes (results in order); one by one if a pool cannot be started.
    on_done(done, total, title, seconds) after each file."""
    import os

    results: list = [None] * len(jobs)
    done = 0

    def finished(index: int, outcome: dict) -> None:
        nonlocal done
        results[index] = outcome
        done += 1
        if on_done:
            on_done(done, len(jobs), jobs[index][3], outcome.get("seconds") or 0.0)

    workers = min(len(jobs), MAX_IMPORT_WORKERS, max(1, (os.cpu_count() or 2) - 2))
    if workers > 1:
        try:
            from concurrent.futures import ProcessPoolExecutor, as_completed

            with ProcessPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_import_one, job): index for index, job in enumerate(jobs)}
                for future in as_completed(futures):
                    finished(futures[future], future.result())
        except Exception:                 # no process pool here (or it broke): the rest one at a time
            pass
    for index, job in enumerate(jobs):
        if results[index] is None:
            finished(index, _import_one(job))
    return results

def _storey_tops(folder: Path, records: list[dict[str, Any]], level_of, is_roof) -> dict[str, float]:
    """
    Several DXF floor plans of one building: each plan's storey reaches the next plan's slab level (a roof
    plan's level closes the top floor). Levels are read straight from each file's printed slab levels.
    """
    levels = {}
    for record in records:
        if record["model_type"] != "dxf":
            continue
        source = Path(folder) / "models" / record["stored_filename"]
        try:
            levels[record["id"]] = level_of(source, highest=is_roof(record["filename"]))
        except OSError:
            levels[record["id"]] = None
    tops = {}
    for record in records:
        base = levels.get(record["id"])
        if base is None or is_roof(record["filename"]):
            continue
        higher = [v for other, v in levels.items() if other != record["id"] and v is not None and v >= base + 2000.0]
        if higher:
            tops[record["id"]] = min(higher)
    return tops


def _roof_equipment(models: list[dict[str, Any]], storeys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Equipment drawn on the roof plans, on the roof of the highest floor below it (each unit once)."""
    placed: list[dict[str, Any]] = []
    for model in models:
        for element in model.get("roof_elements") or []:
            level = min(v[2] for v in element["mesh"]["vertices"])
            below = [s for s in storeys if s["base_elevation_mm"] < level]
            if not below:
                continue
            top = max(below, key=lambda s: s["base_elevation_mm"])
            xs = [v[0] for v in element["mesh"]["vertices"]]; ys = [v[1] for v in element["mesh"]["vertices"]]
            centre = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
            if any(p["component"] == element["component"] and abs(p["_centre"][0] - centre[0]) < 500
                   and abs(p["_centre"][1] - centre[1]) < 500 for p in placed):
                continue                                   # the same unit on another roof plan
            placed.append({**element, "_centre": centre,
                           "storey": {k: top[k] for k in ("placement_id", "base_level_key", "base_elevation_mm")}})
    for element in placed:
        element.pop("_centre", None)
    return placed


def _drop_duplicate_floors(models: list[dict[str, Any]]):
    """
    Two floor plans of the same storey (same slab level, same place: a plan and its furniture copy, say): the
    one with more walls is used. Plans at one level in different places (two wings) are both kept.
    """
    def extent(model):
        boxes = [_bbox(e) for e in model["elements"] if e.get("element_type") == "wall"]
        if not boxes:
            return None
        return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))

    def overlap(a, b):
        w = min(a[2], b[2]) - max(a[0], b[0]); h = min(a[3], b[3]) - max(a[1], b[1])
        if w <= 0 or h <= 0:
            return 0.0
        inter = w * h
        return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)

    plans = sorted((m for m in models if m.get("storeys")),
                   key=lambda m: -sum(1 for e in m["elements"] if e.get("element_type") == "wall"))
    kept, duplicates = [], []
    for model in plans:
        level, box = model["storeys"][0]["base_elevation_mm"], extent(model)
        twin = next((k for k in kept if abs(k["storeys"][0]["base_elevation_mm"] - level) < 100 and box
                     and extent(k) and overlap(box, extent(k)) >= 0.6), None)
        if twin is not None:
            duplicates.append((model, twin))
        else:
            kept.append(model)
    keep = [m for m in models if not m.get("storeys") or any(m is k for k in kept)]   # roof plans stay (no storey)
    return keep, duplicates


def load_imported(folder: Path, project: dict[str, Any]) -> list[dict[str, Any]]:
    out_dir = Path(folder) / "artifacts" / IMPORTED_DIR
    models = []
    for record in model_records(project):
        path = out_dir / f"{record['id']}.json"
        if path.is_file():
            models.append(json.loads(path.read_text("utf-8")))
    return models


def _corner_markers(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Points at the outer corners of each storey's walls, as column-like markers the slab outline is drawn round
    (not model elements)."""
    out = []
    by_storey: dict[str, list[list[float]]] = {}
    for e in elements:
        if e.get("element_type") == "wall" and (e.get("mesh") or {}).get("vertices"):
            by_storey.setdefault(e["storey"]["placement_id"], []).extend(e["mesh"]["vertices"])
    for pid, verts in by_storey.items():
        xs, ys = [v[0] for v in verts], [v[1] for v in verts]
        z0, z1 = min(v[2] for v in verts), max(v[2] for v in verts)
        storey = next(e["storey"] for e in elements if e.get("storey", {}).get("placement_id") == pid)
        for x, y in ((min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys))):
            box = [[x - 1, y - 1, z0], [x + 1, y - 1, z0], [x + 1, y + 1, z0], [x - 1, y + 1, z0],
                   [x - 1, y - 1, z1], [x + 1, y - 1, z1], [x + 1, y + 1, z1], [x - 1, y + 1, z1]]
            out.append({"element_id": f"corner:{pid}:{x:.0f}:{y:.0f}", "element_type": "column", "storey": storey,
                        "mesh": {"vertices": box, "faces": [[0, 1, 2], [0, 2, 3], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
                                                            [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]}})
    return out


def build_from_imported(models: list[dict[str, Any]], project: dict[str, Any], project_id: str,
                        schedule: dict[str, Any] | None = None) -> dict[str, Any]:
    """Building model (same shape as the PDF one) from imported IFC or DXF models."""
    from app.services import building_model

    sheets = [m for m in models if m.get("source_type") == "services"]
    models = [m for m in models if m.get("source_type") != "services"]
    ifc = [m for m in models if m["source_type"] in ("ifc", "scan")]    # complete models: used as they are
    chosen = ifc or [m for m in models if m["source_type"] == "dxf"]
    duplicates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if not ifc:
        chosen, duplicates = _drop_duplicate_floors(chosen)
    unused = [m for m in models if m not in chosen and all(m is not d for d, _ in duplicates)]
    storeys = [s for m in chosen for s in m["storeys"]]
    elements = [e for m in chosen for e in m["elements"]]
    elements += _roof_equipment(chosen, storeys)
    rooms = [r for m in chosen for r in m["rooms"]]
    storeys.sort(key=lambda s: s["base_elevation_mm"])
    schedule_notes: list[str] = []
    if schedule and not ifc:
        from app.services import schedules as schedule_reader

        schedule_notes = schedule_reader.apply(elements, schedule)

    slabs: list[dict[str, Any]] = []
    envelope = None
    stair_notes: list[str] = []
    furniture_notes: list[str] = []
    soil_notes: list[str] = []
    served_count = len(elements)
    if not ifc:
        # DXF plans carry walls and columns only: join them and outline the floors like PDF plans,
        # then mark the outside walls and add the roof's parapet if the file prints its height.
        from app.services import envelope_details, roof_assembly

        from app.services import furnishing, stair_detection

        soil_notes = building_model.drop_columns_in_soil(storeys, elements)
        building_model.add_wall_joins(elements)
        from_photos = {m.get("id") for m in project.get("models") or [] if m.get("generated_from") == "photos"}
        photo_room = bool(chosen) and all(m.get("model_id") in from_photos for m in chosen)
        if photo_room:
            # a room measured from photos: its walls' build-up is not known (shown as painted plaster), and its floor
            # and ceiling close it (a room has no columns to outline the slabs from)
            for e in elements:
                if e.get("element_type") == "wall":
                    e["material"] = "Not known (room measured from photos); shown as painted plaster"
                    e["material_basis"] = "room from photos"
            slabs = building_model.approximate_slabs(storeys, elements + _corner_markers(elements))
            for slab in slabs:
                if slab.get("role") == "roof":
                    slab["role"] = "ceiling"          # a room's top is its ceiling (flat, plastered), not a roof
                    slab["basis"] = f"{slab.get('basis', '')}; the room's ceiling, at the height found in the photos"
        else:
            slabs = building_model.approximate_slabs(storeys, elements)
        facts = envelope_details.envelope_facts([t for m in chosen for t in m.get("envelope_texts", [])])

        # Stairs and lifts from the lines drawn round each STAIR / LIFT label, rising to the next floor.
        contexts = {}
        for m in chosen:
            for storey in m["storeys"]:
                pid = storey["placement_id"]
                mine = [e for e in elements if e["storey"]["placement_id"] == pid]
                context = m.get("stair_context") or {}
                contexts[pid] = {
                    "lines": [tuple(line) for line in context.get("lines", [])],
                    "rects": [r for e in mine if e.get("element_type") in ("wall", "column", "door", "window", "opening")
                              for r in ([tuple(x) for x in e["plan_rects"]] if e.get("plan_rects") else [_bbox(e)])],
                    "arrows": [tuple(a) for a in context.get("arrows", [])],
                    "labels": [(r["name"], (r["position_mm"][0], r["position_mm"][1])) for r in rooms
                               if (r.get("storey") or {}).get("placement_id") == pid],
                    "offset": (0.0, 0.0), "served": mine}
        stairs, stair_voids, stair_notes = stair_detection.stairs_from_contexts(storeys, contexts, facts.get("slab_thickness_mm"))
        elements.extend(stairs)
        lift_doors = {i for e in stairs for i in ((e.get("lift") or {}).get("door_ids") or [])}
        for element in elements:
            if element["element_id"] in lift_doors:
                element["lift_door"] = True
        for void in stair_voids:
            slab = next((s for s in slabs if s["element_id"] == f"slab:{void['placement_id']}:base" and s.get("footprint")), None)
            if slab:
                slab["footprint"]["rects_mm"] = stair_detection.subtract_rect(slab["footprint"]["rects_mm"], void["rect_mm"])
                slab.setdefault("openings", []).append(void)

        envelope = roof_assembly.finish_envelope(
            storeys, elements, slabs, [n for m in chosen for n in m.get("parapet_notes", [])],
            {m["model_id"] for m in chosen},
            facts=facts, axes={k: v for m in chosen for k, v in (m.get("grid_axes") or {}).items()})

        if photo_room:
            # a room measured from photos: its real furniture is in the photos (and the point cloud), not guessed
            furniture, furniture_notes = [], ["Room from photos: no furniture is added; the furniture in the photos "
                                              "shows in the point cloud."]
        else:
            furniture, furniture_notes = furnishing.furnish_building(storeys, elements, rooms)
        elements.extend(furniture)
        furniture_notes += furnishing.open_double_height_rooms(rooms, slabs)
        building_model.trim_slabs_to_slanted_walls(slabs, elements, storeys)
        # LOD 400 is the construction model: handrails and parapets belong to it (and to 500).
        for element in elements:
            if element.get("element_type") in ("railing", "parapet") and (element.get("lod") or {}).get("minimum_lod") == 500:
                element["lod"]["minimum_lod"] = 400

    excluded = [{"drawing_id": d["id"], "drawing_title": d.get("filename"),
                 "reason": "A CAD/BIM model was uploaded, so the PDF drawings are not used for the 3D model."}
                for d in project.get("drawings") or []]
    excluded += [{"drawing_id": m["model_id"], "drawing_title": m["title"],
                  "reason": "An IFC model was uploaded; it is used instead of the DXF plans."} for m in unused]
    excluded += [{"drawing_id": d["model_id"], "drawing_title": d["title"],
                  "reason": f"Same floor as {kept['title']} (same level, same place); that plan is used."}
                 for d, kept in duplicates]
    from app.services.schedules import schedule_kind

    excluded += [{"drawing_id": r["id"], "drawing_title": r["filename"],
                  "reason": (f"{schedule_kind(r['filename']).title()} schedule: read for the sizes, heights and "
                             "specifications of the tagged doors and windows; not modelled.")
                  if schedule_kind(r["filename"]) and r["filename"] in ((schedule or {}).get("sheets") or [])
                  else f"Reference sheet ({cad_sheet_role(r['filename'])[1]}): not modelled."}
                 for r in model_records(project) if r["model_type"] == "dxf"
                 and cad_sheet_role(r["filename"])[0] == "reference"]
    facade = None
    if ifc:
        # An IFC model brings its own furniture and materials. Spaces it leaves empty are furnished like a
        # drawing's rooms (by their names), and a model with no materials gets the default finishes.
        from app.services import furnishing, roof_assembly

        coloured = any(e.get("color") or e.get("mesh_parts") for e in elements
                       if e.get("element_type") in ("wall", "slab", "roof", "column"))
        if not coloured:
            if all(e.get("is_external") is None for e in elements if e.get("element_type") == "wall"):
                roof_assembly.mark_exterior(storeys, elements)
            facade = furnishing.facade_style(rooms, elements)
        furniture, furniture_notes = furnishing.furnish_building(storeys, elements, rooms)
        elements.extend(furniture)
    else:
        facade = furnishing.facade_style(rooms, elements)
    # Pipes from the piping / services drawings, on the floor each is drawn for.
    pipes, pipe_notes = services_pipes(sheets, storeys)
    elements.extend(pipes)
    count = lambda kind: sum(1 for e in elements if e.get("element_type") == kind)   # noqa: E731
    source = ("SCAN" if all(m["source_type"] == "scan" for m in ifc) else "IFC") if ifc else "DXF"
    return {
        "schema_version": "0.1.0",
        "stage": "5.4",
        "artifact_type": "building_model",
        "project_id": project_id,
        "source": {"type": source.lower(), "files": [m["title"] for m in chosen] + [m["title"] for m in sheets]},
        "coordinate_system": {"unit": "mm", "origin": f"{source} model origin", "x_axis": "east / drawing right",
                              "y_axis": "plan down", "z_axis": "up"},
        "summary": {
            "placed_plans": len(storeys),
            "plans_in_model": len(storeys),
            "walls_served": served_count,
            "walls_withheld": 0,
            "walls_superseded": 0,
            "walls_joined": sum(1 for e in elements if e.get("joined_mesh")),
            "automatic_elements": 0,
            "columns_to_review": 0,
            "doors": count("door"),
            "windows": count("window"),
            "openings": count("opening"),
            "rooms": len(rooms),
            "stairs": len({e["element_id"].rsplit(":", 2)[0] for e in elements if e.get("element_type") == "stair"}),
            "lifts": count("lift shaft"),
            "furniture": count("furniture"),
            "pipes": count("pipe"),
            "exterior_elements": (envelope or {}).get("exterior_elements", 0),
            "parapets": (envelope or {}).get("parapets", 0),
            "roof": (envelope or {}).get("roof"),
            "plans_excluded": len(excluded),
        },
        "envelope": envelope,
        # Drawings seldom state the facade, so it follows the building's use; an IFC model with materials keeps them.
        "facade": facade,
        "stair_notes": stair_notes,
        "furniture_notes": furniture_notes,
        "storeys": storeys,
        "elements": elements,
        "slabs": slabs,
        "rooms": rooms,
        "withheld_elements": [],
        "superseded_elements": [],
        "excluded_plans": excluded,
        "lod_notes": lod_notes(elements, slabs, rooms, schedule if not ifc else None),
        "limitations": [n for m in chosen for n in m.get("notes", [])] + schedule_notes + (soil_notes if not ifc else [])
        + pipe_notes + [
            f"Built from the uploaded {source} model(s); geometry, levels and openings come from the file(s)."
            if source != "SCAN" else "Built from the laser scan: every element was found in the scan's points.",
        ] + ([f"LOD 500 roof: {envelope['roof_note']}" if envelope["roof_form"] == "gable"
               else f"LOD 500 roof: the top storey's top slab. {envelope['parapet_note']}"] if envelope else []),
    }


def lod_notes(elements: list[dict[str, Any]], slabs: list[dict[str, Any]], rooms: list[dict[str, Any]],
              schedule: dict[str, Any] | None) -> dict[str, str]:
    """What each level of detail shows for this model (the viewer prints the note of the level picked)."""
    count = lambda kind: sum(1 for e in elements if e.get("element_type") == kind)   # noqa: E731
    beams, columns = count("beam"), count("column")
    doors, windows = count("door"), count("window")
    scheduled = sum(1 for e in elements if (e.get("opening") or {}).get("schedule"))
    assets = sum(1 for e in elements if e.get("element_type") == "furniture" and e.get("detected_by") == "cad_block")
    marks = sum(1 for e in elements if (e.get("opening") or {}).get("tag"))
    return {
        "100": f"LOD 100 — concept: each storey's massing (its floor outline raised to its height, see-through), "
               f"with the structure the plans draw: {columns} columns, "
               + (f"{beams} beams, " if beams else "no beams (the plans do not draw any), ")
               + "stair and lift cores.",
        "200": "LOD 200 — approximate geometry: floor and roof slabs at their levels, columns, and the walls as solid "
               "approximate volumes at their drawn thickness and storey height (openings not yet cut).",
        "300": f"LOD 300 — design model: walls with their openings cut, {doors} doors and {windows} windows at the "
               "sizes the plans and schedules give, stairs and lift, and room names with their sizes "
               f"({len(rooms)} rooms; show them with Room names).",
        "400": "LOD 400 — construction model: walls joined at corners and tees, door frames and leaves "
               "(leaf count and thickness from the door schedule), window frames with mullions where the plans draw "
               f"them, handrails and parapets; {scheduled} doors and windows carry their schedule specification "
               "(hover one to see it).",
        "500": f"LOD 500 — as-built / asset view: finishes, furniture and equipment, component labels ({marks} door and "
               f"window marks and the main plant; show them with Tags) and the asset register below the viewer "
               f"({marks} doors and windows, {assets} equipment items). Not verified against a site scan: scan "
               "comparison is a later stage, so treat this as the as-designed model.",
    }
