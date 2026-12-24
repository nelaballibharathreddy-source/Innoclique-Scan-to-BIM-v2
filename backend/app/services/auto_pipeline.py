"""
Automatic PDF-to-model pipeline: upload PDFs, press one button, get the LOD model.

Runs the existing stages in order and skips whatever is already done:

  1. read PDFs (Stage 3)            6. text evidence (5.3.3)
  2. vector geometry (5.0)          7. level register (5.3.4)
  3. geometry index + sidecars      8. scale from the printed scale
  4. element recognition (5.1)      9. place floor plans (level + grid reference)
  5. (nothing to do here)          10. confirm detected columns and hatch walls
                                    11. generate the model

Every decision the pipeline takes is recorded in the same ledger a person
would use, under the reviewer AUTO_REVIEWER, with the rule it applied - so
the model says which elements nobody has reviewed yet, and any of them can be
revoked in the advanced review screens. Nothing is guessed without evidence:

* scale: the scale printed beside the word SCALE on the sheet (e.g. "1:100"),
  at true paper size (1 pt = 25.4/72 mm on paper); a sheet with no single
  printed scale is left uncalibrated;
* levels: the placement suggestion from the drawing's own level annotations,
  used only when it gives a base and a top level 2-8 m apart;
* reference point: the intersection of the first grid lines every plan shares
  (e.g. A/1), so plans stack; no grid, no placement;
* elements: detected columns and suggested hatch walls (or, on sheets without
  a wall hatch legend, the suggested line-pair walls), all at storey height.

Floor plans are chosen by title: "PLAN" or "FLOOR" and none of the words that
mark other sheet types (ceiling, finishes, landscape, sections, details ...).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.services import height_verification_ledger as ledger_service

AUTO_REVIEWER = "Automatic pipeline (not reviewed)"
STATUS_ARTIFACT = "auto_model_status.json"
INPUTS_ARTIFACT = "auto_model_inputs.json"     # drawings the derived text evidence was built from
BACKEND_DIR = Path(__file__).resolve().parents[2]
MIN_STOREY_MM, MAX_STOREY_MM = 2000.0, 8000.0
MM_PER_PT_ON_PAPER = 25.4 / 72.0

PLAN_WORDS = re.compile(r"\b(PLAN|FLOOR)\b", re.IGNORECASE)
NOT_A_FLOOR_PLAN = re.compile(
    r"CEILING|\bRCP\b|FINISH|LANDSCAPE|HARDSCAPE|\bSITE\b|SETTING OUT|SIGNAGE|WAY ?FINDING|PARTIAL|DETAIL|"
    r"SCHEDULE|SECTION|ELEVATION|PERSPECTIVE|COVER|AREA CALCULATION|KEY PLAN|PARKING|FURNITURE|LAYOUT",
    re.IGNORECASE,
)

STEPS = [
    ("photos", "Build the room from the photos (360-degree panorama)"),
    ("scan", "Scan to BIM: scan, segment, model, check"),
    ("models", "Import CAD / BIM models (IFC, DXF)"),
    ("read", "Read the PDFs"),
    ("geometry", "Extract vector geometry"),
    ("sidecars", "Index drawing primitives"),
    ("recognise", "Recognise elements"),
    ("evidence", "Read text evidence (levels, scales, legends)"),
    ("levels", "Build the level register"),
    ("scale", "Set each floor plan's scale"),
    ("place", "Place floor plans (level + grid reference)"),
    ("confirm", "Detect columns and walls"),
    ("generate", "Generate the 3D model"),
]

_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()
# Live progress by project, served while a run is active so the page never
# reads the status file while it is being replaced (Windows / OneDrive locks).
_LIVE: dict[str, dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Pure rules (unit-tested)
# ---------------------------------------------------------------------------

def is_floor_plan(title: str | None) -> bool:
    # File names use _ and - as separators ("2BHK_GROUND_FLOOR_PLAN.pdf"); treat them as spaces.
    text = re.sub(r"[_\-.]+", " ", title or "")
    return bool(PLAN_WORDS.search(text)) and not NOT_A_FLOOR_PLAN.search(text)


def printed_scale(sheet_entry: dict[str, Any] | None) -> int | None:
    """The sheet's single printed scale denominator (title-block scale first), else None."""
    entry = sheet_entry or {}
    for key in ("titled_scales", "scales"):
        values = {int(s.split(":")[1]) for s in entry.get(key) or [] if re.fullmatch(r"1:\d+", s)}
        if len(values) == 1:
            return values.pop()
        if len(values) > 1:
            return None
    return None


def millimetres_per_point(scale_denominator: int) -> float:
    return MM_PER_PT_ON_PAPER * scale_denominator


