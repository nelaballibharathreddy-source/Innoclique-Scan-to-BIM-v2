"""API: one-click PDF-to-model generation and its progress."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.services import auto_pipeline

router = APIRouter(tags=["Automatic model"])

PROJECTS_DIR = Path(__file__).resolve().parents[2] / "data" / "projects"


def _folder(project_id: str) -> tuple[str, Path]:
    try:
        safe = str(UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Project not found") from None
    folder = PROJECTS_DIR / safe
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Project not found")
    return safe, folder


def missing_sources(folder: Path) -> tuple[dict[str, Any], list[str]]:
    """The project, and the names of its uploaded drawings and CAD/BIM files whose file is not in its folder."""
    try:
        project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, []
    missing = [d.get("filename") or d.get("stored_filename") for d in project.get("drawings") or []
               if d.get("stored_filename") and not (folder / "drawings" / d["stored_filename"]).is_file()]
    for m in project.get("models") or []:
        names = [m.get("stored_filename"), m.get("converted_from")]   # a DWG is kept until it is converted
        if any(names) and not any(n and (folder / "models" / n).is_file() for n in names):
            missing.append(m.get("filename") or m.get("stored_filename"))
    return project, missing


@router.post("/api/projects/{project_id}/auto-model", status_code=202)
def start_auto_model(project_id: str):
    """Start generating the model from the project's PDFs; poll the GET route for progress."""
    safe, folder = _folder(project_id)
    # Generating again without the files would throw away the model made from them.
    project, missing = missing_sources(folder)
    if project.get("ready_made"):
        raise HTTPException(status_code=409, detail=(
            "This is a ready-made example project: its 3D model and scan checks are already made, and the drawings "
            "it was made from are not included, so it cannot be generated again. Look at it under Whole building "
            "(the scan check panel shows its scans), or start a new project to make a model from your own files."))
    if missing:
        names = ", ".join(str(n) for n in missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
        raise HTTPException(status_code=409, detail=(
            f"{len(missing)} file(s) this project was made from are not in its folder ({names}). Upload them again, "
            "or open the project's saved file (.innoclique.zip), then generate. The 3D model made before is kept."))
    try:
        return auto_pipeline.start(folder, safe)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/projects/{project_id}/auto-model")
def get_auto_model_status(project_id: str):
    safe, folder = _folder(project_id)
    status = auto_pipeline.read_status(folder, safe)
    if status is None:
        return {"project_id": safe, "state": "not_started", "steps": [
            {"key": key, "label": label, "status": "pending", "detail": ""} for key, label in auto_pipeline.STEPS]}
    return status
