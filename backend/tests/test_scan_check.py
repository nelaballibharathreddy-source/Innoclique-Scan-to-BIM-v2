"""Phase 10: scan readers and the scan check, on a small made-up building and a scan made from it."""

import json
import math
from pathlib import Path

import numpy as np
import pytest

from app.services import scan_io, scan_validation as V


def _box_vertices(x0, y0, x1, y1, z0, z1):
    return [[x, y, z] for z in (z0, z1) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]


def _model():
    """Two storeys of a 12 x 8 m box with inner walls; plan Y runs down (as cad_import writes it)."""
    elements = []
    # an outer box with an inner wall off centre and a half-length wall, so no turn of it fits as well as the right one
    walls = [(0, 0, 12000, 200), (0, 7800, 12000, 8000), (0, 0, 200, 8000), (11800, 0, 12000, 8000), (3900, 200, 4100, 7800),
             (4100, 3900, 8000, 4100)]
    for k, (base, top) in enumerate(((0, 3000), (3000, 6000))):
        pid = f"s{k}:storey"
        for i, (x0, y0, x1, y1) in enumerate(walls):
            elements.append({"element_id": f"s{k}:wall:{i}", "element_type": "wall", "component": "wall",
                             "detected_by": "dxf", "height_status": "drawing_derived",
                             "storey": {"placement_id": pid, "base_level_key": f"SSL@{base:+d}mm", "base_elevation_mm": base},
                             "drawing_title": f"TEST-ARC-100{k}_PLAN.dwg",
                             "mesh": {"vertices": _box_vertices(x0, -y1, x1, -y0, base, top)}})
    slabs = [{"element_id": f"slab:s{k}:storey:base", "role": "floor", "elevation_mm": base, "level_key": f"SSL@{base:+d}mm",
              "footprint": {"rects_mm": [[0, -8000, 12000, 0]]}} for k, base in enumerate((0, 3000))]
    slabs.append({"element_id": "slab:s1:storey:top", "role": "roof", "elevation_mm": 6000, "level_key": "SSL@+6000mm",
                  "footprint": {"rects_mm": [[0, -8000, 12000, 0]]}})
    storeys = [{"placement_id": f"s{k}:storey", "base_level_key": f"SSL@{b:+d}mm", "base_elevation_mm": b,
                "storey_height_mm": 3000} for k, b in enumerate((0, 3000))]
    return {"coordinate_system": {"y_axis": "plan down"}, "elements": elements, "slabs": slabs, "storeys": storeys,
            "rooms": []}


def _scan(model, skip=(), move=None, extra=True, spacing=60.0, seed=1):
    """Points on the model's faces (drawing frame), less the skipped walls, one wall moved 150 mm, plus a box."""
    rng = np.random.default_rng(seed)
    boxes = V.model_boxes(model)
    parts = []

    def rect(c, u, v, a0, a1, b0, b1):
        n = int((a1 - a0) * (b1 - b0) / spacing ** 2)
        a, b = rng.uniform(a0, a1, n), rng.uniform(b0, b1, n)
        return c + a[:, None] * u + b[:, None] * v

    for i, row in enumerate(boxes.rows):
        if row["id"] in skip:
            continue
        cx, cy, ux, uy, hl, hw = boxes.cx[i], boxes.cy[i], boxes.ux[i], boxes.uy[i], boxes.hl[i], boxes.hw[i]
        u, v, w = np.array([ux, uy, 0.0]), np.array([-uy, ux, 0.0]), np.array([0, 0, 1.0])
        if row["kind"] == "slab":
            parts.append(rect(np.array([cx, cy, boxes.z1[i]]), np.array([1.0, 0, 0]), np.array([0, 1.0, 0]), -hl, hl, -hw, hw))
            continue
        shift = 150.0 if row["id"] == move else 0.0
        for s in (1, -1):
            parts.append(rect(np.array([cx, cy, 0]) + (s * hw + shift) * v, u, w, -hl, hl, boxes.z0[i], boxes.z1[i]))
    if extra:
        for x in (9000, 9600):       # a 1.2 m tall cabinet, 0.6 x 0.6 m, in the right room (drawing frame)
            parts.append(rect(np.array([x, 0, 0]), np.array([0, 1.0, 0]), np.array([0, 0, 1.0]), 1400, 2000, 0, 1200))
    pts = np.concatenate(parts) + rng.normal(0, 3.0, (sum(len(p) for p in parts), 3))
    return pts


def _to_scanner(pts, yaw_deg=33.0, shift=(5000.0, -2000.0, 800.0)):
    """Drawing frame (mm) -> a scanner's frame (m): drawing = R(yaw) * scan + shift."""
    a = math.radians(-yaw_deg)
    q = pts - np.array(shift)
    q = np.column_stack([math.cos(a) * q[:, 0] - math.sin(a) * q[:, 1], math.sin(a) * q[:, 0] + math.cos(a) * q[:, 1], q[:, 2]])
    return q / 1000.0


