"""Pipes from piping drawings (DXF), and the model's pipes against the pipes found in a scan."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import cad_pipes, scan_validation  # noqa: E402


def test_labels():
    a = cad_pipes.parse_label("DN150 CHWS CL +3000")
    assert a["dn"] == 150 and a["service"] == "CHWS" and a["level_mm"] == 3000 and a["level_kind"] == "CL"
    b = cad_pipes.parse_label("DN100 DRAIN CL +0.600 FALL 1:100")
    assert b["level_mm"] == pytest.approx(600) and b["fall"] == pytest.approx(0.01) and b["service"] == "DRAIN"
    c = cad_pipes.parse_label("DN250 CWS RISER FROM CL +200 TO CL +3900")
    assert c["vertical"] == "RISER" and c["from_mm"] == 200 and c["to_mm"] == 3900 and c["service"] == "CW"
    d = cad_pipes.parse_label('4" HWS BOP +2850')
    assert d["dn"] == 100 and d["level_kind"] == "BOP" and d["service"] == "HW"
    assert cad_pipes.parse_label("DROP TO CL +1250")["to_mm"] == 1250
    assert cad_pipes.parse_label("150NB FIRE MAIN @ 3.2")["dn"] == 150


def test_sheet_roles():
    from app.services.imported_models import cad_sheet_role

    assert cad_sheet_role("MEP-2001_BASEMENT FLOOR - LOWER LEVEL - PIPING LAYOUT.dxf")[0] == "services"
    assert cad_sheet_role("P-101 Plumbing plan ground floor.dxf")[0] == "services"
    assert cad_sheet_role("ARC-1001_BASEMENT FLOOR PLAN - LOWER LEVEL.dwg")[0] == "floor_plan"
    assert cad_sheet_role("PLUMBING RISER DIAGRAM.dxf")[0] == "reference"


def _drawing(tmp: Path) -> Path:
    ezdxf = pytest.importorskip("ezdxf")
    doc = ezdxf.new("R2013")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    for layer in ("M-PIPE-CHWS", "P-DRAIN", "M-PIPE-ANNO"):
        doc.layers.add(layer)
    msp.add_line((0, 0), (10000, 0), dxfattribs={"layer": "M-PIPE-CHWS"})
    msp.add_text("DN200 CHWS CL +3000", height=200, dxfattribs={"layer": "M-PIPE-ANNO"}).set_placement((3000, 150))
    msp.add_lwpolyline([(5000, 0), (5000, 4000)], dxfattribs={"layer": "M-PIPE-CHWS"})       # a branch, no label
    msp.add_circle((5000, 4000), 60, dxfattribs={"layer": "M-PIPE-CHWS"})
    msp.add_text("DROP TO CL +1000", height=200, dxfattribs={"layer": "M-PIPE-ANNO"}).set_placement((5200, 4100))
    msp.add_line((0, 6000), (8000, 6000), dxfattribs={"layer": "P-DRAIN"})
    msp.add_text("DN100 DRAIN CL +500 FALL 1:50", height=200, dxfattribs={"layer": "M-PIPE-ANNO"}).set_placement((2000, 6150))
    msp.add_polyline3d([(12000, 0, 2500), (12000, 3000, 2500), (12000, 3000, 500)], dxfattribs={"layer": "M-PIPE-CHWS"})
    msp.add_text("FFL +0.000", height=200).set_placement((0, -2000))
    path = tmp / "M-101 GROUND FLOOR PIPING LAYOUT.dxf"
    doc.saveas(path)
    return path


def test_read_services_drawing(tmp_path):
    sheet = cad_pipes.read_services_dxf(_drawing(tmp_path))
    pipes = sheet["pipes"]
    main = next(p for p in pipes if p["start"][:2] == (0, 0))
    assert main["dn"] == 200 and main["start"][2] == 3000 and main["service"] == "CHWS"
    branch = next(p for p in pipes if p["start"][:2] == (5000, 0))
    assert branch["dn"] == 200 and branch["size_source"] == "inherited" and branch["start"][2] == 3000
    drop = next(p for p in pipes if p["start"][:2] == (5000, 4000))
    assert drop["start"][2] == 3000 and drop["end"][2] == 1000
    drain = next(p for p in pipes if p["service"] == "DRAIN")
    assert drain["start"][2] == 500 and drain["end"][2] == pytest.approx(500 - 8000 / 50)
    three_d = [p for p in pipes if p["start"][0] == 12000]
    assert len(three_d) == 2 and three_d[1]["end"][2] == 500 and three_d[0]["level_source"] == "geometry"

    storey = {"placement_id": "g:storey", "base_level_key": "SSL@+450mm", "base_elevation_mm": 450.0}
    elements = cad_pipes.pipe_elements(sheet, storey, model_id="m", title="M-101")
    runs = [e for e in elements if e["element_type"] == "pipe"]
    fittings = [e for e in elements if e["element_type"] == "pipe fitting"]
    assert len(runs) == len(pipes)
    assert {f["component"] for f in fittings} >= {"tee", "elbow"}
    first = runs[0]["pipe"]
    assert first["start_mm"] == [0.0, -0.0, 3450.0] and first["diameter_mm"] == pytest.approx(219.1)
    assert all(e["storey"]["placement_id"] == "g:storey" for e in elements)


def _model_pipe(eid, a, b, dn):
    od = cad_pipes.nominal_od(dn)
    return {"element_id": eid, "element_type": "pipe", "component": f"pipe DN{dn}",
            "storey": {"base_level_key": "SSL@+0mm"}, "drawing_title": "M-101",
            "pipe": {"start_mm": [a[0], -a[1], a[2]], "end_mm": [b[0], -b[1], b[2]], "diameter_mm": od,
                     "nominal": f"DN{dn}"}}


def _scan_pipe(pid, a, b, dn):
    return {"id": pid, "start_mm": list(a), "end_mm": list(b), "diameter_mm": cad_pipes.nominal_od(dn),
            "nominal": f"DN{dn}", "points": 100}


def test_model_pipes_against_the_scan():
    model = {"coordinate_system": {"y_axis": "plan down"}, "elements": [
        _model_pipe("p:0", (0, 0, 3000), (10000, 0, 3000), 150),          # as built
        _model_pipe("p:1", (0, 2000, 3000), (10000, 2000, 3000), 150),    # built 250 mm north
        _model_pipe("p:2", (0, 4000, 3000), (10000, 4000, 3000), 100),    # built as DN80
        _model_pipe("p:3", (0, 6000, 3000), (10000, 6000, 3000), 200),    # not built
    ]}
    scan = [_scan_pipe("pipe-1", (200, 0, 3002), (9800, 0, 3002), 150),
            _scan_pipe("pipe-2", (0, 2250, 3000), (10000, 2250, 3000), 150),
            _scan_pipe("pipe-3", (0, 4000, 3000), (10000, 4000, 3000), 80),
            _scan_pipe("pipe-4", (0, 9000, 3000), (10000, 9000, 3000), 50)]           # not drawn
    # a scan covering the whole floor
    g = np.mgrid[0:10000:200, -1000:10000:200].reshape(2, -1).T
    placed = np.column_stack([g, np.zeros(len(g))])
    rows = scan_validation.compare_model_pipes(model, scan, placed, [(-100, 5000)], 30.0, -1.0)
    by = {r["element_id"]: r for r in rows}
    assert by["p:0"]["status"] == "matches"
    assert by["p:1"]["status"] == "deviates" and "250 mm north" in by["p:1"]["reason"]
    assert by["p:2"]["status"] == "deviates" and "DN80" in by["p:2"]["reason"]
    assert by["p:3"]["status"] == "missing"
    assert [q.get("model_element") for q in scan] == ["p:0", "p:1", "p:2", None]