def shared_grid_reference(grids: dict[str, dict[str, list[tuple[str, float]]]]) -> tuple[str, str] | None:
    """(vertical, horizontal) grid labels every plan has; the first ones on the first plan."""
    if not grids:
        return None
    first = next(iter(grids.values()))
    vertical_sets = [{label for label, _ in g["vertical"]} for g in grids.values()]
    horizontal_sets = [{label for label, _ in g["horizontal"]} for g in grids.values()]
    common_v = set.intersection(*vertical_sets) if vertical_sets else set()
    common_h = set.intersection(*horizontal_sets) if horizontal_sets else set()
    v = next((label for label, _ in sorted(first["vertical"], key=lambda item: item[1]) if label in common_v), None)
    h = next((label for label, _ in sorted(first["horizontal"], key=lambda item: item[1]) if label in common_h), None)
    return (v, h) if v and h else None


def grid_point(grid: dict[str, list[tuple[str, float]]], vertical: str, horizontal: str) -> tuple[float, float] | None:
    x = next((pos for label, pos in sorted(grid["vertical"], key=lambda i: i[1]) if label == vertical), None)
    y = next((pos for label, pos in sorted(grid["horizontal"], key=lambda i: i[1]) if label == horizontal), None)
    return (x, y) if x is not None and y is not None else None


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

class Progress:
    def __init__(self, folder: Path, project_id: str):
        self.path = folder / "artifacts" / STATUS_ARTIFACT
        self.status: dict[str, Any] = {
            "project_id": project_id,
            "state": "running",
            "started_at": _now(),
            "finished_at": None,
            "steps": [{"key": key, "label": label, "status": "pending", "detail": ""} for key, label in STEPS],
            "plans": [],
            "summary": None,
            "error": None,
            "reviewer": AUTO_REVIEWER,
        }
        self.save()

    def step(self, key: str, status: str, detail: str = "", fraction: float | None = None) -> None:
        for step in self.status["steps"]:
            if step["key"] == key:
                step["status"], step["detail"] = status, detail
                # How far a long running step is (0-1), so the progress bar moves during it.
                if status == "running" and fraction is not None:
                    step["fraction"] = round(max(0.0, min(fraction, 0.99)), 3)
                else:
                    step.pop("fraction", None)
        self.save()

    def save(self, *, final: bool = False) -> None:
        """Publish progress in memory; persist to disk best-effort (a locked file must not stop the run)."""
        _LIVE[self.status["project_id"]] = json.loads(json.dumps(self.status))
        try:
            ledger_service.save_json_atomic(self.path, self.status)
        except OSError:
            if final:
                raise


def read_status(folder: Path, project_id: str | None = None) -> dict[str, Any] | None:
    if project_id and project_id in _LIVE:
        return json.loads(json.dumps(_LIVE[project_id]))
    path = Path(folder) / "artifacts" / STATUS_ARTIFACT
    if not path.is_file():
        return None
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if status.get("state") == "running" and status.get("project_id") not in _RUNNING:
        status["state"] = "interrupted"   # the server restarted while it ran
    return status


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def _run_script(args: list[str]) -> str:
    result = subprocess.run([sys.executable, *args], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=3600)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip().splitlines()[-1] if (result.stderr or result.stdout) else "script failed")
    return result.stdout


# PDFs per call of a 'process the next pending PDFs' route. Each call rewrites the project's geometry artifact
# (gigabytes for a large set), so fewer, larger batches are much faster: 71 PDFs take 3 rewrites, not 15.
ROUTE_BATCH_SIZE = 25


def _loop_route(route: Callable[..., dict], project_id: str, limit: int,
                before_batch: Callable[[int], None] | None = None) -> dict:
    """Call a 'process the next pending PDFs' route until nothing remains."""
    report: dict = {}
    previous_remaining = None
    for number in range(1, limit + 1):
        if before_batch:
            before_batch(number)
        report = route(project_id, filename=None, batch_size=ROUTE_BATCH_SIZE)
        summary = report.get("summary") or {}
        remaining = summary.get("remaining_count")
        if not remaining:
            break
        if remaining == previous_remaining and not summary.get("newly_processed_count"):
            break      # a call that settled nothing cannot make progress on the next one: stop rather than spin
        previous_remaining = remaining
    return report


def _geometry_progress_listener(progress: Progress, state: dict[str, Any]) -> Callable[[dict], None]:
    """Turn extraction events into the step's detail line, so the page shows which PDF it is on."""
    def listen(event: dict) -> None:
        phase = event.get("phase")
        batch = f"Batch {state['batch']}: "
        settled = state.setdefault("settled", 0)
        if phase == "pending":
            # PDFs settled in earlier batches plus those still waiting: the whole run's PDF count.
            state["run_total"] = settled + int(event.get("pending") or 0)
            state["batch_start"] = settled
            return
        total = max(1, state.get("run_total") or 1)
        if phase == "start":
            state["failed"] = 0
            detail = f"{batch}extracting {event['total']} PDF(s), {event['workers']} at a time..."
        elif phase == "pdf":
            state["failed"] += 0 if event.get("ok") else 1
            state["settled"] = state.get("batch_start", 0) + int(event.get("done") or 0)
            detail = f"{batch}{event['done']} of {event['total']} PDF(s) done"
            if state["failed"]:
                detail += f", {state['failed']} failed"
            detail += f" ({state['settled']} of {total} overall; latest: {event.get('filename')})"
        elif phase == "merge":
            detail = f"{batch}saving the extracted geometry ({state['settled']} of {total} PDF(s) extracted)..."
        else:
            return
        progress.step("geometry", "running", detail, fraction=state["settled"] / total)
    return listen


