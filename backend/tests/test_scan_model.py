"""Scan to BIM (scan_model): models built from synthetic coloured scans of a small room and of a street
(everything in a scan is modelled: buildings and the site round them)."""
from __future__ import annotations

import numpy as np
import pytest

from app.services import scan_io, scan_model


def _plane(rng, origin, u, v, density=2500):
    """Random points on the parallelogram origin + a*u + b*v (0 <= a, b <= 1)."""
    area = np.linalg.norm(np.cross(u, v))
    n = int(area * density)
    a, b = rng.random(n), rng.random(n)
    return np.asarray(origin) + a[:, None] * np.asarray(u) + b[:, None] * np.asarray(v)


def _room_scan(tmp_path):
    """An 8 x 6 m room, 3 m high, turned 20 degrees: four walls (a door in the south wall, through which the yard
    outside is seen), a column, a red table, a 168 mm pipe along the north wall and some noise; written as an
    XYZRGB text file in metres."""
    rng = np.random.default_rng(4)
    parts, colours = [], []

    def add(points, rgb):
        parts.append(points)
        colours.append(np.tile(rgb, (len(points), 1)))

    add(_plane(rng, (0, 0, 0), (8, 0, 0), (0, 6, 0)), (120, 120, 115))                 # floor
    add(_plane(rng, (0, 0, 3), (8, 0, 0), (0, 6, 0), 900), (230, 230, 228))           # ceiling
    add(_plane(rng, (0, 0, 0), (0, 6, 0), (0, 0, 3)), (225, 225, 220))                # west wall
    add(_plane(rng, (8, 0, 0), (0, 6, 0), (0, 0, 3)), (225, 225, 220))                # east wall
    add(_plane(rng, (0, 6, 0), (8, 0, 0), (0, 0, 3)), (225, 225, 220))                # north wall
    add(_plane(rng, (0, 0, 0), (3, 0, 0), (0, 0, 3)), (225, 225, 220))                # south wall, west of the door
    add(_plane(rng, (4.2, 0, 0), (3.8, 0, 0), (0, 0, 3)), (225, 225, 220))            # east of the door
    add(_plane(rng, (3, 0, 2.1), (1.2, 0, 0), (0, 0, 0.9)), (225, 225, 220))          # over the door
    add(_plane(rng, (2.5, -3, -0.02), (3, 0, 0), (0, 3, 0), 800), (70, 70, 70))        # the yard, seen through it
    for x0, y0, du, dv in ((5, 4, (0.3, 0, 0), (0, 0, 3)), (5, 4.3, (0.3, 0, 0), (0, 0, 3)),
                           (5, 4, (0, 0.3, 0), (0, 0, 3)), (5.3, 4, (0, 0.3, 0), (0, 0, 3))):
        add(_plane(rng, (x0, y0, 0), du, dv, 6000), (90, 95, 100))                    # the column's faces
    add(_plane(rng, (2, 3, 0.75), (1.5, 0, 0), (0, 0.8, 0), 6000), (200, 30, 30))     # the table top
    t = rng.uniform(0, 2 * np.pi, 60000)                                               # a pipe along the north wall
    add(np.column_stack([rng.uniform(1.0, 7.0, 60000), 5.6 + 0.084 * np.cos(t), 2.4 + 0.084 * np.sin(t)]),
        (190, 190, 60))
    for x, y in ((2, 3), (3.45, 3), (2, 3.75), (3.45, 3.75)):
        add(_plane(rng, (x, y, 0), (0.05, 0, 0), (0, 0, 0.75), 20000), (200, 30, 30))  # its legs
    pts = np.concatenate(parts) + rng.normal(0, 0.004, (sum(len(p) for p in parts), 3))
    rgb = np.concatenate(colours)
    stray = rng.uniform((0, 0, 0), (8, 6, 3), (300, 3))                                # stray points
    pts, rgb = np.concatenate([pts, stray]), np.concatenate([rgb, np.full((300, 3), 128)])
    a = np.radians(20)
    rot = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])
    pts = pts @ rot.T + (100.0, 200.0, 5.0)
    path = tmp_path / "room.xyz"
    with path.open("w") as f:
        for p, c in zip(pts, rgb):
            f.write(f"{p[0]:.4f} {p[1]:.4f} {p[2]:.4f} {int(c[0])} {int(c[1])} {int(c[2])}\n")
    return path


@pytest.fixture(scope="module")
def room_model(tmp_path_factory):
    path = _room_scan(tmp_path_factory.mktemp("scan"))
    return scan_model.build(path, title="room.xyz", model_id="room-model-0001")


