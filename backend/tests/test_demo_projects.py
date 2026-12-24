"""The ready-made Scan to BIM example: shipped complete, copied in once, and protected from being regenerated."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.services import auto_pipeline_router, demo_projects, scan_router  # noqa: E402

EXAMPLE = BACKEND / "demo_projects" / "spurthi"


@pytest.mark.skipif(not (EXAMPLE / "project.json").is_file(), reason="the ready-made example is not in this copy")
def test_shipped_example_is_complete():
    project = json.loads((EXAMPLE / "project.json").read_text(encoding="utf-8"))
    assert project["ready_made"] is True and project["name"] == "spurthi"
    assert project["drawings"] == []                       # the PDFs are not shipped, so none are listed
    imported = {p.name.split(".")[0] for p in (EXAMPLE / "artifacts" / "imported").glob("*.json")}
    assert imported and imported <= {m["id"] for m in project["models"]}
    scans = json.loads((EXAMPLE / "scans" / "index.json").read_text(encoding="utf-8"))["scans"]
    assert [s["filename"] for s in scans][-1] == "plant-room-test-scan.e57"   # the scan the 3D page opens with
    for scan in scans:
        check = EXAMPLE / "artifacts" / "scan_check" / scan["id"]
        status = json.loads((check / "status.json").read_text(encoding="utf-8"))
        assert status["state"] == "done" and status["project_id"] == project["id"]
        for name in ("result.json", "report.html", "elements.csv", "pipes.csv"):
            assert (check / name).is_file(), name
        points = (check / "points.bin").stat().st_size // 16       # x, y, z, distance: four float32 each
        assert points > 0 and (check / "points.bin").stat().st_size == points * 16
        assert (check / "colors.bin").stat().st_size == points * 3  # R, G, B bytes, in the same order
    plant = next(s for s in scans if s.get("sample_file"))
    assert (demo_projects.SAMPLES_DIR / plant["sample_file"]).stat().st_size == plant["size_bytes"]


def _example(tmp_path: Path) -> Path:
    demo = tmp_path / "demo_projects" / "example"
    (demo / "scans").mkdir(parents=True)
    (demo / "project.json").write_text(json.dumps({"id": "12345678-1234-5678-1234-567812345678", "name": "example",
                                                   "drawings": [], "models": [], "ready_made": True}))
    (demo / "scans" / "index.json").write_text(json.dumps({"scans": [
        {"id": "s1", "filename": "room.e57", "stored_filename": "s1.e57", "sample_file": "room.e57"}]}))
    (tmp_path / "samples").mkdir()
    (tmp_path / "samples" / "room.e57").write_bytes(b"E57 points")
    return demo.parent


def test_install_copies_each_example_once(tmp_path: Path):
    demo_dir = _example(tmp_path)
    projects, marker = tmp_path / "data" / "projects", tmp_path / "data" / "installed.json"
    args = dict(projects_dir=projects, marker=marker, demo_dir=demo_dir, samples_dir=tmp_path / "samples")
    assert demo_projects.install(**args) == ["example"]
    folder = projects / "12345678-1234-5678-1234-567812345678"
    assert (folder / "project.json").is_file()
    assert (folder / "scans" / "s1.e57").read_bytes() == b"E57 points"      # the scan comes from the samples
    assert not (tmp_path / "data" / "tmp" / "example-12345678-1234-5678-1234-567812345678").exists()
    assert demo_projects.install(**args) == []                               # already there
    shutil.rmtree(folder)
    assert demo_projects.install(**args) == [] and not folder.exists()       # deleted by the user: stays deleted
    marker.unlink()
    assert demo_projects.install(**args) == ["example"]                      # unless they ask for it back


def test_install_keeps_a_project_already_there(tmp_path: Path):
    demo_dir = _example(tmp_path)
    folder = tmp_path / "projects" / "12345678-1234-5678-1234-567812345678"
    folder.mkdir(parents=True)
    (folder / "project.json").write_text('{"name": "the original"}')
    assert demo_projects.install(projects_dir=tmp_path / "projects", marker=tmp_path / "m.json",
                                 demo_dir=demo_dir, samples_dir=tmp_path / "samples") == []
    assert json.loads((folder / "project.json").read_text())["name"] == "the original"


def test_generate_and_recheck_refused_without_their_files(tmp_path: Path, monkeypatch):
    project_id = "12345678-1234-5678-1234-567812345678"
    folder = tmp_path / project_id
    (folder / "models").mkdir(parents=True)
    (folder / "scans").mkdir()
    project = {"id": project_id, "name": "p", "drawings": [], "models": [
        {"id": "m1", "filename": "plan.dwg", "stored_filename": "m1.dxf", "converted_from": "m1.dwg", "model_type": "dxf"}]}
    (folder / "project.json").write_text(json.dumps({**project, "ready_made": True}))
    (folder / "scans" / "index.json").write_text(json.dumps({"scans": [
        {"id": "s1", "filename": "site.e57", "stored_filename": "s1.e57"}]}))
    monkeypatch.setattr(auto_pipeline_router, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(scan_router, "PROJECTS_DIR", tmp_path)
    with pytest.raises(HTTPException) as refused:
        auto_pipeline_router.start_auto_model(project_id)
    assert refused.value.status_code == 409 and "ready-made" in refused.value.detail
    (folder / "project.json").write_text(json.dumps(project))
    with pytest.raises(HTTPException) as refused:
        auto_pipeline_router.start_auto_model(project_id)
    assert refused.value.status_code == 409 and "plan.dwg" in refused.value.detail
    (folder / "models" / "m1.dwg").write_bytes(b"dwg")                        # not converted yet: that is fine
    assert auto_pipeline_router.missing_sources(folder)[1] == []
    with pytest.raises(HTTPException) as refused:
        scan_router.start_check(project_id, "s1", {})
    assert refused.value.status_code == 409 and "site.e57" in refused.value.detail