def _recognition_progress_listener(progress: Progress, state: dict[str, Any]) -> Callable[[dict], None]:
    """Show which PDF element recognition is on, so the step's bar moves while it runs."""
    def listen(event: dict) -> None:
        settled = state.setdefault("settled", 0)
        if event.get("phase") == "pending":
            state["run_total"] = settled + int(event.get("pending") or 0)
            state["batch_start"] = settled
            return
        if event.get("phase") != "pdf":
            return
        total = max(1, state.get("run_total") or 1)
        state["settled"] = state.get("batch_start", 0) + int(event.get("done") or 0)
        progress.step("recognise", "running",
                      f"{state['settled']} of {total} PDF(s) recognised (latest: {event.get('filename')})",
                      fraction=state["settled"] / total)
    return listen


def run_auto_model(folder: Path, project_id: str, progress: Progress) -> dict[str, Any]:
    from app import main as app_main
    from app.services import geometry_pipeline
    from app.services import column_detection
    from app.services import column_router
    from app.services import hatch_wall_detection
    from app.services import height_verification_router
    from app.services import plan_placement_router
    from app.services import scale_calibration
    from app.services import wall_mesh_generation as generation
    from app.services.building_model import build_building_model
    from app.services.recognition_supplement import read_recognition
    from app.services.sheet_registration import sheet_index
    from app.services.wall_height_evidence_association import generate_project_height_association

    artifacts = folder / "artifacts"
    project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    from app.services import imported_models

    # Photos of a room: the room is built from them first (a DXF floor plan and a point cloud), then imported.
    if project.get("photos"):
        _room_from_photos(folder, project_id, project, progress)
        project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    else:
        progress.step("photos", "skipped", "No room photos uploaded")
    # A laser scan and no drawings: the model is built from the scan (then imported like an uploaded model).
    scan_reason = _scan_model_reason(folder, project)
    if scan_reason is None:
        _model_from_scan(folder, project_id, project, progress)
        project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    else:
        progress.step("scan", "skipped", scan_reason)
    drawings = project.get("drawings") or []
    model_files = imported_models.model_records(project)
    if not drawings and not model_files:
        raise ValueError("Upload at least one PDF, DXF or IFC file, a laser scan, or photos of a room, first.")

    from app.services import structure_model

    if structure_model.is_structure(project) and not project.get("photos"):
        # Towers, dams and power plants have no floor plans to trace: their model comes from the printed dimensions.
        for key, _ in STEPS[:-1]:
            if key == "scan":
                continue
            progress.step(key, "skipped", "Not needed: this structure is built from its drawings' printed dimensions")
        progress.step("generate", "running")
        model = build_building_model(folder, project_id)
        progress.status["summary"] = {**model["summary"], "slabs": 0,
                                      "automatic_confirmations": {"columns": 0, "hatch_walls": 0, "line_pair_walls": 0}}
        kind = model["summary"].get("structure", "structure")
        if model["elements"]:
            progress.step("generate", "done", f"{len(model['elements'])} element(s) of the {kind} from "
                          f"{len(model.get('parameters') or [])} printed value(s)")
        else:
            progress.step("generate", "failed", (model.get("limitations") or ["Nothing could be built."])[0])
        return progress.status

    # 0: CAD / BIM models come first: they carry real geometry, levels, doors and windows.
    progress.step("models", "running")
    if model_files:
        results = imported_models.import_project_models(
            folder, project, lambda detail, fraction: progress.step("models", "running", detail, fraction=fraction))
        progress.status["models"] = results
        progress.step("models", "done" if any(r["status"] != "failed" for r in results) else "failed",
                      "; ".join(f"{r['title']}: {r['status']}" + (f" in {r['seconds']:.0f} s" if r.get("seconds") else "")
                                + (f" - {r['notes'][0]}" if r["notes"] else "") for r in results))
    else:
        progress.step("models", "skipped", "No CAD/BIM models uploaded")
    if imported_models.load_imported(folder, project):
        for key, _ in STEPS[1:-1]:
            if key in ("scan", "models"):
                continue
            progress.step(key, "skipped", "Not needed: the uploaded CAD/BIM model is used"
                          if not project.get("scan_model") else "Not needed: the model is built from the laser scan")
        progress.step("generate", "running")
        model = build_building_model(folder, project_id)
        progress.status["summary"] = {**model["summary"], "slabs": len(model.get("slabs") or []),
                                      "automatic_confirmations": {"columns": 0, "hatch_walls": 0, "line_pair_walls": 0}}
        progress.step("generate", "done", f"{model['summary']['walls_served']} element(s) in "
                      f"{model['summary']['plans_in_model']} storey(s) from the {model['source']['type'].upper()} model")
        _check_photo_scan(folder, project_id)
        _check_model_scan(folder, project_id)
        return progress.status
    titles = {d["id"]: d.get("filename") or d["id"] for d in drawings}
    plan_ids = [d["id"] for d in drawings if is_floor_plan(titles[d["id"]])]

    # 1-4: reading, geometry, primitives, recognition (each skips finished PDFs)
    progress.step("read", "running")
    report = app_main.analyze_project_drawings(project_id)
    progress.step("read", "done", f"{report.get('analyzed_count', 0)} PDF(s) read, {report.get('failed_count', 0)} failed")

    progress.step("geometry", "running", "Starting...")
    geometry_state: dict[str, Any] = {"batch": 1, "failed": 0}
    geometry_pipeline.set_progress_listener(_geometry_progress_listener(progress, geometry_state))
    geometry_pipeline.set_run_token(uuid.uuid4().hex)
    try:
        report = _loop_route(app_main.extract_project_geometry_route, project_id, len(drawings) + 2,
                             before_batch=lambda number: geometry_state.update(batch=number))
    finally:
        geometry_pipeline.set_progress_listener(None)
        geometry_pipeline.set_run_token(None)
    summary = report.get("summary") or {}
    failed_items = report.get("failed") or []
    detail = f"{summary.get('extracted_count', '?')} of {summary.get('drawing_count', '?')} PDF(s) extracted"
    if failed_items:
        first = failed_items[0]
        detail += (f"; {len(failed_items)} could not be extracted ({first.get('filename') or first.get('drawing_id')}: "
                   f"{first.get('reason')})")
    if not summary.get("extracted_count"):
        progress.step("geometry", "failed", detail)
        raise ValueError(f"No PDF could be read for its vector geometry. {detail}")
    progress.step("geometry", "done", detail)

    progress.step("sidecars", "running")
    scale_calibration._load_geometry_metadata_index(folder)
    created, failed, first_failure = 0, 0, None
    for drawing_id in plan_ids:          # only floor plans need per-primitive sidecars
        out = _run_script(["-m", "app.services.primitive_sidecar_batch", "--project-id", project_id,
                           "--drawing-id", drawing_id])
        match = re.search(r"Pages created:\s*(\d+)", out)
        created += int(match.group(1)) if match else 0
        match = re.search(r"Pages failed:\s*(\d+)", out)
        failed += int(match.group(1)) if match else 0
        line = next((ln for ln in out.splitlines() if ln.startswith("FAILED")), None)
        first_failure = first_failure or line
    if failed:
        progress.step("sidecars", "failed", f"{failed} of {len(plan_ids)} floor plan page(s) could not be indexed "
                      f"({first_failure or 'see the server log'}); those plans cannot be modelled.")
    else:
        progress.step("sidecars", "done", f"{len(plan_ids)} floor plan(s); {created} page(s) newly indexed")

    progress.step("recognise", "running")
    from app.services import engineering_element_recognition
    engineering_element_recognition.set_progress_listener(_recognition_progress_listener(progress, {}))
    try:
        report = _loop_route(app_main.recognize_project_elements_route, project_id, len(drawings) + 2)
    finally:
        engineering_element_recognition.set_progress_listener(None)
    summary = report.get("summary") or {}
    progress.step("recognise", "done", f"{summary.get('recognized_drawing_count', '?')} PDF(s) recognised")

    # 5-6: derived text evidence and the level register
    progress.step("evidence", "running")
    evidence = artifacts / "geometry_source_evidence_stage5_3_3_v2.json"
    inputs_file = artifacts / INPUTS_ARTIFACT
    recognised = sorted(d.get("drawing_id") for d in (read_recognition(folder).get("drawings") or []))
    built_from = set(json.loads(inputs_file.read_text("utf-8")).get("drawing_ids", [])) if inputs_file.is_file() else None
    if evidence.is_file() and built_from is None:
        built_from = set(recognised)      # evidence predates this pipeline; take it as covering today's drawings
        ledger_service.save_json_atomic(inputs_file, {"drawing_ids": recognised, "recorded_at": _now()})
    rebuilt_evidence = not evidence.is_file() or not set(recognised) <= (built_from or set())
    if rebuilt_evidence:
        if evidence.is_file():
            shutil.move(str(evidence), str(evidence.with_suffix(f".{datetime.now():%Y%m%d%H%M%S}.bak.json")))
        _run_script([str(BACKEND_DIR / "stage_scripts" / "run_stage5_3_3_source_evidence_project.py"),
                     "--project-id", project_id])
        ledger_service.save_json_atomic(inputs_file, {"drawing_ids": recognised, "recorded_at": _now()})
        progress.step("evidence", "done", f"Text evidence read from {len(recognised)} PDF(s)")
    else:
        progress.step("evidence", "skipped", "Already up to date")

    progress.step("levels", "running")
    levels_file = artifacts / "wall_height_association_stage5_3_4.json"
    if rebuilt_evidence or not levels_file.is_file():
        generate_project_height_association(folder, overwrite=True)
    height_report = ledger_service.read_optional_artifact(folder, "wall_height_association_stage5_3_4.json") or {}
    level_count = len(height_report.get("level_register") or [])
    progress.step("levels", "done", f"{level_count} level(s) found; unit {(height_report.get('level_unit_convention') or {}).get('unit') or 'unresolved'}")

    # 7: scale
    progress.step("scale", "running")
    recognition = read_recognition(folder)
    index = sheet_index(folder)
    calibration_report = ledger_service.read_optional_artifact(folder, ledger_service.CALIBRATION_ARTIFACT_NAME)
    plans: list[dict[str, Any]] = []
    for drawing in recognition.get("drawings") or []:
        drawing_id = drawing.get("drawing_id")
        title = titles.get(drawing_id, drawing.get("filename"))
        if not is_floor_plan(title):
            continue
        page = (drawing.get("pages") or [{}])[0]
        size = ledger_service._page_size_pdf(page)
        plan = {"drawing_id": drawing_id, "title": title, "page_size": size, "notes": []}
        current = ledger_service._page_calibration(calibration_report, drawing_id, 1)
        if current.get("status") == "calibrated":
            plan["scale"] = float(current["millimetres_per_pdf_point"])
            plan["notes"].append("scale kept (already calibrated)")
        else:
            denominator = printed_scale(index.get(drawing_id))
            if denominator and size:
                width = float(size[0])
                record = scale_calibration.calibrate_page(
                    folder, project_id, drawing_id=drawing_id, page_number=1,
                    point_a_pdf=[0.0, 0.0], point_b_pdf=[width, 0.0],
                    known_distance=round(width * millimetres_per_point(denominator), 3), unit="mm",
                    source_reference=(f"Printed scale 1:{denominator} at true paper size ({width:.0f} pt sheet width). "
                                      f"{AUTO_REVIEWER}; requires verification."),
                )
                plan["scale"] = float(record.get("millimetres_per_pdf_point") or (record.get("calibration") or {}).get("millimetres_per_pdf_point"))
                plan["notes"].append(f"scale 1:{denominator} from the sheet")
            else:
                plan["notes"].append("no single printed scale - not calibrated")
        plans.append(plan)
    progress.status["plans"] = plans
    calibrated = [p for p in plans if p.get("scale")]
    progress.step("scale", "done", f"{len(plans)} floor plan(s) found, {len(calibrated)} with a scale")

    # 8: placement on a shared grid reference
    progress.step("place", "running")
    ledger = ledger_service.load_ledger(folder, project_id)
    grids = {}
    for plan in calibrated:
        grid = column_detection.grid_lines(index.get(plan["drawing_id"]), plan["page_size"] or (0.0, 0.0))
        if grid["vertical"] and grid["horizontal"]:
            grids[plan["drawing_id"]] = grid
        else:
            plan["notes"].append("no grid found - not placed")
    reference = shared_grid_reference(grids)
    placed = 0
    for plan in calibrated:
        existing = ledger_service.find_active_placement(ledger, plan["drawing_id"], 1)
        if existing:
            plan["placement_id"] = existing["placement_id"]
            plan["storey_height_mm"] = existing.get("storey_height_mm")
            plan["notes"].append("placement kept")
            placed += 1
            continue
        if plan["drawing_id"] not in grids or not reference:
            continue
        options = ledger_service.placement_options(height_report=height_report, ledger=ledger,
                                                   drawing_id=plan["drawing_id"], page_number=1)
        base, top = options.get("suggested_base_level_key"), options.get("suggested_top_level_key")
        levels = {item["level_key"]: item for item in height_report.get("level_register") or []}
        if not base or not top or base not in levels or top not in levels:
            plan["notes"].append("no base and top level on this plan - not placed")
            continue
        storey = float(levels[top]["elevation_mm"]) - float(levels[base]["elevation_mm"])
        if not MIN_STOREY_MM <= storey <= MAX_STOREY_MM:
            plan["notes"].append(f"suggested storey height {storey:.0f} mm is implausible - not placed")
            continue
        point = grid_point(grids[plan["drawing_id"]], *reference)
        try:
            record = plan_placement_router.create_placement(project_id, plan_placement_router.PlacementRequest(
                drawing_id=plan["drawing_id"], page_number=1, base_level_key=base, top_level_key=top,
                reference_point_pdf=[point[0], point[1]], reference_label=f"Grid {reference[0]}/{reference[1]}",
                reviewer=AUTO_REVIEWER,
                justification=(f"Automatic: base {base} and top {top} suggested from this plan's level annotations; "
                               f"reference grid {reference[0]}/{reference[1]} shared by every placed plan."),
            ))["placement"]
        except Exception as exc:   # an HTTPException from the route carries the reason
            plan["notes"].append(f"placement refused: {getattr(exc, 'detail', exc)}")
            continue
        ledger = ledger_service.load_ledger(folder, project_id)
        plan["placement_id"] = record["placement_id"]
        plan["storey_height_mm"] = record.get("storey_height_mm")
        plan["notes"].append(f"placed {base} to {top}")
        placed += 1
    progress.save()
    progress.step("place", "done", f"{placed} plan(s) placed" + (f" on grid {reference[0]}/{reference[1]}" if reference else ""))

    # 9: detect and confirm columns and walls at storey height
    progress.step("confirm", "running")
    totals = {"columns": 0, "hatch_walls": 0, "line_pair_walls": 0}
    for plan in calibrated:
        if not plan.get("placement_id") or not plan.get("storey_height_mm"):
            continue
        drawing_id = plan["drawing_id"]
        columns = column_router.get_page_columns(project_id, drawing_id=drawing_id, page_number=1)
        new_columns = [c["column_id"] for c in columns["candidates"] if c["confirmation"]["status"] == "unconfirmed"]
        if new_columns:
            column_router.confirm_columns(project_id, column_router.ColumnConfirmRequest(
                drawing_id=drawing_id, page_number=1, column_ids=new_columns, reviewer=AUTO_REVIEWER,
                justification="Automatic: column outlines on grid intersections, full storey height."))
            totals["columns"] += len(new_columns)
        walls = column_router.get_page_hatch_walls(project_id, drawing_id=drawing_id, page_number=1)
        new_walls = [w["wall_id"] for w in walls["candidates"]
                     if w.get("suggested") and w["confirmation"]["status"] == "unconfirmed"]
        if new_walls:
            column_router.confirm_hatch_walls(project_id, column_router.HatchWallConfirmRequest(
                drawing_id=drawing_id, page_number=1, element_ids=new_walls, reviewer=AUTO_REVIEWER,
                justification="Automatic: suggested walls whose hatch matches the sheet's wall legend, full storey height."))
            totals["hatch_walls"] += len(new_walls)
        if not walls["candidates"]:
            # No wall hatch legend on this sheet: fall back to the suggested line-pair walls.
            view = height_verification_router.get_page_wall_candidates(project_id, drawing_id=drawing_id, page_number=1)
            ids = [c["element_id"] for c in view.get("candidates") or []
                   if c.get("suggested") and (c.get("verification") or {}).get("status", "unverified") == "unverified"]
            if ids:
                try:
                    height_verification_router.create_height_verification(project_id, height_verification_router.HeightVerificationRequest(
                        height_source="storey_height", drawing_id=drawing_id, page_number=1, element_ids=ids[:500],
                        decision="confirmed", reviewer=AUTO_REVIEWER,
                        justification="Automatic: suggested wall line pairs (no hatch legend on this sheet), full storey height."))
                    totals["line_pair_walls"] += len(ids[:500])
                except Exception as exc:
                    plan["notes"].append(f"line-pair walls not confirmed: {getattr(exc, 'detail', exc)}")
    progress.save()
    progress.step("confirm", "done", f"{totals['columns']} column(s), {totals['hatch_walls'] + totals['line_pair_walls']} wall(s) added")

    # 10: generate
    progress.step("generate", "running")
    ledger = ledger_service.load_ledger(folder, project_id)
    for placement in ledger.get("plan_placements", []):
        if placement.get("status") != "active":
            continue
        try:
            generation.generate_page_model(folder, project_id, placement["drawing_id"], placement["page_number"])
        except Exception as exc:
            for plan in plans:
                if plan["drawing_id"] == placement["drawing_id"]:
                    plan["notes"].append(f"not generated: {exc}")
    model = build_building_model(folder, project_id)
    progress.status["summary"] = {**model["summary"], "slabs": len(model.get("slabs") or []),
                                  "automatic_confirmations": totals}
    if model["elements"]:
        progress.step("generate", "done", f"{model['summary']['walls_served']} element(s) in {model['summary']['plans_in_model']} storey(s)")
    else:
        progress.step("generate", "failed", nothing_built_reason(plans, len(drawings)))
    return progress.status


