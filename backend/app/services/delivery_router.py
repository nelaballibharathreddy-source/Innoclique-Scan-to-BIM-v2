"""API: BIM export and delivery (Phase 11) -- IFC export, reports, delivery package, save / open a project."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from app.services import delivery, ifc_export

router = APIRouter(tags=["BIM export and delivery"])

PROJECT_FILE_LIMIT = 30 * 1024 ** 3


def _folder(project_id: str) -> tuple[str, Path]:
    try:
        safe = str(UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Project not found") from None
    folder = delivery.PROJECTS_DIR / safe
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Project not found")
    return safe, folder


def _project(folder: Path) -> dict[str, Any]:
    try:
        return json.loads((folder / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="Project not found") from None


def _model(folder: Path, project_id: str) -> dict[str, Any]:
    from app.services import building_model

    try:
        model = building_model.cached_building_model(folder, project_id)
    except Exception as exc:                  # noqa: BLE001
        raise HTTPException(status_code=409, detail=f"The 3D model could not be built: {exc}") from exc
    if not (model.get("elements") or model.get("slabs")):
        raise HTTPException(status_code=409, detail="The project has no 3D model yet. Generate the 3D model first.")
    return model


def _lod(value: int) -> int:
    if value not in ifc_export.LODS:
        raise HTTPException(status_code=400, detail="LOD must be 100, 200, 300, 400 or 500.")
    return value


def _download(name: str) -> dict[str, str]:
    ascii_name = name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "")
    return {"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"}


def _scans(folder: Path) -> list[dict[str, Any]]:
    from app.services import scan_router

    out = []
    for scan in scan_router._read_scans(folder):
        status = folder / "artifacts" / "scan_check" / str(scan.get("id")) / "status.json"
        try:
            check = json.loads(status.read_text(encoding="utf-8")) if status.is_file() else None
        except (OSError, ValueError):
            check = None
        # a scan only placed on the model (not compared) has no results for the delivery
        out.append({**scan, "check": check if check and check.get("state") == "done" and not check.get("preview") else None})
    return out


@router.get("/api/projects/{project_id}/export/ifc")
def export_ifc(project_id: str, lod: int = Query(400), schema: str = Query("IFC4"), rooms: bool = Query(True),
               furniture: bool = Query(True), pipes: bool = Query(True)):
    safe, folder = _folder(project_id)
    project = _project(folder)
    model = _model(folder, safe)
    schema = schema.upper()
    if schema not in ifc_export.SCHEMAS:
        raise HTTPException(status_code=400, detail="schema must be IFC4 or IFC2X3")
    name = f"{delivery.slug(project.get('name') or 'project')}-LOD{_lod(lod)}-{schema}.ifc"
    found, fittings, source = delivery.scan_pipes(folder, _scans(folder)) if pipes else ([], [], None)
    text, summary = ifc_export.export_ifc(model, project_name=project.get("name") or "Project", project_id=safe,
                                          lod=lod, schema=schema, rooms=rooms, furniture=furniture, file_name=name,
                                          pipes=found, fittings=fittings, pipe_source=source)
    headers = _download(name)
    headers["X-Ifc-Summary"] = json.dumps({"products": summary["products"], "storeys": summary["storeys"],
                                           "schema": summary["schema"], "lod": summary["lod"],
                                           "pipes": summary.get("pipes", 0)})
    return Response(text.encode("utf-8"), media_type="application/x-step", headers=headers)


@router.get("/api/projects/{project_id}/export/report.html")
def export_report(project_id: str, lod: int = Query(400)):
    safe, folder = _folder(project_id)
    project = _project(folder)
    model = _model(folder, safe)
    return HTMLResponse(delivery.project_report_html(model, project, lod=_lod(lod), scans=_scans(folder)))


@router.get("/api/projects/{project_id}/export/components.csv")
def export_components(project_id: str, lod: int = Query(400)):
    safe, folder = _folder(project_id)
    project = _project(folder)
    model = _model(folder, safe)
    rows = delivery.component_rows(model, safe, _lod(lod))
    name = f"{delivery.slug(project.get('name') or 'project')}-components-LOD{lod}.csv"
    return Response(delivery.csv_text(rows, delivery.COMPONENT_COLUMNS).encode("utf-8"),
                    media_type="text/csv; charset=utf-8", headers=_download(name))


@router.post("/api/projects/{project_id}/export/package", status_code=202)
def start_package(project_id: str, options: dict[str, Any] = Body(default={})):
    safe, folder = _folder(project_id)
    project = _project(folder)
    lod = _lod(int(options.get("lod") or 400))
    schemas = [str(s).upper() for s in options.get("schemas") or ["IFC4"]]
    if not schemas or any(s not in ifc_export.SCHEMAS for s in schemas):
        raise HTTPException(status_code=400, detail="schemas: IFC4 and / or IFC2X3")
    sources = options.get("sources") or "used"
    if sources not in ("used", "all", "none"):
        raise HTTPException(status_code=400, detail="sources: used, all or none")
    clean = {"lod": lod, "schemas": schemas, "rooms": bool(options.get("rooms", True)),
             "furniture": bool(options.get("furniture", True)), "sources": sources}

    def work(job: dict[str, Any], step) -> Path:
        step("Loading the 3D model", 0.01)
        from app.services import building_model
        model = building_model.cached_building_model(folder, safe)
        if not (model.get("elements") or model.get("slabs")):
            raise ValueError("The project has no 3D model yet. Generate the 3D model first.")
        out = delivery.build_package(folder, project, model, clean, delivery._job_dir(safe, job["id"]), step,
                                     [s for s in _scans(folder) if s.get("check")])
        job["summary"] = {"lod": lod, "schemas": schemas}
        return out

    return delivery.start_job("package", safe, folder, clean, work)


@router.post("/api/projects/{project_id}/save", status_code=202)
def start_save(project_id: str):
    safe, folder = _folder(project_id)
    project = _project(folder)

    def work(job: dict[str, Any], step) -> Path:
        return delivery.save_project(folder, project, delivery._job_dir(safe, job["id"]), step)

    return delivery.start_job("save", safe, folder, {}, work)


@router.get("/api/projects/{project_id}/jobs")
def jobs(project_id: str, kind: str | None = Query(None)):
    safe, _ = _folder(project_id)
    return {"project_id": safe, "jobs": delivery.list_jobs(safe, kind)}


@router.get("/api/projects/{project_id}/jobs/{job_id}")
def job(project_id: str, job_id: str):
    safe, _ = _folder(project_id)
    status = delivery.job_status(safe, job_id) if job_id.isalnum() else None
    if status is None:
        raise HTTPException(status_code=404, detail="No such job")
    return status


@router.get("/api/projects/{project_id}/jobs/{job_id}/download")
def job_download(project_id: str, job_id: str):
    safe, _ = _folder(project_id)
    path = delivery.job_file(safe, job_id) if job_id.isalnum() else None
    if path is None:
        raise HTTPException(status_code=404, detail="The file is not ready (or was replaced by a newer one).")
    return FileResponse(path, media_type="application/zip", filename=path.name)


@router.post("/api/projects/open", status_code=201)
async def open_project(request: Request, filename: str = Query("project.innoclique.zip")):
    """Open a saved project file (sent as the request body) as a new project."""
    tmp_dir = delivery.DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"open-{uuid4().hex}.zip"
    size = 0
    try:
        with open(tmp, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > PROJECT_FILE_LIMIT:
                    raise HTTPException(status_code=413, detail="The project file is larger than 30 GB.")
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="The file is empty.")
        import asyncio
        try:
            project = await asyncio.to_thread(delivery.open_project, tmp)
        except delivery.ProjectFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp.unlink(missing_ok=True)
    return {"project_id": project["id"], "name": project.get("name"), "filename": filename,
            "drawings": len(project.get("drawings") or []), "models": len(project.get("models") or [])}
