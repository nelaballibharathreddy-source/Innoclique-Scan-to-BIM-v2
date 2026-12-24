"""Pipe detection on small synthetic scans: straight runs level, plumb and laid to a fall, with flat surfaces and a
corner around them that must not be taken for pipes."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import scan_pipes  # noqa: E402

RNG = np.random.default_rng(3)


def cylinder(a, b, radius, spacing=12.0, seen=(0.0, 360.0), noise=1.5):
    """Points on the surface of a cylinder from a to b, on the arc ``seen`` (degrees, about the axis)."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    axis = b - a
    length = np.linalg.norm(axis)
    u = axis / length
    ref = np.array([0.0, 0.0, 1.0]) if abs(u[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    e1 = ref - (ref @ u) * u
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(u, e1)
    n_along = int(length / spacing)
    arc = math.radians(seen[1] - seen[0])
    n_round = max(8, int(arc * radius / spacing))
    t = RNG.uniform(0, length, n_along * n_round)
    ang = math.radians(seen[0]) + RNG.uniform(0, arc, len(t))
    r = radius + RNG.normal(0, noise, len(t))
    return a + t[:, None] * u + (r * np.cos(ang))[:, None] * e1 + (r * np.sin(ang))[:, None] * e2


def plane(origin, d1, d2, spacing=15.0, noise=1.5):
    origin, d1, d2 = (np.asarray(v, float) for v in (origin, d1, d2))
    n = int(np.linalg.norm(d1) * np.linalg.norm(d2) / spacing ** 2)
    s, t = RNG.uniform(0, 1, n), RNG.uniform(0, 1, n)
    normal = np.cross(d1, d2)
    normal /= np.linalg.norm(normal)
    return origin + s[:, None] * d1 + t[:, None] * d2 + RNG.normal(0, noise, n)[:, None] * normal


def detect(points):
    log: list[str] = []
    return scan_pipes.detect_pipes(points, lambda p: np.zeros(len(p), dtype=bool), 0.0, log)


def test_level_plumb_and_falling_runs():
    points = np.concatenate([
        cylinder((0, 0, 3000), (4000, 0, 3000), 84.15, seen=(-120, 120)),           # DN150 along x
        cylinder((6000, 2000, 500), (6000, 2000, 3500), 44.45, seen=(0, 300)),      # DN80 riser
        cylinder((0, 3000, 2500), (0, 13000, 2400), 57.15, seen=(-150, 150)),        # DN100 falling 1 %
        plane((-500, -1500, 0), (9000, 0, 0), (0, 0, 3000)),                         # a wall, not modelled
        plane((-500, -1500, 0), (9000, 0, 0), (0, 16000, 0)),                        # the floor
    ])
    found = detect(points)
    pipes = found["pipes"]
    assert len(pipes) == 3, [(q["nominal"], q["orientation"]) for q in pipes]
    by_size = {q["nominal"]: q for q in pipes}
    assert set(by_size) == {"DN150", "DN80", "DN100"}
    assert abs(by_size["DN150"]["diameter_mm"] - 168.3) < 3 and by_size["DN150"]["orientation"] == "horizontal"
    assert abs(by_size["DN150"]["length_mm"] - 4000) < 150
    assert by_size["DN80"]["orientation"] == "vertical" and abs(by_size["DN80"]["diameter_mm"] - 88.9) < 3
    drain = by_size["DN100"]
    assert drain["orientation"] == "falling" and abs(drain["slope_pct"] - 1.0) < 0.2
    assert abs(drain["length_mm"] - 10000) < 400


def test_flat_surfaces_and_corners_are_not_pipes():
    points = np.concatenate([
        plane((0, 0, 0), (6000, 0, 0), (0, 0, 3000)),
        plane((0, 0, 0), (0, 6000, 0), (0, 0, 3000)),
        plane((0, 0, 0), (6000, 0, 0), (0, 6000, 0)),
        # a box (a cabinet) standing in the room: edges and corners, no curves
        plane((2000, 2000, 0), (600, 0, 0), (0, 0, 1800)),
        plane((2000, 2000, 0), (0, 400, 0), (0, 0, 1800)),
        plane((2600, 2000, 0), (0, 400, 0), (0, 0, 1800)),
        plane((2000, 2400, 0), (600, 0, 0), (0, 0, 1800)),
        plane((2000, 2000, 1800), (600, 0, 0), (0, 400, 0)),
    ])
    assert detect(points)["pipes"] == []


def test_pipes_meeting_make_fittings():
    points = np.concatenate([
        cylinder((0, 0, 3000), (5000, 0, 3000), 84.15, seen=(-150, 150)),
        cylinder((5000, 0, 2950), (5000, 0, 800), 84.15, seen=(0, 300)),
        cylinder((2500, 0, 3000), (2500, 3000, 3000), 57.15, seen=(-150, 150)),
    ])
    found = detect(points)
    kinds = sorted(f["kind"] for f in found["fittings"])
    assert len(found["pipes"]) == 3
    assert "elbow" in kinds and "tee" in kinds