def _room_from_photos(folder: Path, project_id: str, project: dict[str, Any], progress: "Progress") -> None:
    """The room-from-photos step: the room, then its floor plan and point cloud put into the project (only when the
    photos or the heights changed since the last run)."""
    from app.services import photo_room, photo_room_router

    progress.step("photos", "running", f"Reading {len(project['photos'])} photo(s)")
    done = project.get("photo_room") or {}
    result_path = folder / "artifacts" / photo_room.OUTPUT_DIR / "result.json"
    model_ids = {m.get("id") for m in project.get("models") or []}
    if (result_path.is_file() and done.get("fingerprint") == photo_room.photos_fingerprint(project)
            and done.get("settings") == photo_room.settings_of(project) and done.get("model_id") in model_ids):
        result = json.loads(result_path.read_text(encoding="utf-8"))
        progress.status["photo_room"] = _photo_summary(result)
        progress.step("photos", "done", "Unchanged: " + _photo_detail(result))
        return
    try:
        result = photo_room.run(folder, project, lambda detail, fraction: progress.step("photos", "running", detail,
                                                                                       fraction=fraction))
    except photo_room.PhotoRoomError as exc:
        progress.step("photos", "failed", str(exc))
        if not (project.get("drawings") or [m for m in project.get("models") or [] if m.get("generated_from") != "photos"]):
            raise ValueError(str(exc)) from exc
        return
    photo_room_router.register_outputs(folder, project_id, result)
    progress.status["photo_room"] = _photo_summary(result)
    progress.step("photos", "done", _photo_detail(result))


