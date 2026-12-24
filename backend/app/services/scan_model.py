"""
Scan to BIM: a 3D model built from a laser scan.

Reads a point cloud (a coloured mobile SLAM scan, or a terrestrial / handheld scan: E57, LAS, LAZ, PLY, PCD, PTS,
XYZ) and models EVERYTHING the scan holds, in the scan's own coordinates:

* every building in it (areas under a roof or ceiling; each with its own axes and floor levels):
  - walls (vertical faces from the floor up to the ceiling or eaves, along the building's two main directions),
    with their top line (gable walls follow the roof), the openings the scan sees through (doors, loading bays)
    and the doors and windows the wall shows in another colour (roller doors, painted doors, dark glass),
  - columns, the roof (one plane per slope, or a flat ceiling), the floor slabs,
  - beams and members under the roof (rafters, purlins, crane runways, and bracing in any direction),
  - everything else standing in it (machines, racks, benches, screens, vehicles, cranes...) as objects made of
    small blocks in the scan's own colours, each named by its shape;
* the site round the buildings: the ground surface (terrain) in its colours with the painted lines on it, the
  facades of buildings only seen from outside (with their roller doors), fences, kerbs, vehicles, trees and
  hedges, poles, bins and anything else, each as an element.

The model says how much of the scan it represents (the share of the scanned points that lie on an element).

The result has the shape of an imported model (``ifc_import.import_ifc``): storeys and elements with meshes in
millimetres (X east, Y plan-down = -north, Z up), so the building model, the viewer, the BIM export and the scan
check use it like an uploaded IFC. Hidden faces (the back of a wall seen from one side, the underside of a roof)
are assumed; every element says how it was measured.

Only numpy is used (no SciPy / Open3D), so it runs wherever the scan check runs.
"""
from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any, Callable

import numpy as np

from app.services import scan_io, scan_shapes
from app.services.scan_validation import detect_up, to_z_up, voxel_centroids, _dominant_angle

VERSION = 4
BUDGET = 10_000_000             # scan points read (an even sample of bigger files)
CLEAN_VOXEL = 0.03              # m: one point per 3 cm voxel for the analysis
PLAN_CELL = 0.05                # m: plan cells for walls and columns
TOP_CELL = 0.5                  # m: plan cells for the footprint, the roof and the slabs
OBJECT_VOXEL = 0.1              # m: block size of the objects' shapes
MIN_WALL_M = 1.5                # shortest wall kept
DEFAULT_WALL_M = 0.15           # thickness of a wall seen from one side only
SLAB_M = 0.2                    # floor slab thickness (not seen by the scan)
ROOF_M = 0.12                   # roof build-up under the scanned surface
GROUND_CELL = 1.0               # m: cells of the ground model (where the buildings and the site are)
SITE_VOXEL = 0.1                # m: block size of the site's objects
UNIT_TO_M = {"m": 1.0, "mm": 0.001, "cm": 0.01, "ft": 0.3048, "in": 0.0254}
SOURCE = "Laser scan (automatic, not reviewed)"

Report = Callable[[str, float], None]


class ScanModelError(ValueError):
    """The scan cannot give a model (too few points, no floor found ...); the message says why."""


# ---------------------------------------------------------------------------------------------------------------
# Small geometry helpers
# ---------------------------------------------------------------------------------------------------------------