@pytest.mark.parametrize("fmt", ["las", "ply", "e57", "xyz"])
def test_readers_round_trip(tmp_path: Path, fmt):
    rng = np.random.default_rng(3)
    xyz = rng.random((20_000, 3)) * [30, 20, 6] + [100.25, -50.5, 2.0]
    path = tmp_path / f"t.{fmt}"
    {"las": scan_io.write_las, "ply": scan_io.write_ply, "xyz": scan_io.write_xyz,
     "e57": lambda p, x: scan_io.write_e57(p, [{"xyz": x, "kind": "scaled"}])}[fmt](path, xyz)
    cloud = scan_io.read_scan(path)
    assert len(cloud.points) == len(xyz)
    assert np.abs(np.sort(cloud.points, axis=0) - np.sort(xyz, axis=0)).max() < 1e-3


def test_e57_pose_and_invalid_points(tmp_path: Path):
    rng = np.random.default_rng(4)
    xyz = rng.random((6_000, 3)) * 10
    state = np.zeros(len(xyz), dtype=int)
    state[::10] = 2
    q = (math.cos(math.radians(15)), 0.0, 0.0, math.sin(math.radians(15)))        # 30 degrees about Z
    scan_io.write_e57(tmp_path / "p.e57", [{"xyz": xyz, "pose": (q, (1.0, 2.0, 3.0)), "state": state}])
    cloud = scan_io.read_scan(tmp_path / "p.e57")
    a = math.radians(30)
    expect = xyz[state == 0] @ np.array([[math.cos(a), -math.sin(a), 0], [math.sin(a), math.cos(a), 0], [0, 0, 1]]).T + [1, 2, 3]
    assert len(cloud.points) == len(expect)
    assert np.abs(np.sort(cloud.points, axis=0) - np.sort(expect, axis=0)).max() < 1e-6


def test_scan_check_finds_placement_missing_moved_and_extra(tmp_path: Path):
    model = _model()
    pts = _scan(model, skip={"s0:wall:4"}, move="s1:wall:4")
    scan_io.write_las(tmp_path / "site.las", _to_scanner(pts))
    steps = []
    result = V.run_check(model, tmp_path / "site.las", tmp_path / "out", {}, lambda k, t, f: steps.append(k))
    a = result["alignment"]
    assert a["units"] == "m" and a["up"] == "z"
    assert abs(((a["rotation_deg"] - 33.0) + 180) % 360 - 180) < 0.2
    assert np.allclose(a["shift_mm"], [5000.0, -2000.0, 800.0], atol=15)
    by = {e["element_id"]: e for e in result["elements"]}
    assert by["s0:wall:4"]["status"] == "missing"
    assert by["s1:wall:4"]["status"] == "deviates"
    assert abs(by["s1:wall:4"]["faces"]["centre_offset_mm"]) == pytest.approx(150, abs=15)
    assert by["s0:wall:0"]["status"] == "matches"
    assert any(o["guess"] in ("large object", "object") for o in result["extra_objects"])
    for name in ("result.json", "report.html", "elements.csv", "points.bin"):
        assert (tmp_path / "out" / name).stat().st_size > 0
    assert set(steps) >= {"read", "prepare", "align", "compare", "extra", "report"}


def test_scan_in_drawing_coordinates_millimetres(tmp_path: Path):
    model = _model()
    pts = _scan(model, extra=False)
    scan_io.write_las(tmp_path / "asis.las", pts, scale=0.1)
    result = V.run_check(model, tmp_path / "asis.las", tmp_path / "out", {"alignment": "as_is"}, lambda *a: None)
    assert result["alignment"]["units"] == "mm"
    assert result["alignment"]["within_50mm_share"] > 0.9
    assert result["summary"]["counts"]["missing"] == 0


def test_preview_places_the_scan_without_comparing(tmp_path: Path):
    """A scan just uploaded is placed on the model (steps 1 to 3) and shown, with nothing compared yet."""
    model = _model()
    pts = _scan(model, skip={"s0:wall:4"}, move="s1:wall:4")
    scan_io.write_las(tmp_path / "site.las", _to_scanner(pts))
    steps = []
    result = V.run_check(model, tmp_path / "site.las", tmp_path / "out", {"mode": "preview"},
                         lambda k, t, f: steps.append(k))
    assert result["preview"] is True and result["elements"] == [] and result["pipes"] == []
    assert result["summary"]["preview"] is True and result["summary"]["counts"] == {}
    assert set(steps) <= set(V.PREVIEW_STEPS)
    a = result["alignment"]
    assert abs(((a["rotation_deg"] - 33.0) + 180) % 360 - 180) < 0.2
    assert np.allclose(a["shift_mm"], [5000.0, -2000.0, 800.0], atol=15)
    points = (tmp_path / "out" / "points.bin").stat().st_size
    assert points > 0 and points % 16 == 0
    assert not (tmp_path / "out" / "report.html").exists() and not (tmp_path / "out" / "elements.csv").exists()