def _photo_summary(result: dict[str, Any]) -> dict[str, Any]:
    return {"room": result["room"], "confidence": result["confidence"], "photos": len(result["stitch"].get("photos") or []),
            "notes": (result["stitch"].get("notes") or []) + (result["room"].get("notes") or [])}


def _photo_detail(result: dict[str, Any]) -> str:
    room = result["room"]
    return (f"Room {room['width_mm'] / 1000:.2f} x {room['length_mm'] / 1000:.2f} m, ceiling "
            f"{room['ceiling_height_mm'] / 1000:.2f} m, from {len(result['stitch'].get('photos') or [])} photo(s); "
            f"{result['confidence']['level']} fit; scaled by {room['scale_source']}")


def _usable_scans(folder: Path) -> list[dict[str, Any]]:
    from app.services import scan_router
    return [s for s in scan_router._read_scans(folder) if s.get("generated_from") != "photos"
            and (folder / "scans" / str(s.get("stored_filename", ""))).is_file()]


def _scan_model_reason(folder: Path, project: dict[str, Any]) -> str | None:
    """None when the model is to be built from a laser scan; otherwise why not (the step's note)."""
    scans = _usable_scans(folder)
    if not scans:
        return "No laser scan uploaded"
    if project.get("photos"):
        return "Not needed: the room is built from its photos (the scan is compared with it)"
    uploaded = [m for m in project.get("models") or [] if m.get("generated_from") not in ("scan", "photos")]
    if project.get("drawings") or uploaded:
        return "Not needed: the drawings / CAD models are used (the scan is compared with them in the scan check)"
    return None