def _hex(rgb) -> str:
    r, g, b = (int(max(0, min(255, round(float(c))))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _label_sparse(keys: np.ndarray, offsets: list[int]) -> np.ndarray:
    """Connected components of cells given by sorted unique integer keys; ``offsets`` are the key steps to the
    neighbours looked at (half of them: the other half is the same pairs the other way). Returns a component
    number per key (0 ... n-1, numbered by size, largest first)."""
    n = len(keys)
    labels = np.arange(n, dtype=np.int64)
    if n == 0:
        return labels
    a_list, b_list = [], []
    for off in offsets:
        nb = keys + off
        idx = np.searchsorted(keys, nb)
        ok = idx < n
        ok[ok] = keys[idx[ok]] == nb[ok]
        a_list.append(np.nonzero(ok)[0])
        b_list.append(idx[ok])
    a = np.concatenate(a_list) if a_list else np.zeros(0, np.int64)
    b = np.concatenate(b_list) if b_list else np.zeros(0, np.int64)
    for _ in range(200):
        la, lb = labels[a], labels[b]
        low = np.minimum(la, lb)
        before = labels.copy()
        np.minimum.at(labels, a, low)
        np.minimum.at(labels, b, low)
        for _ in range(30):                         # pointer jumping
            nxt = labels[labels]
            if np.array_equal(nxt, labels):
                break
            labels = nxt
        if np.array_equal(before, labels):
            break
    uniq, inv, counts = np.unique(labels, return_inverse=True, return_counts=True)
    order = np.argsort(-counts, kind="stable")
    rank = np.empty_like(order)
    rank[order] = np.arange(len(order))
    return rank[inv.reshape(-1)]


def _grid_keys(ij: np.ndarray, span: np.ndarray) -> np.ndarray:
    """Flat keys of 2D or 3D cell indices (already shifted so every index is >= 1 and < span - 1)."""
    if ij.shape[1] == 2:
        return ij[:, 0] * span[1] + ij[:, 1]
    return (ij[:, 0] * span[1] + ij[:, 1]) * span[2] + ij[:, 2]


def _offsets(span: np.ndarray, dims: int, full: bool = True) -> list[int]:
    """Key steps to the neighbours of a cell (half of the 8 or 26, or the 4 / 6 face neighbours)."""
    out = []
    if dims == 2:
        steps = [(1, 0), (0, 1)] + ([(1, 1), (1, -1)] if full else [])
        for di, dj in steps:
            out.append(di * span[1] + dj)
        return out
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for dk in (-1, 0, 1):
                if (di, dj, dk) <= (0, 0, 0):
                    continue
                if not full and abs(di) + abs(dj) + abs(dk) != 1:
                    continue
                out.append((di * span[1] + dj) * span[2] + dk)
    return out


def _mask_label(mask: np.ndarray, full: bool = True) -> np.ndarray:
    """Component number per cell of a 2D boolean mask (-1 outside the mask), largest component 0."""
    ij = np.argwhere(mask) + 1
    out = np.full(mask.shape, -1, np.int64)
    if not len(ij):
        return out
    span = np.array(mask.shape) + 2
    keys = _grid_keys(ij, span)
    order = np.argsort(keys)
    lab = _label_sparse(keys[order], _offsets(span, 2, full))
    sel = ij[order] - 1
    out[sel[:, 0], sel[:, 1]] = lab
    return out


def _dilate(mask: np.ndarray, r: int) -> np.ndarray:
    out = mask.copy()
    for _ in range(r):
        m = out.copy()
        m[1:, :] |= out[:-1, :]
        m[:-1, :] |= out[1:, :]
        m[:, 1:] |= out[:, :-1]
        m[:, :-1] |= out[:, 1:]
        out = m
    return out


def _erode(mask: np.ndarray, r: int) -> np.ndarray:
    return ~_dilate(~mask, r)


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """The mask with every hole (empty area not connected to the border) filled."""
    padded = np.pad(~mask, 1, constant_values=True)
    lab = _mask_label(padded, full=False)
    outside = lab == lab[0, 0]
    return mask | ~outside[1:-1, 1:-1]


def _rects(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """A boolean mask as rectangles (i0, j0, i1, j1 exclusive), merging equal row runs downwards."""
    rects: list[tuple[int, int, int, int]] = []
    open_runs: dict[tuple[int, int], int] = {}
    for i in range(mask.shape[0] + 1):
        runs = set()
        if i < mask.shape[0]:
            row = np.concatenate([[False], mask[i], [False]])
            d = np.diff(row.astype(np.int8))
            starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
            runs = set(zip(starts.tolist(), ends.tolist()))
        for run in list(open_runs):
            if run not in runs:
                rects.append((open_runs.pop(run), run[0], i, run[1]))
        for run in runs:
            open_runs.setdefault(run, i)
    return rects


BOX_FACES = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
             [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]


def _box(corners_xy: list[tuple[float, float]], z0, z1) -> tuple[list[list[float]], list[list[int]]]:
    """A prism on a 4-corner plan outline (counter-clockwise), from z0 to z1 (z1 may be a list per corner)."""
    tops = z1 if isinstance(z1, (list, tuple)) else [z1] * 4
    bots = z0 if isinstance(z0, (list, tuple)) else [z0] * 4
    v = [[x, y, bots[i]] for i, (x, y) in enumerate(corners_xy)] + [[x, y, tops[i]] for i, (x, y) in enumerate(corners_xy)]
    return v, [list(f) for f in BOX_FACES]


# ---------------------------------------------------------------------------------------------------------------
# The frame: scan file -> metres, Z up, building axes
# ---------------------------------------------------------------------------------------------------------------

class Frame:
    """Scan metres (x east, y north, z up, after units and up axis) <-> the analysis frame (rotated so the walls
    run along X and Y) <-> the model's millimetres (X east, Y plan-down, Z up)."""

    def __init__(self, angle_deg: float, centre: np.ndarray, shift: np.ndarray):
        self.angle = math.radians(angle_deg)
        self.centre = centre                    # rotation centre (scan metres, after the shift)
        self.shift = shift                      # subtracted from big (georeferenced) coordinates
        c, s = math.cos(-self.angle), math.sin(-self.angle)
        self.to_r = np.array([[c, -s], [s, c]])
        self.from_r = self.to_r.T

    def rotate(self, pts: np.ndarray) -> np.ndarray:
        out = pts.copy()
        out[:, :2] = (pts[:, :2] - self.centre) @ self.to_r.T
        return out

    def to_model_mm(self, pts_r: np.ndarray) -> list[list[float]]:
        p = np.asarray(pts_r, float).copy()
        p[:, :2] = p[:, :2] @ self.from_r.T + self.centre
        out = np.column_stack([p[:, 0] * 1000.0, -p[:, 1] * 1000.0, p[:, 2] * 1000.0])
        return np.round(out, 1).tolist()


def _guess_units(points: np.ndarray) -> tuple[str, str]:
    lo, hi = np.percentile(points[:, :2], [1, 99], axis=0)
    extent = float(np.max(hi - lo))
    if extent > 2500:
        return "mm", f"the scan spans {extent:,.0f} file units: millimetres"
    return "m", f"the scan spans {extent:,.1f} file units: metres"


# ---------------------------------------------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------------------------------------------

class _Ctx:
    """What the steps share while the model is built: the element list, the storeys, totals and notes."""

    def __init__(self, model_id: str, title: str, shift: np.ndarray, say: Report):
        self.model_id, self.title, self.shift, self.say = model_id, title, shift, say
        self.elements: list[dict[str, Any]] = []
        self.storeys: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self.n = 0
        self.totals = {"buildings": 0, "walls": 0, "openings": 0, "doors": 0, "windows": 0, "columns": 0,
                       "beams": 0, "roofs": 0, "slabs": 0, "objects": 0, "terrain": 0, "site_walls": 0,
                       "vehicles": 0, "trees": 0, "site_objects": 0, "pipes": 0}

    def storey(self, key: str, pid: str, z: float) -> dict[str, Any]:
        st = {"placement_id": f"{self.model_id}:{pid}", "drawing_id": self.model_id,
              "drawing_title": f"{self.title} - {key}", "page_number": 1, "base_level_key": key,
              "base_elevation_mm": round((z + self.shift[2]) * 1000.0, 1), "top_level_key": None,
              "storey_height_mm": None, "reference_label": "Scan coordinates"}
        self.storeys.append(st)
        return st

    def element(self, kind: str, name: str, vertices_r, faces, colour, *, frame: "Frame", component: str, lod: int,
                storey: dict, dims: dict | None = None, parts: list | None = None, method: str = "",
                extra: dict | None = None) -> dict[str, Any]:
        self.n += 1
        verts_mm = frame.to_model_mm(np.asarray(vertices_r, float))
        v = np.asarray(verts_mm)
        size = sorted([float(np.ptp(v[:, 0])), float(np.ptp(v[:, 1]))]) if len(v) else [0, 0]
        e = {
            "element_id": f"scan:{self.model_id[:8]}:{self.n:05d}",
            "element_type": kind,
            "component": component,
            "ifc_class": None,
            "name": name,
            "material": None,
            "is_external": None,
            "color": colour if isinstance(colour, str) else _hex(colour),
            "detected_by": "scan",
            "reviewed_by": SOURCE,
            "dimensions_mm": dims or {"length": round(size[1], 1), "thickness": round(size[0], 1),
                                      "height": round(float(np.ptp(v[:, 2])), 1) if len(v) else 0.0, "volume": 0.0},
            "mesh": {"vertices": verts_mm, "faces": faces},
            "mesh_parts": parts,
            "lod": {"category": kind, "minimum_lod": lod},
            "provenance": {"source": "Laser scan", "file": self.title, "method": method},
            "storey": {"placement_id": storey["placement_id"], "base_level_key": storey["base_level_key"],
                       "base_elevation_mm": storey["base_elevation_mm"]},
            "drawing_id": self.model_id,
            "drawing_title": self.title,
        }
        if extra:
            e.update(extra)
        self.elements.append(e)
        return e


def build(path: Path, *, title: str, model_id: str, settings: dict[str, Any] | None = None,
          report: Report | None = None) -> dict[str, Any]:
    """The model found in the scan at ``path`` (shape of an imported model; see the module docstring)."""
    settings = settings or {}
    say = report or (lambda detail, fraction: None)

    # 1. read ------------------------------------------------------------------------------------------------------
    say("Scan: reading the points", 0.02)
    cloud = scan_io.read_scan(Path(path), BUDGET, lambda f: say("Scan: reading the points", 0.02 + 0.18 * f))
    pts = np.asarray(cloud.points, np.float64)
    cols = cloud.colors if cloud.colors is not None else np.full((len(pts), 3), 170, np.uint8)
    unit = settings.get("units") or cloud.units_hint
    unit_reason = f"the {unit} the format prescribes" if unit else ""
    if not unit:
        unit, unit_reason = _guess_units(pts)
    pts *= UNIT_TO_M.get(unit, 1.0)
    up = settings.get("up") or detect_up(pts * 1000.0)[0]
    pts = to_z_up(pts, up)
    shift = np.zeros(3)
    centre_xy = np.median(pts[:, :2], axis=0)
    if np.abs(centre_xy).max() > 20_000:          # georeferenced (e.g. UTM): work near the origin
        shift[:2] = np.round(centre_xy / 100.0) * 100.0
        pts[:, :2] -= shift[:2]
    ctx = _Ctx(model_id, title, shift, say)
    if shift.any():
        ctx.notes.append(f"The scan is georeferenced; its coordinates were moved by {shift[0]:,.0f} m east and "
                         f"{shift[1]:,.0f} m north (the model is placed on the scan by the scan check).")
    ctx.notes.append(f"{cloud.total_points:,} points in the file ({cloud.file_format}); {len(pts):,} read. Units: "
                     f"{unit_reason}. Up: the {up.upper()} axis." + ("" if cloud.colors is not None else
                                                                  " The scan has no colour: objects are shown grey."))

    # 2. clean: one point per 3 cm, no stray points ------------------------------------------------------------------
    say("Scan: cleaning (stray points, moving people)", 0.22)
    vp, vcount, vcol = voxel_centroids(pts, CLEAN_VOXEL, cols)
    del pts, cols
    sampled = len(vcount) and cloud.total_points > 1.5 * BUDGET     # an even sample of a big file: sparser
    keep = _dense_enough(vp, vcount, need=3 if sampled else 5)
    vp, vcol = vp[keep], vcol[keep]
    if len(vp) < 20_000:
        raise ScanModelError("Too few points are left after cleaning the scan to model anything in it.")

    # 3. the ground, the buildings (roofed areas) and the site round them ---------------------------------------------
    say("Segment: the ground, the buildings and the site round them", 0.28)
    gmodel = _ground_model(vp)
    vg = _ground_at(gmodel, vp[:, :2])
    footprint, fp_origin = _footprint(vp, vg)
    buildings = _buildings(vp, vcol, vg, footprint, fp_origin)
    owner = np.full(footprint.shape, -1, np.int64)
    for k, m in enumerate(buildings):
        owner[_dilate(m, 2) & (owner < 0)] = k                    # the building and 1 m round it (its outer faces)
    ij = np.floor((vp[:, :2] - fp_origin) / TOP_CELL).astype(np.int64)
    okc = (ij[:, 0] >= 0) & (ij[:, 1] >= 0) & (ij[:, 0] < owner.shape[0]) & (ij[:, 1] < owner.shape[1])
    b_of = np.full(len(vp), -1, np.int64)
    b_of[okc] = owner[ij[okc, 0], ij[okc, 1]]
    site_share = float(np.mean(b_of < 0))
    ctx.notes.append(f"{len(buildings)} building(s) or roofed structure(s) found"
                     + (f"; {site_share:.0%} of the scan is the site round them (ground, facades seen from outside, "
                        "vehicles, trees ...), modelled too." if site_share > 0.02 else "."))

    # 4. each building ---------------------------------------------------------------------------------------------
    for k, bmask in enumerate(buildings):
        sel = b_of == k
        if sel.sum() < 2000:
            b_of[sel] = -1
            continue
        label = f"Building {k + 1}" if len(buildings) > 1 else ""
        span = (0.32 + 0.5 * k / max(1, len(buildings)), 0.32 + 0.5 * (k + 1) / max(1, len(buildings)))
        if site_share < 0.02:
            span = (0.32, 0.86)
        _model_building(ctx, vp[sel], vcol[sel], bmask, fp_origin, float(np.median(vg[sel])), label, f"B{k}", span)
        ctx.totals["buildings"] += 1

    # 5. the site -------------------------------------------------------------------------------------------------
    site = b_of < 0
    if site.sum() >= 2000:
        union = np.zeros(footprint.shape, bool)
        for m in buildings:
            union |= m
        _model_site(ctx, vp[site], vcol[site], gmodel, union, fp_origin)
    if not ctx.elements:
        raise ScanModelError("Nothing could be modelled from the scan (no floor, ground, walls or objects found).")

    for group in {s["placement_id"].rsplit(":", 1)[-1].split("L")[0] for s in ctx.storeys}:
        mine = [s for s in ctx.storeys if s["placement_id"].rsplit(":", 1)[-1].split("L")[0] == group
                and "L" in s["placement_id"].rsplit(":", 1)[-1]]
        for i, st in enumerate(mine[:-1]):
            st["top_level_key"] = mine[i + 1]["base_level_key"]
            st["storey_height_mm"] = round(mine[i + 1]["base_elevation_mm"] - st["base_elevation_mm"], 1)
    for st in ctx.storeys:
        st["walls_served"] = sum(1 for e in ctx.elements if e["storey"]["placement_id"] == st["placement_id"])
        st["walls_withheld"] = 0

    # 6. identities, what was measured and what inferred, and how much of the scan the model represents -------------
    say("Check: the model against the scan, element by element", 0.94)
    review = _identify(ctx, vp)
    coverage = _coverage(vp, ctx.elements)
    t = ctx.totals
    summary = (f"{t['buildings']} building(s): {t['walls']} wall(s), {t['doors']} door(s), {t['windows']} window(s), "
               f"{t['openings']} opening(s), {t['columns']} column(s), {t['beams']} beam(s) and member(s), "
               f"{t['roofs']} roof plane(s), {t['slabs']} floor slab(s), {t['pipes']} pipe run(s), "
               f"{t['objects']} object(s)")
    if t["terrain"] or t["site_walls"] or t["site_objects"] or t["vehicles"] or t["trees"]:
        summary += (f"; site: ground surface, {t['site_walls']} facade / wall(s), {t['vehicles']} vehicle(s), "
                    f"{t['trees']} tree(s) / hedge(s), {t['site_objects']} other object(s)")
    summary += f"; {coverage:.0%} of the scanned points are on the model"
    t["coverage"] = round(coverage, 4)
    ctx.notes.append("Found " + summary + ".")
    ctx.notes.append("Read automatically from the scan, not reviewed: walls along each building's two main "
                     f"directions; a wall seen from one side is drawn {DEFAULT_WALL_M * 1000:.0f} mm thick; doors and "
                     "loading bays are found where the scan sees through a wall, doors and windows also where a wall "
                     f"shows them in another colour; pipes and round ducts are cylinders fitted to the scan; objects are "
                     "rebuilt from their surfaces (solid boxes and cylinders where they fit, else plates on flat "
                     "surfaces and bars on members, curved parts smooth), in the scan's colours, and named by "
                     "their shape (check the names).")
    say("Done", 1.0)
    return {
        "source_type": "scan",
        "model_id": model_id,
        "title": title,
        "schema": "scan",
        "storeys": ctx.storeys,
        "elements": ctx.elements,
        "rooms": [],
        "units": "mm",
        "notes": ctx.notes,
        "summary": summary,
        "review_notes": review,
        "pipeline": ["Scan", "Segment", "Model", "Check", "Review", "Deliver"],
        "scan_frame": {"units": unit, "up": up, "shift_m": shift.round(3).tolist(),
                       "angle_deg": round(float(getattr(ctx, "angle", 0.0)), 3),
                       "points_read": int(cloud.total_points), "version": VERSION},
        "totals": t,
    }


def _model_building(ctx: _Ctx, bp: np.ndarray, bcol: np.ndarray, bmask: np.ndarray, fp_origin: np.ndarray,
                    ground: float, label: str, bkey: str, span: tuple[float, float]) -> None:
    """One building: its axes, floor levels and, per level, walls (with openings, doors and windows), columns,
    slab, roof, beams and members, and the objects in it."""
    say = ctx.say
    prefix = f"{label} - " if label else ""
    angle = _orientation(bp, ground)
    if not hasattr(ctx, "angle"):
        ctx.angle = angle
    centre = bp[:, :2].mean(axis=0)
    frame = Frame(angle, centre, ctx.shift)
    rp = frame.rotate(bp)
    levels = _levels(rp, ground)
    ctx.notes.append(f"{label or 'The building'}: {len(levels)} floor level(s) "
                     + ", ".join(f"{z - levels[0]:+.2f} m" for z in levels)
                     + f" (the first at {levels[0]:.2f} m in the scan's coordinates); axes turned {angle:.1f} "
                     "degrees from the scan's X axis.")
    t = ctx.totals
    for li, z0 in enumerate(levels):
        z_next = levels[li + 1] if li + 1 < len(levels) else None
        last = z_next is None
        key = prefix + ("Ground floor" if li == 0 else f"Level {li}")
        storey = ctx.storey(key, f"{bkey}L{li}", z0)
        band = (rp[:, 2] > z0 - 0.15) & ((rp[:, 2] < z_next - 0.05) if z_next is not None else True)
        lp, lcol = rp[band], bcol[band]
        frac = lambda f: span[0] + (span[1] - span[0]) * (li + f) / len(levels)      # noqa: E731
        say(f"Model: {key}: the ceiling or roof", frac(0.05))
        top = _top_surface(lp, z0)
        roofs = _roofs(lp, lcol, z0, top) if last else []
        say(f"Model: {key}: walls, openings, doors and windows", frac(0.15))
        walls, wall_mask, used = _walls(lp, lcol, z0, top, bmask, fp_origin, frame)
        for w in walls:
            found = [{"name": op["name"], "kind": op["component"], "width_mm": round(op["width"] * 1000),
                      "height_mm": round(op["height"] * 1000), "found_by": op["method"]} for op in w["openings"]]
            if w["pieces"]:                       # one element per wall (its pieces round the openings in one mesh)
                verts, faces = _merge_meshes([(pc["vertices"], pc["faces"]) for pc in w["pieces"]])
                ctx.element("wall", prefix + w["name"], verts, faces, _hex(w["colour"]),
                            frame=frame, component="wall (from the scan)", lod=300, storey=storey, method=w["method"],
                            dims={"length": round(max(pc["length"] for pc in w["pieces"]) * 1000, 1),
                                  "thickness": round(w["thickness"] * 1000, 1),
                                  "height": round(max(pc["height"] for pc in w["pieces"]) * 1000, 1), "volume": 0.0},
                            extra={"scan_openings": found} if found else None)
            for pn in w.get("panels", []) + w.get("windows", []):
                _panel_element(ctx, pn, frame, storey, prefix + w["name"])
            t["walls"] += 1
            t["openings"] += len(found)
        say(f"Model: {key}: columns", frac(0.35))
        for c in _columns(lp, lcol, z0, top, wall_mask, used):
            ctx.element("column", prefix + c["name"], c["vertices"], BOX_FACES, _hex(c["colour"]), frame=frame,
                        component="column (from the scan)", lod=100, storey=storey, method=c["method"])
            t["columns"] += 1
        say(f"Model: {key}: floor slab", frac(0.45))
        slab = _slab(lp, lcol, z0, bmask, fp_origin, frame)
        if slab["pieces"]:                        # one slab element (its rectangles in one mesh)
            verts, faces = _merge_meshes([(pc["vertices"], pc["faces"]) for pc in slab["pieces"]])
            ctx.element("slab", f"{prefix}Floor slab - {'Ground floor' if li == 0 else f'Level {li}'}",
                        verts, faces, _hex(slab["colour"]), frame=frame,
                        component="floor slab (from the scan)", lod=200, storey=storey, method=slab["method"])
        t["slabs"] += 1 if slab["pieces"] else 0
        for r in roofs:
            ctx.element("roof", prefix + r["name"], r["vertices"], r["faces"], _hex(r["colour"]), frame=frame,
                        component="roof (from the scan)", lod=200, storey=storey, method=r["method"])
            t["roofs"] += 1
        say(f"Model: {key}: pipes and round ducts", frac(0.55))
        used = used | _pipes(ctx, lp, lcol, z0, top, used, frame, storey, prefix)
        say(f"Model: {key}: beams and members", frac(0.62))
        overhead, beams = _beams(lp, lcol, z0, top, used)
        for b in beams:
            ctx.element("beam", prefix + b["name"], b["vertices"], BOX_FACES, _hex(b["colour"]), frame=frame,
                        component=b.get("component", "beam (from the scan)"), lod=100, storey=storey,
                        method=b["method"])
            t["beams"] += 1
        taken = used | overhead["beam_points"]
        say(f"Model: {key}: objects", frac(0.78))
        for o in _objects(lp, lcol, z0, top, taken, bmask, fp_origin):
            ctx.element("furniture", prefix + o["name"], o["vertices"], o["faces"], o["colour"], frame=frame,
                        component=o["component"], lod=400, storey=storey, parts=o["parts"], method=o["method"],
                        extra={"furniture": {"room": None, "room_type": o["component"], "modelled": True}})
            t["objects"] += 1


def _pipes(ctx: _Ctx, lp: np.ndarray, lcol: np.ndarray, z0: float, top: dict[str, Any], taken: np.ndarray,
           frame: "Frame", storey: dict, prefix: str) -> np.ndarray:
    """Pipe runs and round ducts among the points no wall, column, beam or roof took (cylinders seen along the
    building's axes or vertical: scan_pipes), with the elbows and tees where they meet. Returns which points
    they take."""
    from app.services import scan_pipes
    roof = _top_at(top, lp[:, :2])
    cand = (lp[:, 2] > z0 + 0.1) & (lp[:, 2] < roof - 0.06) & ~taken
    out = np.zeros(len(lp), bool)
    if cand.sum() < 500:
        return out
    pts_mm = lp[cand] * 1000.0
    log: list[str] = []
    try:
        found = scan_pipes.detect_pipes(pts_mm, lambda q: np.zeros(len(q), bool), 0.0, log,
                                        levels=[{"level": storey["base_level_key"], "base": z0 * 1000.0}])
    except Exception as exc:                                  # the pipe search must never stop the model
        ctx.notes.append(f"Pipe search skipped on {storey['base_level_key']}: {exc}")
        return out
    pipes = [q for q in found.get("pipes") or [] if q.get("confidence") in ("high", "medium")]
    if not pipes:
        return out
    near = scan_pipes.near_pipes(pts_mm, pipes, margin=30.0)
    idx = np.nonzero(cand)[0]
    out[idx[near]] = True
    ids = {}
    for q in pipes:
        a = np.asarray(q["start_mm"], float) / 1000.0
        b = np.asarray(q["end_mm"], float) / 1000.0
        r = q["diameter_mm"] / 2000.0
        verts, faces = scan_shapes._cylinder(a, b, r, seg=16)
        mine = scan_pipes.near_pipes(pts_mm, [q], margin=30.0)
        colour = np.median(lcol[idx[mine]], axis=0) if mine.any() else (100, 116, 139)
        am, bm = frame.to_model_mm(np.array([a, b]))
        duct = q["diameter_mm"] >= 350
        kind = "round duct" if duct else "pipe"
        e = ctx.element("pipe", f"{prefix}{'Round duct' if duct else 'Pipe'} {q['nominal']} ({q['length_mm'] / 1000:.1f} m)",
                        verts, faces.tolist(), colour, frame=frame, component=f"{kind} {q['nominal']} (from the scan)",
                        lod=300, storey=storey,
                        method=f"Cylinder fitted to the scan points along {q['seen_length_mm'] / 1000:.1f} m of its "
                               f"{q['length_mm'] / 1000:.1f} m ({q['arc_deg']} degrees of its round seen; fit "
                               f"{q['fit_rms_mm']} mm RMS; confidence {q['confidence']})",
                        extra={"pipe": {"start_mm": am, "end_mm": bm, "diameter_mm": q["diameter_mm"],
                                        "nominal": q["nominal"], "service": None, "service_name": None,
                                        "orientation": q["orientation"], "slope_pct": q.get("slope_pct"),
                                        "length_mm": q["length_mm"], "label": None, "size_source": "scan",
                                        "level_source": "scan", "confidence": q["confidence"],
                                        "seen_length_mm": q["seen_length_mm"], "fit_rms_mm": q["fit_rms_mm"]}})
        ids[q["id"]] = e["element_id"]
        ctx.totals["pipes"] += 1
    for f in found.get("fittings") or []:
        mine = [ids[k] for k in f.get("pipes") or [] if k in ids]
        if len(mine) < 2:
            continue
        c = np.asarray(f["point_mm"], float) / 1000.0
        r = f["diameter_mm"] / 2000.0 * 1.12
        d = np.array([r, 0.0, 0.0])
        verts, faces = scan_shapes._cylinder(c - d, c + d, r, seg=12)
        e = ctx.element("pipe fitting", f"{prefix}{f['kind'].capitalize()} (inferred)", verts, faces.tolist(),
                        (100, 116, 139), frame=frame, component=f["kind"], lod=400, storey=storey,
                        method="Inferred where two pipe runs found in the scan meet",
                        extra={"pipe": {"kind": f["kind"], "point_mm": frame.to_model_mm(np.array([c]))[0],
                                        "pipes": mine, "diameter_mm": f["diameter_mm"], "inferred": True}})
    return out


def _merge_meshes(meshes: list[tuple]) -> tuple[list, list]:
    verts: list = []
    faces: list = []
    for v, f in meshes:
        faces += [[a + len(verts) for a in face] for face in f]
        verts += [list(map(float, x)) for x in v]
    return verts, faces


def _panel_element(ctx: _Ctx, pn: dict, frame: "Frame", storey: dict, wall_name: str) -> None:
    kind = pn["kind"]
    word = {"door": "Door", "window": "Window"}.get(kind, "Sign / panel")
    method = ("Hole in the wall face the scan sees through, with wall below and beside it: glass is shown in it"
              if pn.get("seen_through") else
              "Part of the wall face in a colour clearly unlike the wall's (a door or roller door, glass, a sign); "
              "shown on the wall face")
    ctx.element("furniture" if kind == "panel" else kind, f"{word} in {wall_name} ({pn['w']:.1f} x {pn['h']:.1f} m)",
                pn["vertices"], BOX_FACES, _hex(pn["colour"]), frame=frame, component=pn["component"], lod=300,
                storey=storey, method=method)
    if kind in ("door", "window"):
        ctx.totals["doors" if kind == "door" else "windows"] += 1
    else:
        ctx.totals["objects"] += 1


# ---------------------------------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------------------------------

def _dense_enough(p: np.ndarray, count: np.ndarray, cell: float = 0.15, need: int = 5) -> np.ndarray:
    """Voxels with enough neighbours within ~15 cm (stray points, mixed-pixel ghosts and passing people are sparse)."""
    ijk = np.floor((p - p.min(axis=0)) / cell).astype(np.int64) + 1
    span = ijk.max(axis=0) + 2
    keys = _grid_keys(ijk, span)
    uniq, inv, per = np.unique(keys, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    total = np.zeros(len(uniq), np.int64)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for dk in (-1, 0, 1):
                nb = uniq + (di * span[1] + dj) * span[2] + dk
                idx = np.searchsorted(uniq, nb)
                ok = idx < len(uniq)
                ok[ok] = uniq[idx[ok]] == nb[ok]
                total[ok] += per[idx[ok]]
    return total[inv] >= need


def _ground_level(p: np.ndarray) -> float:
    """The lowest height with a large flat area (the ground floor, or the ground it stands on)."""
    z = p[:, 2]
    lo, hi = np.percentile(z, [0.2, 99.8])
    zb = np.floor((z - lo) / 0.02).astype(np.int64)
    ok = (zb >= 0) & (z <= hi)
    cell = np.floor(p[ok, :2] / 0.5).astype(np.int64)
    cell -= cell.min(axis=0)
    ck = cell[:, 0] * (cell[:, 1].max() + 1) + cell[:, 1]
    pairs = np.unique(zb[ok] * (ck.max() + 1) + ck)
    cover = np.bincount(pairs // (ck.max() + 1))
    cover = np.convolve(cover, np.ones(3), "same")
    big = np.nonzero(cover >= 0.35 * cover.max())[0]
    return float(lo + (big[0] + 0.5) * 0.02) if len(big) else float(lo)


def _min_filter(a: np.ndarray, r: int) -> np.ndarray:
    """Minimum over a (2r+1)-square window (+inf = no data)."""
    out = a
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        b = np.pad(out, pad, constant_values=np.inf)
        out = np.lib.stride_tricks.sliding_window_view(b, 2 * r + 1, axis=axis).min(axis=-1)
    return out


def _max_filter(a: np.ndarray, r: int) -> np.ndarray:
    """Maximum over a (2r+1)-square window (-inf = no data)."""
    out = a
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        b = np.pad(out, pad, constant_values=-np.inf)
        out = np.lib.stride_tricks.sliding_window_view(b, 2 * r + 1, axis=axis).max(axis=-1)
    return out


def _opening(cmin: np.ndarray, r: int) -> np.ndarray:
    """Grey opening of a grid of lowest heights: things narrower than the window (cars, machines, people) are taken
    off; the ground under them is kept, slopes included. +inf where there is nothing near."""
    low = _min_filter(cmin, r)
    out = _max_filter(np.where(np.isfinite(low), low, -np.inf), r)
    out = np.where(np.isfinite(out) & np.isfinite(low), out, np.inf)
    return np.minimum(out, np.where(np.isfinite(cmin), cmin, np.inf))


def _shift(a: np.ndarray, di: int, dj: int, fill=np.nan) -> np.ndarray:
    out = np.full_like(a, fill)
    h, w = a.shape
    out[max(di, 0):h + min(di, 0), max(dj, 0):w + min(dj, 0)] = a[max(-di, 0):h + min(-di, 0), max(-dj, 0):w + min(-dj, 0)]
    return out


def _fill_grid(z: np.ndarray, iters: int, allowed: np.ndarray | None = None) -> np.ndarray:
    """NaN cells take the mean of their filled neighbours, growing ``iters`` cells from the data (only where
    ``allowed``)."""
    z = z.copy()
    for _ in range(iters):
        empty = np.isnan(z)
        if allowed is not None:
            empty &= allowed
        if not empty.any():
            break
        acc = np.zeros_like(z)
        cnt = np.zeros_like(z)
        for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            sh = _shift(z, di, dj)
            ok = ~np.isnan(sh)
            acc[ok] += sh[ok]
            cnt[ok] += 1
        new = empty & (cnt > 0)
        if not new.any():
            break
        z[new] = acc[new] / cnt[new]
    return z


def _ground_model(p: np.ndarray) -> dict[str, Any]:
    """The ground (or floor) height everywhere: the lowest points of 1 m cells with things standing on the ground
    taken off (a grey opening 7 m wide), the gaps filled from round them."""
    cell = GROUND_CELL
    origin = np.floor(p[:, :2].min(axis=0) / cell) * cell - cell * 4
    ij = np.floor((p[:, :2] - origin) / cell).astype(np.int64)
    shape = tuple(ij.max(axis=0) + 5)
    cmin = np.full(shape, np.inf)
    np.minimum.at(cmin, (ij[:, 0], ij[:, 1]), p[:, 2])
    g = _opening(cmin, 3)
    g = np.where(np.isfinite(g), g, np.nan)
    g = _fill_grid(g, max(shape))
    g = np.where(np.isnan(g), float(np.nanmedian(g)) if np.isfinite(g).any() else float(p[:, 2].min()), g)
    return {"origin": origin, "cell": cell, "z": g}


def _ground_at(g: dict[str, Any], xy: np.ndarray) -> np.ndarray:
    ij = np.floor((xy - g["origin"]) / g["cell"]).astype(np.int64)
    ij[:, 0] = np.clip(ij[:, 0], 0, g["z"].shape[0] - 1)
    ij[:, 1] = np.clip(ij[:, 1], 0, g["z"].shape[1] - 1)
    return g["z"][ij[:, 0], ij[:, 1]]


def _footprint(p: np.ndarray, ground, roofed: bool = True) -> tuple[np.ndarray, np.ndarray]:
    """Plan cells (0.5 m) under a roof or ceiling (points 2.3 m or more above the ground under them), cleaned:
    holes filled, specks dropped. ``ground`` is one height or the ground under every point. Returns the mask
    and its origin."""
    origin = np.floor(p[:, :2].min(axis=0) / TOP_CELL) * TOP_CELL - TOP_CELL * 4
    ij = np.floor((p[:, :2] - origin) / TOP_CELL).astype(np.int64)
    shape = ij.max(axis=0) + 5
    mask = np.zeros(shape, bool)
    sel = p[:, 2] > np.asarray(ground) + 2.3 if roofed else np.ones(len(p), bool)
    mask[ij[sel, 0], ij[sel, 1]] = True
    mask = _erode(_dilate(mask, 2), 2)
    mask = _fill_holes(mask)
    lab = _mask_label(mask)
    if lab.max() < 0:
        return mask, origin
    counts = np.bincount(lab[lab >= 0])
    big = np.nonzero(counts * TOP_CELL ** 2 >= 25.0)[0]
    return np.isin(lab, big), origin


def _buildings(p: np.ndarray, col: np.ndarray, vg: np.ndarray, footprint: np.ndarray,
               origin: np.ndarray) -> list[np.ndarray]:
    """The roofed areas that are buildings (or carports, canopies): at least 40 m2 with real area (not a line of
    high points: a facade seen from outside, a fence of trees), and not a tree canopy (mostly green)."""
    lab = _mask_label(footprint)
    out = []
    for c in range(lab.max() + 1):
        m = lab == c
        if m.sum() * TOP_CELL ** 2 < 40.0:
            continue
        if _erode(m, 2).sum() * TOP_CELL ** 2 < 12.0:
            continue
        inside = _in_mask(p[:, :2], m, origin, TOP_CELL)
        high = inside & (p[:, 2] > vg + 2.3)
        if high.sum() < 200:
            continue
        c_ = col[high].astype(float)
        green = np.mean((c_[:, 1] > c_[:, 0] + 20) & (c_[:, 1] > c_[:, 2] + 15))
        if green > 0.5:
            continue
        out.append(m)
    out.sort(key=lambda m: -int(m.sum()))
    return out


def _in_mask(xy: np.ndarray, mask: np.ndarray, origin: np.ndarray, cell: float, grow: float = 0.0) -> np.ndarray:
    m = _dilate(mask, int(math.ceil(grow / cell))) if grow else mask
    ij = np.floor((xy - origin) / cell).astype(np.int64)
    ok = (ij[:, 0] >= 0) & (ij[:, 1] >= 0) & (ij[:, 0] < m.shape[0]) & (ij[:, 1] < m.shape[1])
    out = np.zeros(len(xy), bool)
    out[ok] = m[ij[ok, 0], ij[ok, 1]]
    return out


def _orientation(p: np.ndarray, ground: float) -> float:
    """The walls' main direction (degrees, 0-90) from the plan cells with points through the height."""
    sel = (p[:, 2] > ground + 0.3) & (p[:, 2] < ground + 3.0)
    q = p[sel]
    if len(q) < 1000:
        return 0.0
    cell = np.floor(q[:, :2] / 0.1).astype(np.int64)
    base = cell.min(axis=0)
    cell -= base
    span = cell.max(axis=0) + 1
    flat = cell[:, 0] * span[1] + cell[:, 1]
    zb = np.floor((q[:, 2] - ground) / 0.25).astype(np.int64)
    pairs = np.unique(flat * 16 + zb)
    cells, bins = np.unique(pairs // 16, return_counts=True)
    keep = cells[bins >= 7]
    if len(keep) < 50:
        return 0.0
    xy = (np.column_stack([keep // span[1], keep % span[1]]) + base + 0.5) * 100.0      # mm, for _dominant_angle
    return _dominant_angle(xy)


def _flat_cells(p: np.ndarray, ground: float, cell: float = 0.5):
    """Horizontal surfaces: (plan cell, 2 cm slice) pairs holding many points with few points 6-24 cm above or
    below them (a floor, a table top, a roof; not a wall or a machine, which have points at every height).
    Returns (cell ids, slice numbers, the cell id of every point, slice of every point)."""
    zb = np.floor((p[:, 2] - ground + 0.5) / 0.02).astype(np.int64)
    zb = np.maximum(zb, 0)
    c = np.floor(p[:, :2] / cell).astype(np.int64)
    c -= c.min(axis=0)
    ck = c[:, 0] * (int(c[:, 1].max()) + 1) + c[:, 1]
    nz = int(zb.max()) + 30
    key = ck * nz + zb
    uk, cnt = np.unique(key, return_counts=True)
    near = np.zeros(len(uk))
    for d in list(range(-12, -2)) + list(range(3, 13)):
        idx = np.searchsorted(uk, uk + d)
        ok = idx < len(uk)
        ok[ok] = uk[idx[ok]] == uk[ok] + d
        near[ok] += cnt[idx[ok]]
    flat = (cnt >= 15) & (near < 0.5 * cnt)
    return uk[flat] // nz, uk[flat] % nz, ck, zb


def _levels(p: np.ndarray, ground: float) -> list[float]:
    """Floor levels: large flat areas with things standing on them. The ground floor is the lowest of the largest
    flat areas; a floor above it must be at least half as large, 2.2 m or more higher, with walls or objects on
    most of it (a mezzanine or a machine top stays an object)."""
    cells, slices, ck, zb = _flat_cells(p, ground)
    if not len(cells):
        return [ground]
    per = np.bincount(slices).astype(float)
    smooth = np.convolve(per, np.ones(5), "same")
    peaks = [i for i in range(len(smooth)) if smooth[i] > 0 and smooth[i] == smooth[max(0, i - 5):i + 6].max()]
    cand = []
    for i in peaks:
        area = len(np.unique(cells[np.abs(slices - i) <= 5]))
        h = ground - 0.5 + (i + 0.5) * 0.02
        cand.append((h, area, i))
    top_area = max(a for _, a, _ in cand)
    base = next((c for c in sorted(cand) if c[1] >= 0.5 * top_area), max(cand, key=lambda c: c[1]))
    levels = [base[0]]
    for h, area, i in sorted(cand):
        if h < levels[-1] + 2.2 or area < 0.5 * base[1]:
            continue
        mine = np.unique(cells[np.abs(slices - i) <= 5])
        above = np.unique(ck[(p[:, 2] > h + 0.3) & (p[:, 2] < h + 2.0)])
        if np.isin(mine, above).mean() >= 0.5:
            levels.append(h)
    # the floor's height: the middle of its flat points
    out = []
    for h in levels:
        i = int(round((h - ground + 0.5) / 0.02 - 0.5))
        sel = np.isin(zb, np.arange(i - 5, i + 6)) & np.isin(ck, cells[np.abs(slices - i) <= 5])
        out.append(float(np.median(p[sel, 2])) if sel.any() else h)
    return out


def _top_surface(p: np.ndarray, z0: float) -> dict[str, Any]:
    """Height of the ceiling / roof over each 0.5 m cell (the highest points), and a 5 cm lookup of it."""
    origin = np.floor(p[:, :2].min(axis=0) / TOP_CELL) * TOP_CELL - TOP_CELL * 2
    ij = np.floor((p[:, :2] - origin) / TOP_CELL).astype(np.int64)
    shape = ij.max(axis=0) + 3
    sel = p[:, 2] > z0 + 1.8
    # the ceiling's height: a high percentile of the cell's points, not the highest (stray points and edge
    # ghosts beyond the sheet would lift it)
    top = _high_level(ij[sel, 0] * shape[1] + ij[sel, 1], p[sel, 2], tuple(shape))
    # a cell with nothing high in it takes the highest of its neighbours (near walls: the eaves)
    filled = top.copy()
    for _ in range(3):
        nb = filled.copy()
        nb[1:, :] = np.maximum(nb[1:, :], filled[:-1, :])
        nb[:-1, :] = np.maximum(nb[:-1, :], filled[1:, :])
        nb[:, 1:] = np.maximum(nb[:, 1:], filled[:, :-1])
        nb[:, :-1] = np.maximum(nb[:, :-1], filled[:, 1:])
        filled = np.where(np.isfinite(filled), filled, nb)
    filled[~np.isfinite(filled)] = z0 + 3.0
    return {"origin": origin, "cell": TOP_CELL, "top": filled, "raw": top}


def _high_level(flat: np.ndarray, z: np.ndarray, shape: tuple, q: float = 0.97) -> np.ndarray:
    """Per cell, a high height that a few stray points above do not set (-inf where a cell has no points)."""
    out = np.full(shape[0] * shape[1], -np.inf)
    if not len(z):
        return out.reshape(shape)
    order = np.lexsort((z, flat))
    fs = flat[order]
    uk, start, cnt = np.unique(fs, return_index=True, return_counts=True)
    pick = start + np.floor(q * (cnt - 1)).astype(np.int64)
    out[uk] = z[order][pick]
    return out.reshape(shape)


def _top_at(top: dict[str, Any], xy: np.ndarray) -> np.ndarray:
    """The ceiling / roof height over each point: the fitted roof planes where there are some, else the highest
    points of the 0.5 m cell."""
    ij = np.floor((xy - top["origin"]) / top["cell"]).astype(np.int64)
    ij[:, 0] = np.clip(ij[:, 0], 0, top["top"].shape[0] - 1)
    ij[:, 1] = np.clip(ij[:, 1], 0, top["top"].shape[1] - 1)
    z = top["top"][ij[:, 0], ij[:, 1]]
    for coef, mask in top.get("planes", []):
        on = mask[ij[:, 0], ij[:, 1]]
        z[on] = xy[on] @ coef[:2] + coef[2]
    return z


def _tall_cells(p: np.ndarray, z0: float, top: dict[str, Any]):
    """Plan cells (5 cm) with points through the whole height, from the floor up to the ceiling / roof (walls,
    columns): (cell index array, origin, the cell's point indices grouped)."""
    origin = np.floor(p[:, :2].min(axis=0) / PLAN_CELL) * PLAN_CELL - PLAN_CELL * 2
    ij = np.floor((p[:, :2] - origin) / PLAN_CELL).astype(np.int64)
    span = ij.max(axis=0) + 3
    flat = ij[:, 0] * span[1] + ij[:, 1]
    roof = _top_at(top, p[:, :2])
    lo_z = z0 + 0.2
    hi_z = roof - 0.3
    rel = (p[:, 2] - lo_z) / np.maximum(hi_z - lo_z, 0.5)
    inside = (rel >= 0) & (rel <= 1) & (hi_z - lo_z > 1.2)
    zb = np.floor(rel * 20).astype(np.int64)                  # 20 slices of the height, whatever it is
    pairs = np.unique(flat[inside] * 20 + zb[inside])
    cells, nbin = np.unique(pairs // 20, return_counts=True)
    top_pairs = pairs[(pairs % 20) >= 14]
    tcells, ntop = np.unique(top_pairs // 20, return_counts=True)
    top_count = np.zeros(len(cells), np.int64)
    idx = np.searchsorted(cells, tcells)
    top_count[idx] = ntop
    tall = cells[(nbin >= 9) & (top_count >= 2)]
    return tall, origin, span, flat


def _walls(p: np.ndarray, col: np.ndarray, z0: float, top: dict[str, Any], footprint: np.ndarray,
           fp_origin: np.ndarray, frame: Frame):
    """Walls along X and Y (analysis frame): runs of tall cells on a line, paired into both faces when both are
    scanned. Returns (walls, tall-cell mask info, set of point indices used)."""
    tall, origin, span, flat = _tall_cells(p, z0, top)
    tall_ij = np.column_stack([tall // span[1], tall % span[1]])
    walls: list[dict[str, Any]] = []
    used_cells = np.zeros(len(tall), bool)
    segments = []        # (axis, offset_m, s0, s1, cell indices)
    for axis in (0, 1):  # axis 0: wall runs along X (faces at constant y); 1: along Y
        along, across = tall_ij[:, axis], tall_ij[:, 1 - axis]
        counts = np.bincount(across, minlength=span[1 - axis])
        smooth = np.convolve(counts, np.ones(3), "same")
        for c in np.argsort(-smooth):
            if smooth[c] < MIN_WALL_M / PLAN_CELL:
                break
            if c > 0 and smooth[c - 1] > smooth[c] or c + 1 < len(smooth) and smooth[c + 1] > smooth[c]:
                continue
            sel = np.nonzero((np.abs(across - c) <= 2) & ~used_cells)[0]
            if len(sel) < MIN_WALL_M / PLAN_CELL:
                continue
            order = sel[np.argsort(along[sel])]
            a = along[order]
            gaps = np.nonzero(np.diff(a) > int(0.75 / PLAN_CELL))[0]
            for run in np.split(np.arange(len(order)), gaps + 1):
                if not len(run):
                    continue
                s0, s1 = a[run[0]], a[run[-1]] + 1
                if (s1 - s0) * PLAN_CELL < 0.5 or len(run) < 0.5 * (s1 - s0):
                    continue
                cells = order[run]
                used_cells[cells] = True
                off = (across[cells].mean() + 0.5) * PLAN_CELL + origin[1 - axis]
                segments.append({"axis": axis, "off": float(off), "s0": float(s0 * PLAN_CELL + origin[axis]),
                                 "s1": float(s1 * PLAN_CELL + origin[axis]), "cells": cells})
    segments = _merge_collinear(segments, p, z0, top)
    # pair the two faces of a wall scanned from both sides
    segments.sort(key=lambda s: (s["axis"], s["off"]))
    taken = set()
    pairs = []
    for i, a in enumerate(segments):
        if i in taken:
            continue
        best = None
        for j in range(i + 1, len(segments)):
            b = segments[j]
            if b["axis"] != a["axis"] or j in taken:
                continue
            if b["off"] - a["off"] > 0.5:
                break
            overlap = min(a["s1"], b["s1"]) - max(a["s0"], b["s0"])
            if overlap > 0.5 * min(a["s1"] - a["s0"], b["s1"] - b["s0"]) and b["off"] - a["off"] > 0.06:
                best = j
                break
        if best is not None:
            taken.add(best)
            pairs.append((a, segments[best]))
        else:
            pairs.append((a, None))
    # the points of each wall, its top line and openings
    tall_set_keys = tall
    used_points = np.zeros(len(p), bool)
    n = 0
    for a, b in pairs:
        if max(a["s1"] - a["s0"], (b["s1"] - b["s0"]) if b else 0) < MIN_WALL_M:
            continue
        n += 1
        axis = a["axis"]
        body = None
        if b is not None:
            near, far = a["off"], b["off"]
            thickness = far - near + 0.03
            centre = (near + far) / 2
            s0, s1 = min(a["s0"], b["s0"]), max(a["s1"], b["s1"])
            cells = np.concatenate([a["cells"], b["cells"]])
            sided = "both faces scanned"
        else:
            thickness = DEFAULT_WALL_M
            body = _body_side(a, axis, footprint, fp_origin, frame, p, z0)
            centre = a["off"] + body * (thickness / 2 - 0.02)
            s0, s1 = a["s0"], a["s1"]
            cells = a["cells"]
            sided = f"seen from one side; drawn {DEFAULT_WALL_M * 1000:.0f} mm thick"
        # points within the wall's band
        lo_off, hi_off = centre - thickness / 2 - 0.1, centre + thickness / 2 + 0.1
        if b is None:                    # seen from one side: what lies just behind the face is the wall too
            if body > 0:
                hi_off += 0.3
            else:
                lo_off -= 0.3
        across_m = p[:, 1 - axis]
        along_m = p[:, axis]
        in_band = (across_m > lo_off) & (across_m < hi_off) & (along_m > s0 - 0.05) & (along_m < s1 + 0.05) \
            & (p[:, 2] > z0 - 0.05)
        idx = np.nonzero(in_band)[0]
        if len(idx) < 50:
            continue
        roof = _top_at(top, p[idx, :2])
        wall_pts = idx[p[idx, 2] < roof + 0.05]
        used_points[wall_pts] = True
        windows = _wall_windows(axis, centre, body, s0, s1, z0, p, wall_pts)
        wall = _wall_geometry(n, axis, centre, thickness, s0, s1, z0, p, wall_pts, sided, body, windows)
        if wall:
            wall["colour"] = np.median(col[wall_pts], axis=0)
            wall["panels"] = _wall_panels(axis, centre, thickness, s0, z0, p[wall_pts], col[wall_pts])
            walls.append(wall)
    return [w for w in walls if w], {"tall": tall_set_keys, "origin": origin, "span": span}, used_points


def _wall_windows(axis: int, centre: float, body, s0: float, s1: float, z0: float, p: np.ndarray,
                  wall_pts: np.ndarray) -> list[dict[str, float]]:
    """Windows of a building wall: holes the scan sees through in its best-scanned face."""
    across = p[wall_pts, 1 - axis]
    best = None
    for side in ([-1, 1] if body is None else [-body]):
        on = (across - centre) * side > 0
        if best is None or on.sum() > best[1]:
            best = (side, int(on.sum()), on)
    if best is None or best[1] < 300:
        return []
    side, _, on = best
    face = float(np.median(across[on]))
    on = on & (np.abs(across - face) < 0.06)
    a_all = p[:, 1 - axis]
    front = ((a_all - face) * side > 0.1) & ((a_all - face) * side < 8.0) & (p[:, axis] > s0) & (p[:, axis] < s1) \
        & (p[:, 2] > z0 + 0.3)
    return _holes(p[wall_pts[on], axis], p[wall_pts[on], 2], s0, s1, z0, p[front, axis], p[front, 2])


def _holes(fs: np.ndarray, fz: np.ndarray, s0: float, s1: float, z0: float, occ_s: np.ndarray,
           occ_z: np.ndarray) -> list[dict[str, float]]:
    """Windows: rectangular holes in a wall face (points at ``fs`` along it, height ``fz``) with wall below and
    beside them and under the wall's top, that nothing standing in front of the wall explains (``occ_*``: points
    in front of the face)."""
    v = 0.1
    if len(fs) < 200:
        return []
    ns = int(math.ceil((s1 - s0) / v)) + 1
    si = np.clip(np.floor((fs - s0) / v).astype(np.int64), 0, ns - 1)
    zi = np.floor((fz - z0) / v).astype(np.int64)
    ok = zi >= 0
    si, zi = si[ok], zi[ok]
    if not len(zi):
        return []
    nz = int(zi.max()) + 2
    occ = np.zeros((ns, nz), bool)
    occ[si, zi] = True
    top = np.full(ns, -1, np.int64)
    np.maximum.at(top, si, zi)
    zz = np.arange(nz)[None, :]
    region = (zz >= 5) & (zz <= top[:, None] - 3) & (top[:, None] > 8)
    # what stands in front of the wall hides its face there: neither wall nor hole (unknown)
    blocked = np.zeros((ns, nz), bool)
    oi = np.floor((occ_s - s0) / v).astype(np.int64)
    oz = np.floor((occ_z - z0) / v).astype(np.int64)
    ok = (oi >= 0) & (oi < ns) & (oz >= 0) & (oz < nz)
    blocked[oi[ok], oz[ok]] = True
    blocked = _dilate(blocked, 1) & ~occ
    holes = region & ~_dilate(occ, 1) & ~blocked          # 10 cm specks between scan lines are not holes
    holes = _dilate(holes, 1) & region & ~occ & ~blocked
    support = occ | blocked                               # wall, or hidden (may be wall)
    lab = _mask_label(holes, full=False)
    out = []
    for c in range(lab.max() + 1):
        cells = np.argwhere(lab == c)
        a0, b0 = cells.min(axis=0)
        a1, b1 = cells.max(axis=0) + 1
        if a1 - a0 < 6 or b1 - b0 < 6 or len(cells) < 0.6 * (a1 - a0) * (b1 - b0) or (a1 - a0) * (b1 - b0) < 50:
            continue                                      # smaller than a window (at least 0.6 x 0.6 m, 0.5 m2)
        if b0 * v > 3.0 and (a1 - a0) * v < 1.2:
            continue                                      # high up, only a wide band of glass counts
        below = support[a0:a1, max(0, b0 - 3):b0].any(axis=1).mean() if b0 > 0 else 0.0
        above = support[a0:a1, b1:b1 + 3].any(axis=1).mean() if b1 < nz else 0.0
        left = support[max(0, a0 - 3):a0, b0:b1].any(axis=0).mean() if a0 > 0 else 0.0
        right = support[a1:a1 + 3, b0:b1].any(axis=0).mean() if a1 < ns else 0.0
        if occ[a0:a1, max(0, b0 - 6):b0].any(axis=1).mean() < 0.2 and occ[a0:a1, b1:b1 + 6].any(axis=1).mean() < 0.2:
            continue                                      # no wall seen above or below it: not a hole in a wall
        if below < 0.6 or above < 0.6 or min(left, right) < 0.5:
            continue                                      # a window is a hole with wall all round it
        if (b1 - b0) * v > 2.5 and (a1 - a0) * v < 0.8:
            continue                                      # a tall slit: the shadow of a post in front, not a window
        out.append({"s0": s0 + a0 * v, "s1": s0 + a1 * v, "z0": z0 + b0 * v, "z1": z0 + b1 * v,
                    "w": (a1 - a0) * v, "h": (b1 - b0) * v})
    return out


def _cut_pieces(stations: np.ndarray, tops: np.ndarray, bottoms: np.ndarray, holes: list[tuple]) -> list[tuple]:
    """A wall's pieces between its stations: full height, except where a hole (s0, s1, z_lo, z_hi) is; there the
    wall stops below the hole (unless it starts at the bottom: a door) and starts again above it.
    Returns (stations, bottom line, top line) per piece."""
    n = len(stations) - 1
    hid = np.full(n, -1, np.int64)
    for k, (h0, h1, _lo, _hi) in enumerate(holes):
        hid[(stations[:-1] >= h0 - 1e-6) & (stations[1:] <= h1 + 1e-6) & (hid < 0)] = k
    out = []
    for run in np.split(np.arange(n), np.nonzero(np.diff(hid) != 0)[0] + 1):
        if not len(run):
            continue
        i0, i1 = int(run[0]), int(run[-1]) + 1
        ss = stations[i0:i1 + 1]
        tt = np.concatenate([[tops[i0]], (tops[i0:i1 - 1] + tops[i0 + 1:i1]) / 2, [tops[i1 - 1]]]) if i1 - i0 > 1 \
            else np.array([tops[i0], tops[i0]])
        bb = np.asarray(bottoms[i0:i1 + 1], float)
        k = hid[i0]
        if k < 0:
            out.append((ss, bb, tt))
            continue
        _h0, _h1, lo, hi = holes[k]
        if lo > bb.max() + 0.05:
            out.append((ss, bb, np.minimum(np.full(len(ss), lo), tt)))
        if hi < tt.min() - 0.05:
            out.append((ss, np.full(len(ss), hi), tt))
    return out


def _wall_panels(axis: int, centre: float, thickness: float, s0: float, z0: float, wp: np.ndarray,
                 wc: np.ndarray) -> list[dict[str, Any]]:
    """Doors and windows a building wall shows by colour, on each scanned face (boxes 5 cm deep on the face)."""
    out = []
    across = wp[:, 1 - axis]
    for side in (-1, 1):
        on = (across - centre) * side > 0
        if on.sum() < 300:
            continue
        face_pts = np.median(across[on])
        on &= np.abs(across - face_pts) < 0.06              # the face itself, not what stands in front of it
        if on.sum() < 300:
            continue
        face = centre + side * thickness / 2
        lo_, hi_ = sorted((face - side * 0.01, face + side * 0.04))
        for pn in _panels(wp[on, axis], wp[on, 2], wc[on], s0, z0):
            a0, a1 = pn["s0"], pn["s1"]
            corners = [(a0, lo_), (a1, lo_), (a1, hi_), (a0, hi_)] if axis == 0 else \
                [(lo_, a0), (hi_, a0), (hi_, a1), (lo_, a1)]
            pv, _ = _box(corners, pn["z0"], pn["z1"])
            pn = dict(pn)
            pn["vertices"] = pv
            out.append(pn)
    return out


def _merge_collinear(segments: list[dict], p: np.ndarray, z0: float, top: dict[str, Any]) -> list[dict]:
    """Pieces of one wall line split where something stands in front of it: joined when the gap is short, or when
    the scan shows the wall in the gap at some height (above the racks, round the machines)."""
    out: list[dict] = []
    for axis in (0, 1):
        segs = sorted((s for s in segments if s["axis"] == axis), key=lambda s: s["off"])
        groups: list[list[dict]] = []
        for seg in segs:
            if groups and abs(seg["off"] - np.mean([g["off"] for g in groups[-1]])) <= 0.12:
                groups[-1].append(seg)
            else:
                groups.append([seg])
        for group in groups:
            group.sort(key=lambda s: s["s0"])
            cur = dict(group[0])
            for seg in group[1:]:
                gap = seg["s0"] - cur["s1"]
                join = gap <= 1.0
                if not join and gap <= 8.0:
                    off = (cur["off"] + seg["off"]) / 2
                    along, across = p[:, axis], p[:, 1 - axis]
                    roof = None
                    sel = (np.abs(across - off) < 0.12) & (along > cur["s1"]) & (along < seg["s0"]) \
                        & (p[:, 2] > z0 + 0.3)
                    if sel.any():
                        roof = _top_at(top, p[sel, :2])
                        zs = p[sel, 2]
                        good = zs < roof - 0.3
                        st = np.unique(np.floor((along[sel][good] - cur["s1"]) / 0.25))
                        join = len(st) >= 0.5 * gap / 0.25
                if join:
                    w0, w1 = cur["s1"] - cur["s0"], seg["s1"] - seg["s0"]
                    cur["off"] = (cur["off"] * w0 + seg["off"] * w1) / (w0 + w1)
                    cur["s1"] = max(cur["s1"], seg["s1"])
                    cur["cells"] = np.concatenate([cur["cells"], seg["cells"]])
                else:
                    out.append(cur)
                    cur = dict(seg)
            out.append(cur)
    return out


def _body_side(seg: dict, axis: int, footprint: np.ndarray, fp_origin: np.ndarray, frame: Frame, p: np.ndarray,
               z0: float) -> int:
    """Which side of a face seen from one side the wall's body lies on (+1 / -1 across): away from where the scan
    was taken (the side with floor or ground points: a building scanned from outside has none inside), else
    outside the building."""
    across = p[:, 1 - axis]
    along = p[:, axis]
    floor = (np.abs(p[:, 2] - z0) < 0.15) & (along > seg["s0"]) & (along < seg["s1"])
    plus = int(((across > seg["off"] + 0.3) & (across < seg["off"] + 2.0) & floor).sum())
    minus = int(((across < seg["off"] - 0.3) & (across > seg["off"] - 2.0) & floor).sum())
    if max(plus, minus) >= 50 and max(plus, minus) >= 3 * max(1, min(plus, minus)):
        return 1 if plus < minus else -1
    mid = (seg["s0"] + seg["s1"]) / 2
    sides = []
    for sign in (1, -1):
        probe_r = np.zeros((3, 3))
        for k, d in enumerate((0.6, 1.2, 2.0)):
            probe_r[k, axis] = mid
            probe_r[k, 1 - axis] = seg["off"] + sign * d
        xy = probe_r[:, :2] @ frame.from_r.T + frame.centre
        sides.append(_in_mask(xy, footprint, fp_origin, TOP_CELL).mean())
    if sides[0] != sides[1]:
        return 1 if sides[0] < sides[1] else -1
    return 1 if plus < minus else -1


def _wall_geometry(n, axis, centre, thickness, s0, s1, z0, p, idx, sided, body=None, windows=None):
    """A wall's pieces (full-height parts and the parts over its openings) and its openings, from its points."""
    along = p[idx, axis]
    z = p[idx, 2]
    step = 0.25
    stations = np.arange(s0, s1 + 1e-6, step)
    if len(stations) < 2:
        stations = np.array([s0, s1])
    k = np.clip(np.floor((along - s0) / step).astype(np.int64), 0, len(stations) - 2)
    tops = np.full(len(stations) - 1, np.nan)
    lows = np.full(len(stations) - 1, np.nan)
    for i in range(len(stations) - 1):
        zi = z[k == i]
        zi = zi[zi > z0 + 0.1]
        if len(zi) >= 5:
            tops[i] = np.percentile(zi, 98)
            lows[i] = np.percentile(zi, 2)
    valid = np.isfinite(tops)
    if valid.sum() < 2:
        return None
    # fill stations with no points (hidden behind objects) from their neighbours
    xs = np.arange(len(tops))
    tops = np.interp(xs, xs[valid], tops[valid])
    lows_f = np.where(np.isfinite(lows), lows, z0 + 0.1)
    # a steady top line: the median of the stations around (ribs and flashings make it ragged), then smoothed
    padded = np.pad(tops, 3, mode="edge")
    tops = np.median(np.lib.stride_tricks.sliding_window_view(padded, 7), axis=1)
    tops = np.maximum(np.convolve(np.pad(tops, 1, mode="edge"), np.ones(3) / 3, "valid"), z0 + 2.0)
    height = float(np.median(tops) - z0)
    # openings: no wall in the lower part, and (for a wall seen from one side) the scan sees through it: points
    # beyond the wall, below the opening's head (the yard through a loading bay, the next room through a door)
    openings = []
    gap = np.where(np.isfinite(lows), lows, np.inf) > z0 + 1.9
    runs = np.split(np.arange(len(gap)), np.nonzero(np.diff(gap.astype(np.int8)) != 0)[0] + 1)
    low_s = along[(z > z0 + 0.15) & (z < z0 + 1.5)]   # where the wall comes down towards the floor
    for run in runs:
        if not len(run) or not gap[run[0]]:
            continue
        a0, a1 = stations[run[0]], stations[run[-1] + 1]
        left, right = low_s[low_s < a0 + step / 2], low_s[low_s > a1 - step / 2]
        a0 = float(left.max()) if len(left) else s0          # the opening's sides: the wall's last points
        a1 = float(right.min()) if len(right) else s1
        width = a1 - a0
        if width < 0.7:
            continue
        known = lows[run][np.isfinite(lows[run])]
        h = float(np.median(known) - z0) if len(known) else height - 0.5
        h = min(h, height - 0.2)
        if body is not None:
            across = (p[:, 1 - axis] - centre) * body
            seen = ((across > thickness / 2 + 0.3) & (across < thickness / 2 + 8.0) & (p[:, axis] > a0 + 0.1)
                    & (p[:, axis] < a1 - 0.1) & (p[:, 2] > z0 - 0.5) & (p[:, 2] < z0 + h - 0.2))
            if seen.sum() < 30:
                continue
        openings.append({"s0": a0, "s1": a1, "height": h, "width": width})
    holes = [(op["s0"], op["s1"], z0, z0 + op["height"]) for op in openings]
    holes += [(w["s0"], w["s1"], w["z0"], w["z1"]) for w in (windows or [])]
    pieces = []
    for ss, bb, tt in _cut_pieces(stations, tops, np.full(len(stations), z0), holes):
        verts, faces = _extruded_profile(axis, centre, thickness, ss, bb, tt)
        pieces.append({"vertices": verts, "faces": faces, "length": float(ss[-1] - ss[0]),
                       "height": float(np.max(tt) - np.min(bb))})
    out_windows = []
    for j, w in enumerate(windows or []):
        lo_, hi_ = centre - thickness / 2 + 0.02, centre + thickness / 2 - 0.02
        corners = [(w["s0"], lo_), (w["s1"], lo_), (w["s1"], hi_), (w["s0"], hi_)] if axis == 0 else \
            [(lo_, w["s0"]), (hi_, w["s0"]), (hi_, w["s1"]), (lo_, w["s1"])]
        verts, _ = _box(corners, w["z0"], w["z1"])
        out_windows.append({"vertices": verts, "w": w["w"], "h": w["h"], "kind": "window",
                            "component": "window (the scan sees through the wall)", "colour": (143, 201, 239),
                            "seen_through": True})
    out_openings = []
    for j, op in enumerate(openings):
        kind = "door opening" if op["width"] <= 2.4 else "loading bay / large opening"
        out_openings.append({"name": f"Opening {n}.{j + 1} ({op['width']:.1f} x {op['height']:.1f} m)",
                             "component": kind, "width": op["width"],
                             "height": op["height"],
                             "method": "the scan sees through the wall here (no wall points in the lower part)"})
    return {"name": f"Wall {n}", "pieces": pieces, "openings": out_openings, "windows": out_windows,
            "thickness": thickness,
            "colour": None, "points": idx, "method": f"Vertical face found in the scan ({sided}); top line "
                                                       "follows the highest wall points (gables follow the roof)"}


def _extruded_profile(axis, centre, thickness, ss, bottoms, tops):
    """A wall piece: the outline (s, z) between bottom and top lines, extruded across the wall's thickness."""
    m = len(ss)
    verts = []
    for side in (-1, 1):
        off = centre + side * thickness / 2
        for s, b in zip(ss, bottoms):
            verts.append(_xyz(axis, s, off, b))
        for s, t in zip(ss, tops):
            verts.append(_xyz(axis, s, off, t))
    faces = []
    A = 0          # side -1: bottoms 0..m-1, tops m..2m-1 ; side +1: +2m
    B = 2 * m
    for i in range(m - 1):
        b0, b1, t0, t1 = i, i + 1, m + i, m + i + 1
        faces += [[A + b0, A + t1, A + b1], [A + b0, A + t0, A + t1]]               # face -1
        faces += [[B + b0, B + b1, B + t1], [B + b0, B + t1, B + t0]]               # face +1
        faces += [[A + t0, B + t1, A + t1], [A + t0, B + t0, B + t1]]               # top
        faces += [[A + b0, A + b1, B + b1], [A + b0, B + b1, B + b0]]               # bottom
    for i, (bb, tt) in enumerate(((0, m), (m - 1, 2 * m - 1))):
        if i == 0:
            faces += [[A + bb, B + bb, B + tt], [A + bb, B + tt, A + tt]]
        else:
            faces += [[A + bb, A + tt, B + tt], [A + bb, B + tt, B + bb]]
    return verts, faces


def _xyz(axis, s, off, z):
    return [s, off, z] if axis == 0 else [off, s, z]


def _columns(p, col, z0, top, wall_mask, used):  # noqa: C901
    """Columns: small groups of tall cells away from the walls, rising from the floor towards the roof."""
    tall, origin, span = wall_mask["tall"], wall_mask["origin"], wall_mask["span"]
    ij = np.floor((p[:, :2] - origin) / PLAN_CELL).astype(np.int64)
    flat = ij[:, 0] * span[1] + ij[:, 1]
    wall_cells = np.unique(flat[used])
    free = tall[~np.isin(tall, wall_cells)]
    # cells next to a wall's cells belong to the wall (its ribs, its flashings)
    near_wall = np.unique(np.concatenate([wall_cells + di * span[1] + dj for di in (-2, -1, 0, 1, 2)
                                          for dj in (-2, -1, 0, 1, 2)])) if len(wall_cells) else np.zeros(0, np.int64)
    free = free[~np.isin(free, near_wall)]
    out = []
    if not len(free):
        return out
    free = np.sort(free)
    lab = _label_sparse(free, [span[1], 1, span[1] + 1, span[1] - 1, 2 * span[1], 2])
    for c in range(lab.max() + 1):
        cells = free[lab == c]
        ci, cj = cells // span[1], cells % span[1]
        w, d = (np.ptp(ci) + 1) * PLAN_CELL, (np.ptp(cj) + 1) * PLAN_CELL
        if len(cells) < 3 or w > 1.2 or d > 1.2:
            continue
        if min(w, d) < 0.12:
            continue
        sel = np.isin(flat, cells)
        roof = _top_at(top, p[sel, :2])
        below = p[sel, 2] < roof - 0.1
        if below.sum() < 20:
            continue
        z = p[sel, 2]
        z1 = float(np.percentile(z[below], 99))
        if z1 - z0 < max(2.0, 0.6 * (float(np.median(roof)) - z0)):
            continue
        x0, y0 = ci.min() * PLAN_CELL + origin[0], cj.min() * PLAN_CELL + origin[1]
        x1, y1 = x0 + max(w, 0.1), y0 + max(d, 0.1)
        verts, _ = _box([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0, z1)
        used[np.nonzero(sel)[0][z < z1 + 0.05]] = True
        out.append({"name": f"Column {len(out) + 1} ({w * 1000:.0f} x {d * 1000:.0f} mm)", "vertices": verts,
                    "colour": np.median(col[sel], axis=0),
                    "method": "Narrow upright found in the scan from the floor to "
                              f"{z1 - z0:.2f} m; shown as its outer box"})
    return out


def _slab(p, col, z0, footprint, fp_origin, frame):
    """The floor slab: the floor's scanned area (0.5 m cells, holes under objects filled), SLAB_M thick."""
    floor = np.abs(p[:, 2] - z0) < 0.06
    origin = np.floor(p[:, :2].min(axis=0) / TOP_CELL) * TOP_CELL - TOP_CELL * 2
    ij = np.floor((p[floor, :2] - origin) / TOP_CELL).astype(np.int64)
    shape = np.floor((p[:, :2].max(axis=0) - origin) / TOP_CELL).astype(np.int64) + 3
    mask = np.zeros(shape, bool)
    mask[ij[:, 0], ij[:, 1]] = True
    mask = _fill_holes(_erode(_dilate(mask, 2), 2))
    # only under the building's roof (not the yard the scanner walked out to)
    gi, gj = np.nonzero(mask)
    centres = origin + (np.column_stack([gi, gj]) + 0.5) * TOP_CELL
    under = _in_mask(centres @ frame.from_r.T + frame.centre, footprint, fp_origin, TOP_CELL)
    mask[gi[~under], gj[~under]] = False
    mask = _erode(_dilate(mask, 1), 1) & mask | _fill_holes(mask)
    mask = _dilate(_erode(mask, 1), 1) & mask                          # strips (the ground along a wall) are not a slab
    lab = _mask_label(mask)
    if lab.max() < 0:
        return {"pieces": [], "colour": (128, 128, 128), "method": ""}
    counts = np.bincount(lab[lab >= 0])
    core = _erode(mask, 2)
    inner = np.bincount(lab[core & (lab >= 0)], minlength=len(counts))
    mask = np.isin(lab, np.nonzero((counts * TOP_CELL ** 2 >= 4.0) & (inner * TOP_CELL ** 2 >= 2.0))[0])
    ii, jj = np.nonzero(mask)
    if len(ii) and mask.sum() >= 0.9 * (np.ptp(ii) + 1) * (np.ptp(jj) + 1):      # nearly a rectangle: one piece
        mask[ii.min():ii.max() + 1, jj.min():jj.max() + 1] = True
    pieces = []
    for i0, j0, i1, j1 in _rects(mask):
        x0, y0 = origin + np.array([i0, j0]) * TOP_CELL
        x1, y1 = origin + np.array([i1, j1]) * TOP_CELL
        verts, faces = _box([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0 - SLAB_M, z0)
        pieces.append({"vertices": verts, "faces": faces})
    colour = np.median(col[floor], axis=0) if floor.any() else (150, 150, 145)
    return {"pieces": pieces, "colour": colour,
            "method": f"Floor area found in the scan at {z0:.2f} m; slab {SLAB_M * 1000:.0f} mm thick (assumed)"}


def _roofs(p, col, z0, top):
    """Roof planes fitted to the highest points over the building (one per slope), or a flat ceiling."""
    raw = top["raw"]
    ok = np.isfinite(raw)
    ii, jj = np.nonzero(ok)
    if len(ii) < 20:
        return []
    xy = top["origin"] + (np.column_stack([ii, jj]) + 0.5) * top["cell"]
    zz = raw[ii, jj]
    rng = np.random.default_rng(11)
    left = np.ones(len(zz), bool)
    planes = []
    for _ in range(4):
        cand = np.nonzero(left)[0]
        if len(cand) < max(20, 0.1 * len(zz)):
            break
        best, best_in = None, None
        for _ in range(300):
            s = cand[rng.choice(len(cand), 3, replace=False)]
            A = np.c_[xy[s], np.ones(3)]
            try:
                coef = np.linalg.solve(A, zz[s])
            except np.linalg.LinAlgError:
                continue
            if math.hypot(coef[0], coef[1]) > 1.2:          # steeper than 50 degrees: a wall, not a roof
                continue
            res = np.abs(xy[cand] @ coef[:2] + coef[2] - zz[cand])
            inl = cand[res < 0.12]
            if best_in is None or len(inl) > len(best_in):
                best, best_in = coef, inl
        if best is None or len(best_in) < 0.12 * len(zz):
            break
        A = np.c_[xy[best_in], np.ones(len(best_in))]
        coef = np.linalg.lstsq(A, zz[best_in], rcond=None)[0]
        planes.append((coef, best_in))
        left[best_in] = False
    out = []
    if not planes:
        return out
    # every cell under the roof (with high points, or between cells that have them) goes to the plane closest to
    # its highest points; cells hidden from the scan take their neighbours' plane
    roofed = _fill_holes(_erode(_dilate(ok, 2), 2))
    gi, gj = np.nonzero(roofed)
    gxy = top["origin"] + (np.column_stack([gi, gj]) + 0.5) * top["cell"]
    pred = np.stack([gxy @ c[:2] + c[2] for c, _ in planes], axis=1)
    has = np.isfinite(raw[gi, gj])
    choice = np.where(has, np.abs(pred - np.where(has, raw[gi, gj], 0)[:, None]).argmin(axis=1), -1)
    owner = np.full(raw.shape, -1, np.int64)
    owner[gi, gj] = choice
    for _ in range(40):
        empty = roofed & (owner < 0)
        if not empty.any():
            break
        grown = owner.copy()
        for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            shifted = np.roll(np.roll(owner, di, axis=0), dj, axis=1)
            grown = np.where((grown < 0) & (shifted >= 0), shifted, grown)
        owner = np.where(empty, grown, owner)
    for n, (coef, inl) in enumerate(planes, 1):
        mask = owner == n - 1
        lab = _mask_label(mask)
        if lab.max() < 0:
            continue
        counts = np.bincount(lab[lab >= 0])
        mask = np.isin(lab, np.nonzero(counts >= max(4, 0.05 * counts.max()))[0])
        top.setdefault("planes", []).append((coef, mask))
        slope = math.degrees(math.atan(math.hypot(coef[0], coef[1])))
        verts, faces = [], []
        for i0, j0, i1, j1 in _rects(mask):
            x0, y0 = top["origin"] + np.array([i0, j0]) * top["cell"]
            x1, y1 = top["origin"] + np.array([i1, j1]) * top["cell"]
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            zt = [float(coef[0] * x + coef[1] * y + coef[2]) for x, y in corners]
            v, f = _box(corners, [t - ROOF_M for t in zt], zt)
            faces += [[a + len(verts) for a in face] for face in f]
            verts += v
        near = (p[:, 2] > z0 + 1.8) & (np.abs(p[:, :2] @ coef[:2] + coef[2] - p[:, 2]) < 0.1)
        colour = np.median(col[near], axis=0) if near.any() else (170, 174, 178)
        out.append({"name": f"Roof plane {n} ({slope:.0f} degree slope)", "vertices": verts, "faces": faces,
                    "colour": colour,
                    "method": f"Plane fitted to the highest scan points over the building ({len(inl)} cells of "
                              f"0.5 m; slope {slope:.1f} degrees); {ROOF_M * 1000:.0f} mm build-up assumed"})
    return out


def _beams(p, col, z0, top, used):
    """Long straight members under the roof (rafters, purlins, runway beams) along the building's axes."""
    roof = _top_at(top, p[:, :2])
    height = roof - z0
    lo = z0 + np.maximum(2.3, 0.5 * height)
    over = (p[:, 2] > lo) & (p[:, 2] < roof - 0.1) & ~used
    idx_over = np.nonzero(over)[0]
    beam_points = np.zeros(len(p), bool)
    beams = []
    if len(idx_over) < 200:
        return {"beam_points": beam_points}, beams
    q = p[idx_over]
    taken = np.zeros(len(q), bool)
    rng = np.random.default_rng(5)
    for axis in (0, 1):
        across = q[:, 1 - axis]
        cells = np.floor((across - across.min()) / PLAN_CELL).astype(np.int64)
        counts = np.bincount(cells[~taken], minlength=cells.max() + 1)
        smooth = np.convolve(counts, np.ones(3), "same")
        for c in np.argsort(-smooth)[:400]:
            if smooth[c] < 60:
                break
            band = np.nonzero((np.abs(cells - c) <= 2) & ~taken)[0]
            if len(band) < 60:
                continue
            s, z = q[band, axis], q[band, 2]
            free = np.ones(len(band), bool)
            for _ in range(6):
                cand = np.nonzero(free)[0]
                if len(cand) < 40:
                    break
                best = None
                for _ in range(60):
                    a, b = cand[rng.choice(len(cand), 2, replace=False)]
                    if abs(s[a] - s[b]) < 0.5:
                        continue
                    k = (z[b] - z[a]) / (s[b] - s[a])
                    if abs(k) > 1.0:
                        continue
                    res = np.abs(z[cand] - (z[a] + k * (s[cand] - s[a])))
                    inl = cand[res < 0.12]
                    if best is None or len(inl) > len(best[1]):
                        best = ((z[a] - k * s[a], k), inl)
                if best is None or len(best[1]) < 40:
                    break
                (c0, k), inl = best
                inl = inl[np.argsort(s[inl])]
                gaps = np.nonzero(np.diff(s[inl]) > 0.8)[0]
                for run in np.split(inl, gaps + 1):
                    if len(run) < 25 or s[run[-1]] - s[run[0]] < 1.5:
                        continue
                    s0, s1 = float(s[run[0]]), float(s[run[-1]])
                    # a member stands alone across its length; points beside it at its height mean a wider
                    # surface (a crane girder's deck, a platform): that is an object, not a beam
                    mid = float(np.median(q[band[run], 1 - axis]))
                    zline = c0 + k * q[:, axis]
                    beside = ((np.abs(q[:, 1 - axis] - mid) > 0.3) & (np.abs(q[:, 1 - axis] - mid) < 0.7)
                              & (q[:, axis] > s0) & (q[:, axis] < s1) & (np.abs(q[:, 2] - zline) < 0.15))
                    if beside.sum() > 0.4 * len(run):
                        continue
                    zr = z[run] - (c0 + k * s[run])
                    depth = float(np.clip(np.percentile(zr, 95) - np.percentile(zr, 5), 0.1, 0.8))
                    acr = q[band[run], 1 - axis]
                    width = float(np.clip(np.percentile(acr, 95) - np.percentile(acr, 5), 0.06, 0.6))
                    a_mid = float(np.median(acr))
                    zc = float(np.median(zr))
                    za, zb = c0 + k * s0 + zc, c0 + k * s1 + zc
                    corners = [_xyz(axis, s0, a_mid - width / 2, 0)[:2], _xyz(axis, s1, a_mid - width / 2, 0)[:2],
                               _xyz(axis, s1, a_mid + width / 2, 0)[:2], _xyz(axis, s0, a_mid + width / 2, 0)[:2]]
                    if axis == 1:
                        corners = corners[::-1]
                    zs = [za, zb, zb, za]
                    verts, _ = _box(corners, [t - depth / 2 for t in zs], [t + depth / 2 for t in zs])
                    taken[band[run]] = True
                    beam_points[idx_over[band[run]]] = True
                    slope = math.degrees(math.atan(abs(k)))
                    beams.append({"name": f"Beam {len(beams) + 1} ({s1 - s0:.1f} m)", "vertices": verts,
                                  "colour": np.median(col[idx_over[band[run]]], axis=0),
                                  "method": f"Straight member found under the roof ({s1 - s0:.1f} m long, "
                                            f"{slope:.0f} degree slope); section {width * 1000:.0f} x "
                                            f"{depth * 1000:.0f} mm from the scanned faces"})
                free[inl] = False
    # members in any direction (roof bracing, purlins under the sheet, jib arms) from the overhead points left
    left = np.nonzero((p[:, 2] > lo) & (p[:, 2] < roof - 0.06) & ~used & ~beam_points)[0]
    found, taken_pts = _members3d(p[left], col[left])
    for m in found:
        beams.append({"name": f"Member {len(beams) + 1} ({m['length']:.1f} m)", "vertices": m["vertices"],
                      "colour": m["colour"], "component": "member / bracing (from the scan)",
                      "method": f"Straight member found under the roof in any direction ({m['length']:.1f} m long, "
                                f"{m['slope']:.0f} degree slope); section {m['w'] * 1000:.0f} x {m['h'] * 1000:.0f} mm "
                                "from the scanned faces"})
    beam_points[left[taken_pts]] = True
    return {"beam_points": beam_points}, beams


def _members3d(q: np.ndarray, qc: np.ndarray, min_len: float = 1.5) -> tuple[list[dict[str, Any]], np.ndarray]:
    """Straight members in any direction through points (5 cm voxels): lines found by sampling pairs of nearby
    voxels, kept when a long run of voxels follows the line closely and little lies round it. Returns the
    members (oriented boxes) and which of the points they take."""
    taken = np.zeros(len(q), bool)
    if len(q) < 60:
        return [], taken
    v = 0.05
    keys = np.floor(q / v).astype(np.int64)
    keys -= keys.min(axis=0)
    span = keys.max(axis=0) + 1
    flat = (keys[:, 0] * span[1] + keys[:, 1]) * span[2] + keys[:, 2]
    uk, inv = np.unique(flat, return_inverse=True)
    inv = inv.reshape(-1)
    cnt = np.bincount(inv).astype(float)
    c = np.stack([np.bincount(inv, weights=q[:, k]) / cnt for k in range(3)], axis=1)
    colours = np.stack([np.bincount(inv, weights=qc[:, k].astype(float)) / cnt for k in range(3)], axis=1)
    left = np.ones(len(c), bool)
    rng = np.random.default_rng(9)
    out = []
    fails, tries = 0, 0
    while fails < 200 and tries < 8000 and left.sum() >= 30 and len(out) < 400:
        tries += 1
        cand = np.nonzero(left)[0]
        a = cand[rng.integers(len(cand))]
        near = cand[(np.abs(c[cand] - c[a]) < 3.0).all(axis=1)]
        # the direction: the voxels round ``a`` must line up (a member), not spread in a plane (a sheet)
        local = near[np.linalg.norm(c[near] - c[a], axis=1) < 0.35]
        if len(local) < 8:
            fails += 1
            continue
        lc = c[local] - c[local].mean(axis=0)
        ev, evec = np.linalg.eigh(lc.T @ lc)
        if ev[2] < 6.0 * max(ev[1], 1e-9):
            fails += 1
            continue
        d = evec[:, 2]
        rel = c[near] - c[a]
        tt = rel @ d
        perp = np.linalg.norm(rel - tt[:, None] * d, axis=1)
        inl = near[perp < 0.06]
        if len(inl) < 20:
            fails += 1
            continue
        m0 = c[inl].mean(axis=0)
        d = np.linalg.svd(c[inl] - m0, full_matrices=False)[2][0]
        rel = c[cand] - m0
        tt = rel @ d
        perp = np.linalg.norm(rel - tt[:, None] * d, axis=1)
        on = perp < 0.07
        inl, ti = cand[on], tt[on]
        order = np.argsort(ti)
        inl, ti = inl[order], ti[order]
        best = None
        for run in np.split(np.arange(len(inl)), np.nonzero(np.diff(ti) > 0.35)[0] + 1):
            if len(run) < 2:
                continue
            length = ti[run[-1]] - ti[run[0]]
            if length >= min_len and len(run) >= 8 * length and (best is None or length > best[1]):
                best = (run, length)
        if best is None:
            fails += 1
            continue
        run, length = best
        t0, t1 = ti[run[0]], ti[run[-1]]
        around = int(((perp > 0.25) & (perp < 0.6) & (tt > t0) & (tt < t1)).sum())
        if around > len(run):
            fails += 1
            continue
        mem = inl[run]
        e1 = np.cross(d, [0.0, 0.0, 1.0])
        e1 = e1 / np.linalg.norm(e1) if np.linalg.norm(e1) > 1e-6 else np.array([1.0, 0.0, 0.0])
        e2 = np.cross(e1, d)
        rel_m = c[mem] - m0
        pp = rel_m - (rel_m @ d)[:, None] * d
        a1, a2 = pp @ e1, pp @ e2
        w = float(np.clip(np.percentile(a1, 95) - np.percentile(a1, 5) + 0.03, 0.05, 0.4))
        h = float(np.clip(np.percentile(a2, 95) - np.percentile(a2, 5) + 0.03, 0.05, 0.5))
        off = e1 * float(np.mean(a1)) + e2 * float(np.mean(a2))
        p0, p1 = m0 + d * t0 + off, m0 + d * t1 + off
        corners = []
        for z_side in (-1, 1):
            for p_end, s1_ in ((p0, -1), (p1, -1), (p1, 1), (p0, 1)):
                corners.append(p_end + e1 * s1_ * w / 2 + e2 * z_side * h / 2)
        bottom = np.array(corners[:4])
        area = sum(bottom[i, 0] * bottom[(i + 1) % 4, 1] - bottom[(i + 1) % 4, 0] * bottom[i, 1] for i in range(4))
        if area < 0:
            corners = corners[:4][::-1] + corners[4:][::-1]
        out.append({"vertices": [list(map(float, x)) for x in corners], "length": float(length),
                    "slope": float(np.degrees(np.arcsin(min(1.0, abs(d[2]))))), "w": w, "h": h,
                    "colour": np.median(colours[mem], axis=0)})
        left[mem] = False
        fails = 0
    used_v = ~left
    taken = used_v[inv]
    return out, taken


# ---------------------------------------------------------------------------------------------------------------
# Objects: blocks in the scan's colours
# ---------------------------------------------------------------------------------------------------------------

DIRS = [(0, 1), (0, -1), (1, 1), (1, -1), (2, 1), (2, -1)]


def _objects(p, col, z0, top, used, footprint, fp_origin):
    """Everything else standing in the building: groups of touching points (10 cm grid), each rebuilt as a proper
    shape from the surfaces its points lie on (tops and shelves as slabs, sides and screens as panels, legs and
    frames as bars, the rest smooth), in the colours of its points, and named by its shape."""
    roof = _top_at(top, p[:, :2])
    # the roof's own build-up (sheeting, purlins, bracing just under it) belongs to the roof, not to the objects
    roof_zone = np.minimum(0.6, 0.15 * np.maximum(roof - z0, 0.0))
    sel = (p[:, 2] > z0 + 0.04) & (p[:, 2] < roof - roof_zone) & ~used
    q, c = p[sel], col[sel]
    if len(q) < 100:
        return []
    v = OBJECT_VOXEL
    origin = q.min(axis=0) - v * 2
    ijk = np.floor((q - origin) / v).astype(np.int64)
    span = ijk.max(axis=0) + 3
    keys = _grid_keys(ijk, span)
    uniq_all, inv, counts = np.unique(keys, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    solid = counts >= 2
    rgb_all = np.zeros((len(uniq_all), 3))
    for k in range(3):
        rgb_all[:, k] = np.bincount(inv, weights=c[:, k].astype(float), minlength=len(uniq_all)) / counts
    uniq, rgb = uniq_all[solid], rgb_all[solid]
    # parts of one thing the scan saw apart (the members of a frame, a bench's legs and top) are joined: the
    # blocks are grouped on a 20 cm grid
    vi_all = np.column_stack([uniq // (span[1] * span[2]), (uniq // span[2]) % span[1], uniq % span[2]])
    coarse = vi_all // 2 + 1
    cspan = coarse.max(axis=0) + 2 if len(coarse) else np.array([3, 3, 3])
    cu, cinv = np.unique(_grid_keys(coarse, cspan), return_inverse=True)
    lab = _label_sparse(cu, _offsets(cspan, 3, full=True))[cinv.reshape(-1)] if len(cu) else np.zeros(0, np.int64)
    vox_lab = np.full(len(uniq_all), -1, np.int64)
    vox_lab[np.nonzero(solid)[0]] = lab
    plab = vox_lab[inv]
    porder = np.argsort(plab, kind="stable")
    nlab = lab.max() + 1 if len(lab) else 0
    pbounds = np.searchsorted(plab[porder], np.arange(nlab + 1))
    out = []
    named: dict[str, int] = {}
    order = np.argsort(lab, kind="stable")
    bounds = np.searchsorted(lab[order], np.arange(nlab + 1))
    for g in range(nlab):
        members = order[bounds[g]:bounds[g + 1]]
        if len(members) < 12:
            continue
        k = uniq[members]
        vi = np.column_stack([k // (span[1] * span[2]), (k // span[2]) % span[1], k % span[2]])
        ext = (vi.max(axis=0) - vi.min(axis=0) + 1) * v
        if ext.max() < 0.25:
            continue
        size = sorted(ext[:2].tolist())
        cm = rgb[members]
        green = float(np.mean((cm[:, 1] > cm[:, 0] + 20) & (cm[:, 1] > cm[:, 2] + 15)))
        name_kind = "plant / hedge" if green >= 0.5 else _object_kind(vi, v, origin, z0)
        idx = porder[pbounds[g]:pbounds[g + 1]]
        mesh = scan_shapes.object_shape(q[idx], c[idx], name_kind)
        if mesh is None:
            continue
        named[name_kind] = named.get(name_kind, 0) + 1
        out.append({"name": f"{name_kind[0].upper() + name_kind[1:]} {named[name_kind]} "
                            f"({size[1]:.1f} x {size[0]:.1f} x {ext[2]:.1f} m)",
                    "component": name_kind, "vertices": mesh["vertices"], "faces": mesh["faces"],
                    "parts": mesh["parts"], "colour": mesh["colour"],
                    "method": f"Rebuilt from {len(idx)} scan points as {mesh['how']}, in the colours of its points; "
                              "named by its shape"})
    return out


def _object_kind(vi: np.ndarray, v: float, origin: np.ndarray, z0: float) -> str:
    """What an object in a building probably is, from its blocks' size and shape (a name to check, not a fact)."""
    xyz = origin + (vi + 0.5) * v
    shape = _plan_shape(xyz, v)
    L, W = shape["L"], shape["W"]
    zmin, zmax = float(xyz[:, 2].min() - v / 2), float(xyz[:, 2].max() + v / 2)
    H, bottom = zmax - zmin, zmin - z0
    fill = len(vi) / max(1.0, (L / v) * (W / v) * (H / v))
    if bottom >= 2.3:
        if L >= 5.0 and W >= 0.8:
            return "overhead crane / runway structure"
        if L >= 2.0 and W <= 0.6 and H <= 0.8:
            return "pipe / duct / cable tray"
        return "overhead item (light, hoist, duct)"
    if H <= 0.15 and L >= 1.0:
        return "hose / cable"
    if W <= 0.25 and L >= 0.8 and H >= 1.2:
        return "screen / panel"
    plan = np.unique(vi[:, 0] * (int(vi[:, 1].max()) + 2) + vi[:, 1])
    zs = vi[:, 2] - vi[:, 2].min()
    per_level = np.array([len(np.unique((vi[zs == k, 0] * (int(vi[:, 1].max()) + 2) + vi[zs == k, 1])))
                          for k in range(int(zs.max()) + 1)])
    levels = int(np.sum(per_level >= 0.35 * len(plan)))
    top = zs >= zs.max() - 1
    top_cover = len(np.unique(vi[top, 0] * (int(vi[:, 1].max()) + 2) + vi[top, 1])) / max(1, len(plan))
    if H >= 1.5 and L >= 1.0 and levels >= 3 and fill < 0.35:
        return "rack / shelving"
    if 0.55 <= H <= 1.3 and top_cover >= 0.5 and L >= 0.6:
        return "workbench / table"
    if L <= 0.6 and W <= 0.6 and H >= 0.8:
        return "cylinder / gas bottle / post"
    if 2.0 <= L <= 4.5 and 0.9 <= W <= 2.2 and 1.8 <= H <= 3.2:
        return "large machine or vehicle (forklift, press...)"
    if L >= 2.5 and W >= 2.0 and H >= 2.0:
        return "booth / enclosure / large machine"
    if H >= 2.5 and L < 1.5:
        return "tall equipment"
    if L > 4.0:
        return "long fixture / large equipment"
    if L * W * H < 0.15:
        return "small item (box, bin, tool)"
    return "machine / equipment"


def _palette(rgb: np.ndarray, most: int = 4) -> tuple[np.ndarray, np.ndarray]:
    """A few colours for an object's blocks (k-means), and each block's colour number."""
    k = min(most, len(rgb))
    rng = np.random.default_rng(1)
    centres = rgb[rng.choice(len(rgb), k, replace=False)].astype(float)
    for _ in range(8):
        d = ((rgb[:, None, :] - centres[None]) ** 2).sum(axis=2)
        lab = d.argmin(axis=1)
        for j in range(k):
            if (lab == j).any():
                centres[j] = rgb[lab == j].mean(axis=0)
    d = ((rgb[:, None, :] - centres[None]) ** 2).sum(axis=2)
    lab = d.argmin(axis=1)
    # colours closer than ~30 (of 255) are one colour
    for a in range(k):
        for b in range(a + 1, k):
            if np.linalg.norm(centres[a] - centres[b]) < 30:
                lab[lab == b] = a
    return centres, lab


def _block_mesh(vi: np.ndarray, rgb: np.ndarray, origin: np.ndarray, v: float) -> dict[str, Any]:
    """The outer faces of a group of blocks, merged into rectangles per colour (greedy meshing)."""
    centres, colour_of = _palette(rgb)
    lo = vi.min(axis=0) - 1
    g = vi - lo
    shape = g.max(axis=0) + 2
    occ = np.full(shape, -1, np.int64)
    occ[g[:, 0], g[:, 1], g[:, 2]] = colour_of
    verts: list[list[float]] = []
    faces_by_colour: dict[int, list[list[int]]] = {}
    for axis, sign in DIRS:
        nb = np.roll(occ, -sign, axis=axis)
        exposed = (occ >= 0) & (nb < 0)
        if not exposed.any():
            continue
        # for each layer along `axis`, merge the exposed faces of one colour into rectangles
        layers = np.nonzero(exposed.any(axis=tuple(a for a in range(3) if a != axis)))[0]
        u_ax, w_ax = [a for a in range(3) if a != axis]
        for layer in layers:
            sl = [slice(None)] * 3
            sl[axis] = layer
            ex = exposed[tuple(sl)]
            cl = occ[tuple(sl)]
            for colour in np.unique(cl[ex]):
                mask = ex & (cl == colour)
                for i0, j0, i1, j1 in _rects(mask):
                    plane = layer + (1 if sign > 0 else 0)
                    quad = []
                    for a, b in ((i0, j0), (i1, j0), (i1, j1), (i0, j1)):
                        pt = [0.0, 0.0, 0.0]
                        pt[axis] = plane
                        pt[u_ax] = a
                        pt[w_ax] = b
                        quad.append([(pt[d] + lo[d]) * v + origin[d] for d in range(3)])
                    base = len(verts)
                    verts += quad
                    flip = (sign > 0) == ((u_ax, w_ax) in ((0, 1), (1, 2), (2, 0)))
                    tri = [[base, base + 1, base + 2], [base, base + 2, base + 3]] if flip else \
                        [[base, base + 2, base + 1], [base, base + 3, base + 2]]
                    faces_by_colour.setdefault(int(colour), []).extend(tri)
    weights = np.bincount(colour_of, minlength=len(centres))
    parts = [{"color": _hex(centres[cid]), "opacity": 1.0, "faces": f} for cid, f in sorted(faces_by_colour.items())]
    faces = [f for part in parts for f in part["faces"]]
    return {"vertices": verts, "faces": faces, "parts": parts if len(parts) > 1 else None,
            "colour": _hex(centres[int(np.argmax(weights))])}


# ---------------------------------------------------------------------------------------------------------------
# Doors and windows a wall shows in another colour
# ---------------------------------------------------------------------------------------------------------------

def _panels(s: np.ndarray, z: np.ndarray, rgb: np.ndarray, s0: float, z_floor: float) -> list[dict[str, Any]]:
    """Rectangles of a wall face (points at ``s`` along it, height ``z``) in a colour clearly unlike the wall's:
    doors and roller doors (from the floor), windows (dark glass, frames) higher up."""
    v = 0.1
    si = np.floor((s - s0) / v).astype(np.int64)
    zi = np.floor((z - z_floor) / v).astype(np.int64)
    ok = (si >= 0) & (zi >= 0) & (zi < 200)
    if ok.sum() < 200:
        return []
    si, zi, c = si[ok], zi[ok], rgb[ok].astype(float)
    shape = (int(si.max()) + 3, int(zi.max()) + 3)
    flat = si * shape[1] + zi
    uk, inv, cnt = np.unique(flat, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    mean = np.stack([np.bincount(inv, weights=c[:, k]) / cnt for k in range(3)], axis=1)
    if len(uk) < 100:
        return []
    dominant = np.median(mean, axis=0)
    dist = np.linalg.norm(mean - dominant, axis=1)
    grid = np.zeros(shape, bool)
    distinct = uk[dist > 60]
    grid[distinct // shape[1], distinct % shape[1]] = True
    colour_grid = np.zeros(shape + (3,))
    colour_grid[uk // shape[1], uk % shape[1]] = mean
    grid = _erode(_dilate(grid, 1), 1)
    lab = _mask_label(grid, full=False)
    out = []
    for c_ in range(lab.max() + 1):
        cells = np.argwhere(lab == c_)
        if len(cells) < 30:
            continue
        a0, b0 = cells.min(axis=0)
        a1, b1 = cells.max(axis=0) + 1
        w, h = (a1 - a0) * v, (b1 - b0) * v
        if w < 0.6 or h < 0.6 or len(cells) < 0.55 * (a1 - a0) * (b1 - b0):
            continue
        bottom = b0 * v
        if bottom <= 0.35 and h >= 1.5 and w >= 0.7:
            kind, comp = "door", ("roller door / loading door" if w >= 2.4 else "door")
        elif bottom > 0.35 and h >= 0.5 and w <= 6.0:
            kind, comp = "window", "window"
        else:
            continue
        colour = colour_grid[cells[:, 0], cells[:, 1]].mean(axis=0)
        if kind == "window" and np.ptp(colour) > 80 and colour @ np.array([0.3, 0.59, 0.11]) > 90:
            kind, comp = "panel", "sign / coloured panel"
        out.append({"s0": s0 + a0 * v, "s1": s0 + a1 * v, "z0": z_floor + b0 * v, "z1": z_floor + b1 * v,
                    "w": w, "h": h, "kind": kind, "component": f"{comp} (from the scan's colours)", "colour": colour})
    return out


# ---------------------------------------------------------------------------------------------------------------
# The site: ground surface, markings, facades, vehicles, trees, everything outside the buildings
# ---------------------------------------------------------------------------------------------------------------

def _model_site(ctx: _Ctx, sp: np.ndarray, scol: np.ndarray, gmodel: dict[str, Any], bunion: np.ndarray,
                fp_origin: np.ndarray) -> None:
    say = ctx.say
    frame = Frame(0.0, np.zeros(2), ctx.shift)
    z_site = float(np.median(_ground_at(gmodel, sp[:, :2])))
    storey = ctx.storey("Site", "site", z_site)
    say("Model: site: the ground surface and the markings on it", 0.86)
    terr = _terrain(sp, scol, bunion, fp_origin)
    if terr["mesh"]:
        m = terr["mesh"]
        ctx.element("terrain", "Ground surface (terrain)", m["vertices"], m["faces"], m["colour"], frame=frame,
                    component="terrain (from the scan)", lod=200, storey=storey, parts=m["parts"],
                    method=f"The ground the scan sees round the buildings, in {terr['cell']:.1f} m cells (under "
                           "vehicles and other things filled from round them), in the ground's own colours")
        ctx.totals["terrain"] += 1
    if terr["markings"]:
        m = terr["markings"]
        ctx.element("terrain", "Painted lines and markings", m["vertices"], m["faces"], m["colour"], frame=frame,
                    component="ground markings (from the scan's colours)", lod=300, storey=storey, parts=m["parts"],
                    method="Parts of the ground in a clearly lighter or yellow colour (painted bays, lines, hatching), "
                           "10 cm cells")
    say("Segment and model: site: facades, fences, vehicles, trees and other objects", 0.9)
    for o in _site_objects(sp, scol, terr):
        if o["etype"] == "wall":
            ctx.element("wall", o["name"], o["vertices"], o["faces"], _hex(o["colour"]), frame=frame,
                        component=o["component"], lod=300, storey=storey, method=o["method"])
            for pn in o.get("panels", []):
                _panel_element(ctx, pn, frame, storey, o["name"].split(" (")[0])
            ctx.totals["site_walls"] += 1
            continue
        ctx.element(o["etype"], o["name"], o["vertices"], o["faces"], o["colour"], frame=frame,
                    component=o["component"], lod=400, storey=storey, parts=o["parts"], method=o["method"],
                    extra={"furniture": {"room": None, "room_type": o["component"], "modelled": True}}
                    if o["etype"] == "furniture" else None)
        key = {"vehicle": "vehicles", "vegetation": "trees"}.get(o["etype"], "site_objects")
        ctx.totals[key] += 1


def _terrain(sp: np.ndarray, scol: np.ndarray, bunion: np.ndarray, fp_origin: np.ndarray) -> dict[str, Any]:
    """The ground surface: per plan cell, the height and colour of its ground points (the lowest points, where the
    lowest is the ground and not the top of something); cells under vehicles and other things, and small gaps,
    filled from round them (not inside the buildings)."""
    n1 = len(np.unique(np.floor(sp[:, :2]).astype(np.int64) @ np.array([1, 1_000_003])))
    cell = 0.5 if 4 * n1 <= 150_000 else (1.0 if n1 <= 150_000 else 2.0)
    origin = np.floor(sp[:, :2].min(axis=0) / cell) * cell - cell * 4
    ij = np.floor((sp[:, :2] - origin) / cell).astype(np.int64)
    shape = tuple(ij.max(axis=0) + 5)
    flat = ij[:, 0] * shape[1] + ij[:, 1]
    cmin = _low_level(flat, sp[:, 2], shape)
    g = _opening(cmin, max(1, int(round(3.5 / cell))))
    zc, zg = cmin.reshape(-1)[flat], g.reshape(-1)[flat]
    is_ground = (sp[:, 2] - zc < 0.12) & (sp[:, 2] - zc > -0.1) & (zc - zg < 0.25)
    n = np.bincount(flat[is_ground], minlength=shape[0] * shape[1]).astype(float)
    h = np.bincount(flat[is_ground], weights=sp[is_ground, 2], minlength=len(n))
    cg = [np.bincount(flat[is_ground], weights=scol[is_ground, k].astype(float), minlength=len(n)) for k in range(3)]
    valid = n >= 2
    hz = np.where(valid, h / np.maximum(n, 1), np.nan).reshape(shape)
    rgb = np.stack([np.where(valid, c_ / np.maximum(n, 1), np.nan).reshape(shape) for c_ in cg], axis=2)
    gi, gj = np.indices(shape)
    centres = origin + (np.column_stack([gi.reshape(-1), gj.reshape(-1)]) + 0.5) * cell
    in_bld = _in_mask(centres, bunion, fp_origin, TOP_CELL).reshape(shape)
    hz[in_bld] = np.nan
    reach = int(math.ceil(3.0 / cell))
    allowed = _dilate(~np.isnan(hz), reach) & ~in_bld
    hz = _fill_grid(hz, reach + 2, allowed)
    for k in range(3):
        ch = rgb[:, :, k]
        ch[in_bld] = np.nan
        rgb[:, :, k] = _fill_grid(ch, reach + 2, allowed)
    tmask = ~np.isnan(hz) & ~np.isnan(rgb[:, :, 0])
    # small specks of ground (between parked cars, behind a fence) are kept; single cells are not
    lab = _mask_label(tmask)
    if lab.max() >= 0:
        counts = np.bincount(lab[lab >= 0])
        tmask = np.isin(lab, np.nonzero(counts >= 4)[0])
    out = {"cell": cell, "origin": origin, "h": np.where(tmask, hz, np.nan), "g": g, "mesh": None,
           "markings": None, "is_ground": is_ground}
    if tmask.sum() < 4:
        return out
    # the mesh: one vertex per cell corner (the mean of the cells round it), two triangles per cell
    hp = np.pad(np.where(tmask, hz, np.nan), 1, constant_values=np.nan)
    stack = np.stack([hp[:-1, :-1], hp[1:, :-1], hp[:-1, 1:], hp[1:, 1:]], axis=0)
    have = ~np.isnan(stack)
    corner = np.where(have.any(axis=0), np.nansum(np.where(have, stack, 0), axis=0) / np.maximum(have.sum(axis=0), 1),
                      np.nan)                                       # (shape + 1): corner (i, j) of cell (i, j)
    used = ~np.isnan(corner)
    vid = np.full(corner.shape, -1, np.int64)
    vid[used] = np.arange(int(used.sum()))
    ci, cj = np.nonzero(used)
    verts = np.column_stack([origin[0] + ci * cell, origin[1] + cj * cell, corner[used]])
    ti, tj = np.nonzero(tmask)
    a, b, c_, d = vid[ti, tj], vid[ti + 1, tj], vid[ti + 1, tj + 1], vid[ti, tj + 1]
    centres_rgb = rgb[ti, tj]
    palette, which = _palette(centres_rgb, most=6)
    parts = []
    all_faces = []
    for k in np.unique(which):
        sel = which == k
        f = np.concatenate([np.column_stack([a[sel], b[sel], c_[sel]]), np.column_stack([a[sel], c_[sel], d[sel]])])
        parts.append({"color": _hex(palette[k]), "opacity": 1.0, "faces": f.tolist()})
        all_faces.append(f)
    weights = np.bincount(which, minlength=len(palette))
    out["mesh"] = {"vertices": verts.tolist(), "faces": np.concatenate(all_faces).tolist(),
                   "parts": parts if len(parts) > 1 else None, "colour": _hex(palette[int(np.argmax(weights))])}
    out["markings"] = _markings(sp[is_ground], scol[is_ground], out)
    return out


def _low_level(flat: np.ndarray, z: np.ndarray, shape: tuple) -> np.ndarray:
    """Per cell, a low height that stray points below the ground do not set: the 10th percentile of its points
    (+inf where a cell has none)."""
    out = np.full(shape[0] * shape[1], np.inf)
    order = np.lexsort((z, flat))
    fs = flat[order]
    uk, start, cnt = np.unique(fs, return_index=True, return_counts=True)
    pick = start + np.floor(0.1 * (cnt - 1)).astype(np.int64)
    out[uk] = z[order][pick]
    return out.reshape(shape)


def _terrain_at(terr: dict[str, Any], xy: np.ndarray) -> np.ndarray:
    """The ground height under each point: the terrain where it is modelled, else the ground model."""
    ij = np.floor((xy - terr["origin"]) / terr["cell"]).astype(np.int64)
    ij[:, 0] = np.clip(ij[:, 0], 0, terr["h"].shape[0] - 1)
    ij[:, 1] = np.clip(ij[:, 1], 0, terr["h"].shape[1] - 1)
    z = terr["h"][ij[:, 0], ij[:, 1]]
    g = terr["g"][ij[:, 0], ij[:, 1]]
    z = np.where(np.isnan(z), np.where(np.isfinite(g), g, np.nan), z)
    if np.isnan(z).any():
        fill = np.nanmedian(z) if np.isfinite(z).any() else 0.0
        z = np.where(np.isnan(z), fill, z)
    return z


def _markings(gp: np.ndarray, gcol: np.ndarray, terr: dict[str, Any]) -> dict[str, Any] | None:
    """Painted lines on the ground: ground points clearly lighter than the ground round them, or yellow / red on a
    grey ground, gathered in 10 cm cells and merged into rectangles per colour."""
    if len(gp) < 500:
        return None
    cell = terr["cell"]
    ij = np.floor((gp[:, :2] - terr["origin"]) / cell).astype(np.int64)
    ij[:, 0] = np.clip(ij[:, 0], 0, terr["h"].shape[0] - 1)
    ij[:, 1] = np.clip(ij[:, 1], 0, terr["h"].shape[1] - 1)
    base = np.median(gcol, axis=0).astype(float)
    c = gcol.astype(float)
    luma = c @ np.array([0.3, 0.59, 0.11])
    # the ground's own colour round each point: the median of its 0.5 m cell's points
    key = ij[:, 0] * terr["h"].shape[1] + ij[:, 1]
    order = np.argsort(key, kind="stable")
    ks = key[order]
    starts = np.r_[0, np.nonzero(np.diff(ks))[0] + 1]
    local = np.empty(len(gp))
    lum_sorted = luma[order]
    for s0, s1 in zip(starts, np.r_[starts[1:], len(ks)]):
        local[order[s0:s1]] = np.median(lum_sorted[s0:s1])
    yellow = (c[:, 0] > 140) & (c[:, 1] > 110) & (c[:, 2] < 0.65 * c[:, 1])
    red = (c[:, 0] > 130) & (c[:, 1] < 0.6 * c[:, 0]) & (c[:, 2] < 0.6 * c[:, 0])
    base_coloured = (base[0] > 140 and base[2] < 0.65 * base[1]) or (base[0] > 130 and base[1] < 0.6 * base[0])
    mk = ((luma - local > 45) & (luma > 175)) | ((yellow | red) & (not base_coloured) & (np.abs(luma - local) > 10))
    if mk.sum() < 50 or mk.mean() > 0.3:
        return None
    q, qc = gp[mk], c[mk]
    v = 0.1
    o2 = np.floor(q[:, :2].min(axis=0) / v) * v - v
    mi = np.floor((q[:, :2] - o2) / v).astype(np.int64)
    shape = tuple(mi.max(axis=0) + 2)
    if shape[0] * shape[1] > 40_000_000:
        return None
    flat = mi[:, 0] * shape[1] + mi[:, 1]
    uk, inv, cnt = np.unique(flat, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    mean = np.stack([np.bincount(inv, weights=qc[:, k]) / cnt for k in range(3)], axis=1)
    keep = cnt >= 2
    uk, mean = uk[keep], mean[keep]
    if len(uk) < 20:
        return None
    grid = np.zeros(shape, bool)
    grid[uk // shape[1], uk % shape[1]] = True
    lab = _mask_label(grid)
    counts = np.bincount(lab[lab >= 0]) if lab.max() >= 0 else np.zeros(0, int)
    big = np.isin(lab, np.nonzero(counts >= 6)[0])
    keep = big[uk // shape[1], uk % shape[1]]
    uk, mean = uk[keep], mean[keep]
    if len(uk) < 20:
        return None
    paints = np.array([[236, 236, 230], [222, 192, 34], [200, 45, 40], [45, 85, 190]], float)
    dist = np.linalg.norm(mean[:, None, :] - paints[None], axis=2)
    which = dist.argmin(axis=1)
    ok = dist[np.arange(len(mean)), which] < 95
    uk, which = uk[ok], which[ok]
    if len(uk) < 20:
        return None
    palette = paints
    verts, parts, faces_all = [], [], []
    for k in np.unique(which):
        g2 = np.zeros(shape, bool)
        sel = uk[which == k]
        g2[sel // shape[1], sel % shape[1]] = True
        faces = []
        for i0, j0, i1, j1 in _rects(g2):
            corners = np.array([[i0, j0], [i1, j0], [i1, j1], [i0, j1]], float) * v + o2
            zs = _terrain_at(terr, corners) + 0.012
            base_i = len(verts)
            verts += [[x, y, z] for (x, y), z in zip(corners.tolist(), zs.tolist())]
            faces += [[base_i, base_i + 1, base_i + 2], [base_i, base_i + 2, base_i + 3]]
        parts.append({"color": _hex(palette[k]), "opacity": 1.0, "faces": faces})
        faces_all += faces
    if not faces_all:
        return None
    weights = np.bincount(which, minlength=len(palette))
    return {"vertices": verts, "faces": faces_all, "parts": parts if len(parts) > 1 else None,
            "colour": _hex(palette[int(np.argmax(weights))])}


def _site_objects(sp: np.ndarray, scol: np.ndarray, terr: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything standing on the ground outside the buildings: groups of touching 10 cm blocks; a long, thin,
    tall and solid group is a wall or a facade (with its doors and windows by colour), the others are named by
    their shape and colour (vehicle, tree, hedge, fence, pole, kerb, bollard, bin ...)."""
    th = _terrain_at(terr, sp[:, :2])
    above = (sp[:, 2] - th > 0.1) & ~terr["is_ground"]
    q, c, qt = sp[above], scol[above], th[above]
    if len(q) < 100:
        return []
    v = SITE_VOXEL
    origin = q.min(axis=0) - v * 2
    ijk = np.floor((q - origin) / v).astype(np.int64)
    span = ijk.max(axis=0) + 3
    keys = _grid_keys(ijk, span)
    uniq, inv, counts = np.unique(keys, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    rgb = np.stack([np.bincount(inv, weights=c[:, k].astype(float), minlength=len(uniq)) / counts for k in range(3)],
                   axis=1)
    tv = np.bincount(inv, weights=qt, minlength=len(uniq)) / counts
    solid = counts >= 2
    n_all = len(uniq)
    uniq, rgb, tv = uniq[solid], rgb[solid], tv[solid]
    # plants and the rest are grouped apart (a tree over a fence is two things); parts of one thing the scan saw
    # apart are joined (a tree's canopy on a 30 cm grid, a car's body and wheels on a 20 cm grid); a trunk joins
    # the canopy over it
    vi_all = np.column_stack([uniq // (span[1] * span[2]), (uniq // span[2]) % span[1], uniq % span[2]])
    is_green = (rgb[:, 1] > rgb[:, 0] + 20) & (rgb[:, 1] > rgb[:, 2] + 15)
    lab = np.full(len(uniq), -1, np.int64)
    nxt = 0
    for mask, factor in ((is_green, 3), (~is_green, 2)):
        if not mask.any():
            continue
        coarse = vi_all[mask] // factor + 1
        cspan = coarse.max(axis=0) + 2
        cu, cinv = np.unique(_grid_keys(coarse, cspan), return_inverse=True)
        sub = _label_sparse(cu, _offsets(cspan, 3, full=True))[cinv.reshape(-1)]
        lab[mask] = sub + nxt
        nxt = int(lab.max()) + 1
    lab = _attach_trunks(lab, vi_all, is_green, v)
    lab = _merge_fragments(lab, vi_all, is_green, tv, origin, v)
    vox_lab = np.full(n_all, -1, np.int64)
    vox_lab[np.nonzero(solid)[0]] = lab
    plab = vox_lab[inv]
    porder = np.argsort(plab, kind="stable")
    pbounds = np.searchsorted(plab[porder], np.arange((lab.max() + 1 if len(lab) else 0) + 1))
    out = []
    nlab = lab.max() + 1 if len(lab) else 0
    order = np.argsort(lab, kind="stable")
    bounds = np.searchsorted(lab[order], np.arange(nlab + 1))
    names: dict[str, int] = {}
    for g in range(nlab):
        members = order[bounds[g]:bounds[g + 1]]
        if len(members) < 8:
            continue
        k = uniq[members]
        vi = np.column_stack([k // (span[1] * span[2]), (k // span[2]) % span[1], k % span[2]])
        xyz = origin + (vi + 0.5) * v
        ext = (vi.max(axis=0) - vi.min(axis=0) + 1) * v
        if ext.max() < 0.25:
            continue
        ground = float(np.median(tv[members]))
        shape = _plan_shape(xyz, v)
        H = float(xyz[:, 2].max() + v / 2 - ground)
        bottom = float(xyz[:, 2].min() - v / 2 - ground)
        col_m = rgb[members]
        green = float(np.mean((col_m[:, 1] > col_m[:, 0] + 20) & (col_m[:, 1] > col_m[:, 2] + 15)))
        L, W = shape["L"], shape["W"]
        if H <= 0.3 and np.ptp(xyz[:, 2]) <= 0.15 and not (L >= 1.5 and W <= 0.5):
            continue                                       # a patch of ground (a slope, a step), not a thing
        fill = len(np.unique(np.column_stack([np.floor(shape["s"] / v), np.floor((xyz[:, 2] - ground) / v)]), axis=0)) \
            / max(1.0, (L / v) * (H / v))
        if L >= 3.0 and W <= 0.6 and H >= 2.0 and fill >= 0.45 and green < 0.4:
            wall = _site_wall(xyz, col_m, shape, ground, sp, terr)
            if wall:
                names["wall"] = names.get("wall", 0) + 1
                wall["name"] = f"Site wall / facade {names['wall']} ({L:.1f} m long, {H:.1f} m high)"
                out.append(wall)
                continue
        etype, kind = _site_kind(L, W, H, bottom, green, fill)
        idx = porder[pbounds[g]:pbounds[g + 1]]
        mesh = scan_shapes.object_shape(q[idx], c[idx], kind)
        if mesh is None:
            continue
        names[kind] = names.get(kind, 0) + 1
        out.append({"etype": etype, "component": kind,
                    "name": f"{kind[0].upper() + kind[1:]} {names[kind]} ({L:.1f} x {W:.1f} x {H:.1f} m)",
                    "vertices": mesh["vertices"], "faces": mesh["faces"], "parts": mesh["parts"],
                    "colour": mesh["colour"],
                    "method": f"Rebuilt from {len(idx)} scan points outside the buildings as {mesh['how']}, in the "
                              "colours of its points; named by its size, shape and colour"})
    return out


def _attach_trunks(lab: np.ndarray, vi: np.ndarray, is_green: np.ndarray, v: float) -> np.ndarray:
    """A thin upright (not green) whose top reaches a plant's blocks is that plant's trunk."""
    if not is_green.any() or is_green.all():
        return lab
    green_cells = np.unique(_grid_keys(vi[is_green] // 3 + 1, vi.max(axis=0) // 3 + 3))
    span = vi.max(axis=0) // 3 + 3
    owner_of = {}
    gk = _grid_keys(vi[is_green] // 3 + 1, span)
    for key, l in zip(gk.tolist(), lab[is_green].tolist()):
        owner_of.setdefault(key, l)
    for l in np.unique(lab[~is_green]):
        sel = lab == l
        part = vi[sel]
        ext = (part.max(axis=0) - part.min(axis=0) + 1) * v
        if max(ext[0], ext[1]) > 0.8 or ext[2] < 1.0:
            continue
        top = part[part[:, 2] >= part[:, 2].max() - 2]
        tk = _grid_keys(top // 3 + 1, span)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for dk in (0, 1):
                    hit = [owner_of.get(int(k + (di * span[1] + dj) * span[2] + dk)) for k in tk]
                    hit = [h for h in hit if h is not None]
                    if hit:
                        lab[sel] = hit[0]
                        break
                else:
                    continue
                break
            else:
                continue
            break
    # renumber 0..n-1
    _, lab = np.unique(lab, return_inverse=True)
    return lab.reshape(-1)


def _merge_fragments(lab: np.ndarray, vi: np.ndarray, is_green: np.ndarray, tv: np.ndarray, origin: np.ndarray,
                     v: float) -> np.ndarray:
    """Pieces of one thing the scan saw apart: bits of a canopy join the plant they hang in; the parts of a vehicle
    seen from its two ends (nothing scanned between) join when together they have a vehicle's size."""
    n = int(lab.max()) + 1 if len(lab) else 0
    if n < 2:
        return lab
    order = np.argsort(lab, kind="stable")
    bounds = np.searchsorted(lab[order], np.arange(n + 1))
    xyz = origin + (vi + 0.5) * v
    info = []
    for g in range(n):
        mem = order[bounds[g]:bounds[g + 1]]
        lo, hi = xyz[mem].min(axis=0) - v / 2, xyz[mem].max(axis=0) + v / 2
        ground = float(np.median(tv[mem]))
        info.append({"n": len(mem), "lo": lo, "hi": hi, "green": float(is_green[mem].mean()), "ground": ground,
                     "mem": mem})
    parent = np.arange(n)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    big = [g for g in range(n) if info[g]["green"] >= 0.5 and info[g]["n"] >= 300]
    for g in range(n):
        it = info[g]
        if it["green"] < 0.5 or it["n"] >= 300 or not big:
            continue
        c = (it["lo"] + it["hi"]) / 2
        for b in big:
            bi = info[b]
            if np.all(c >= bi["lo"] - 1.5) and np.all(c <= bi["hi"] + 1.5):
                parent[find(g)] = find(b)
                break

    def vehicle_size(lo, hi, ground):
        d = sorted([hi[0] - lo[0], hi[1] - lo[1]])
        return 3.0 <= d[1] <= 7.5 and 1.3 <= d[0] <= 2.8 and 1.0 <= hi[2] - ground <= 3.4 and lo[2] - ground < 0.6

    cand = [g for g in range(n) if info[g]["green"] < 0.3 and info[g]["hi"][2] - info[g]["ground"] <= 3.4
            and info[g]["lo"][2] - info[g]["ground"] < 0.8 and max(info[g]["hi"][:2] - info[g]["lo"][:2]) <= 7.5
            and not vehicle_size(info[g]["lo"], info[g]["hi"], info[g]["ground"])]
    merged = True
    boxes = {g: (info[g]["lo"].copy(), info[g]["hi"].copy()) for g in cand}
    while merged and len(boxes) > 1:
        merged = False
        keys = list(boxes)
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                if a not in boxes or b not in boxes:
                    continue
                (la, ha), (lb, hb) = boxes[a], boxes[b]
                gap = np.maximum(0, np.maximum(la[:2] - hb[:2], lb[:2] - ha[:2]))
                if np.hypot(*gap) > 1.2:
                    continue
                lo, hi = np.minimum(la, lb), np.maximum(ha, hb)
                if vehicle_size(lo, hi, min(info[a]["ground"], info[b]["ground"])):
                    parent[find(b)] = find(a)
                    boxes[a] = (lo, hi)
                    del boxes[b]
                    merged = True
    roots = np.array([find(g) for g in range(n)])
    _, new = np.unique(roots[lab], return_inverse=True)
    return new.reshape(-1)


def _plan_shape(xyz: np.ndarray, v: float) -> dict[str, Any]:
    """The plan's main direction (u), the length L along it and the width W across (1-99 % of the blocks)."""
    xy = xyz[:, :2]
    m = xy.mean(axis=0)
    d = xy - m
    if len(xy) >= 3:
        cov = d.T @ d / len(d)
        w_, vecs = np.linalg.eigh(cov)
        u = vecs[:, 1]
    else:
        u = np.array([1.0, 0.0])
    w = np.array([-u[1], u[0]])
    s, t = d @ u, d @ w
    lo_s, hi_s = np.percentile(s, [0.5, 99.5])
    lo_t, hi_t = np.percentile(t, [1, 99])
    return {"u": u, "w": w, "m": m, "s": s, "t": t, "L": float(hi_s - lo_s + v), "W": float(hi_t - lo_t + v),
            "s0": float(lo_s), "s1": float(hi_s + v), "t_mid": float(np.median(t))}


def _site_kind(L: float, W: float, H: float, bottom: float, green: float, fill: float) -> tuple[str, str]:
    """(element type, name) of a thing outside the buildings, from its size, shape and colour."""
    if green >= 0.35 and H >= 3.0:
        return "vegetation", "tree"
    if green >= 0.35:
        return "vegetation", "hedge / shrub"
    if 3.0 <= L <= 7.5 and 1.3 <= W <= 2.8 and 1.0 <= H <= 3.4 and bottom < 0.6:
        return "vehicle", "vehicle (car / van)"
    if 7.5 < L <= 20.0 and 1.8 <= W <= 3.2 and 2.0 <= H <= 4.8:
        return "vehicle", "truck / trailer"
    if H >= 3.0 and L >= 3.0 and W >= 1.5:
        return "vegetation" if fill < 0.15 else "furniture", ("tree" if fill < 0.15 else "large structure")
    if H >= 2.5 and L <= 1.2:
        return "furniture", "pole / post (light, sign)"
    if L >= 3.0 and W <= 0.8 and 0.5 <= H <= 2.8:
        return "railing", "fence / railing"
    if H <= 0.35 and L >= 1.5:
        return "kerb", "kerb / edging"
    if 0.5 <= H <= 1.4 and L <= 0.4:
        return "furniture", "bollard"
    if 1.2 <= H <= 2.1 and L <= 0.9 and W <= 0.7:
        return "furniture", "person-sized object (person, sign, cylinder)"
    if 0.5 <= H <= 1.6 and L <= 1.5:
        return "furniture", "bin / small object"
    if L >= 2.0 and H <= 1.4:
        return "furniture", "low structure (planter, barrier, pallets)"
    return "furniture", "site object"


def _site_wall(xyz: np.ndarray, col: np.ndarray, shape: dict[str, Any], ground: float, sp: np.ndarray,
               terr: dict[str, Any]) -> dict[str, Any] | None:
    """A wall or facade outside the buildings (any direction): its face line, top line, and the doors and windows
    its face shows by colour; the body is drawn on the side the scan did not see (no ground scanned there)."""
    u, w, m = shape["u"], shape["w"], shape["m"]
    s, t = shape["s"], shape["t"]
    s0, s1 = shape["s0"], shape["s1"]
    face = shape["t_mid"]
    # the body's side: where the scan has fewer ground points (inside the building behind a facade)
    mid = m + u * (s0 + s1) / 2
    sides = []
    for sign in (1, -1):
        probe = mid + w * (face + sign * 2.0)
        d = np.linalg.norm(sp[:, :2] - probe, axis=1)
        sides.append(int((d < 1.5).sum()))
    body = 1 if sides[0] < sides[1] else -1
    thickness = float(np.clip(np.percentile(t, 98) - np.percentile(t, 2) + 0.05, DEFAULT_WALL_M, 0.6))
    centre = face + body * (thickness / 2 - 0.05)
    step = 0.5
    stations = np.arange(s0, s1 + 1e-6, step)
    if len(stations) < 2:
        stations = np.array([s0, s1])
    k = np.clip(np.floor((s - s0) / step).astype(np.int64), 0, len(stations) - 2)
    tops = np.full(len(stations) - 1, np.nan)
    for i in range(len(stations) - 1):
        zi = xyz[k == i, 2]
        if len(zi) >= 3:
            tops[i] = np.percentile(zi, 98) + SITE_VOXEL / 2
    ok = np.isfinite(tops)
    if ok.sum() < 2:
        return None
    xs = np.arange(len(tops))
    tops = np.interp(xs, xs[ok], tops[ok])
    bottoms_xy = np.array([m + u * st + w * centre for st in stations])
    bb = _terrain_at(terr, bottoms_xy) - 0.05
    # windows: holes in the face (things in front of it, between it and the scan, explain other holes)
    rel = sp[:, :2] - m
    ps, pt = rel @ u, rel @ w
    front = ((pt - face) * -body > 0.15) & ((pt - face) * -body < 3.0) & (ps > s0) & (ps < s1) \
        & (sp[:, 2] > ground + 0.3)
    windows = _holes(s, xyz[:, 2], s0, s1, ground, ps[front], sp[front, 2])
    holes = [(wd["s0"], wd["s1"], wd["z0"], wd["z1"]) for wd in windows]
    verts, faces = [], []
    for ss, bl, tl in _cut_pieces(stations, tops, bb, holes):
        vl, fl = _extruded_profile(0, centre, thickness, ss, bl, tl)
        faces += [[a_ + len(verts) for a_ in f_] for f_ in fl]
        for sx, tx, zz in vl:
            xy = m + u * sx + w * tx
            verts.append([float(xy[0]), float(xy[1]), float(zz)])
    colour = np.median(col, axis=0)
    panels = []
    for pn in _panels(s, xyz[:, 2], col, s0, ground):
        a0, a1 = pn["s0"], pn["s1"]
        f0, f1 = face - body * 0.04, face + body * 0.01
        corners = [m + u * a0 + w * f0, m + u * a1 + w * f0, m + u * a1 + w * f1, m + u * a0 + w * f1]
        e1_, e2_ = corners[1] - corners[0], corners[2] - corners[1]
        if e1_[0] * e2_[1] - e1_[1] * e2_[0] < 0:
            corners = corners[::-1]
        pv, _ = _box([tuple(c_) for c_ in corners], pn["z0"], pn["z1"])
        pn = dict(pn)
        pn["vertices"] = pv
        panels.append(pn)
    for wd in windows:
        lo_, hi_ = centre - thickness / 2 + 0.02, centre + thickness / 2 - 0.02
        corners = [m + u * wd["s0"] + w * lo_, m + u * wd["s1"] + w * lo_, m + u * wd["s1"] + w * hi_,
                   m + u * wd["s0"] + w * hi_]
        e1_, e2_ = corners[1] - corners[0], corners[2] - corners[1]
        if e1_[0] * e2_[1] - e1_[1] * e2_[0] < 0:
            corners = corners[::-1]
        pv, _ = _box([tuple(c_) for c_ in corners], wd["z0"], wd["z1"])
        panels.append({"vertices": pv, "w": wd["w"], "h": wd["h"], "kind": "window", "seen_through": True,
                       "component": "window (the scan sees through the wall)", "colour": (143, 201, 239)})
    return {"etype": "wall", "component": "wall / facade (from the scan)", "vertices": verts, "faces": faces,
            "colour": colour, "panels": panels,
            "method": f"Long, thin, solid vertical face found outside the buildings ({len(xyz)} blocks of 10 cm); seen "
                      f"from one side, drawn {thickness * 1000:.0f} mm thick on the side the scan did not see; top line "
                      "from its highest points"}


# ---------------------------------------------------------------------------------------------------------------
# How much of the scan the model represents
# ---------------------------------------------------------------------------------------------------------------

def _coverage(vp: np.ndarray, elements: list[dict[str, Any]], sample: int = 300_000) -> float:
    """The share of the scanned points (a sample) within about 15 cm of an element's faces (10 cm cells: the
    point's cell or one next to it holds a sample of a face)."""
    if not len(vp) or not elements:
        return 0.0
    rng = np.random.default_rng(3)
    pts = vp[rng.choice(len(vp), min(sample, len(vp)), replace=False)]
    v = 0.1
    keys = []
    for e in elements:
        verts = np.asarray(e["mesh"]["vertices"], float)
        faces = np.asarray(e["mesh"]["faces"], np.int64)
        if not len(verts) or not len(faces):
            continue
        vv = np.column_stack([verts[:, 0], -verts[:, 1], verts[:, 2]]) / 1000.0
        tri = vv[faces]
        area = 0.5 * np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1)
        n = rng.poisson(area * 150) + 1
        idx = np.repeat(np.arange(len(tri)), n)
        r1, r2 = rng.random(len(idx)), rng.random(len(idx))
        sq = np.sqrt(r1)
        smp = (1 - sq)[:, None] * tri[idx, 0] + (sq * (1 - r2))[:, None] * tri[idx, 1] + (sq * r2)[:, None] * tri[idx, 2]
        keys.append(np.floor(smp / v).astype(np.int64))
    if not keys:
        return 0.0
    allk = np.concatenate(keys)
    base = np.minimum(allk.min(axis=0), np.floor(pts / v).astype(np.int64).min(axis=0)) - 2
    span = np.maximum(allk.max(axis=0), np.floor(pts / v).astype(np.int64).max(axis=0)) - base + 3
    flat = np.unique(_grid_keys(allk - base, span))
    pk = np.floor(pts / v).astype(np.int64) - base
    hit = np.zeros(len(pts), bool)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for dk in (-1, 0, 1):
                q = _grid_keys(pk + np.array([di, dj, dk]), span)
                idx = np.searchsorted(flat, q)
                ok = idx < len(flat)
                ok[ok] = flat[idx[ok]] == q[ok]
                hit |= ok
    return float(hit.mean())



# ---------------------------------------------------------------------------------------------------------------
# Identities and scan support: what each element is, its mark, and how much of it the scan saw
# ---------------------------------------------------------------------------------------------------------------

import re as _re

def _category(e: dict[str, Any]) -> tuple[str, str]:
    """(BIM category, mark prefix) of an element, as a Revit model would file it."""
    t = e.get("element_type") or ""
    c = (e.get("component") or "").lower()
    fixed = {"wall": ("Walls", "W"), "door": ("Doors", "D"), "window": ("Windows", "WN"),
             "column": ("Structural Columns", "C"), "beam": ("Structural Framing", "B"), "slab": ("Floors", "FL"),
             "roof": ("Roofs", "RF"), "pipe fitting": ("Pipe Fittings", "PF"), "terrain": ("Topography", "TOPO"),
             "vegetation": ("Planting", "PL"), "vehicle": ("Entourage", "V"), "kerb": ("Site", "SK"),
             "railing": ("Railings", "RL")}
    if t == "pipe":
        return ("Ducts", "DU") if "duct" in c else ("Pipes", "P")
    if t in fixed:
        return fixed[t]
    for pattern, cat in ((r"rack|shelv", ("Specialty Equipment", "RK")), (r"workbench|table", ("Furniture", "T")),
                         (r"crane|hoist|runway", ("Specialty Equipment", "CR")),
                         (r"cylinder|bottle|machine|equipment|booth|vehicle|forklift|enclosure|press",
                          ("Mechanical Equipment", "EQ")),
                         (r"pipe|duct|cable", ("Generic Models", "GM")), (r"plant|hedge", ("Planting", "PL")),
                         (r"pole|post|bollard|bin|sign", ("Site", "S"))):
        if _re.search(pattern, c):
            return cat
    return "Generic Models", "GM"


def _identify(ctx: _Ctx, vp: np.ndarray) -> list[dict[str, Any]]:
    """Every element gets a mark (W-001, EQ-014, P-003 ...), a BIM category, the Existing phase and how much of
    its surface the scan saw (within about 40 mm of scan points): measured, partly measured or inferred. Returns
    the review notes: the elements that are mostly inferred, to be checked."""
    v = 0.04
    base = np.floor(vp.min(axis=0) / v).astype(np.int64) - 3
    pk = np.floor(vp / v).astype(np.int64) - base
    span = pk.max(axis=0) + 4
    occ = np.unique(_grid_keys(pk + 1, span + 2))
    span2 = span + 2
    rng = np.random.default_rng(7)
    counters: dict[str, int] = {}
    review: list[dict[str, Any]] = []
    for e in ctx.elements:
        cat, prefix = _category(e)
        counters[prefix] = counters.get(prefix, 0) + 1
        e["mark"] = f"{prefix}-{counters[prefix]:03d}"
        e["category"] = cat
        e["phase"] = "Existing"
        e["comments"] = f"From scan, LOD {e['lod']['minimum_lod']}"
        verts = np.asarray(e["mesh"]["vertices"], float)
        faces = np.asarray(e["mesh"]["faces"], np.int64)
        share = 0.0
        if len(verts) and len(faces):
            vv = np.column_stack([verts[:, 0], -verts[:, 1], verts[:, 2]]) / 1000.0
            tri = vv[faces]
            area = 0.5 * np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1)
            total = float(area.sum())
            if total > 0:
                n = int(min(3000, max(50, total * 100)))
                pick = rng.choice(len(tri), n, p=area / total)
                r1, r2 = rng.random(n), rng.random(n)
                sq = np.sqrt(r1)
                smp = (1 - sq)[:, None] * tri[pick, 0] + (sq * (1 - r2))[:, None] * tri[pick, 1] \
                    + (sq * r2)[:, None] * tri[pick, 2]
                sk = np.floor(smp / v).astype(np.int64) - base + 1
                inside = np.all((sk >= 1) & (sk < span2 - 1), axis=1)
                hit = np.zeros(n, bool)
                for di in (-1, 0, 1):
                    for dj in (-1, 0, 1):
                        for dk in (-1, 0, 1):
                            q = _grid_keys(np.clip(sk + (di, dj, dk), 0, span2 - 1), span2)
                            idx = np.searchsorted(occ, q)
                            ok = idx < len(occ)
                            ok[ok] = occ[idx[ok]] == q[ok]
                            hit |= ok & inside
                share = float(hit.mean())
        status = "measured" if share >= 0.6 else "partly measured" if share >= 0.25 else "inferred"
        e["scan_support"] = {"measured_share": round(share, 3), "status": status,
                             "note": {"measured": "Measured: fitted to scan points",
                                      "partly measured": "Partly measured: the rest inferred (hidden from the scanner)",
                                      "inferred": "Inferred: the scan saw little of it"}[status]}
        if status != "measured" and e.get("element_type") not in ("terrain",):
            review.append({"element_id": e["element_id"], "mark": e["mark"], "name": e["name"], "category": cat,
                           "measured_share": round(share, 3),
                           "note": f"{share:.0%} of its surface seen by the scan; the rest is inferred"})
    review.sort(key=lambda r: r["measured_share"])
    measured = sum(1 for e in ctx.elements if e["scan_support"]["status"] == "measured")
    ctx.notes.append(f"{measured} of {len(ctx.elements)} elements are measured (most of their surface seen by the "
                     f"scan); {len(review)} are partly measured or inferred and are listed in the review notes.")
    return review[:500]
