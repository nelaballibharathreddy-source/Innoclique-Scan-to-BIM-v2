"""API: site scans (point clouds) and the scan check against the model (Phase 10)."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app.services import scan_io, scan_validation

router = APIRouter(tags=["Scan check"])

PROJECTS_DIR = Path(__file__).resolve().parents[2] / "data" / "projects"
SCAN_SIZE_LIMIT = 30 * 1024 ** 3          # 30 GB: scans are big


def _folder(project_id: str) -> tuple[str, Path]:
    try:
        safe = str(UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Project not found") from None
    folder = PROJECTS_DIR / safe
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Project not found")
    return safe, folder


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# The project's scans are listed in scans/index.json, not in project.json: the model is rebuilt whenever the
# project's files change (building_model._project_fingerprint), and adding a scan must not do that.
def _index_path(folder: Path) -> Path:
    return folder / "scans" / "index.json"


def _read_scans(folder: Path) -> list[dict[str, Any]]:
    path = _index_path(folder)
    if not path.is_file():
        # scans stored before the index existed were listed in project.json
        try:
            legacy = json.loads((folder / "project.json").read_text(encoding="utf-8")).get("scans", [])
        except (OSError, ValueError):
            legacy = []
        return [s for s in legacy if (folder / "scans" / s.get("stored_filename", "")).is_file()]
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("scans", [])
    except (OSError, ValueError):
        return []


def _write_scans(folder: Path, scans: list[dict[str, Any]]) -> None:
    path = _index_path(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"scans": scans}, indent=2), encoding="utf-8")
    tmp.replace(path)


def add_scan_record(folder: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Register a stored scan in the project's scan index."""
    scans = _read_scans(folder)
    scans.append(record)
    _write_scans(folder, scans)
    return record


def new_scan_path(folder: Path, filename: str) -> tuple[str, Path]:
    suffix = Path(filename).suffix.lower()
    if suffix not in scan_io.SCAN_SUFFIXES:
        raise ValueError(f"{suffix or 'This file'} is not a scan format (E57, LAS, LAZ, PLY, PCD, PTS, XYZ, TXT, CSV).")
    scan_id = str(uuid4())
    target = folder / "scans"
    target.mkdir(parents=True, exist_ok=True)
    return scan_id, target / f"{scan_id}{suffix}"


def scan_record(scan_id: str, filename: str, path: Path, size: int) -> dict[str, Any]:
    return {"id": scan_id, "filename": filename, "stored_filename": path.name, "size_bytes": size,
            "format": path.suffix.lower().lstrip(".").upper(), "uploaded_at": _now()}


async def store_upload(folder: Path, upload, filename: str) -> dict[str, Any]:
    """Store a scan sent as a multipart file (the project's main upload); returns its record (not yet registered)."""
    scan_id, path = new_scan_path(folder, filename)
    size = 0
    try:
        with path.open("wb") as out:
            while chunk := await upload.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > SCAN_SIZE_LIMIT:
                    raise ValueError("The scan is larger than 30 GB.")
                out.write(chunk)
        if size == 0:
            raise ValueError("Empty file.")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return scan_record(scan_id, filename, path, size)


def _scan(folder: Path, scan_id: str) -> dict[str, Any]:
    for record in _read_scans(folder):
        if record.get("id") == scan_id:
            return record
    raise HTTPException(status_code=404, detail="Scan not found")


def _with_check(folder: Path, record: dict[str, Any], fingerprint: str | None) -> dict[str, Any]:
    out = dict(record)
    status = scan_validation.read_status(folder, record["id"])
    if status:
        out["check"] = {k: status.get(k) for k in ("state", "started_at", "finished_at", "error", "summary",
                                                   "alignment", "options", "preview")}
        result_path = scan_validation.out_dir(folder, record["id"]) / "result.json"
        if status.get("state") == "done" and result_path.is_file() and fingerprint:
            try:
                with result_path.open("r", encoding="utf-8") as f:
                    head = f.read(4096)
                out["check"]["model_changed"] = f'"fingerprint": "{fingerprint}"' not in head
            except OSError:
                pass
    return out


def _fingerprint(folder: Path, project_id: str) -> str | None:
    """The model's fingerprint when it is already built (listing the scans must not build it)."""
    try:
        from app.services import building_model
        hit = building_model._MODEL_CACHE.get(project_id)
        return scan_validation.model_fingerprint(hit[1]) if hit else None
    except Exception:
        return None


@router.get("/api/projects/{project_id}/scans")
def list_scans(project_id: str):
    safe, folder = _folder(project_id)
    scans = _read_scans(folder)
    fingerprint = _fingerprint(folder, safe) if scans else None
    return {"project_id": safe, "scans": [_with_check(folder, s, fingerprint) for s in scans],
            "formats": sorted(s.lstrip(".").upper() for s in scan_io.SCAN_SUFFIXES)}