def _model_from_scan(folder: Path, project_id: str, project: dict[str, Any], progress: "Progress") -> None:
    """The scan-to-model step: the newest laser scan read into walls, columns, roof, beams and objects, stored as a
    model of the project (replacing the one made from a scan before; kept when the scan has not changed)."""
    from app.services import imported_models, scan_model

    scan = _usable_scans(folder)[-1]
    path = folder / "scans" / scan["stored_filename"]
    stat = path.stat()
    fingerprint = f"{scan['id']}:{stat.st_size}:{int(stat.st_mtime)}:v{scan_model.VERSION}"
    done = project.get("scan_model") or {}
    kept = next((m for m in project.get("models") or [] if m.get("id") == done.get("model_id")), None)
    if done.get("fingerprint") == fingerprint and kept and (folder / "models" / kept["stored_filename"]).is_file():
        progress.status["scan_model"] = done
        progress.step("scan", "done", "Unchanged: " + str(done.get("detail") or ""))
        return
    progress.step("scan", "running", f"Reading {scan['filename']}")
    model_id = str(uuid.uuid4())
    try:
        result = scan_model.build(path, title=scan["filename"], model_id=model_id,
                                  settings=project.get("scan_settings") or {},
                                  report=lambda detail, fraction: progress.step("scan", "running", detail,
                                                                                fraction=fraction))
    except (scan_model.ScanModelError, ValueError) as exc:
        progress.step("scan", "failed", str(exc))
        raise ValueError(f"The model could not be built from the scan {scan['filename']}: {exc}") from exc
    (folder / "models").mkdir(parents=True, exist_ok=True)
    target = folder / "models" / f"{model_id}.scanmodel.json"
    target.write_text(json.dumps(result), encoding="utf-8")
    project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    for old in [m for m in project.get("models") or [] if m.get("generated_from") == "scan"]:
        (folder / "models" / old["stored_filename"]).unlink(missing_ok=True)
        (folder / "artifacts" / imported_models.IMPORTED_DIR / f"{old['id']}.json").unlink(missing_ok=True)
    project["models"] = [m for m in project.get("models") or [] if m.get("generated_from") != "scan"]
    project["models"].append({"id": model_id, "filename": f"{Path(scan['filename']).stem} - MODEL FROM SCAN",
                              "stored_filename": target.name, "model_type": imported_models.SCAN_MODEL_TYPE,
                              "converted_from": None, "size_bytes": target.stat().st_size,
                              "uploaded_at": _now(), "generated_from": "scan", "scan_id": scan["id"]})
    t = result["totals"]
    detail = (f"{result['summary']} (from {scan['filename']})" if result.get("summary") else
              f"{t['walls']} wall(s), {t['openings']} opening(s), {t['columns']} column(s), {t['beams']} beam(s), "
              f"{t['roofs']} roof plane(s) and {t['objects']} object(s) found in {scan['filename']}")
    project["scan_model"] = {"model_id": model_id, "scan_id": scan["id"], "fingerprint": fingerprint,
                             "frame": result["scan_frame"], "totals": t, "detail": detail, "finished_at": _now()}
    tmp = folder / "project.json.tmp"
    tmp.write_text(json.dumps(project, indent=2), encoding="utf-8")
    tmp.replace(folder / "project.json")
    progress.status["scan_model"] = project["scan_model"]
    progress.step("scan", "done", detail)