def test_room_scan_reads_with_colour(tmp_path):
    cloud = scan_io.read_scan(_room_scan(tmp_path))
    assert cloud.colors is not None and len(cloud.points) > 100_000


def test_room_levels_walls_and_column(room_model):
    kinds = [e["element_type"] for e in room_model["elements"]]
    floors = [s for s in room_model["storeys"] if s["base_level_key"] != "Site"]
    assert len(floors) == 1
    assert abs(floors[0]["base_elevation_mm"] - 5000) < 50                      # the floor at 5 m (scan frame)
    assert 3 <= kinds.count("wall") <= 6
    assert kinds.count("column") == 1
    column = next(e for e in room_model["elements"] if e["element_type"] == "column")
    v = np.array(column["mesh"]["vertices"])
    assert np.ptp(v[:, 2]) > 2500                                                # floor to ceiling
    assert room_model["scan_frame"]["angle_deg"] == pytest.approx(20, abs=1.0) or \
        room_model["scan_frame"]["angle_deg"] == pytest.approx(70, abs=1.0)


def test_room_door_found_through_the_wall(room_model):
    openings = {o["name"]: o for e in room_model["elements"] for o in e.get("scan_openings") or []}
    assert len(openings) == 1
    door = next(iter(openings.values()))
    assert 0.9 <= door["width_mm"] / 1000 <= 1.6 and 1.8 <= door["height_mm"] / 1000 <= 2.4
    assert room_model["totals"]["openings"] == 1


def test_room_objects_keep_the_scan_colour(room_model):
    objects = [e for e in room_model["elements"] if e["element_type"] == "furniture"]
    assert objects
    red = [e for e in objects if int(e["color"][1:3], 16) > 150 and int(e["color"][3:5], 16) < 90]
    assert red, [e["color"] for e in objects]
    table = red[0]
    v = np.array(table["mesh"]["vertices"])
    assert 600 < np.ptp(v[:, 2]) < 1100                                          # about 0.75 m high
    # a proper shape, not blocks: its top is a plate, its legs bars
    assert "plate(s) on flat tops" in table["provenance"]["method"]
    assert len(table["mesh"]["faces"]) < 1500


def test_room_model_is_in_the_scan_frame(room_model):
    """Model millimetres: X = scan x, Y = -scan y (plan down), Z = scan z."""
    wall = next(e for e in room_model["elements"] if e["element_type"] == "wall")
    v = np.array(wall["mesh"]["vertices"]) / 1000.0
    assert 95 < v[:, 0].mean() < 112 and -212 < v[:, 1].mean() < -195 and v[:, 2].min() == pytest.approx(5.0, abs=0.1)
    assert all(e["detected_by"] == "scan" for e in room_model["elements"])


def test_room_yard_and_coverage(room_model):
    """The yard seen through the door is modelled too (the site's ground), and the model says how much of the
    scan it represents."""
    terrain = [e for e in room_model["elements"] if e["element_type"] == "terrain"]
    assert terrain and terrain[0]["storey"]["base_level_key"] == "Site"
    assert room_model["totals"]["coverage"] >= 0.9


