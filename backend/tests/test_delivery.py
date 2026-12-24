"""Phase 11: IFC export, reports, delivery package, save and reopen a project."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ifc_check  # noqa: E402

from app.services import delivery, ifc_export  # noqa: E402


def _box(x0, y0, z0, x1, y1, z1):
    v = [[x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0], [x0, y0, z1], [x1, y0, z1], [x1, y1, z1],
         [x0, y1, z1]]
    f = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7],
         [2, 7, 6], [3, 0, 4], [3, 4, 7]]
    return {"vertices": v, "faces": f}


def _storey(key, elev):
    return {"placement_id": f"d1:{key}", "base_level_key": key, "base_elevation_mm": elev}


def small_model() -> dict:
    """Two storeys: walls, a column, a door with its schedule, a window, a stair flight, a pump, a chair, a room
    named with a non-ASCII character, floor and roof slabs."""
    g, f = _storey("SSL@+0mm", 0.0), _storey("SSL@+3500mm", 3500.0)
    door_schedule = {"Door number": "D01", "Door type": "FD01", "Fire rating": "60 Min",
                     "Structural opening": "1000 × 2200 mm", "Schedule sheet": "A-600 DOOR SCHEDULE.dwg"}
    elements = [
        {"element_id": "d1:wall:0", "element_type": "wall", "component": "wall", "mesh": _box(0, 0, 0, 6000, 200, 3500),
         "lod": {"minimum_lod": 300}, "storey": g, "drawing_title": "A-101 GROUND.dwg", "is_external": True,
         "dimensions_mm": {"length": 6000, "thickness": 200, "height": 3500},
         "cad": {"layer": "A-WALL", "entity": "LWPOLYLINE", "handle": "2F1", "material": "Brick"}},
        {"element_id": "d1:wall:1", "element_type": "wall", "component": "partition wall",
         "mesh": _box(7000, 0, 0, 9000, 100, 3500), "lod": {"minimum_lod": 300}, "storey": g,
         "drawing_title": "A-101 GROUND.dwg", "dimensions_mm": {"length": 2000, "thickness": 100, "height": 3500}},
        {"element_id": "d1:column:0", "element_type": "column", "component": "column",
         "mesh": _box(0, 1000, 0, 400, 1400, 3500), "lod": {"minimum_lod": 100}, "storey": g,
         "drawing_title": "A-101 GROUND.dwg", "dimensions_mm": {"length": 400, "thickness": 400, "height": 3500},
         "cad": {"layer": "S-COLS", "entity": "HATCH", "handle": "9A", "material": "Reinforced concrete (structural)"}},
        {"element_id": "d1:door:0", "element_type": "door", "component": "door", "mesh": _box(6000, 0, 0, 7000, 200, 3500),
         "lod": {"minimum_lod": 300}, "storey": g, "drawing_title": "A-101 GROUND.dwg",
         "opening": {"axis": "h", "width_mm": 1000, "thickness_mm": 200, "sill_mm": 0, "head_mm": 2200, "tag": "D01",
                     "door_type": "FD01", "leaves": 1, "leaf_thickness_mm": 55, "schedule": door_schedule,
                     "height_source": "door schedule A-600"},
         "dimensions_mm": {"length": 1000, "thickness": 200, "height": 2200}},
        {"element_id": "d1:window:0", "element_type": "window", "component": "window",
         "mesh": _box(1000, 0, 3500, 3000, 200, 7000), "lod": {"minimum_lod": 300}, "storey": f,
         "drawing_title": "A-102 FIRST.dwg",
         "opening": {"axis": "h", "width_mm": 2000, "thickness_mm": 200, "sill_mm": 900, "head_mm": 2400, "tag": "W1",
                     "schedule": {"Mark": "W1", "Operation": "Fixed"}},
         "dimensions_mm": {"length": 2000, "thickness": 200, "height": 1500}},
        {"element_id": "d1:wall:2", "element_type": "wall", "component": "wall", "mesh": _box(0, 0, 3500, 1000, 200, 7000),
         "lod": {"minimum_lod": 300}, "storey": f, "drawing_title": "A-102 FIRST.dwg",
         "dimensions_mm": {"length": 1000, "thickness": 200, "height": 3500}},
        {"element_id": "stair:0:flight:0", "element_type": "stair", "component": "stair flight",
         "mesh": {"vertices": [[2000, 2000, 0], [3000, 2000, 0], [3000, 5000, 1750], [2000, 5000, 1750],
                               [2000, 2000, 150], [3000, 2000, 150]],
                  "faces": [[0, 1, 2], [0, 2, 3], [4, 5, 2], [4, 2, 3], [0, 1, 5], [0, 5, 4]]},
         "lod": {"minimum_lod": 100}, "storey": g, "stair": {"risers": 10, "rise_mm": 175, "going_mm": 280}},
        {"element_id": "d1:equipment:0", "element_type": "furniture", "component": "pump set",
         "mesh": _box(4000, 2000, 0, 5000, 2600, 800), "lod": {"minimum_lod": 500}, "storey": g,
         "furniture": {"room": "Pump room"}},
        {"element_id": "d1:chair:0", "element_type": "furniture", "component": "office chair",
         "mesh": _box(4000, 3000, 0, 4500, 3500, 900), "lod": {"minimum_lod": 500}, "storey": g,
         "mesh_parts": [{"color": "#334155", "opacity": 1, "faces": [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7]]},
                        {"color": "#94a3b8", "opacity": 0.5, "faces": [[0, 1, 5], [0, 5, 4]]}]},
    ]
    rect = [[0, 0, 9000, 6000]]
    slabs = [{"element_id": "slab:d1:SSL@+0mm:base", "element_type": "slab_extent", "level_key": "SSL@+0mm",
              "elevation_mm": 0.0, "outline_mm": [[0, 0], [9000, 0], [9000, 6000], [0, 6000]],
              "footprint": {"rects_mm": rect}, "role": "floor", "lod": {"minimum_lod": 200}},
             {"element_id": "slab:d1:roof", "element_type": "slab_extent", "level_key": "SSL@+7000mm",
              "elevation_mm": 7000.0, "outline_mm": [[0, 0], [9000, 0], [9000, 6000], [0, 6000]], "role": "roof",
              "lod": {"minimum_lod": 200}}]
    return {"project_id": "p1", "source": {"type": "dxf", "files": ["A-101 GROUND.dwg", "A-102 FIRST.dwg"]},
            "storeys": [{**g, "storey_height_mm": 3500.0, "drawing_title": "A-101 GROUND.dwg"},
                        {**f, "storey_height_mm": 3500.0, "drawing_title": "A-102 FIRST.dwg"}],
            "elements": elements, "slabs": slabs,
            "rooms": [{"name": "Pump room", "storey": g, "bounds_mm": [3500, 1500, 5500, 4000],
                       "source": "room label"},
                      {"name": "Café × 2", "storey": f, "bounds_mm": [0, 0, 4000, 4000]}],
            "excluded_plans": [{"drawing_title": "A-900 DETAILS.pdf", "reason": "detail sheet"}],
            "lod_notes": {"300": "LOD 300 - design model."}, "limitations": ["Heights from the plans."]}


PID = "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize("schema", ["IFC4", "IFC2X3"])
@pytest.mark.parametrize("lod", [100, 200, 300, 400, 500])
def test_ifc_is_well_formed(schema, lod):
    text, summary = ifc_export.export_ifc(small_model(), project_name="Test × project", project_id=PID, lod=lod,
                                          schema=schema)
    result = ifc_check.check(text)
    assert result["schema"] == schema
    assert summary["products"] > 0
    assert "\\X2\\00D7\\X0\\" in text                       # the multiplication sign, encoded
    assert "IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.)" in text


def classes(text):
    return [m.group(1) for m in re.finditer(r"^#\d+=(IFC[A-Z]+)\(", text, re.M)]


def test_lod_content_follows_the_viewer():
    m = small_model()
    t100 = classes(ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=100)[0])
    assert "IFCWALL" not in t100 and "IFCCOLUMN" in t100 and "IFCSTAIRFLIGHT" in t100
    assert "IFCBUILDINGELEMENTPROXY" in t100                 # storey massing
    t200 = classes(ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=200)[0])
    assert "IFCDOOR" not in t200 and t200.count("IFCWALL") == 5    # door and window gaps are solid wall at 200
    assert "IFCSLAB" in t200 and "IFCSPACE" not in t200
    t300 = classes(ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=300)[0])
    assert "IFCDOOR" in t300 and "IFCWINDOW" in t300 and t300.count("IFCSPACE") == 2
    assert "IFCPUMP" not in t300
    t500 = ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=500)[0]
    assert "IFCPUMP(" in t500 and "IFCFURNITURE(" in t500 and ".CHAIR." in t500
    t500b = ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=500, schema="IFC2X3")[0]
    assert "IFCPUMP(" not in t500b and "IFCFURNISHINGELEMENT(" in t500b


def test_door_window_and_walls_around_them():
    text = ifc_export.export_ifc(small_model(), project_name="t", project_id=PID, lod=300)[0]
    door = re.search(r"IFCDOOR\(([^;]*)\);", text).group(1)
    args = ifc_check.split_args(door)
    assert args[2] == "'Door D01'" and args[7] == "'D01'"
    assert float(args[8]) == 2200.0 and float(args[9]) == 1000.0     # OverallHeight, OverallWidth
    assert "'Wall above door D01'" in text                          # lintel to the wall top
    assert "'Wall below window W1'" in text and "'Wall above window W1'" in text
    assert "'Innoclique_Schedule'" in text and "'60 Min'" in text and "'FireRating'" in text
    # the source of each element
    assert "'A-WALL'" in text and "'2F1'" in text and "'Innoclique_Source'" in text


def test_guids_are_stable_and_match_the_schedule():
    m = small_model()
    a = ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=400)[0]
    b = ifc_export.export_ifc(m, project_name="t", project_id=PID, lod=400)[0]
    guid = lambda t: re.search(r"IFCWALL\('([^']+)'", t).group(1)
    assert guid(a) == guid(b)
    rows = delivery.component_rows(m, PID, 400)
    wall = next(r for r in rows if r["ElementId"] == "d1:wall:0")
    assert wall["GlobalId"] == guid(a)
    assert wall["SourceDrawing"] == "A-101 GROUND.dwg" and wall["CADHandle"] == "2F1"


def test_geometry_extrusion_and_y_flip():
    text = ifc_export.export_ifc(small_model(), project_name="t", project_id=PID, lod=300)[0]
    parsed = ifc_check.parse(text)["entities"]
    # the first wall: 6000 x 200 box -> an extrusion 3500 high
    depths = {float(args[3]) for name, args in parsed.values() if name == "IFCEXTRUDEDAREASOLID"}
    assert 3500.0 in depths
    # its placement is at y = -100 (model y 0..200 is south of the origin in IFC)
    assert "IFCCARTESIANPOINT((3000.0,-100.0,0.))" in text


SCAN_PIPES = [
    {"id": "pipe-1", "start_mm": [1000.0, 500.0, 2800.0], "end_mm": [5000.0, 500.0, 2800.0], "diameter_mm": 168.4,
     "nominal": "DN150", "nominal_match": True, "orientation": "horizontal", "slope_pct": 0.0, "length_mm": 4000.0,
     "seen_length_mm": 3000.0, "arc_deg": 200, "observed_fraction": 0.75, "fit_rms_mm": 1.8, "level": "SSL@0mm",
     "height_above_floor_mm": 2800.0, "confidence": "high", "connects_to": ["Pump P1"]},
    {"id": "pipe-2", "start_mm": [5000.0, 500.0, 2800.0], "end_mm": [5000.0, 500.0, 600.0], "diameter_mm": 168.4,
     "nominal": "DN150", "nominal_match": True, "orientation": "vertical", "slope_pct": None, "length_mm": 2200.0,
     "seen_length_mm": 2000.0, "arc_deg": 180, "observed_fraction": 0.9, "fit_rms_mm": 1.7, "level": "SSL@0mm",
     "height_above_floor_mm": 600.0, "confidence": "medium", "connects_to": []},
]
SCAN_FITTINGS = [{"kind": "elbow", "pipes": ["pipe-1", "pipe-2"], "point_mm": [5000.0, 500.0, 2800.0],
                  "diameter_mm": 168.4, "inferred": True}]


@pytest.mark.parametrize("schema", ["IFC4", "IFC2X3"])
def test_scan_pipes_in_ifc(schema):
    text, summary = ifc_export.export_ifc(small_model(), project_name="t", project_id=PID, lod=300, schema=schema,
                                          pipes=SCAN_PIPES, fittings=SCAN_FITTINGS, pipe_source="plant.e57")
    ifc_check.check(text)
    names = classes(text)
    if schema == "IFC4":
        assert names.count("IFCPIPESEGMENT") == 2 and names.count("IFCPIPEFITTING") == 1
        assert ".RIGIDSEGMENT." in text and ".BEND." in text
    else:
        assert names.count("IFCFLOWSEGMENT") == 2 and names.count("IFCFLOWFITTING") == 1
    assert summary["pipes"] == 3
    parsed = ifc_check.parse(text)["entities"]
    radii = {float(args[3]) for name, args in parsed.values() if name == "IFCCIRCLEPROFILEDEF"}
    assert 84.2 in radii
    depths = {float(args[3]) for name, args in parsed.values() if name == "IFCEXTRUDEDAREASOLID"}
    assert 4000.0 in depths and 2200.0 in depths
    # the run along x: its placement's axis is (1, 0, 0); the riser points down
    assert re.search(r"IFCDIRECTION\(\(1\.0?,0\.,0\.\)\)", text) and re.search(r"IFCDIRECTION\(\(0\.,0\.,-1\.0?\)\)", text)
    assert "'DN150'" in text and "'Pump P1'" in text and "'plant.e57'" in text and "'Innoclique_ScanPipe'" in text


def test_prism_outline_rejects_non_prisms():
    box = _box(0, 0, 0, 10, 10, 10)
    outline, z0, z1 = ifc_export.prism_outline(box["vertices"], box["faces"])
    assert len(outline) == 4 and (z0, z1) == (0, 10)
    stair = small_model()["elements"][6]["mesh"]
    assert ifc_export.prism_outline(stair["vertices"], stair["faces"]) is None


def test_report_and_schedules():
    m = small_model()
    html = delivery.project_report_html(m, {"id": PID, "name": "Test project"}, lod=400, scans=[
        {"filename": "site.e57", "check": {"summary": {"counts": {"matches": 7, "missing": 1}, "extra_objects": 2,
                                                       "deviation_mm": {"median": 3.1}}}}])
    for text in ("Test project", "D01", "FD01", "60 Min", "W1", "Pump room", "Café × 2", "site.e57",
                 "A-101 GROUND.dwg", "detail sheet", "Heights from the plans."):
        assert text in html, text
    doors = delivery.schedule_rows(m, "door")
    assert doors[0]["Mark"] == "D01" and doors[0]["Width_mm"] == 1000.0 and doors[0]["Room"] == ""
    rooms = delivery.room_rows(m)
    assert {r["Room"] for r in rooms} == {"Pump room", "Café × 2"} and rooms[0]["Area_m2"]
    text = delivery.csv_text(delivery.component_rows(m, PID, 500), delivery.COMPONENT_COLUMNS)
    rows = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))
    pump = next(r for r in rows if r["Component"] == "pump set")
    assert pump["IfcClass"] == "IfcPump" and pump["Room"] == "Pump room"


def make_project(root: Path) -> tuple[Path, dict]:
    folder = root / "projects" / PID
    (folder / "drawings").mkdir(parents=True)
    (folder / "models").mkdir()
    (folder / "scans").mkdir()
    (folder / "artifacts" / "imported").mkdir(parents=True)
    (folder / "artifacts" / "scan_check" / "s1").mkdir(parents=True)
    (folder / "drawings" / "a.pdf").write_bytes(b"%PDF-1.4 details")
    for name in ("g", "f"):
        (folder / "models" / f"{name}.dwg").write_bytes(b"AC1032" + name.encode() * 100)
        (folder / "models" / f"{name}.dxf").write_bytes(b"0\nSECTION\n" * 1000)         # converted copy
    (folder / "scans" / "s1.e57").write_bytes(b"ASTM-E57" + b"\0" * 100)
    (folder / "artifacts" / "imported" / "g.json").write_text('{"source_type": "dxf"}')
    (folder / "artifacts" / "auto_model_status.json").write_text(json.dumps({"project_id": PID}))
    (folder / "artifacts" / "scan_check" / "s1" / "report.html").write_text("<html>scan report</html>")
    (folder / "artifacts" / "scan_check" / "s1" / "status.json").write_text(json.dumps({"state": "done"}))
    project = {"id": PID, "name": "Test project", "project_type": "building", "created_at": "2026-01-01T00:00:00",
               "drawings": [{"id": "a", "filename": "A-900 DETAILS.pdf", "stored_filename": "a.pdf"}],
               "models": [{"id": "g", "filename": "A-101 GROUND.dwg", "stored_filename": "g.dxf", "model_type": "dxf",
                           "converted_from": "g.dwg"},
                          {"id": "f", "filename": "A-102 FIRST.dwg", "stored_filename": "f.dxf", "model_type": "dxf",
                           "converted_from": "f.dwg"}],
               "scans": [{"id": "s1", "filename": "site.e57", "stored_filename": "s1.e57"}]}
    (folder / "project.json").write_text(json.dumps(project))
    return folder, project


def test_delivery_package(tmp_path):
    folder, project = make_project(tmp_path)
    steps = []
    out = delivery.build_package(folder, project, small_model(),
                                 {"lod": 400, "schemas": ["IFC4", "IFC2X3"], "sources": "used"},
                                 tmp_path / "out", lambda d, f: steps.append((d, f)),
                                 [{"id": "s1", "filename": "site.e57", "check": {"summary": {}}}])
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        root = names[0].split("/")[0]
        rel = {n[len(root) + 1:] for n in names}
        assert {"model/Test project-LOD400-IFC4.ifc", "model/Test project-LOD400-IFC2X3.ifc",
                "reports/project-report.html", "reports/components.csv", "reports/door-schedule.csv",
                "reports/window-schedule.csv", "reports/rooms.csv", "scan-checks/site-report.html",
                "sources/source-files.csv", "sources/files/A-101 GROUND.dwg", "sources/files/A-102 FIRST.dwg",
                "manifest.json", "README.txt"} <= rel
        assert "sources/files/A-900 DETAILS.pdf" not in rel           # not used for the model
        manifest = json.loads(z.read(f"{root}/manifest.json"))
        for entry in manifest["files"]:
            data = z.read(f"{root}/{entry['path']}")
            assert hashlib.sha256(data).hexdigest() == entry["sha256"], entry["path"]
        ifc_check.check(z.read(f"{root}/model/Test project-LOD400-IFC2X3.ifc").decode())
        sources = list(csv.DictReader(io.StringIO(z.read(f"{root}/sources/source-files.csv").decode().lstrip("﻿"))))
        used = {r["File"]: r["Used for"] for r in sources}
        assert used["A-101 GROUND.dwg"] == "3D model: storey plan"
        assert used["A-900 DETAILS.pdf"] == "not used: detail sheet"
    assert steps and steps[-1][1] > 0.9


def test_save_and_reopen(tmp_path):
    folder, project = make_project(tmp_path)
    saved = delivery.save_project(folder, project, tmp_path / "out", lambda d, f: None)
    assert saved.name == "Test project.innoclique.zip"
    with zipfile.ZipFile(saved) as z:
        names = set(z.namelist())
    assert "models/g.dwg" in names and "models/g.dxf" not in names            # the DXF copy is made again
    assert {"project.json", "innoclique-project.json", "drawings/a.pdf", "scans/s1.e57",
            "artifacts/imported/g.json", "artifacts/scan_check/s1/report.html"} <= names

    opened = delivery.open_project(saved, tmp_path / "projects")
    new = tmp_path / "projects" / opened["id"]
    assert opened["id"] != PID and new.is_dir()
    assert opened["name"].startswith("Test project (opened")                # the original is still there
    assert opened["saved_from"]["project_id"] == PID
    assert (new / "models" / "g.dwg").read_bytes() == (folder / "models" / "g.dwg").read_bytes()
    assert PID not in (new / "artifacts" / "auto_model_status.json").read_text()
    assert json.loads((new / "project.json").read_text())["id"] == opened["id"]
    assert not list((tmp_path / "tmp").iterdir())                            # staging folder cleaned up


def test_open_rejects_other_files_and_unsafe_paths(tmp_path):
    (tmp_path / "projects").mkdir()
    plain = tmp_path / "drawings.zip"
    with zipfile.ZipFile(plain, "w") as z:
        z.writestr("plan.pdf", b"%PDF")
    with pytest.raises(delivery.ProjectFileError):
        delivery.open_project(plain, tmp_path / "projects")
    not_zip = tmp_path / "x.zip"
    not_zip.write_bytes(b"hello")
    with pytest.raises(delivery.ProjectFileError):
        delivery.open_project(not_zip, tmp_path / "projects")
    evil = tmp_path / "evil.innoclique.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("innoclique-project.json", json.dumps({"format": "innoclique-project", "version": 1}))
        z.writestr("project.json", json.dumps({"id": "x", "name": "Evil"}))
        z.writestr("../escape.txt", b"no")
        z.writestr("drawings/../../escape2.txt", b"no")
        z.writestr("other/file.txt", b"no")
        z.writestr("drawings/ok.pdf", b"%PDF")
    opened = delivery.open_project(evil, tmp_path / "projects")
    new = tmp_path / "projects" / opened["id"]
    assert (new / "drawings" / "ok.pdf").is_file()
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "projects" / "escape2.txt").exists()
    assert not (new / "other").exists()