def _check_model_scan(folder: Path, project_id: str) -> None:
    """Lay the scan the model was built from over the model (Scan / Scan + model show it at once)."""
    try:
        project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        done = project.get("scan_model") or {}
        if not done.get("scan_id"):
            return
        from app.services import scan_router, scan_validation
        status = scan_validation.read_status(folder, done["scan_id"]) or {}
        if status.get("state") == "running" or (status.get("state") == "done" and not status.get("preview")
                                                 and (status.get("finished_at") or "") > (done.get("finished_at") or "")):
            return                                    # already laid over this model
        frame = done.get("frame") or {}
        shifted = any(abs(v) > 0 for v in (frame.get("shift_m") or [0, 0, 0]))
        scan_router.start_check(project_id, done["scan_id"], {
            "units": frame.get("units") or "auto", "up": frame.get("up") or "auto",
            "alignment": "auto" if shifted else "as_is", "tolerance_mm": 50})
    except Exception:
        traceback.print_exc()


def _check_photo_scan(folder: Path, project_id: str) -> None:
    """Compare the point cloud made from the photos with the model (so Scan / Scan + model show it at once)."""
    try:
        project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        scan_id = (project.get("photo_room") or {}).get("scan_id")
        if not scan_id:
            return
        from app.services import scan_router
        scan_router.start_check(project_id, scan_id, {"units": "m", "alignment": "auto", "tolerance_mm": 50})
    except Exception:
        traceback.print_exc()