def _street_scan(tmp_path):
    """A street with no building roof in the scan: a sloping ground, the facade of a building across it (grey,
    with a blue roller door and a window the scan sees through), a parked car, a tree and a light pole."""
    rng = np.random.default_rng(8)
    parts, colours = [], []

    def add(points, rgb):
        parts.append(points)
        colours.append(np.tile(rgb, (len(points), 1)))

    g = _plane(rng, (-5, -10, 0), (30, 0, 0), (0, 20, 0), 900)
    g[:, 2] = -0.01 * (g[:, 1] + 10)                                                   # sloping 1 %
    add(g, (64, 64, 66))                                                               # asphalt
    face = _plane(rng, (0, 10, -0.2), (15, 0, 0), (0, 0, 5.2), 2500)
    door = (face[:, 0] > 3) & (face[:, 0] < 6) & (face[:, 2] < 3.3)
    window = (face[:, 0] > 9) & (face[:, 0] < 10.5) & (face[:, 2] > 1.2) & (face[:, 2] < 2.4)
    add(face[~door & ~window], (185, 180, 170))                                        # the facade
    add(face[door], (45, 85, 185))                                                     # the roller door
    for z0, z1 in ((0.3, 1.8),):                                                       # the car (4.5 x 1.8 m)
        for x in (12.0, 16.5):
            add(_plane(rng, (x, 0, z0), (0, 1.8, 0), (0, 0, z1 - z0), 3000), (200, 30, 30))
        for y in (0.0, 1.8):
            add(_plane(rng, (12, y, z0), (4.5, 0, 0), (0, 0, z1 - z0), 3000), (200, 30, 30))
        add(_plane(rng, (12, 0, z1), (4.5, 0, 0), (0, 1.8, 0), 3000), (200, 30, 30))
    t = rng.uniform(0, 2 * np.pi, 3000)
    add(np.column_stack([2 + 0.15 * np.cos(t), -4 + 0.15 * np.sin(t), rng.uniform(0, 2.5, 3000)]), (90, 70, 50))
    d = rng.normal(size=(40000, 3))
    d /= np.linalg.norm(d, axis=1)[:, None]
    add(np.array([2, -4, 4.5]) + 2.2 * d, (60, 110, 45))                               # the tree's canopy
    add(np.column_stack([20 + 0.08 * np.cos(t), -5 + 0.08 * np.sin(t), rng.uniform(0, 6, 3000)]), (120, 125, 130))
    pts = np.concatenate(parts) + rng.normal(0, 0.004, (sum(len(p) for p in parts), 3))
    rgb = np.concatenate(colours)
    path = tmp_path / "street.xyz"
    with path.open("w") as f:
        for p_, c in zip(pts, rgb):
            f.write(f"{p_[0]:.4f} {p_[1]:.4f} {p_[2]:.4f} {int(c[0])} {int(c[1])} {int(c[2])}\n")
    return path


@pytest.fixture(scope="module")
def street_model(tmp_path_factory):
    path = _street_scan(tmp_path_factory.mktemp("street"))
    return scan_model.build(path, title="street.xyz", model_id="street-model-001")


def test_street_everything_is_modelled(street_model):
    kinds = [e["element_type"] for e in street_model["elements"]]
    assert street_model["totals"]["buildings"] == 0
    assert kinds.count("terrain") >= 1                                           # the ground
    assert kinds.count("vehicle") == 1                                           # the car
    assert kinds.count("vegetation") == 1                                        # the tree (trunk and canopy)
    assert "wall" in kinds                                                       # the facade
    pole = [e for e in street_model["elements"] if "pole" in (e["component"] or "")]
    assert len(pole) == 1 and "round upright" in pole[0]["provenance"]["method"]
    car = next(e for e in street_model["elements"] if e["element_type"] == "vehicle")
    assert "smooth surface" in car["provenance"]["method"]                       # wrapped, not blocks
    assert street_model["totals"]["coverage"] >= 0.9


def test_street_facade_door_and_window(street_model):
    doors = [e for e in street_model["elements"] if e["element_type"] == "door"]
    windows = [e for e in street_model["elements"] if e["element_type"] == "window"]
    assert len(doors) == 1 and len(windows) == 1
    v = np.array(doors[0]["mesh"]["vertices"]) / 1000.0
    assert 2.6 <= np.ptp(v[:, 0]) <= 3.4 and 3.0 <= np.ptp(v[:, 2]) <= 3.8         # 3 x 3.5 m, from the ground
    assert int(doors[0]["color"][5:7], 16) > 140                                     # blue
    w = np.array(windows[0]["mesh"]["vertices"]) / 1000.0
    assert 1.2 <= np.ptp(w[:, 0]) <= 1.8 and 0.9 <= np.ptp(w[:, 2]) <= 1.5


def test_room_pipe_and_identities(room_model):
    """The pipe is a pipe element (diameter, nominal size, run), and every element has a mark, a BIM category, the
    Existing phase and how much of it the scan measured."""
    pipes = [e for e in room_model["elements"] if e["element_type"] == "pipe"]
    assert len(pipes) == 1, [e["name"] for e in pipes]
    info = pipes[0]["pipe"]
    assert 150 <= info["diameter_mm"] <= 185 and info["nominal"].startswith("DN150")
    assert 4500 <= info["length_mm"] <= 6500 and info["orientation"] == "horizontal"
    for e in room_model["elements"]:
        assert e["mark"] and e["category"] and e["phase"] == "Existing"
        assert e["scan_support"]["status"] in ("measured", "partly measured", "inferred")
    assert pipes[0]["category"] == "Pipes" and pipes[0]["mark"].startswith("P-")
    assert room_model["pipeline"][:4] == ["Scan", "Segment", "Model", "Check"]
