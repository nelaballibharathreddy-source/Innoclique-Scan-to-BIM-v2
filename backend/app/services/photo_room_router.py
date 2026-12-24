"""API: the room built from a project's photos (see photo_room): its result, pictures, files, and its heights."""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import FileResponse

from app.services import photo_room

router = APIRouter(tags=["Room from photos"])

PROJECTS_DIR = Path(__file__).resolve().parents[2] / "data" / "projects"
DOWNLOADS = {
    "e57": ("points.e57", "application/octet-stream", "room from photos - point cloud.e57"),
    "ply": ("points.ply", "application/octet-stream", "room from photos - point cloud.ply"),
    "dxf": ("room.dxf", "application/dxf", "room from photos - floor plan.dxf"),
    "panorama": ("panorama.jpg", "image/jpeg", "room from photos - panorama.jpg"),
    "overlay": ("overlay.jpg", "image/jpeg", "room from photos - walls found.jpg"),
}


def _folder(project_id: str) -> tuple[str, Path]:
    try:
        safe = str(UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Project not found") from None
    folder = PROJECTS_DIR / safe
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Project not found")
    return safe, folder


def _project(folder: Path) -> dict[str, Any]:
    path = folder / "project.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _save_project(folder: Path, project: dict[str, Any]) -> None:
    path = folder / "project.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(project, indent=2), encoding="utf-8")
    tmp.replace(path)


def _safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', " ", text).strip() or "Room"


@router.get("/api/projects/{project_id}/photo-room")
def get_photo_room(project_id: str):
    """The room built from the project's photos, or why there is none yet."""
    safe, folder = _folder(project_id)
    project = _project(folder)
    photos = project.get("photos") or []
    if not photos:
        raise HTTPException(status_code=404, detail="This project has no room photos.")
    out = folder / "artifacts" / photo_room.OUTPUT_DIR
    result_path = out / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else None
    stale = bool(result) and (result.get("fingerprint") != photo_room.photos_fingerprint(project)
                              or result.get("settings") != photo_room.settings_of(project))
    return {
        "project_id": safe, "photos": [{"id": p["id"], "filename": p["filename"], "size_bytes": p.get("size_bytes")}
                                       for p in photos],
        "settings": photo_room.settings_of(project), "result": result, "stale": stale,
        "registered": project.get("photo_room"), "missing_support": photo_room.missing_support(),
        "downloads": {k: f"/api/projects/{safe}/photo-room/files/{k}" for k, (name, _, _) in DOWNLOADS.items()
                      if (out / name).is_file()},
    }


@router.get("/api/projects/{project_id}/photo-room/files/{kind}")
def photo_room_file(project_id: str, kind: str):
    safe, folder = _folder(project_id)
    if kind not in DOWNLOADS:
        raise HTTPException(status_code=404, detail="Unknown file")
    name, media, download = DOWNLOADS[kind]
    path = folder / "artifacts" / photo_room.OUTPUT_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not made yet: press Generate 3D model.")
    title = _safe_name(_project(folder).get("name") or "Room")
    inline = kind in ("panorama", "overlay")
    return FileResponse(path, media_type=media, filename=None if inline else f"{title} - {download}",
                        headers={"Cache-Control": "no-cache"})


@router.post("/api/projects/{project_id}/photo-room/settings")
def set_photo_room_settings(project_id: str, body: dict[str, Any] = Body(default={})):
    """Set the camera height and / or the ceiling height (metres; empty for 'work it out') and build again."""
    safe, folder = _folder(project_id)
    project = _project(folder)
    if not project.get("photos"):
        raise HTTPException(status_code=404, detail="This project has no room photos.")

    def metres(key: str, lo: float, hi: float) -> float | None:
        value = body.get(key)
        if value in (None, "", 0):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{key}: a number of metres") from None
        if not lo <= value <= hi:
            raise HTTPException(status_code=400, detail=f"{key}: between {lo} and {hi} m")
        return round(value, 3)
    settings = {"camera_height_m": metres("camera_height_m", 0.3, 3.0),
                "ceiling_height_m": metres("ceiling_height_m", 1.8, 12.0)}
    if settings["camera_height_m"] and settings["ceiling_height_m"] and settings["ceiling_height_m"] <= settings["camera_height_m"]:
        raise HTTPException(status_code=400, detail="The ceiling must be higher than the camera.")
    project["photo_room_settings"] = settings
    _save_project(folder, project)
    from app.services import auto_pipeline
    try:
        status = auto_pipeline.start(folder, safe)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"settings": settings, "run": status}


def register_outputs(folder: Path, project_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """
    Put the room's floor plan (DXF) among the project's CAD models and its point cloud (E57) among its scans,
    replacing the ones made from the photos before. Returns the project's photo_room record.
    """
    from app.services import scan_router
    out = folder / "artifacts" / photo_room.OUTPUT_DIR
    project = _project(folder)
    name = _safe_name(project.get("name") or "Room")
    old = project.get("photo_room") or {}
    # the floor plan
    models = [m for m in project.get("models") or [] if m.get("generated_from") != "photos"]
    for m in project.get("models") or []:
        if m.get("generated_from") == "photos":
            (folder / "models" / m["stored_filename"]).unlink(missing_ok=True)
    model_id = str(uuid4())
    (folder / "models").mkdir(parents=True, exist_ok=True)
    target = folder / "models" / f"{model_id}.dxf"
    shutil.copyfile(out / "room.dxf", target)
    now = datetime.now(timezone.utc).isoformat()
    models.append({"id": model_id, "filename": f"{name} - ROOM FROM PHOTOS - FLOOR PLAN.dxf",
                   "stored_filename": target.name, "model_type": "dxf", "converted_from": None,
                   "size_bytes": target.stat().st_size, "uploaded_at": now, "generated_from": "photos"})
    project["models"] = models
    # the point cloud
    if old.get("scan_id"):
        try:
            scan_router.delete_scan(project_id, old["scan_id"])
        except Exception:
            pass
    scan_id, path = scan_router.new_scan_path(folder, "room.e57")
    shutil.copyfile(out / "points.e57", path)
    record = scan_router.scan_record(scan_id, f"{name} - room from photos.e57", path, path.stat().st_size)
    record["generated_from"] = "photos"
    scan_router.add_scan_record(folder, record)
    project["photo_room"] = {"model_id": model_id, "scan_id": scan_id, "fingerprint": result["fingerprint"],
                             "settings": result["settings"], "finished_at": result["finished_at"]}
    _save_project(folder, project)
    return project["photo_room"]