@router.post("/api/projects/{project_id}/scans/upload", status_code=201)
async def upload_scan(project_id: str, request: Request, filename: str):
    """Upload one scan as the raw request body (no form encoding), streamed straight to disk."""
    safe, folder = _folder(project_id)
    name = Path(filename or "").name
    try:
        scan_id, path = new_scan_path(folder, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    size = 0
    try:
        with path.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > SCAN_SIZE_LIMIT:
                    raise HTTPException(status_code=413, detail="The scan is larger than 30 GB.")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Empty file.")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    record = add_scan_record(folder, scan_record(scan_id, name, path, size))
    return record


@router.delete("/api/projects/{project_id}/scans/{scan_id}")
def delete_scan(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    scans = _read_scans(folder)
    record = next((s for s in scans if s.get("id") == scan_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    if scan_id in scan_validation._RUNNING:
        raise HTTPException(status_code=409, detail="The scan is being checked; wait for it to finish.")
    _write_scans(folder, [s for s in scans if s.get("id") != scan_id])
    (folder / "scans" / record["stored_filename"]).unlink(missing_ok=True)
    shutil.rmtree(scan_validation.out_dir(folder, scan_id), ignore_errors=True)
    scan_validation._LIVE.pop(scan_id, None)
    return {"deleted": scan_id}


def _options(record: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    return {
        "units": options.get("units") if options.get("units") in ("auto", *scan_validation.UNIT_SCALES) else "auto",
        "alignment": options.get("alignment") if options.get("alignment") in ("auto", "as_is") else "auto",
        "up": options.get("up") if options.get("up") in ("auto", "x", "y", "z") else "auto",
        "tolerance_mm": min(max(float(options.get("tolerance_mm") or scan_validation.TOLERANCE_MM), 5.0), 200.0),
        # a point cloud made from photos lies on the room's flat surfaces: no pipes to find in it
        "pipes": record.get("generated_from") != "photos" and options.get("pipes", True) is not False,
    }


def _start(folder: Path, safe: str, record: dict[str, Any], clean: dict[str, Any]) -> dict[str, Any]:
    if not (folder / "scans" / record.get("stored_filename", "")).is_file():
        # e.g. the ready-made example, which carries this scan's check but not the scan file itself
        raise HTTPException(status_code=409, detail=(
            f"The scan file {record.get('filename', '')} is not in this copy of the project, only its check results "
            "(still shown). To check it again, upload the scan again."))

    def load_model_json() -> bytes:
        from app.services import building_model
        model = building_model.cached_building_model(folder, safe)
        if not model.get("elements"):
            raise ValueError("The project has no 3D model yet. Generate the 3D model first, then check the scan.")
        return building_model.cached_building_model_json(folder, safe)
    try:
        return scan_validation.start(folder, safe, record, clean, load_model_json)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/projects/{project_id}/scans/{scan_id}/check", status_code=202)
def start_check(project_id: str, scan_id: str, options: dict[str, Any] = Body(default={})):
    """Compare the scan with the project's 3D model in the background; poll the GET route for progress."""
    safe, folder = _folder(project_id)
    record = _scan(folder, scan_id)
    return _start(folder, safe, record, {**_options(record, options), "mode": "full"})


@router.post("/api/projects/{project_id}/scans/{scan_id}/preview", status_code=202)
def start_preview(project_id: str, scan_id: str, options: dict[str, Any] = Body(default={})):
    """Place the scan on the model without comparing it (steps 1 to 3), so the 3D view shows it at once in Scan and
    Scan + model; poll the check's GET route for progress. A scan already placed, compared or being checked is left
    as it is (its status is returned)."""
    safe, folder = _folder(project_id)
    record = _scan(folder, scan_id)
    status = scan_validation.read_status(folder, scan_id)
    if status and status.get("state") in ("running", "done"):
        return status
    return _start(folder, safe, record, {**_options(record, options), "pipes": False, "mode": "preview"})


@router.get("/api/projects/{project_id}/scans/{scan_id}/check")
def check_status(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    _scan(folder, scan_id)
    status = scan_validation.read_status(folder, scan_id)
    if status is None:
        return {"scan_id": scan_id, "state": "not_started", "steps": [
            {"key": k, "label": label, "status": "pending", "detail": ""} for k, label in scan_validation.STEPS]}
    return status


def _output(folder: Path, scan_id: str, name: str) -> Path:
    path = scan_validation.out_dir(folder, scan_id) / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No scan check result yet. Run the check first.")
    return path


@router.get("/api/projects/{project_id}/scans/{scan_id}/result")
def check_result(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    _scan(folder, scan_id)
    return Response(_output(folder, scan_id, "result.json").read_bytes(), media_type="application/json")


@router.get("/api/projects/{project_id}/scans/{scan_id}/report.html")
def check_report(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    _scan(folder, scan_id)
    return FileResponse(_output(folder, scan_id, "report.html"), media_type="text/html")


@router.get("/api/projects/{project_id}/scans/{scan_id}/elements.csv")
def check_csv(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    record = _scan(folder, scan_id)
    name = Path(record.get("filename") or "scan").stem
    return FileResponse(_output(folder, scan_id, "elements.csv"), media_type="text/csv",
                        filename=f"scan-check-{name}.csv")


@router.get("/api/projects/{project_id}/scans/{scan_id}/pipes.csv")
def check_pipes_csv(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    record = _scan(folder, scan_id)
    name = Path(record.get("filename") or "scan").stem
    path = scan_validation.out_dir(folder, scan_id) / "pipes.csv"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="This check has no pipe list (it ran before pipes were looked for). Run it again.")
    return FileResponse(path, media_type="text/csv", filename=f"pipes-{name}.csv")


@router.get("/api/projects/{project_id}/scans/{scan_id}/points.bin")
def check_points(project_id: str, scan_id: str):
    safe, folder = _folder(project_id)
    _scan(folder, scan_id)
    return FileResponse(_output(folder, scan_id, "points.bin"), media_type="application/octet-stream")


@router.get("/api/projects/{project_id}/scans/{scan_id}/colors.bin")
def scan_colors(project_id: str, scan_id: str):
    """The scan's own colour of each point in points.bin (R, G, B bytes), when the scan file has colour."""
    safe, folder = _folder(project_id)
    _scan(folder, scan_id)
    return FileResponse(_output(folder, scan_id, "colors.bin"), media_type="application/octet-stream")