def nothing_built_reason(plans: list[dict[str, Any]], drawing_count: int) -> str:
    """Why a PDF project produced no model, in one sentence the user can act on."""
    if not plans:
        return (f"None of the {drawing_count} PDF(s) is a floor plan with vector lines (a scanned drawing has none, and a "
                "floor plan's title names it, e.g. GROUND FLOOR PLAN). Upload vector PDFs exported from CAD or Revit, "
                "or the DWG / IFC files.")
    first = next((p for p in plans if p.get("notes")), plans[0])
    reason = first["notes"][-1] if first.get("notes") else "not placed"
    return (f"No floor plan could be placed ({first.get('title')}: {reason}). Each plan needs a printed scale, grid "
            "lines and its slab levels; the DWG or IFC files give the model directly.")


def is_running(project_id: str) -> bool:
    """A Generate run is in progress for the project in this server."""
    with _RUNNING_LOCK:
        return project_id in _RUNNING


def start(folder: Path, project_id: str) -> dict[str, Any]:
    """Run in a background thread; returns the initial status. Raises RuntimeError if already running."""
    with _RUNNING_LOCK:
        if project_id in _RUNNING:
            raise RuntimeError("The automatic model is already being generated for this project.")
        _RUNNING.add(project_id)
    progress = Progress(folder, project_id)

    def work():
        try:
            run_auto_model(folder, project_id, progress)
            progress.status["state"] = "done"
        except Exception as exc:
            progress.status["state"] = "failed"
            progress.status["error"] = str(getattr(exc, "detail", exc))
            progress.status["traceback"] = traceback.format_exc()[-2000:]
            for step in progress.status["steps"]:
                if step["status"] == "running":
                    step["status"] = "failed"
        finally:
            progress.status["finished_at"] = _now()
            with _RUNNING_LOCK:
                _RUNNING.discard(project_id)
            try:
                progress.save(final=True)
            except OSError:
                pass          # the in-memory status still reports the result

    threading.Thread(target=work, name=f"auto-model-{project_id}", daemon=True).start()
    return progress.status
