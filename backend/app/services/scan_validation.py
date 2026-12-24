"""Phase 10: check the generated model against a site scan (a point cloud).

The scan is read (scan_io), put in millimetres with Z up, placed on the model (automatically, or as the file's
coordinates give it) and compared element by element:

  matches      the scan shows the element where and as big as the model has it (within the tolerance);
  deviates     the scan shows it, but its faces lie off the drawn ones (moved, thicker, thinner);
  partial      only a little of it is seen: too little to confirm it;
  missing      the area was scanned but the element is not there (not built, removed, or hidden behind something);
  not_scanned  the scan does not reach it: nothing can be said.

Points the model does not explain (more than 250 mm from every element, inside the building) are grouped into
"objects in the scan, not in the model". Results: result.json, elements.csv, report.html and points.bin (a sample
of the placed points with their distance to the model, for the 3D viewer).

Everything is computed in the drawing's own (right-handed) frame: the model's plan Y runs down the sheet
(cad_import), so its Y is negated here and the placed points are flipped back for the viewer.
"""

from __future__ import annotations

import csv
from collections import Counter
import hashlib
import html
import io
import json
import math
import os
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

from app.services import scan_io, scan_pipes

VERSION = 1
TOLERANCE_MM = 30.0          # default: faces within this of the drawn ones match
ASSIGN_MM = 300.0            # points further than this from every element are not the element's
VIEWER_POINTS = 800_000      # scan points sent to the 3D viewer (points.bin, colors.bin)
EXTRA_MM = 250.0             # points further than this from the model are "not in the model"
SLAB_THICKNESS_MM = 250.0    # display thickness of a slab the drawings do not dimension
UNIT_SCALES = {"m": 1000.0, "cm": 10.0, "mm": 1.0, "ft": 304.8, "in": 25.4}
UNIT_NAMES = {"m": "metres", "cm": "centimetres", "mm": "millimetres", "ft": "feet", "in": "inches"}

STATUS_LABELS = {
    "matches": "Matches the scan",
    "deviates": "Off the drawn position or size",
    "partial": "Partly seen (not enough to confirm)",
    "missing": "Not found in the scan",
    "not_scanned": "Outside the scanned area",
    "not_checked": "Not checked",
}
STATUS_COLORS = {
    "matches": "#22c55e", "deviates": "#f59e0b", "partial": "#eab308", "missing": "#ef4444",
    "not_scanned": "#64748b", "not_checked": "#94a3b8",
}
STEPS = [
    ("read", "Read the scan"),
    ("prepare", "Units, up direction and thinning"),
    ("align", "Place the scan on the model"),
    ("compare", "Compare every element"),
    ("pipes", "Find pipes the drawings do not show"),
    ("extra", "Find what the model does not have"),
    ("report", "Write the validation report"),
]

# Placing a scan on the model without comparing it (the "preview" a scan gets as soon as it is uploaded): the first
# three steps only. Its result has no element results, so the 3D view shows the scan on the model, uncoloured.
PREVIEW_STEPS = ("read", "prepare", "align")

_LIVE: dict[str, dict[str, Any]] = {}
_RUNNING: set[str] = set()
_LOCK = threading.Lock()


# ---------------------------------------------------------------------------------------------------------------
# The model as boxes
# ---------------------------------------------------------------------------------------------------------------

KIND_OF_TYPE = {
    "wall": "wall", "column": "column", "beam": "beam", "parapet": "wall", "railing": "railing",
    "door": "opening", "window": "opening", "opening": "opening", "stair": "stair", "lift shaft": "lift",
    "lift car": "lift", "furniture": "furniture", "slab": "slab",
}
FACE_KINDS = {"wall", "column", "beam", "railing", "lift"}
# Boxes that stand for a volume, not a solid with these faces (a stair flight, furniture, a door leaf in its gap):
# a point inside them is explained by them.
VOLUME_KINDS = {"stair", "furniture", "other", "opening"}


class Boxes:
    """Every element of the model as an oriented box (plan rectangle and height range), drawing frame, mm."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(self, row: dict[str, Any]) -> None:
        self.rows.append(row)

    def finish(self) -> None:
        r = self.rows
        self.cx = np.array([b["cx"] for b in r]); self.cy = np.array([b["cy"] for b in r])
        self.ux = np.array([b["ux"] for b in r]); self.uy = np.array([b["uy"] for b in r])
        self.hl = np.array([b["hl"] for b in r]); self.hw = np.array([b["hw"] for b in r])
        self.z0 = np.array([b["z0"] for b in r]); self.z1 = np.array([b["z1"] for b in r])
        self.zc = (self.z0 + self.z1) / 2; self.hz = (self.z1 - self.z0) / 2
        self.kind = [b["kind"] for b in r]
        self.volume = np.array([b["kind"] in VOLUME_KINDS or b.get("type") == "lift car" for b in r], dtype=bool)

    def __len__(self) -> int:
        return len(self.rows)


def _hull(points: np.ndarray) -> np.ndarray:
    pts = np.unique(np.round(points[:, :2] * 2) / 2, axis=0)
    if len(pts) < 3:
        return pts
    pts = pts[np.lexsort((pts[:, 1], pts[:, 0]))]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in pts[::-1]:
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return np.array(lower[:-1] + upper[:-1])


def oriented_rect(points: np.ndarray, axis: str | None = None) -> tuple[float, float, float, float, float, float]:
    """Smallest plan rectangle around the points: centre x, y, long-axis unit ux, uy, half length, half width."""
    hull = _hull(points)
    if axis == "x":
        dirs = [(1.0, 0.0)]
    elif axis == "y":
        dirs = [(0.0, 1.0)]
    else:
        dirs = []
        for i in range(len(hull)):
            d = hull[(i + 1) % len(hull)] - hull[i]
            n = math.hypot(d[0], d[1])
            if n > 1:
                dirs.append((d[0] / n, d[1] / n))
        dirs = dirs or [(1.0, 0.0)]
    best = None
    for ux, uy in dirs:
        a = hull[:, 0] * ux + hull[:, 1] * uy
        b = -hull[:, 0] * uy + hull[:, 1] * ux
        area = (a.max() - a.min()) * (b.max() - b.min())
        if best is None or area < best[0] - 1e-3:
            best = (area, ux, uy, a.min(), a.max(), b.min(), b.max())
    _, ux, uy, a0, a1, b0, b1 = best
    if axis is None and (b1 - b0) > (a1 - a0):
        ux, uy, a0, a1, b0, b1 = -uy, ux, b0, b1, -a1, -a0
    ca, cb = (a0 + a1) / 2, (b0 + b1) / 2
    return ca * ux - cb * uy, ca * uy + cb * ux, ux, uy, (a1 - a0) / 2, (b1 - b0) / 2


def model_boxes(model: dict[str, Any]) -> Boxes:
    """The model's elements and slabs as boxes in the drawing frame (the model's plan Y flipped back)."""
    flip = -1.0 if (model.get("coordinate_system") or {}).get("y_axis") == "plan down" else 1.0
    boxes = Boxes()
    for e in model.get("elements") or []:
        if e.get("element_type") in ("pipe", "pipe fitting"):
            continue                    # pipes are compared run by run with the pipes found in the scan
        verts = np.asarray((e.get("mesh") or {}).get("vertices") or [], dtype=float)
        if len(verts) < 2:
            continue
        verts = verts * [1.0, flip, 1.0]
        etype = e.get("element_type") or "wall"
        kind = KIND_OF_TYPE.get(etype, "other")
        opening = e.get("opening") or None
        axis = None
        if opening and opening.get("axis") in ("h", "v"):
            axis = "x" if opening["axis"] == "h" else "y"
        cx, cy, ux, uy, hl, hw = oriented_rect(verts, axis)
        boxes.add({
            "id": e["element_id"], "kind": kind, "type": etype, "component": e.get("component") or etype,
            "cx": cx, "cy": cy, "ux": ux, "uy": uy, "hl": max(hl, 1.0), "hw": max(hw, 1.0),
            "z0": float(verts[:, 2].min()), "z1": float(verts[:, 2].max()),
            "storey": (e.get("storey") or {}).get("placement_id"), "level": (e.get("storey") or {}).get("base_level_key"),
            "base": (e.get("storey") or {}).get("base_elevation_mm"), "sheet": e.get("drawing_title"),
            "opening": opening, "detected_by": e.get("detected_by"), "height_status": e.get("height_status"),
            "tag": (opening or {}).get("tag"), "title": _title(e),
        })
    for s in model.get("slabs") or []:
        top = float(s.get("elevation_mm") or 0.0)
        thick = float(s.get("thickness_mm") or SLAB_THICKNESS_MM)
        for k, (x0, y0, x1, y1) in enumerate((s.get("footprint") or {}).get("rects_mm") or []):
            ya, yb = sorted((y0 * flip, y1 * flip))
            boxes.add({
                "id": s["element_id"], "part": k, "kind": "slab", "type": "slab", "component": s.get("role") or "floor",
                "cx": (x0 + x1) / 2, "cy": (ya + yb) / 2, "ux": 1.0, "uy": 0.0,
                "hl": max(abs(x1 - x0) / 2, 1.0), "hw": max((yb - ya) / 2, 1.0), "z0": top - thick, "z1": top,
                "storey": None, "level": s.get("level_key"), "base": top, "sheet": None, "opening": None,
                "detected_by": "slab", "height_status": "drawing_derived", "tag": None,
                "title": f"{'Roof' if s.get('role') == 'roof' else 'Floor'} slab {s.get('level_key', '')}",
            })
    boxes.finish()
    return boxes


def _title(e: dict[str, Any]) -> str:
    etype = e.get("element_type") or "element"
    kind = (e.get("component") or etype)[:1].upper() + (e.get("component") or etype)[1:]
    tag = (e.get("opening") or {}).get("tag")
    block = (e.get("cad") or {}).get("block") or (e.get("provenance") or {}).get("block")
    tail = e["element_id"].rsplit(":", 1)[-1]
    if tag:
        return f"{kind} {tag}"
    if block:
        return f"{kind} · {block}"
    return f"{kind} {int(tail) + 1}" if tail.isdigit() else kind


def model_fingerprint(model: dict[str, Any]) -> str:
    ids = sorted(e.get("element_id", "") for e in model.get("elements") or [])
    return hashlib.sha1("|".join(ids).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------------------------
# Distance from points to the model
# ---------------------------------------------------------------------------------------------------------------

class Distancer:
    """Signed distance from points to the nearest box (negative inside), with the closest surface point and its
    normal. A plan grid lists the boxes near each cell; the points are handled many cells at a time (grouped by
    how many boxes their cell lists), so a query costs a few array operations rather than one loop per cell."""

    CHUNK = 1_500_000           # point x candidate pairs per step (bounds the memory one step needs)
    CROWDED = 96                # points in one cell from which that cell is handled on its own

    def __init__(self, boxes: Boxes, cell: float = 1500.0, reach: float = 450.0):
        self.b = boxes
        self.cell = cell
        self.reach = reach
        cells: dict[int, list[int]] = {}
        ex = np.abs(boxes.ux) * boxes.hl + np.abs(boxes.uy) * boxes.hw + reach
        ey = np.abs(boxes.uy) * boxes.hl + np.abs(boxes.ux) * boxes.hw + reach
        for i in range(len(boxes)):
            i0, i1 = int(math.floor((boxes.cx[i] - ex[i]) / cell)), int(math.floor((boxes.cx[i] + ex[i]) / cell))
            j0, j1 = int(math.floor((boxes.cy[i] - ey[i]) / cell)), int(math.floor((boxes.cy[i] + ey[i]) / cell))
            for ci in range(i0, i1 + 1):
                for cj in range(j0, j1 + 1):
                    cells.setdefault(int(self._key(ci, cj)), []).append(i)
        self.keys = np.array(sorted(cells), dtype=np.int64)
        lengths = np.array([len(cells[int(k)]) for k in self.keys], dtype=np.int64)
        width = max(1, int(lengths.max()) if len(lengths) else 1)
        self.cand = np.full((len(self.keys), width), -1, dtype=np.int64)
        for row, k in enumerate(self.keys):
            v = cells[int(k)]
            self.cand[row, :len(v)] = v
        self.count = lengths
        # the box arrays, with one extra "box" at the end for the padding (far away, never the nearest)
        pad = lambda a, v: np.r_[a, v]
        self._cx, self._cy = pad(boxes.cx, 1e12), pad(boxes.cy, 1e12)
        self._ux, self._uy = pad(boxes.ux, 1.0), pad(boxes.uy, 0.0)
        self._hl, self._hw = pad(boxes.hl, 1.0), pad(boxes.hw, 1.0)
        self._zc, self._hz = pad(boxes.zc, 0.0), pad(boxes.hz, 1.0)
        self._vol = np.r_[boxes.volume, False]
        self.cand[self.cand < 0] = len(boxes)

    @staticmethod
    def _key(i, j):
        return (np.asarray(i, dtype=np.int64) + (1 << 20)) * (1 << 21) + (np.asarray(j, dtype=np.int64) + (1 << 20))

    def query(self, pts: np.ndarray, want_surface: bool = False) -> dict[str, np.ndarray]:
        n = len(pts)
        sd = np.full(n, np.inf)
        best = np.full(n, -1, dtype=np.int64)
        surf = np.full((n, 3), np.nan) if want_surface else None
        normal = np.zeros((n, 3)) if want_surface else None
        if not n or not len(self.keys):
            return {"sd": sd, "box": best, "surface": surf, "normal": normal}
        keys = self._key(np.floor(pts[:, 0] / self.cell).astype(np.int64), np.floor(pts[:, 1] / self.cell).astype(np.int64))
        row = np.searchsorted(self.keys, keys)
        row = np.minimum(row, len(self.keys) - 1)
        known = self.keys[row] == keys
        count = np.where(known, self.count[row], 0)
        has = count > 0
        # a cell with many points: on its own (its boxes broadcast over the points)
        cells, inverse, per_cell = np.unique(np.where(has, row, -1), return_inverse=True, return_counts=True)
        crowded = (per_cell >= self.CROWDED) & (cells >= 0)
        if crowded.any():
            order = np.argsort(inverse, kind="stable")
            starts = np.r_[0, np.cumsum(per_cell)[:-1]]
            for c in np.flatnonzero(crowded):
                members = order[starts[c]:starts[c] + per_cell[c]]
                r = int(cells[c])
                w = int(self.count[r])
                step = max(1, self.CHUNK // w)
                for a in range(0, len(members), step):
                    idx = members[a:a + step]
                    self._solve(pts[idx], self.cand[r:r + 1, :w], idx, sd, best, surf, normal)
            has &= ~crowded[inverse]
        # the other points many cells at a time, grouped by how many boxes their cell lists (rounded up to a power
        # of two): little padding, few steps
        width = np.zeros(n, dtype=np.int64)
        width[has] = 1 << np.ceil(np.log2(count[has])).astype(np.int64)
        for w in np.unique(width[has]):
            members = np.flatnonzero(width == w)
            w = int(min(w, self.cand.shape[1]))
            step = max(1, self.CHUNK // w)
            for a in range(0, len(members), step):
                idx = members[a:a + step]
                self._solve(pts[idx], self.cand[row[idx], :w], idx, sd, best, surf, normal)
        return {"sd": sd, "box": best, "surface": surf, "normal": normal}

    def _solve(self, p, cand, idx, sd, best, surf, normal) -> None:
        dx = p[:, 0:1] - self._cx[cand]
        dy = p[:, 1:2] - self._cy[cand]
        ux, uy = self._ux[cand], self._uy[cand]
        la = dx * ux + dy * uy
        lb = dy * ux - dx * uy
        lc = p[:, 2:3] - self._zc[cand]
        qa = np.abs(la) - self._hl[cand]
        qb = np.abs(lb) - self._hw[cand]
        qc = np.abs(lc) - self._hz[cand]
        out = np.sqrt(np.maximum(qa, 0) ** 2 + np.maximum(qb, 0) ** 2 + np.maximum(qc, 0) ** 2)
        dist = out + np.minimum(np.maximum(np.maximum(qa, qb), qc), 0)
        dist = np.where(self._vol[cand], np.maximum(dist, 0.0), dist)
        k = np.argmin(np.abs(dist), axis=1)
        rows = np.arange(len(idx))
        sd[idx] = dist[rows, k]
        ci = cand[rows, k] if cand.shape[0] > 1 else cand[0, k]
        best[idx] = ci
        if surf is None:
            return
        b = self.b
        a, bb, c = la[rows, k], lb[rows, k], lc[rows, k]
        hl, hw, hz = b.hl[ci], b.hw[ci], b.hz[ci]
        inside = sd[idx] < 0
        ca, cb, cc = np.clip(a, -hl, hl), np.clip(bb, -hw, hw), np.clip(c, -hz, hz)
        na, nb, nc = a - ca, bb - cb, c - cc
        if inside.any():
            q = np.column_stack([np.abs(a) - hl, np.abs(bb) - hw, np.abs(c) - hz])[inside]
            ax = np.argmax(q, axis=1)
            ia = np.flatnonzero(inside)
            sa, sb, sc = np.sign(a[ia]) + (a[ia] == 0), np.sign(bb[ia]) + (bb[ia] == 0), np.sign(c[ia]) + (c[ia] == 0)
            ca[ia] = np.where(ax == 0, sa * hl[ia], a[ia])
            cb[ia] = np.where(ax == 1, sb * hw[ia], bb[ia])
            cc[ia] = np.where(ax == 2, sc * hz[ia], c[ia])
            na[ia] = np.where(ax == 0, sa, 0.0)
            nb[ia] = np.where(ax == 1, sb, 0.0)
            nc[ia] = np.where(ax == 2, sc, 0.0)
        norm = np.sqrt(na * na + nb * nb + nc * nc)
        norm[norm == 0] = 1.0
        na, nb, nc = na / norm, nb / norm, nc / norm
        ux, uy = b.ux[ci], b.uy[ci]
        surf[idx, 0] = b.cx[ci] + ca * ux - cb * uy
        surf[idx, 1] = b.cy[ci] + ca * uy + cb * ux
        surf[idx, 2] = b.zc[ci] + cc
        normal[idx, 0] = na * ux - nb * uy
        normal[idx, 1] = na * uy + nb * ux
        normal[idx, 2] = nc


# ---------------------------------------------------------------------------------------------------------------
# Units, up axis, thinning
# ---------------------------------------------------------------------------------------------------------------

def _peakiness(values: np.ndarray, bin_mm: float) -> float:
    lo, hi = np.percentile(values, [0.5, 99.5])
    if hi - lo < bin_mm * 4:
        return 0.0
    hist, _ = np.histogram(values, bins=max(8, int((hi - lo) / bin_mm)), range=(lo, hi))
    top = np.sort(hist)[-6:].sum()
    return float(top / max(hist.sum(), 1))


def detect_units(points: np.ndarray, hint: str | None, model_extent_mm: float) -> tuple[str, str]:
    if hint:
        return hint, f"the {hint} the format prescribes"
    lo, hi = np.percentile(points[:, :2], [1, 99], axis=0)
    extent = float(np.max(hi - lo))
    if extent <= 0:
        return "m", "assumed (the scan has no extent)"
    best, reason = "m", ""
    best_score = None
    for unit in ("m", "mm", "ft", "cm", "in"):
        ratio = extent * UNIT_SCALES[unit] / max(model_extent_mm, 1.0)
        if ratio > 2.0:          # bigger than the building: not these units
            continue
        score = abs(math.log(max(ratio, 1e-6)))
        score += {"m": 0.0, "mm": 0.15, "ft": 0.6, "cm": 0.9, "in": 1.2}[unit]   # metres unless clearly not
        if best_score is None or score < best_score:
            best, best_score = unit, score
    reason = (f"the scan spans {extent:,.1f} file units and the model {model_extent_mm / 1000:,.1f} m: "
              f"{UNIT_NAMES[best]}")
    return best, reason


def to_z_up(points: np.ndarray, up: str) -> np.ndarray:
    if up == "y":                                  # (x, y up, z) -> (x, -z, y), still right-handed
        return np.column_stack([points[:, 0], -points[:, 2], points[:, 1]])
    if up == "x":
        return np.column_stack([points[:, 1], points[:, 2], points[:, 0]])
    return points


def detect_up(points_mm: np.ndarray) -> tuple[str, str]:
    """Floors and ceilings make sharp peaks in the height histogram; the axis with the sharpest is up."""
    sample = points_mm[np.random.default_rng(3).choice(len(points_mm), min(len(points_mm), 300_000), replace=False)]
    scores = {axis: _peakiness(sample[:, k], 40.0) for k, axis in enumerate("xyz")}
    # walls are flat too: another axis has to be clearly sharper before Z is given up
    best = max(scores, key=lambda a: scores[a] * (2.0 if a == "z" else 1.0))
    return best, f"the {best.upper()} axis (floors and ceilings line up across it)"


def voxel_centroids(points: np.ndarray, size: float, colors: np.ndarray | None = None):
    """One point per voxel (the mean of the points in it) and how many points each stands for; with colours,
    also each voxel's mean colour (a third value)."""
    keys = np.floor(points / size).astype(np.int64)
    keys -= keys.min(axis=0)
    span = keys.max(axis=0) + 1
    flat = (keys[:, 0] * span[1] + keys[:, 1]) * span[2] + keys[:, 2]
    uniq, inv, counts = np.unique(flat, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    out = np.zeros((len(uniq), 3))
    for k in range(3):
        out[:, k] = np.bincount(inv, weights=points[:, k], minlength=len(uniq)) / counts
    if colors is None:
        return out, counts
    rgb = np.zeros((len(uniq), 3), dtype=np.uint8)
    for k in range(3):
        rgb[:, k] = np.clip(np.round(np.bincount(inv, weights=colors[:, k].astype(np.float64), minlength=len(uniq))
                                     / counts), 0, 255).astype(np.uint8)
    return out, counts, rgb


# ---------------------------------------------------------------------------------------------------------------
# Placing the scan on the model
# ---------------------------------------------------------------------------------------------------------------

def _rotate(points: np.ndarray, angle: float, about: np.ndarray | None = None) -> np.ndarray:
    c, s = math.cos(angle), math.sin(angle)
    p = points.copy()
    if about is not None:
        p[:, :2] -= about
    x, y = p[:, 0].copy(), p[:, 1].copy()
    p[:, 0] = c * x - s * y
    p[:, 1] = s * x + c * y
    if about is not None:
        p[:, :2] += about
    return p


def _wall_cells(points: np.ndarray, cell: float = 100.0) -> np.ndarray:
    """Plan cells where the scan has points through at least 1.25 m of height (walls, columns), not just a floor
    and a ceiling above each other; as cell centres."""
    ij = np.floor(points[:, :2] / cell).astype(np.int64)
    base = ij.min(axis=0)
    ij -= base
    span = ij.max(axis=0) + 1
    flat = ij[:, 0] * span[1] + ij[:, 1]
    zb = np.floor((points[:, 2] - points[:, 2].min()) / 250).astype(np.int64)
    pairs = np.unique(flat * (int(zb.max()) + 1) + zb)
    cells, bins = np.unique(pairs // (int(zb.max()) + 1), return_counts=True)
    keep = cells[bins >= 5]
    if len(keep) < 50:
        keep = cells[bins >= 2]
    return (np.column_stack([keep // span[1], keep % span[1]]) + base + 0.5) * cell


def _model_wall_cells(boxes: Boxes, cell: float = 100.0) -> np.ndarray:
    out = []
    for i, kind in enumerate(boxes.kind):
        if kind not in ("wall", "column"):
            continue
        hl, hw = boxes.hl[i], boxes.hw[i]
        a = np.arange(-hl, hl + 1e-6, cell / 2)
        b = np.arange(-hw, hw + 1e-6, cell / 2) if hw > cell / 4 else np.array([0.0])
        A, B = np.meshgrid(a, b)
        x = boxes.cx[i] + A * boxes.ux[i] - B * boxes.uy[i]
        y = boxes.cy[i] + A * boxes.uy[i] + B * boxes.ux[i]
        out.append(np.column_stack([x.ravel(), y.ravel()]))
    pts = np.concatenate(out) if out else np.zeros((0, 2))
    return np.unique(np.floor(pts / cell), axis=0) * cell + cell / 2 if len(pts) else pts


def _dominant_angle(cells: np.ndarray) -> float:
    """Wall direction (0-90 degrees): the angle at which the cells line up into the sharpest rows."""
    sample = cells if len(cells) <= 60_000 else cells[np.random.default_rng(5).choice(len(cells), 60_000, replace=False)]

    def sharp(deg):
        a = math.radians(deg)
        x = sample[:, 0] * math.cos(a) + sample[:, 1] * math.sin(a)
        y = -sample[:, 0] * math.sin(a) + sample[:, 1] * math.cos(a)
        hx = np.bincount(np.floor((x - x.min()) / 100).astype(np.int64))
        hy = np.bincount(np.floor((y - y.min()) / 100).astype(np.int64))
        return float((hx.astype(float) ** 2).sum() + (hy.astype(float) ** 2).sum())
    coarse = max(np.arange(0, 90, 0.5), key=sharp)
    fine = max(np.arange(coarse - 0.5, coarse + 0.5, 0.05), key=sharp)
    return float(fine % 90)


def _model_angle(boxes: Boxes) -> float:
    weights = np.zeros(1800)
    for i, kind in enumerate(boxes.kind):
        if kind == "wall" and boxes.hl[i] > 400:
            deg = math.degrees(math.atan2(boxes.uy[i], boxes.ux[i])) % 90
            weights[int(deg * 20) % 1800] += boxes.hl[i]
    if not weights.any():
        return 0.0
    smooth = np.convolve(np.r_[weights[-10:], weights, weights[:10]], np.ones(5), "same")[10:-10]
    return float(np.argmax(smooth) / 20)


def _correlate(model_cells: np.ndarray, scan_cells: np.ndarray, cell: float = 100.0,
               peaks: int = 3) -> list[tuple[float, float, float]]:
    """Best plan shifts of the scan's wall cells onto the model's (FFT cross-correlation): up to ``peaks``
    distinct ones, each (tx, ty, share of the scan's wall cells on model walls)."""
    m0, s0 = model_cells.min(axis=0), scan_cells.min(axis=0)
    mi = np.floor((model_cells - m0) / cell).astype(np.int64)
    si = np.floor((scan_cells - s0) / cell).astype(np.int64)
    shape = mi.max(axis=0) + 1 + si.max(axis=0) + 1
    size = [1 << int(math.ceil(math.log2(max(int(n), 8)))) for n in shape]
    M = np.zeros(size, dtype=np.float32); S = np.zeros(size, dtype=np.float32)
    M[mi[:, 0], mi[:, 1]] = 1.0
    # a little slack: a model wall cell also counts its neighbours (a 3 x 3 dilation, one axis at a time)
    M = np.maximum(np.maximum(M, np.roll(M, 1, 0)), np.roll(M, -1, 0))
    M = np.maximum(np.maximum(M, np.roll(M, 1, 1)), np.roll(M, -1, 1))
    S[si[:, 0], si[:, 1]] = 1.0
    corr = np.fft.irfft2(np.fft.rfft2(M) * np.conj(np.fft.rfft2(S)), s=M.shape)
    total = max(S.sum(), 1.0)
    flat = corr.ravel()
    top = np.argpartition(flat, -400)[-400:]
    top = top[np.argsort(flat[top])[::-1]]
    found: list[tuple[int, int, float]] = []
    for k in top:
        di, dj = np.unravel_index(int(k), corr.shape)
        di = di - size[0] if di > size[0] // 2 else di
        dj = dj - size[1] if dj > size[1] // 2 else dj
        if all(abs(di - a) > 5 or abs(dj - b) > 5 for a, b, _ in found):
            found.append((int(di), int(dj), float(flat[k] / total)))
        if len(found) >= peaks:
            break
    return [(float(m0[0] + di * cell - s0[0]), float(m0[1] + dj * cell - s0[1]), sc) for di, dj, sc in found]


def _fit_score(dist: Distancer, pts: np.ndarray, band: float = 100.0) -> float:
    q = dist.query(pts)
    return float(np.mean(np.abs(q["sd"]) <= band))


class Placement:
    """Scan (mm, Z up) -> drawing frame: optional mirror (Y), yaw about the origin, then a shift."""

    def __init__(self, yaw: float = 0.0, shift=(0.0, 0.0, 0.0), mirror: bool = False):
        self.yaw, self.shift, self.mirror = yaw, np.array(shift, dtype=float), mirror

    def apply(self, pts: np.ndarray) -> np.ndarray:
        p = pts * [1.0, -1.0, 1.0] if self.mirror else pts
        return _rotate(p, self.yaw) + self.shift

    def as_dict(self) -> dict[str, Any]:
        return {"rotation_deg": round(math.degrees(self.yaw) % 360, 3),
                "shift_mm": [round(float(v), 1) for v in self.shift], "mirrored": self.mirror}


def refine(dist: Distancer, pts: np.ndarray, placement: Placement, log: list[str], rounds: int = 12,
           sample_size: int = 60_000) -> Placement:
    """Point-to-plane ICP: small yaw and a shift, against the nearest element faces; tighter each round."""
    rng = np.random.default_rng(11)
    sample = pts[rng.choice(len(pts), min(len(pts), sample_size), replace=False)]
    bands = np.repeat(np.r_[np.linspace(400, 60, rounds - 3), [50, 40, 40]], 2)    # two steps at each band
    for band in bands:
        placed = placement.apply(sample)
        q = dist.query(placed, want_surface=True)
        ok = np.abs(q["sd"]) <= band
        if ok.sum() < 200:
            break
        p, s, n = placed[ok], q["surface"][ok], q["normal"][ok]
        centre = p[:, :2].mean(axis=0)
        rel = p[:, :2] - centre
        r = np.einsum("ij,ij->i", s - p, n)
        J = np.column_stack([n[:, 0] * -rel[:, 1] + n[:, 1] * rel[:, 0], n[:, 0], n[:, 1], n[:, 2]])
        w = 1.0 / np.maximum(1.0, np.abs(r) / max(20.0, band / 2))   # soften the far points, less while the band is wide
        A = J.T @ (J * w[:, None]) + np.diag([1e3, 1e-3, 1e-3, 1e-3])
        x = np.linalg.solve(A, J.T @ (r * w))
        dyaw, tx, ty, tz = float(x[0]), float(x[1]), float(x[2]), float(x[3])
        # rotating about the sample centre = rotating about the origin plus a shift
        c, sn = math.cos(dyaw), math.sin(dyaw)
        shift = placement.shift.copy()
        about = centre
        new_xy = np.array([c * (shift[0] - about[0]) - sn * (shift[1] - about[1]) + about[0],
                           sn * (shift[0] - about[0]) + c * (shift[1] - about[1]) + about[1]])
        placement = Placement(placement.yaw + dyaw, (new_xy[0] + tx, new_xy[1] + ty, shift[2] + tz), placement.mirror)
    placed = placement.apply(sample)
    q = dist.query(placed)
    inl = np.abs(q["sd"]) <= 50
    log.append(f"refined: {inl.mean() * 100:.0f}% of the sample within 50 mm of the model")
    return placement


def place_scan(boxes: Boxes, dist: Distancer, pts: np.ndarray, mode: str, levels: list[float],
               log: list[str], step: Callable[[str, float], None]) -> tuple[Placement, dict[str, Any]]:
    rng = np.random.default_rng(7)
    probe = pts[rng.choice(len(pts), min(len(pts), 20_000), replace=False)]
    as_is = Placement()
    as_is_score = _fit_score(dist, probe)
    log.append(f"as in the file: {as_is_score * 100:.0f}% of a sample within 100 mm of the model")
    if mode == "as_is":
        placement = refine(dist, pts, as_is, log, rounds=6)
        return placement, {"method": "the file's own coordinates, fine-tuned", "coarse_score": as_is_score}
    if as_is_score >= 0.45:
        placement = refine(dist, pts, as_is, log)
        return placement, {"method": "the file's coordinates already fit the model; fine-tuned", "coarse_score": as_is_score}

    step("Finding the wall directions", 0.1)
    model_cells = _model_wall_cells(boxes)
    scan_cells = _wall_cells(pts)
    theta_m = _model_angle(boxes)
    small = probe[:8000]
    z_all = None

    def best_height(plan: Placement) -> tuple[float, float]:
        """Put a floor of the scan on a level of the model: the shift that fits best, and how well."""
        placed = plan.apply(small)
        z = placed[:, 2]
        hist, edges = np.histogram(z, bins=max(10, int((z.max() - z.min()) / 50)))
        peaks = []
        for idx in np.argsort(hist)[::-1]:
            centre = (edges[idx] + edges[idx + 1]) / 2
            if hist[idx] < max(10, hist.mean() * 2):
                break
            if all(abs(centre - p) > 1000 for p in peaks):
                peaks.append(centre)
            if len(peaks) >= 5:
                break
        peaks = peaks or [float(np.percentile(z, 2))]
        best = (-1.0, 0.0)
        for p in peaks:
            for level in levels:
                s_ = _fit_score(dist, placed + [0, 0, level - p], band=200.0)
                if s_ > best[0]:
                    best = (s_, level - p)
        return best

    candidates = []
    for mirror in (False, True):
        cells = scan_cells * [1.0, -1.0] if mirror else scan_cells
        theta_s = _dominant_angle(cells)
        found = []
        for k in range(4):
            yaw = math.radians(theta_m - theta_s + 90 * k)
            rot = _rotate(np.column_stack([cells, np.zeros(len(cells))]), yaw)[:, :2]
            for tx, ty, score in _correlate(model_cells, rot, peaks=6):
                found.append((score, yaw, tx, ty, mirror))
        found.sort(key=lambda c: -c[0])
        step("Matching the plan", 0.25 if not mirror else 0.4)
        for score, yaw, tx, ty, mir in found[:16]:
            fit, dz = best_height(Placement(yaw, (tx, ty, 0.0), mir))
            candidates.append((fit, score, yaw, tx, ty, dz, mir))
        if max(c[0] for c in candidates) >= 0.5:
            break                                   # a good fit without mirroring: no need to try it
    candidates.sort(key=lambda c: -c[0])
    step("Matching the levels", 0.55)
    # fine-tune the best few and keep the one that ends up closest to the model (a regular column grid can fit
    # one bay off nearly as well as in the right place)
    finals = []
    distinct: list[tuple[float, float, float, float, bool]] = []
    for c in candidates:                    # the same placement found twice is fine-tuned once
        fit, score, yaw, tx, ty, dz, mir = c
        if any(m == mir and abs((yaw - y + math.pi) % (2 * math.pi) - math.pi) < math.radians(1.0)
               and math.hypot(tx - x, ty - y_) < 300 and abs(dz - z) < 300 for y, x, y_, z, m in distinct):
            continue
        distinct.append((yaw, tx, ty, dz, mir))
        if len(distinct) >= 5:
            break
    trials = [c for c in candidates if (c[2], c[3], c[4], c[5], c[6]) in distinct]
    for k, (fit, score, yaw, tx, ty, dz, mir) in enumerate(trials):
        step(f"Fine-tuning placement {k + 1} of {len(trials)}", 0.6 + 0.07 * k)
        trial_log: list[str] = []
        placed_plan = refine(dist, pts, Placement(yaw, (tx, ty, dz), mir), trial_log, rounds=7, sample_size=20_000)
        final = _fit_score(dist, placed_plan.apply(probe), band=50.0)
        finals.append((final, placed_plan, fit, score, mir, trial_log))
    finals.sort(key=lambda f: -f[0])
    final, placement, fit, score, mirror, trial_log = finals[0]
    log.append(f"plan: walls turned {math.degrees(placement.yaw) % 360:.1f} degrees{' (mirrored)' if mirror else ''}, "
               f"{score * 100:.0f}% of the scan's wall cells on model walls; {len(candidates)} placements tried")
    log.append(f"height: shifted {placement.shift[2]:+.0f} mm ({fit * 100:.0f}% of a sample within 100 mm)")
    if len(finals) > 1:
        log.append(f"the runner-up placement fitted {finals[1][0] * 100:.0f}% (against {final * 100:.0f}%)")
    placement = refine(dist, pts, placement, log, rounds=6)
    step("Fine-tuning", 0.95)
    return placement, {"method": "automatic (wall directions, plan match, floor levels, then fine-tuned)",
                       "coarse_score": score, "mirrored": mirror}


# ---------------------------------------------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------------------------------------------

def _coverage(boxes: Boxes, i: int, pts: np.ndarray, d: np.ndarray, tolerance: float,
              area=None) -> tuple[float, float, float]:
    """How much of the element the scan shows, from the points that are nearest to it: the share of its visible
    faces (cells of 250 mm) with any of its points, and with points within 1.5 x the tolerance.

    Walls: the long faces, both sides together, between floor and ceiling. Columns, lift shafts: each side by
    height. Openings: the wall above the head and below the sill. Slabs: the top. Stairs, furniture: the plan."""
    kind = boxes.kind[i]
    row = boxes.rows[i]
    hl, hw, z0, z1 = boxes.hl[i], boxes.hw[i], boxes.z0[i], boxes.z1[i]
    cell = 250.0
    if len(pts):
        dx, dy = pts[:, 0] - boxes.cx[i], pts[:, 1] - boxes.cy[i]
        a = dx * boxes.ux[i] + dy * boxes.uy[i]
        b = -dx * boxes.uy[i] + dy * boxes.ux[i]
        z = pts[:, 2]
    else:
        a = b = z = np.zeros(0)
    close = np.abs(d) <= max(1.5 * tolerance, 20.0)

    def share(keys: np.ndarray, total: int) -> tuple[float, float]:
        if total <= 0:
            return 0.0, 0.0
        return (len(np.unique(keys)) / total, len(np.unique(keys[close[mask]])) / total) if len(keys) else (0.0, 0.0)

    scanned_mid = _scanned_fraction(area, boxes, i) if area is not None else 1.0

    if kind == "slab":
        na, nb = max(1, int(2 * hl / 500)), max(1, int(2 * hw / 500))
        mask = np.abs(z - z1) <= 150
        ka = np.clip(((a[mask] + hl) / (2 * hl) * na).astype(int), 0, na - 1)
        kb = np.clip(((b[mask] + hw) / (2 * hw) * nb).astype(int), 0, nb - 1)
        return (*share(ka * nb + kb, na * nb), scanned_mid)
    if kind in FACE_KINDS or kind == "opening":
        if kind == "opening":
            o = row["opening"] or {}
            sill, head = z0 + float(o.get("sill_mm") or 0), z0 + float(o.get("head_mm") or 0)
            bands = [(head + 50, z1 - 100)] if z1 - head > 250 else []
            if sill - z0 > 250:
                bands.append((z0 + 100, sill - 50))
            if not bands:
                return (_occupancy(boxes, i, pts, d, max(tolerance, 100.0)), _occupancy(boxes, i, pts, d, tolerance),
                        scanned_mid)
        else:
            margin = 150.0 if z1 - z0 > 800 else (z1 - z0) * 0.15
            bands = [(z0 + margin, z1 - margin)]
        zcells = []
        for lo, hi in bands:
            n = max(1, int((hi - lo) / cell))
            zcells.append((lo, hi, n))
        zn = sum(n for _, _, n in zcells)
        # only the heights the scan covers count (a lift shaft through unscanned basements, say)
        zmid = np.concatenate([lo + (np.arange(n) + 0.5) * (hi - lo) / n for lo, hi, n in zcells])
        if area is not None:
            levels = {}
            live = np.array([levels.setdefault(round(z_ / 500), _scanned_fraction(area, boxes, i, z_)) >= 0.5 for z_ in zmid])
        else:
            live = np.ones(zn, dtype=bool)
        scanned_share = float(live.mean()) if zn else 0.0
        around = (kind in ("column", "lift", "beam")) or hl < 3 * hw
        if around:
            side = np.where(np.abs(a) / hl >= np.abs(b) / hw, np.where(a > 0, 0, 1), np.where(b > 0, 2, 3))
            cols, ncols = side, 4
        else:
            inset = min(100.0, hl * 0.3)
            ncols = max(1, int((2 * hl - 2 * inset) / cell))
            cols = np.floor((a + hl - inset) / (2 * hl - 2 * inset) * ncols).astype(int)
        mask = np.zeros(len(z), dtype=bool)
        zk = np.full(len(z), -1)
        offset = 0
        for lo, hi, n in zcells:
            inside = (z >= lo) & (z <= hi)
            zk = np.where(inside, offset + np.clip(((z - lo) / max(hi - lo, 1) * n).astype(int), 0, n - 1), zk)
            mask |= inside
            offset += n
        mask &= (cols >= 0) & (cols < ncols)
        mask[mask] &= live[zk[mask]]
        if not live.any():
            return 0.0, 0.0, 0.0
        return (*share(cols[mask] * zn + zk[mask], ncols * int(live.sum())), scanned_share)
    loose = _occupancy(boxes, i, pts, d, max(tolerance, 100.0))
    tight = _occupancy(boxes, i, pts, d, tolerance)
    return loose, tight, scanned_mid


def _scanned_area(pts: np.ndarray, storeys: list[tuple[float, float]], cell: float = 500.0):
    """Per storey (its height band): the plan cells the scan has points in, grown by one cell."""
    origin = pts[:, :2].min(axis=0) - 2 * cell
    ij = np.floor((pts[:, :2] - origin) / cell).astype(np.int64)
    span = ij.max(axis=0) + 3
    maps = []
    for lo, hi in storeys:
        sel = (pts[:, 2] >= lo) & (pts[:, 2] < hi)
        counts = np.zeros(span, dtype=np.int32)
        np.add.at(counts, (ij[sel, 0], ij[sel, 1]), 1)
        grid = counts >= 3                       # a few stray points do not make an area scanned
        grown = grid.copy()
        grown[1:] |= grid[:-1]; grown[:-1] |= grid[1:]
        grown[:, 1:] |= grid[:, :-1]; grown[:, :-1] |= grid[:, 1:]
        maps.append((lo, hi, grown))
    return origin, cell, maps


def _scanned_fraction(area, box: Boxes, i: int, z: float | None = None) -> float:
    origin, cell, maps = area
    z = (box.z0[i] + box.z1[i]) / 2 if z is None else z
    grid = next((g for lo, hi, g in maps if lo <= z < hi), None)
    if grid is None:
        return 0.0
    hl, hw = box.hl[i], box.hw[i]
    a = np.linspace(-hl, hl, max(2, int(2 * hl / cell) + 1))
    b = np.linspace(-hw, hw, max(2, int(2 * hw / cell) + 1))
    A, B = np.meshgrid(a, b)
    x = box.cx[i] + A.ravel() * box.ux[i] - B.ravel() * box.uy[i]
    y = box.cy[i] + A.ravel() * box.uy[i] + B.ravel() * box.ux[i]
    ij = np.floor((np.column_stack([x, y]) - origin) / cell).astype(np.int64)
    ok = (ij[:, 0] >= 0) & (ij[:, 1] >= 0) & (ij[:, 0] < grid.shape[0]) & (ij[:, 1] < grid.shape[1])
    if not ok.any():
        return 0.0
    hits = np.zeros(len(ij), dtype=bool)
    hits[ok] = grid[ij[ok, 0], ij[ok, 1]]
    return float(hits.mean())


def _faces_offset(boxes: Boxes, i: int, pts: np.ndarray) -> dict[str, Any] | None:
    """Where a wall's faces really are, from the scan points across it: one or two faces found, how far off."""
    hl, hw = boxes.hl[i], boxes.hw[i]
    dx, dy = pts[:, 0] - boxes.cx[i], pts[:, 1] - boxes.cy[i]
    a = dx * boxes.ux[i] + dy * boxes.uy[i]
    b = -dx * boxes.uy[i] + dy * boxes.ux[i]
    keep = (np.abs(a) <= hl - min(150, hl * 0.3)) & (pts[:, 2] > boxes.z0[i] + 150) & (pts[:, 2] < boxes.z1[i] - 150)
    b = b[keep]
    if len(b) < 20:
        return None
    c1, c2 = float(np.percentile(b, 5)), float(np.percentile(b, 95))
    if c2 - c1 < 1:
        c1, c2 = -hw, hw
    for _ in range(10):
        near1 = np.abs(b - c1) <= np.abs(b - c2)
        if near1.all() or (~near1).all():
            break
        c1, c2 = float(np.median(b[near1])), float(np.median(b[~near1]))
    near1 = np.abs(b - c1) <= np.abs(b - c2)
    n1, n2 = int(near1.sum()), int((~near1).sum())
    both = min(n1, n2) >= max(10, 0.15 * len(b)) and c2 - c1 > 20
    if both:
        return {"faces": 2, "centre_offset_mm": round((c1 + c2) / 2, 0), "thickness_mm": round(c2 - c1, 0),
                "drawn_thickness_mm": round(2 * hw, 0), "face_offsets_mm": [round(c1 + hw, 0), round(c2 - hw, 0)]}
    c = float(np.median(b))
    return {"faces": 1, "face_offset_mm": round(abs(c) - hw, 0), "drawn_thickness_mm": round(2 * hw, 0)}


def compare(boxes: Boxes, dist: Distancer, placed: np.ndarray, tolerance: float, storeys: list[tuple[float, float]],
            step: Callable[[str, float], None]) -> tuple[list[dict[str, Any]], dict[str, np.ndarray]]:
    q = dist.query(placed)
    sd = q["sd"]
    nearest = np.abs(sd)
    area = _scanned_area(placed, storeys)
    # points by plan cell, to gather each element's neighbourhood
    cell = dist.cell
    keys = dist._key(np.floor(placed[:, 0] / cell).astype(np.int64), np.floor(placed[:, 1] / cell).astype(np.int64))
    order = np.argsort(keys, kind="stable")
    sk = keys[order]
    ukeys, starts = np.unique(sk, return_index=True)
    ends = np.r_[starts[1:], len(sk)]
    per_element: dict[str, dict[str, Any]] = {}
    n = len(boxes)
    b = boxes
    for i in range(n):
        if i % 50 == 0:
            step(f"Comparing elements: {i} of {n}", i / n)
        row = b.rows[i]
        ex = abs(b.ux[i]) * b.hl[i] + abs(b.uy[i]) * b.hw[i] + ASSIGN_MM
        ey = abs(b.uy[i]) * b.hl[i] + abs(b.ux[i]) * b.hw[i] + ASSIGN_MM
        ci = np.arange(math.floor((b.cx[i] - ex) / cell), math.floor((b.cx[i] + ex) / cell) + 1)
        cj = np.arange(math.floor((b.cy[i] - ey) / cell), math.floor((b.cy[i] + ey) / cell) + 1)
        want = dist._key(np.repeat(ci, len(cj)), np.tile(cj, len(ci)))
        at = np.searchsorted(ukeys, want)
        ok = at < len(ukeys)
        ok[ok] = ukeys[at[ok]] == want[ok]
        at = at[ok]
        idx = np.concatenate([order[starts[k]:ends[k]] for k in at]) if len(at) else np.zeros(0, dtype=np.int64)
        if len(idx):
            p = placed[idx]
            dx, dy = p[:, 0] - b.cx[i], p[:, 1] - b.cy[i]
            la = dx * b.ux[i] + dy * b.uy[i]
            lb = -dx * b.uy[i] + dy * b.ux[i]
            qa, qb, qc = np.abs(la) - b.hl[i], np.abs(lb) - b.hw[i], np.abs(p[:, 2] - b.zc[i]) - b.hz[i]
            d = (np.sqrt(np.maximum(qa, 0) ** 2 + np.maximum(qb, 0) ** 2 + np.maximum(qc, 0) ** 2)
                 + np.minimum(np.maximum(np.maximum(qa, qb), qc), 0))
            if b.volume[i]:
                d = np.maximum(d, 0.0)
            # the element's points: within reach, and it is (one of) the nearest elements to them
            mine = (np.abs(d) <= ASSIGN_MM) & (np.abs(d) <= nearest[idx] + 5.0)
            idx, d = idx[mine], d[mine]
        else:
            d = np.zeros(0)
        cov_loose, cov_tight, scanned = _coverage(b, i, placed[idx], d, tolerance, area)
        result = {
            "kind": row["kind"], "points": int(len(idx)), "coverage": round(cov_loose, 3),
            "coverage_tight": round(cov_tight, 3), "scanned_area": round(scanned, 2),
        }
        if len(d):
            ad = np.abs(d)
            result.update(median_mm=round(float(np.median(ad)), 1), p90_mm=round(float(np.percentile(ad, 90)), 1),
                          signed_median_mm=round(float(np.median(d)), 1))
        faces = _faces_offset(b, i, placed[idx]) if row["kind"] in ("wall", "column") and len(idx) >= 20 else None
        if faces:
            result["faces"] = faces
        result["status"], result["reason"] = _status(row, result, tolerance)
        key = row["id"]
        if key in per_element:                    # a slab made of several rectangles: combine
            per_element[key] = _merge(per_element[key], result, tolerance, row)
        else:
            per_element[key] = result
    elements = []
    first_row = {}
    for r in b.rows:
        first_row.setdefault(r["id"], r)
    for key, res in per_element.items():
        row = first_row[key]
        elements.append({"element_id": key, "title": row["title"], "type": row["type"], "component": row["component"],
                         "level": row["level"], "sheet": row["sheet"], "tag": row["tag"], **res,
                         "uncertain_geometry": row.get("height_status") in ("assumed_typical", "display_only")
                         or row.get("detected_by") == "room_furnishing"})
    return elements, {"sd": sd, "owner": q["box"]}


def _occupancy(boxes: Boxes, i: int, pts: np.ndarray, d: np.ndarray, tolerance: float) -> float:
    hl, hw = boxes.hl[i], boxes.hw[i]
    cell = 250.0
    na, nb = max(1, int(2 * hl / cell)), max(1, int(2 * hw / cell))
    if not len(pts):
        return 0.0
    near = pts[np.abs(d) <= tolerance * 1.5]
    if not len(near):
        return 0.0
    dx, dy = near[:, 0] - boxes.cx[i], near[:, 1] - boxes.cy[i]
    a = np.clip(((dx * boxes.ux[i] + dy * boxes.uy[i]) + hl) / (2 * hl) * na, 0, na - 1).astype(int)
    b = np.clip(((-dx * boxes.uy[i] + dy * boxes.ux[i]) + hw) / (2 * hw) * nb, 0, nb - 1).astype(int)
    return float(len(np.unique(a * nb + b)) / (na * nb))


def _status(row: dict[str, Any], r: dict[str, Any], tol: float) -> tuple[str, str]:
    if row.get("detected_by") == "room_furnishing":
        return "not_checked", "typical furniture for the room (not drawn), so there is nothing to check"
    cov, tight, scanned = r["coverage"], r["coverage_tight"], r["scanned_area"]
    if cov < 0.1:
        if scanned < 0.7:
            return "not_scanned", f"the scan does not reach it ({scanned * 100:.0f}% of its footprint scanned)"
        return "missing", (f"its area was scanned ({scanned * 100:.0f}%) but only {cov * 100:.0f}% of its faces have "
                           "points near them: not built, removed, or hidden behind something")
    if cov < 0.3:
        return "partial", f"only {cov * 100:.0f}% of its faces are seen"
    faces = r.get("faces")
    off = None
    if faces:
        if faces["faces"] == 2:
            off = max(abs(faces["centre_offset_mm"]), abs(faces["thickness_mm"] - faces["drawn_thickness_mm"]))
        else:
            off = abs(faces["face_offset_mm"])
    med = r.get("median_mm")
    if off is not None and off > tol * 1.5:
        if faces["faces"] == 2:
            return "deviates", (f"centre line {faces['centre_offset_mm']:+.0f} mm across, {faces['thickness_mm']:.0f} mm "
                                f"thick (drawn {faces['drawn_thickness_mm']:.0f} mm)")
        return "deviates", f"its seen face lies {faces['face_offset_mm']:+.0f} mm from the drawn face"
    if tight < 0.5 * cov and (med is None or med > tol):
        return "deviates", f"seen, but most points are {med or 0:.0f} mm or more from its drawn faces"
    if med is not None and med > tol * 1.5 and row["kind"] not in ("stair", "furniture", "lift", "other"):
        return "deviates", f"points lie a median {med:.0f} mm from its drawn faces"
    return "matches", (f"{cov * 100:.0f}% of its faces seen; median distance {med:.0f} mm" if med is not None
                       else f"{cov * 100:.0f}% of its faces seen")


def _merge(a: dict[str, Any], b: dict[str, Any], tol: float, row: dict[str, Any]) -> dict[str, Any]:
    wa, wb = max(a["points"], 1), max(b["points"], 1)
    out = dict(a)
    out["points"] = a["points"] + b["points"]
    for k in ("coverage", "coverage_tight", "scanned_area"):
        out[k] = round((a[k] * wa + b[k] * wb) / (wa + wb), 3)
    for k in ("median_mm", "p90_mm", "signed_median_mm"):
        if k in a and k in b:
            out[k] = round((a[k] * wa + b[k] * wb) / (wa + wb), 1)
        elif k in b:
            out[k] = b[k]
    out["status"], out["reason"] = _status(row, out, tol)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Objects in the scan, not in the model
# ---------------------------------------------------------------------------------------------------------------

def extra_objects(boxes: Boxes, placed: np.ndarray, sd: np.ndarray, storeys: list[dict[str, Any]],
                  rooms: list[dict[str, Any]], flip: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    # inside the building: over a floor slab (grown by 1 m) and between the lowest and highest element
    slabs = [i for i, k in enumerate(boxes.kind) if k == "slab"]
    zlo = min(boxes.z0) - 500
    zhi = max(boxes.z1) + 500
    if slabs:
        cell = 500.0
        x0 = float(np.min(boxes.cx[slabs] - boxes.hl[slabs])) - 2000
        y0 = float(np.min(boxes.cy[slabs] - boxes.hw[slabs])) - 2000
        nx = int((np.max(boxes.cx[slabs] + boxes.hl[slabs]) + 2000 - x0) / cell) + 1
        ny = int((np.max(boxes.cy[slabs] + boxes.hw[slabs]) + 2000 - y0) / cell) + 1
        grid = np.zeros((nx, ny), dtype=bool)
        for i in slabs:
            i0, i1 = int((boxes.cx[i] - boxes.hl[i] - 1000 - x0) / cell), int((boxes.cx[i] + boxes.hl[i] + 1000 - x0) / cell)
            j0, j1 = int((boxes.cy[i] - boxes.hw[i] - 1000 - y0) / cell), int((boxes.cy[i] + boxes.hw[i] + 1000 - y0) / cell)
            grid[max(i0, 0):i1 + 1, max(j0, 0):j1 + 1] = True
        gi = np.floor((placed[:, 0] - x0) / cell).astype(np.int64)
        gj = np.floor((placed[:, 1] - y0) / cell).astype(np.int64)
        ok = (gi >= 0) & (gj >= 0) & (gi < nx) & (gj < ny)
        over = np.zeros(len(placed), dtype=bool)
        over[ok] = grid[gi[ok], gj[ok]]
    else:
        over = np.ones(len(placed), dtype=bool)
    inside = over & (placed[:, 2] >= zlo) & (placed[:, 2] <= zhi)
    far = (~np.isfinite(sd)) | (np.abs(sd) > EXTRA_MM)
    stats = {"outside_building_share": round(float((~inside).mean()), 3),
             "not_in_model_share": round(float((far & inside).mean()), 3)}
    pts = placed[far & inside]
    if len(pts) < 50:
        return [], stats
    size = 200.0
    ijk = np.floor(pts / size).astype(np.int64)
    uniq, inv, counts = np.unique(ijk, axis=0, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    index = {tuple(v): k for k, v in enumerate(map(tuple, uniq))}
    label = np.full(len(uniq), -1, dtype=np.int64)
    clusters = []
    for start in range(len(uniq)):
        if label[start] >= 0:
            continue
        cid = len(clusters)
        label[start] = cid
        queue, members = deque([start]), [start]
        while queue:
            v = uniq[queue.popleft()]
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        k = index.get((v[0] + dx, v[1] + dy, v[2] + dz))
                        if k is not None and label[k] < 0:
                            label[k] = cid
                            queue.append(k)
                            members.append(k)
        clusters.append(members)
    point_label = label[inv]
    out = []
    for cid, members in enumerate(clusters):
        n_pts = int(counts[members].sum())
        if n_pts < 40 or len(members) < 4:
            continue
        p = pts[point_label == cid]
        lo, hi = p.min(axis=0), p.max(axis=0)
        dims = hi - lo
        if max(dims) < 300:
            continue
        ext = sorted(dims[:2])
        storey = next((s for s in storeys if s["base"] - 200 <= lo[2] < s["base"] + s["height"]), None)
        guess = "object"
        if dims[2] >= 1500 and ext[0] <= 450 and ext[1] >= 1000:
            guess = "possible wall or partition"
        elif storey and lo[2] > storey["base"] + storey["height"] - 1200 and dims[2] < 1200:
            guess = "near the ceiling (services, ducts or a false ceiling?)"
        elif dims[2] >= 1200:
            guess = "large object"
        centre = (lo + hi) / 2
        room = _room_at(rooms, centre[0], centre[1] * flip, storey)
        out.append({
            "id": f"extra-{len(out) + 1}", "guess": guess, "points": n_pts,
            "centre_mm": [round(float(v), 0) for v in centre], "size_mm": [round(float(v), 0) for v in dims],
            "min_mm": [round(float(v), 0) for v in lo], "max_mm": [round(float(v), 0) for v in hi],
            "level": storey["level"] if storey else None, "room": room,
            "volume_m3": round(float(np.prod(np.maximum(dims, 50)) / 1e9), 2),
        })
    out.sort(key=lambda o: (o["guess"] != "possible wall or partition", -o["volume_m3"]))
    for k, o in enumerate(out):
        o["id"] = f"extra-{k + 1}"
    stats["objects"] = len(out)
    return out[:150], stats


def _room_at(rooms, x, y_model, storey) -> str | None:
    best, area = None, None
    for r in rooms or []:
        b = r.get("bounds_mm")
        if not b or (storey and (r.get("storey") or {}).get("placement_id") != storey.get("placement_id")):
            continue
        if b[0] <= x <= b[2] and b[1] <= y_model <= b[3]:
            a = (b[2] - b[0]) * (b[3] - b[1])
            if area is None or a < area:
                best, area = r.get("name"), a
    return best


# ---------------------------------------------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------------------------------------------

def run_check(model: dict[str, Any], scan_path: Path, out_dir: Path, options: dict[str, Any],
              step: Callable[[str, str, float | None], None], scan_name: str = "") -> dict[str, Any]:
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    tolerance = float(options.get("tolerance_mm") or TOLERANCE_MM)
    preview = options.get("mode") == "preview"       # place the scan on the model, compare nothing
    log: list[str] = []

    step("read", "Reading the scan…", 0.0)
    cloud = scan_io.read_scan(scan_path, progress=lambda f: step("read", f"Reading the scan: {f * 100:.0f}%", f))
    log.append(f"read {len(cloud.points):,} of {cloud.total_points:,} points ({cloud.file_format})")
    log += cloud.notes

    step("prepare", "Working out units and the up direction…", 0.1)
    boxes = model_boxes(model)
    if not len(boxes):
        raise ValueError("The model has no elements to compare. Generate the 3D model first.")
    flip = -1.0 if (model.get("coordinate_system") or {}).get("y_axis") == "plan down" else 1.0
    model_extent = float(max(np.ptp(boxes.cx), np.ptp(boxes.cy))) + 1.0
    unit = options.get("units") or "auto"
    if unit == "auto":
        unit, unit_reason = detect_units(cloud.points, cloud.units_hint, model_extent)
    else:
        unit_reason = "chosen in the scan check"
    pts = cloud.points * UNIT_SCALES[unit]
    up = options.get("up") or "auto"
    if up == "auto" and cloud.file_format.split()[0] in ("E57", "LAS", "LAZ"):
        up, up_reason = "z", "the Z axis (E57 and LAS scans are Z-up)"
    elif up == "auto":
        up, up_reason = detect_up(pts)
    else:
        up_reason = "chosen in the scan check"
    pts = to_z_up(pts, up)
    voxel = 30.0
    thin_rgb = None
    while True:
        if cloud.colors is not None and len(cloud.colors) == len(pts):
            thin, weight, thin_rgb = voxel_centroids(pts, voxel, cloud.colors)
        else:
            thin, weight = voxel_centroids(pts, voxel)
        if len(thin) <= 3_000_000:
            break
        voxel *= 1.5
    log.append(f"units: {UNIT_NAMES[unit]} ({unit_reason}); up: {up_reason}; thinned to {len(thin):,} points "
               f"({voxel:.0f} mm voxels)")
    if preview or not options.get("pipes", True):
        del pts

    step("align", "Placing the scan on the model…", 0.0)
    dist = Distancer(boxes)
    levels = sorted({float(s.get("base_elevation_mm") or 0) for s in model.get("storeys") or []}
                    | {float(s.get("elevation_mm") or 0) for s in model.get("slabs") or []})
    mode = options.get("alignment") or "auto"
    placement, align_info = place_scan(boxes, dist, thin, mode, levels or [0.0], log,
                                       lambda text, f: step("align", text, f))
    placed = placement.apply(thin)
    q = dist.query(placed)
    near = np.abs(q["sd"]) <= 50
    rms = float(np.sqrt(np.mean(q["sd"][near] ** 2))) if near.any() else None
    alignment = {**align_info, **placement.as_dict(), "units": unit, "units_reason": unit_reason, "up": up,
                 "within_50mm_share": round(float(near.mean()), 3),
                 "within_25mm_share": round(float((np.abs(q["sd"]) <= 25).mean()), 3),
                 "rms_mm": round(rms, 1) if rms is not None else None}
    quality = "good" if near.mean() >= 0.5 else "fair" if near.mean() >= 0.3 else "poor"
    alignment["quality"] = quality
    scan_info = {"filename": scan_name or scan_path.name, "format": cloud.file_format,
                 "points_in_file": cloud.total_points, "points_read": int(len(cloud.points)),
                 "points_compared": int(len(thin)), "voxel_mm": voxel, "colors": thin_rgb is not None}
    model_info = {"fingerprint": model_fingerprint(model), "elements": len(model.get("elements") or []),
                  "source": (model.get("source") or {}).get("type")}
    settings = {"tolerance_mm": tolerance, "units": options.get("units") or "auto", "alignment": mode,
                "up": options.get("up") or "auto"}
    if preview:
        # The scan on the model as it is placed, with each point's distance to the model (for the distance colours):
        # shown at once in Scan and Scan + model; "Compare with the model" then checks every element.
        result = {
            "version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "preview": True,
            "scan": scan_info, "model": model_info, "settings": settings, "alignment": alignment,
            "summary": _preview_summary(model_info["elements"]), "elements": [], "extra_objects": [], "pipes": [],
            "fittings": [], "log": log, "seconds": round(time.time() - t0, 1),
            "status_labels": STATUS_LABELS, "status_colors": STATUS_COLORS,
        }
        _write_points(out_dir, result, placed, q["sd"], flip, thin_rgb)
        return result

    step("compare", "Comparing every element…", 0.0)
    storey_rows = []
    for s in sorted(model.get("storeys") or [], key=lambda s: s.get("base_elevation_mm") or 0):
        base = float(s.get("base_elevation_mm") or 0)
        height = float(s.get("storey_height_mm") or 3000)
        storey_rows.append({"placement_id": s.get("placement_id"), "base": base, "height": height,
                            "level": s.get("base_level_key"), "title": s.get("drawing_title")})
    # a storey's band runs from just under its floor surface to just under the next floor's surface, so the
    # ceiling (the slab's underside) belongs to the storey below
    bands = [(s["base"] - 50, (storey_rows[k + 1]["base"] if k + 1 < len(storey_rows) else s["base"] + s["height"] + 2000) - 50)
             for k, s in enumerate(storey_rows)] or [(-1e9, 1e9)]
    elements, per_point = compare(boxes, dist, placed, tolerance, bands, lambda text, f: step("compare", text, f))

    pipes, fittings = [], []
    sd_extra = per_point["sd"]
    if options.get("pipes", True):
        step("pipes", "Looking for pipes…", 0.0)
        pipes, fittings = find_pipes(pts, placement, placed, per_point["sd"], boxes, dist, storey_rows, log,
                                     lambda text, f: step("pipes", text, f))
        del pts
        if pipes:       # the points on the pipes found are not "not in the model" objects any more
            sd_extra = per_point["sd"].copy()
            sd_extra[scan_pipes.near_pipes(placed, pipes)] = 0.0
    # the model's own pipes (from piping drawings), each against the pipes found in the scan
    elements += compare_model_pipes(model, pipes, placed, bands, tolerance, flip)
    step("extra", "Looking for what the model does not have…", 0.2)
    extras, extra_stats = extra_objects(boxes, placed, sd_extra, storey_rows, model.get("rooms") or [], flip)

    step("report", "Writing the report…", 0.3)
    counts = {k: 0 for k in STATUS_LABELS}
    for e in elements:
        counts[e["status"]] += 1
    checked = [e for e in elements if e["status"] not in ("not_checked",)]
    seen = [e for e in checked if e["status"] in ("matches", "deviates")]
    dev = np.abs(per_point["sd"][np.abs(per_point["sd"]) <= ASSIGN_MM])
    by_level = {}
    for e in elements:
        lv = by_level.setdefault(e["level"] or "—", {k: 0 for k in STATUS_LABELS})
        lv[e["status"]] += 1
    summary = {
        "elements": len(elements), "counts": counts,
        "verified_share": round(counts["matches"] / max(len(seen), 1), 3),
        "scanned_share": round(len([e for e in checked if e["status"] != "not_scanned"]) / max(len(checked), 1), 3),
        "deviation_mm": {"median": round(float(np.median(dev)), 1) if len(dev) else None,
                         "p95": round(float(np.percentile(dev, 95)), 1) if len(dev) else None},
        "extra_objects": len(extras), **extra_stats,
        "pipes": _pipe_summary(pipes, fittings, elements),
        "uncertain_geometry": sum(1 for e in elements if e["uncertain_geometry"]),
        "by_level": by_level,
    }
    result = {
        "version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scan": scan_info, "model": model_info, "settings": settings, "alignment": alignment, "summary": summary, "elements": elements, "extra_objects": extras,
        "pipes": pipes, "fittings": fittings,
        "log": log, "seconds": round(time.time() - t0, 1),
        "status_labels": STATUS_LABELS, "status_colors": STATUS_COLORS,
    }
    _write_outputs(out_dir, result, placed, per_point["sd"], boxes, flip, model, thin_rgb)
    step("report", "Done", 1.0)
    return result


def find_pipes(pts: np.ndarray, placement: "Placement", placed: np.ndarray, sd: np.ndarray, boxes: Boxes,
               dist: "Distancer", storeys: list[dict[str, Any]], log: list[str],
               progress: Callable[[str, float], None]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pipes in the scan points the model does not explain (see scan_pipes). Searched at full resolution, but only
    where the thinned scan has points away from the model."""
    far = (~np.isfinite(sd)) | (np.abs(sd) > scan_pipes.CANDIDATE_MM)
    if far.sum() < 50:
        log.append("pipes: every point is on the model")
        return [], []
    cell = 250.0
    def code(p: np.ndarray) -> np.ndarray:
        k = np.floor(p / cell).astype(np.int64) + (1 << 20)
        return (k[:, 0] << 42) | (k[:, 1] << 21) | k[:, 2]
    wanted = np.unique(code(placed[far]))
    keep = np.zeros(len(pts), dtype=bool)
    for a in range(0, len(pts), 2_000_000):
        chunk = placement.apply(pts[a:a + 2_000_000])
        keep[a:a + 2_000_000] = np.isin(code(chunk), wanted)
    candidates = placement.apply(pts[keep])

    def explained(p: np.ndarray) -> np.ndarray:
        d = dist.query(p)["sd"]
        return np.isfinite(d) & (np.abs(d) <= scan_pipes.CANDIDATE_MM)

    equipment = [{"cx": boxes.cx[i], "cy": boxes.cy[i], "ux": boxes.ux[i], "uy": boxes.uy[i], "hl": boxes.hl[i],
                  "hw": boxes.hw[i], "z0": boxes.z0[i], "z1": boxes.z1[i],
                  "title": f"{boxes.rows[i]['component']}" + (f" {boxes.rows[i]['tag']}" if boxes.rows[i].get("tag") else "")}
                 for i, k in enumerate(boxes.kind) if k in ("furniture", "other")]
    levels = [{"base": s["base"], "level": s["level"]} for s in storeys]
    found = scan_pipes.detect_pipes(candidates, explained, _model_angle(boxes), log, progress, equipment, levels)
    return found["pipes"], found["fittings"]


PIPE_REACH_MM = 400.0


def _direction_words(v: np.ndarray) -> str:
    """'300 mm east, 20 mm up' for the larger parts of an offset (drawing frame: x east, y north, z up)."""
    words = []
    for k, (plus, minus) in enumerate((("east", "west"), ("north", "south"), ("up", "down"))):
        if abs(v[k]) >= 15:
            words.append(f"{abs(v[k]):.0f} mm {plus if v[k] > 0 else minus}")
    return ", ".join(words) or "less than 15 mm"


def compare_model_pipes(model: dict[str, Any], pipes: list[dict[str, Any]], placed: np.ndarray,
                        bands: list[tuple[float, float]], tolerance: float, flip: float) -> list[dict[str, Any]]:
    """
    Each pipe of the model (from a piping drawing) against the pipe runs found in the scan: found where drawn
    (matches), found but off its drawn position or another size (deviates), found along only part of it (partial),
    not found though its area was scanned (missing), or outside the scanned area. Scan pipes that match a model pipe
    are marked with it (model_element), so they are not reported as missing from the model.
    """
    modelled = [e for e in model.get("elements") or [] if e.get("element_type") == "pipe" and e.get("pipe")]
    if not modelled:
        return []
    area = _scanned_area(placed, bands) if len(placed) else None
    scan = []
    for q in pipes:
        s0, s1 = np.asarray(q["start_mm"], float), np.asarray(q["end_mm"], float)
        u = s1 - s0
        n = np.linalg.norm(u)
        if n > 1:
            scan.append((q, s0, u / n, n))
    best_for_scan: dict[str, tuple[float, str, float]] = {}
    rows = []
    for e in modelled:
        info = e["pipe"]
        a = np.asarray(info["start_mm"], float) * [1.0, flip, 1.0]
        b = np.asarray(info["end_mm"], float) * [1.0, flip, 1.0]
        axis = b - a
        length = float(np.linalg.norm(axis))
        if length < 1:
            continue
        ua = axis / length
        dm = float(info["diameter_mm"])
        reach = max(PIPE_REACH_MM, 2 * dm)
        hits = []
        for q, s0, us, ls in scan:
            if abs(float(ua @ us)) < 0.99:
                continue
            t0, t1 = sorted(((s0 - a) @ ua, (s0 + us * ls - a) @ ua))
            lo, hi = max(0.0, t0), min(length, t1)
            overlap = hi - lo
            if overlap < min(500.0, 0.3 * min(length, ls)):
                continue
            pm = a + ua * (lo + hi) / 2
            ps = s0 + us * float((pm - s0) @ us)
            offset = ps - pm
            if np.linalg.norm(offset) > reach:
                continue
            hits.append((q, lo, hi, offset))
        eid = e["element_id"]
        row = {"element_id": eid, "title": _title(e), "type": "pipe", "component": e.get("component") or "pipe",
               "level": (e.get("storey") or {}).get("base_level_key"), "sheet": e.get("drawing_title"), "tag": None,
               "kind": "pipe", "uncertain_geometry": e.get("height_status") == "assumed_typical"}
        drawn = {"start_mm": [round(float(v), 1) for v in a], "end_mm": [round(float(v), 1) for v in b],
                 "diameter_mm": dm, "nominal": info.get("nominal"), "service": info.get("service")}
        if hits:
            spans = sorted((lo, hi) for _, lo, hi, _ in hits)
            covered, cur_lo, cur_hi = 0.0, spans[0][0], spans[0][1]
            for lo, hi in spans[1:]:
                if lo > cur_hi:
                    covered += cur_hi - cur_lo
                    cur_lo, cur_hi = lo, hi
                else:
                    cur_hi = max(cur_hi, hi)
            covered = min(1.0, (covered + cur_hi - cur_lo) / length)
            weight = np.array([hi - lo for _, lo, hi, _ in hits])
            offset = np.average(np.array([o for *_, o in hits]), axis=0, weights=weight)
            off = float(np.linalg.norm(offset))
            measured = float(np.average([q["diameter_mm"] for q, *_ in hits], weights=weight))
            main = max(hits, key=lambda h: h[2] - h[1])[0]
            size_ok = main["nominal"] == info.get("nominal") or abs(measured - dm) <= max(6.0, 0.08 * dm)
            for q, lo, hi, o in hits:
                score = (hi - lo) / (1.0 + float(np.linalg.norm(o)) / 100.0)
                if score > best_for_scan.get(q["id"], (0.0, "", 0.0))[0]:
                    best_for_scan[q["id"]] = (score, eid, float(np.linalg.norm(o)))
            found = ", ".join(q["id"] for q, *_ in hits)
            if covered < 0.3:
                status, reason = "partial", f"found in the scan along only {covered * 100:.0f}% of its length ({found})"
            elif off > max(1.5 * tolerance, 45.0):
                status, reason = "deviates", (f"the pipe found in the scan ({found}, {main['nominal']}) runs "
                                              f"{_direction_words(offset)} of where it is drawn")
            elif not size_ok:
                status, reason = "deviates", (f"found where drawn, but measures {main['nominal']} (Ø {measured:.0f} mm); "
                                              f"drawn {info.get('nominal')} (Ø {dm:.0f} mm)")
            else:
                status, reason = "matches", (f"found in the scan ({found}): centre line within {off:.0f} mm, Ø {measured:.0f} mm "
                                             f"(drawn {dm:.0f}), {covered * 100:.0f}% of its length seen")
            row.update(points=int(sum(q.get("points", 0) for q, *_ in hits)), coverage=round(covered, 3),
                       coverage_tight=round(covered if off <= tolerance * 1.5 else 0.0, 3), scanned_area=1.0,
                       median_mm=round(off, 1), signed_median_mm=round(off, 1), status=status, reason=reason,
                       pipe={**drawn, "found": [q["id"] for q, *_ in hits], "offset_mm": [round(float(v), 1) for v in offset],
                             "measured_diameter_mm": round(measured, 1), "measured_nominal": main["nominal"]})
        else:
            scanned = 0.0
            if area is not None:
                origin, cell, maps = area
                ts = np.linspace(0, 1, max(2, int(length / 250) + 1))
                pts = a + np.outer(ts, axis)
                hits_area = []
                for p in pts:
                    grid = next((g for lo, hi, g in maps if lo <= p[2] < hi), None)
                    ij = np.floor((p[:2] - origin) / cell).astype(int)
                    hits_area.append(grid is not None and 0 <= ij[0] < grid.shape[0] and 0 <= ij[1] < grid.shape[1]
                                     and bool(grid[ij[0], ij[1]]))
                scanned = float(np.mean(hits_area))
            if scanned < 0.5:
                status, reason = "not_scanned", f"the scan does not reach it ({scanned * 100:.0f}% of its run scanned)"
            else:
                status, reason = "missing", (f"its area was scanned ({scanned * 100:.0f}%) but no pipe was found along it "
                                             f"(within {reach:.0f} mm): not built, re-routed, or hidden behind something")
            row.update(points=0, coverage=0.0, coverage_tight=0.0, scanned_area=round(scanned, 2), status=status,
                       reason=reason, pipe={**drawn, "found": []})
        rows.append(row)
    titles = {r["element_id"]: r["title"] for r in rows}
    for q in pipes:
        hit = best_for_scan.get(q["id"])
        if hit:
            q["model_element"], q["model_title"], q["model_offset_mm"] = hit[1], titles.get(hit[1]), round(hit[2], 1)
    return rows


def _pipe_summary(pipes: list[dict[str, Any]], fittings: list[dict[str, Any]],
                  elements: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    by_size: dict[str, dict[str, float]] = {}
    for q in pipes:
        row = by_size.setdefault(q["nominal"], {"runs": 0, "length_m": 0.0})
        row["runs"] += 1
        row["length_m"] = round(float(row["length_m"] + q["length_mm"] / 1000), 1)
    return {"runs": len(pipes), "length_m": round(float(sum(q["length_mm"] for q in pipes)) / 1000, 1),
            "fittings": len(fittings), "by_size": by_size,
            "high_confidence": sum(1 for q in pipes if q["confidence"] == "high"),
            # the model's own pipes (from piping drawings) and how they compare
            "modelled": dict(Counter(e["status"] for e in elements or [] if e.get("kind") == "pipe"),
                             pipes=sum(1 for e in elements or [] if e.get("kind") == "pipe")),
            "not_in_model": sum(1 for q in pipes if not q.get("model_element"))}


def _preview_summary(elements: int) -> dict[str, Any]:
    """The summary of a scan placed on the model and not compared: no element results yet."""
    return {"preview": True, "elements": elements, "counts": {}, "extra_objects": 0}


def _write_outputs(out_dir: Path, result: dict[str, Any], placed: np.ndarray, sd: np.ndarray, boxes: Boxes,
                   flip: float, model: dict[str, Any], rgb: np.ndarray | None = None) -> None:
    _write_points(out_dir, result, placed, sd, flip, rgb)
    with (out_dir / "elements.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Element ID", "Element", "Type", "Level", "Sheet", "Status", "Reason", "Faces seen %",
                    "Within tolerance %", "Median distance mm", "90% within mm", "Signed median mm", "Points",
                    "Geometry assumed"])
        for e in sorted(result["elements"], key=_status_order):
            w.writerow([e["element_id"], e["title"], e["type"], e["level"] or "", e["sheet"] or "",
                        STATUS_LABELS[e["status"]], e["reason"], round(e["coverage"] * 100),
                        round(e["coverage_tight"] * 100), e.get("median_mm", ""), e.get("p90_mm", ""),
                        e.get("signed_median_mm", ""), e["points"], "yes" if e["uncertain_geometry"] else ""])
    write_pipes_csv(out_dir / "pipes.csv", result.get("pipes") or [], result.get("fittings") or [])
    (out_dir / "report.html").write_text(render_report(result, boxes, flip), encoding="utf-8")


def _write_points(out_dir: Path, result: dict[str, Any], placed: np.ndarray, sd: np.ndarray, flip: float,
                  rgb: np.ndarray | None = None) -> None:
    """result.json, and the scan's points for the 3D view (points.bin, colors.bin)."""
    (out_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    # points for the viewer: the model frame (plan Y flipped back), distance in mm (1e6: not near the model);
    # with the scan's colours, colors.bin holds each of them as R, G, B bytes, in the same order
    rng = np.random.default_rng(17)
    take = rng.choice(len(placed), min(len(placed), VIEWER_POINTS), replace=False)
    pts = placed[take]
    d = sd[take]
    d = np.where(np.isfinite(d), d, 1e6)
    arr = np.column_stack([pts[:, 0], pts[:, 1] * flip, pts[:, 2], d]).astype("<f4")
    (out_dir / "points.bin").write_bytes(arr.tobytes())
    if rgb is not None and len(rgb) == len(placed):
        (out_dir / "colors.bin").write_bytes(np.ascontiguousarray(rgb[take], dtype=np.uint8).tobytes())


PIPE_COLUMNS = ["Pipe ID", "Nominal size", "Outside diameter mm", "Length m", "Seen length m", "Orientation",
                "Fall %", "Level", "Height above floor m", "Start x m", "Start y m", "Start z m", "End x m", "End y m",
                "End z m", "Circumference seen deg", "Length seen %", "Fit RMS mm", "Confidence", "Connects to",
                "Fittings", "Size matches a standard pipe", "In the model"]


def pipe_rows(pipes: list[dict[str, Any]], fittings: list[dict[str, Any]]) -> list[list[Any]]:
    """One row per pipe found in the scan (drawing coordinates, metres)."""
    at: dict[str, list[str]] = {}
    for f in fittings:
        for pid in f["pipes"]:
            at.setdefault(pid, []).append(f["kind"])
    rows = []
    for q in pipes:
        s, e = q["start_mm"], q["end_mm"]
        rows.append([q["id"], q["nominal"], q["diameter_mm"], round(q["length_mm"] / 1000, 3),
                     round(q["seen_length_mm"] / 1000, 3), q["orientation"],
                     q["slope_pct"] if q["orientation"] == "falling" else "", _level(q["level"]),
                     round(q["height_above_floor_mm"] / 1000, 3) if q.get("height_above_floor_mm") is not None else "",
                     *(round(v / 1000, 3) for v in s), *(round(v / 1000, 3) for v in e), q["arc_deg"],
                     round(q["observed_fraction"] * 100), q["fit_rms_mm"], q["confidence"],
                     "; ".join(q["connects_to"]),
                     ", ".join(f"{k} × {n}" if n > 1 else k for k, n in sorted(Counter(at.get(q["id"], [])).items())),
                     "yes" if q["nominal_match"] else "no",
                     f"{q['model_title']} ({q['model_offset_mm']:.0f} mm off)" if q.get("model_element") else "not in the model"])
    return rows


def write_pipes_csv(path: Path, pipes: list[dict[str, Any]], fittings: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(PIPE_COLUMNS)
        w.writerows(pipe_rows(pipes, fittings))


def _status_order(e: dict[str, Any]) -> tuple:
    rank = {"deviates": 0, "missing": 1, "partial": 2, "matches": 3, "not_scanned": 4, "not_checked": 5}
    return rank[e["status"]], e["level"] or "", e["title"]


# ---------------------------------------------------------------------------------------------------------------
# The HTML report
# ---------------------------------------------------------------------------------------------------------------

def _plan_svg(result: dict[str, Any], boxes: Boxes, level: str | None, extras: list[dict[str, Any]],
              pipes: list[dict[str, Any]] | None = None) -> str:
    status = {e["element_id"]: e["status"] for e in result["elements"]}
    polys = []
    xs, ys = [], []
    for i, row in enumerate(boxes.rows):
        if row["kind"] == "slab" or row["level"] != level or row["kind"] == "furniture":
            continue
        cx, cy, ux, uy, hl, hw = boxes.cx[i], boxes.cy[i], boxes.ux[i], boxes.uy[i], boxes.hl[i], boxes.hw[i]
        corners = [(cx + a * ux - b * uy, cy + a * uy + b * ux) for a, b in ((-hl, -hw), (hl, -hw), (hl, hw), (-hl, hw))]
        xs += [c[0] for c in corners]; ys += [c[1] for c in corners]
        polys.append((corners, STATUS_COLORS[status.get(row["id"], "not_checked")]))
    if not polys:
        return ""
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    pad = max(x1 - x0, y1 - y0) * 0.03
    w, h = x1 - x0 + 2 * pad, y1 - y0 + 2 * pad
    parts = [f'<svg viewBox="{x0 - pad:.0f} {-y1 - pad:.0f} {w:.0f} {h:.0f}" class="plan">']
    for corners, color in polys:
        pts = " ".join(f"{x:.0f},{-y:.0f}" for x, y in corners)
        parts.append(f'<polygon points="{pts}" fill="{color}" />')
    # the model's pipes in their result's colour, then the scan's pipes that are not in the model (cyan)
    drawn = [(e["pipe"], STATUS_COLORS[e["status"]]) for e in result["elements"]
             if e.get("kind") == "pipe" and e.get("level") == level and e.get("pipe")]
    found = [(q, "#06b6d4") for q in pipes or [] if q.get("level") == level and not q.get("model_element")]
    for q, colour in drawn + found:
        (ax, ay, _), (bx, by, _) = q["start_mm"], q["end_mm"]
        width = max(q["diameter_mm"], max(w, h) * 0.004)
        if math.hypot(bx - ax, by - ay) < width:              # a riser, seen end on
            parts.append(f'<circle cx="{ax:.0f}" cy="{-ay:.0f}" r="{width:.0f}" fill="{colour}" />')
        else:
            parts.append(f'<line x1="{ax:.0f}" y1="{-ay:.0f}" x2="{bx:.0f}" y2="{-by:.0f}" stroke="{colour}" '
                         f'stroke-width="{width:.0f}" stroke-linecap="round" />')
    for o in extras:
        if o.get("level") != level:
            continue
        (ax, ay, _), (bx, by, _) = o["min_mm"], o["max_mm"]
        parts.append(f'<rect x="{ax:.0f}" y="{-by:.0f}" width="{bx - ax:.0f}" height="{by - ay:.0f}" fill="none" '
                     f'stroke="#d946ef" stroke-width="{max(w, h) * 0.003:.0f}" />')
    parts.append("</svg>")
    return "".join(parts)


def render_report(result: dict[str, Any], boxes: Boxes, flip: float) -> str:
    esc = html.escape
    s, a, sc = result["summary"], result["alignment"], result["scan"]
    counts = s["counts"]
    chips = "".join(
        f'<div class="chip"><span style="background:{STATUS_COLORS[k]}"></span><b>{counts[k]}</b> {esc(STATUS_LABELS[k])}</div>'
        for k in ("matches", "deviates", "partial", "missing", "not_scanned", "not_checked") if counts.get(k))
    issues = [e for e in sorted(result["elements"], key=_status_order) if e["status"] in ("deviates", "missing", "partial")]

    def row(e):
        dist = f'{e["median_mm"]:.0f}' if e.get("median_mm") is not None else "—"
        return (f'<tr><td><span class="dot" style="background:{STATUS_COLORS[e["status"]]}"></span>{esc(STATUS_LABELS[e["status"]])}</td>'
                f'<td><b>{esc(e["title"])}</b><div class="muted">{esc(e["element_id"])}</div></td><td>{esc(_level(e["level"]))}</td>'
                f'<td>{esc(_sheet(e["sheet"]))}</td><td>{esc(e["reason"])}{" <span class=warn>(geometry assumed)</span>" if e["uncertain_geometry"] else ""}</td>'
                f'<td class="num">{e["coverage"] * 100:.0f}%</td><td class="num">{dist}</td></tr>')
    rows = "".join(row(e) for e in issues[:400])
    more = f'<p class="muted">{len(issues) - 400} more in elements.csv.</p>' if len(issues) > 400 else ""
    extras = result["extra_objects"]
    pipes = result.get("pipes") or []
    fittings = result.get("fittings") or []
    ps = s.get("pipes") or {"runs": 0, "length_m": 0, "fittings": 0, "by_size": {}}
    pipe_rows_html = "".join(
        f'<tr><td>{esc(r[0])}</td><td><b>{esc(r[1])}</b><div class="muted">Ø {r[2]:.0f} mm</div></td>'
        f'<td>{esc(r[5])}{f" {r[6]} %" if r[6] != "" else ""}</td><td>{esc(r[7])}</td>'
        f'<td class="num">{r[3]:.2f} m<div class="muted">{r[16]}% seen</div></td>'
        f'<td class="num">{r[9]:.2f} / {r[10]:.2f} / {r[11]:.2f}<br>{r[12]:.2f} / {r[13]:.2f} / {r[14]:.2f}</td>'
        f'<td>{esc(r[18])}<div class="muted">{r[15]}° · {r[17]} mm</div></td><td>{esc(r[19] or "—")}'
        f'{f"<div class=muted>{esc(r[20])}</div>" if r[20] else ""}</td>'
        f'<td>{esc(r[22]) if r[22] != "not in the model" else "<b>not in the model</b>"}</td></tr>'
        for r in pipe_rows(pipes[:300], fittings))
    modelled = ps.get("modelled") or {}
    pipe_model_text = (
        f"The model has {modelled['pipes']} pipe run(s) from the piping drawings: "
        + ", ".join(f"{modelled[k]} {STATUS_LABELS[k].lower()}" for k in ("matches", "deviates", "partial", "missing",
                                                                           "not_scanned") if modelled.get(k))
        + f". {ps.get('not_in_model', 0)} pipe run(s) found in the scan are not in the model."
        if modelled.get("pipes") else "The model has no pipes (no piping drawing uploaded): every pipe found is new to it.")
    size_text = ", ".join(f'{esc(k)}: {v["runs"]} × {v["length_m"]:.1f} m' for k, v in sorted(
        ps["by_size"].items(), key=lambda kv: -kv[1]["length_m"]))
    extra_rows = "".join(
        f'<tr><td>{esc(o["id"])}</td><td>{esc(o["guess"])}</td><td>{esc(_level(o["level"]))}</td><td>{esc(o["room"] or "—")}</td>'
        f'<td class="num">{o["size_mm"][0] / 1000:.2f} × {o["size_mm"][1] / 1000:.2f} × {o["size_mm"][2] / 1000:.2f} m</td>'
        f'<td class="num">x {o["centre_mm"][0] / 1000:.2f} · y {o["centre_mm"][1] / 1000:.2f} · z {o["centre_mm"][2] / 1000:.2f}</td></tr>'
        for o in extras[:100])
    levels = sorted({r["level"] for r in boxes.rows if r["kind"] != "slab" and r["level"]},
                    key=lambda k: float(k.split("@")[1].replace("mm", "")) if "@" in k else 0)
    plans = "".join(
        f'<figure><figcaption>{esc(_level(lv))}</figcaption>{svg}</figure>'
        for lv in levels if (svg := _plan_svg(result, boxes, lv, extras, pipes)))
    level_rows = "".join(
        f'<tr><td>{esc(_level(lv))}</td>' + "".join(f'<td class="num">{c.get(k, 0) or "—"}</td>' for k in
                                             ("matches", "deviates", "partial", "missing", "not_scanned")) + "</tr>"
        for lv, c in sorted(s["by_level"].items()))
    dev = s["deviation_mm"]
    quality_note = {"good": "The scan sits well on the model.",
                    "fair": "The scan fits only part of the model: check the placement before relying on the results.",
                    "poor": "The scan does not fit the model well: the placement is probably wrong. Try "
                            "'Use the file's coordinates' or check the units."}[a["quality"]]
    log = "".join(f"<li>{esc(line)}</li>" for line in result["log"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Scan check · {esc(sc['filename'])}</title>
<style>
body{{font:14px/1.5 system-ui,Segoe UI,Arial,sans-serif;color:#0f172a;margin:0;background:#f8fafc}}
main{{max-width:1100px;margin:0 auto;padding:28px 24px 60px}}
h1{{font-size:24px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 10px;border-bottom:1px solid #e2e8f0;padding-bottom:6px}}
.muted{{color:#64748b;font-size:12px}} .warn{{color:#b45309}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-top:16px}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px}}
.card b{{font-size:20px;display:block}}
.chips{{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}}
.chip{{background:#fff;border:1px solid #e2e8f0;border-radius:999px;padding:4px 12px;display:flex;align-items:center;gap:6px}}
.chip span,.dot{{width:10px;height:10px;border-radius:3px;display:inline-block;margin-right:6px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;font-size:12.5px}}
th,td{{padding:6px 8px;border-bottom:1px solid #eef2f7;text-align:left;vertical-align:top}}
th{{background:#f1f5f9;font-weight:600}} td.num,th.num{{text-align:right;white-space:nowrap}}
.plans{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}}
figure{{margin:0;background:#0b1220;border-radius:10px;padding:10px}} figcaption{{color:#cbd5e1;font-size:12px;margin-bottom:6px}}
svg.plan{{width:100%;height:auto;display:block}}
.note{{background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:10px 14px;margin-top:14px}}
</style></head><body><main>
<h1>Scan check: model against the site scan</h1>
<div class="muted">{esc(sc['filename'])} · {esc(sc['format'])} · {sc['points_in_file']:,} points ({sc['points_compared']:,} compared,
{sc['voxel_mm']:.0f} mm spacing) · tolerance {result['settings']['tolerance_mm']:.0f} mm · {esc(result['created_at'])}</div>
<div class="chips">{chips}</div>
<div class="cards">
<div class="card"><b>{s['verified_share'] * 100:.0f}%</b>of the elements seen in the scan match it</div>
<div class="card"><b>{dev['median'] if dev['median'] is not None else '—'} mm</b>median distance of scan points from the model
(95% within {dev['p95'] if dev['p95'] is not None else '—'} mm)</div>
<div class="card"><b>{s['scanned_share'] * 100:.0f}%</b>of the checked elements are inside the scanned area</div>
<div class="card"><b>{s['extra_objects']}</b>objects in the scan that the model does not have</div>
<div class="card"><b>{ps['runs']}</b>pipe runs found in the scan ({ps['length_m']:.1f} m)</div>
</div>
<div class="note"><b>Placement ({a['quality']}).</b> {esc(quality_note)} Method: {esc(a['method'])}. Units: {esc(UNIT_NAMES[a['units']])};
turned {a['rotation_deg']:.2f}°, shifted {a['shift_mm'][0] / 1000:.3f} / {a['shift_mm'][1] / 1000:.3f} / {a['shift_mm'][2] / 1000:.3f} m
(x / y / z){', mirrored' if a.get('mirrored') else ''}; {a.get('within_25mm_share', 0) * 100:.1f}% of the scan points within 25 mm of the model, {a['within_50mm_share'] * 100:.0f}% within 50 mm
{f"(RMS {a['rms_mm']:.0f} mm)" if a.get('rms_mm') is not None else ''}.</div>
<h2>Plans by level</h2>
<p class="muted">Walls, columns, doors and windows coloured by result; magenta outlines: objects the model does not have;
cyan: pipes found in the scan.
Drawing coordinates, as the CAD sheets.</p>
<div class="plans">{plans}</div>
<h2>By level</h2>
<table><tr><th>Level</th><th class="num">Matches</th><th class="num">Off</th><th class="num">Partly seen</th><th class="num">Missing</th>
<th class="num">Not scanned</th></tr>{level_rows}</table>
<h2>Elements to look at ({len(issues)})</h2>
<table><tr><th>Result</th><th>Element</th><th>Level</th><th>Sheet</th><th>Finding</th><th class="num">Faces seen</th>
<th class="num">Median mm</th></tr>{rows}</table>{more}
<h2>Pipes found in the scan ({len(pipes)})</h2>
<p class="muted">Straight pipe runs measured from the scan points the model does not explain: the outside diameter from
circles fitted to the surface, the nearest standard steel size (DN), the run's direction and fall, and how much of it the
scan saw. Joins between runs (elbows and tees) are inferred where runs meet: {ps['fittings']} found. Lagged (insulated) pipes
measure over the lagging. Start and end are drawing coordinates in metres (x / y / z). {size_text or ''}</p>
<p>{esc(pipe_model_text)} The model's pipes are listed with the other elements above (their results by run).</p>
<table><tr><th>#</th><th>Size</th><th>Direction</th><th>Level</th><th class="num">Length</th><th class="num">Start · end (m)</th>
<th>Confidence</th><th>Connects to</th><th>In the model</th></tr>
{pipe_rows_html or '<tr><td colspan="9">None found.</td></tr>'}</table>
{f'<p class="muted">{len(pipes) - 300} more in pipes.csv.</p>' if len(pipes) > 300 else ''}
<h2>In the scan, not in the model ({len(extras)})</h2>
<p class="muted">Groups of points more than {EXTRA_MM:.0f} mm from every element, inside the building; groups under 300 mm or
of very few points (clutter, people, noise) are left out. {s.get('outside_building_share', 0) * 100:.0f}% of the scan lies outside
the building (site and surroundings) and is not compared.</p>
<table><tr><th>#</th><th>What it may be</th><th>Level</th><th>Room</th><th class="num">Size</th><th class="num">Centre (drawing, m)</th></tr>
{extra_rows or '<tr><td colspan="6">None found.</td></tr>'}</table>
<h2>How this was checked</h2>
<ul>{log}</ul>
<p class="muted">Each element is compared as its box in the model (walls, columns, slabs exactly; stairs, lifts and furniture by their
overall size). Each scan point belongs to the element nearest to it (within {ASSIGN_MM:.0f} mm). "Faces seen" is the share of
the element's visible faces (in 250 mm squares, between floor and ceiling) that have its points; the scan has to have
points around the element on that storey for it to count as scanned. A wall's real faces are found from its points
across it, which gives how far it is off and how thick it really is.
Missing means the area around it was scanned but it shows no points: it may also be hidden behind furniture or
storage. Furniture the model adds as typical for a room is not checked. Geometry the drawings do not give (assumed
heights, display-only items) is flagged as assumed.</p>
</main></body></html>"""


def _level(key: str | None) -> str:
    """"SSL@-7600mm" -> "SSL −7.600 m"."""
    import re
    m = re.match(r"^([A-Z]+)@([+-]?\d+(?:\.\d+)?)mm$", key or "")
    if not m:
        return key or "—"
    v = float(m.group(2)) / 1000
    return f"{m.group(1)} {'+' if v >= 0 else '−'}{abs(v):.3f} m"


def _sheet(title: str | None) -> str:
    import re
    m = re.search(r"([A-Z]{2,5}-\d{3,5})", title or "")
    return m.group(1) if m else (title or "—")


# ---------------------------------------------------------------------------------------------------------------
# Background runs and their status
# ---------------------------------------------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def out_dir(folder: Path, scan_id: str) -> Path:
    return Path(folder) / "artifacts" / "scan_check" / scan_id


def _save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for attempt in range(8):            # Windows refuses to replace a file another process has open for a moment
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def read_status(folder: Path, scan_id: str) -> dict[str, Any] | None:
    path = out_dir(folder, scan_id) / "status.json"
    status = None
    if path.is_file():
        try:
            status = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = None                       # being rewritten: use the last one seen
    if status is None and scan_id in _LIVE:
        status = json.loads(json.dumps(_LIVE[scan_id]))
    if status is None:
        return None
    if status.get("state") == "running" and scan_id not in _RUNNING:
        status["state"] = "interrupted"
    if scan_id in _RUNNING:
        _LIVE[scan_id] = status
    return status


def _status_writer(path: Path, status: dict[str, Any]) -> Callable[[str, str, float | None], None]:
    """step(key, detail, fraction) for run_check: marks the step running (the earlier ones done) and saves the
    status file at most once a second."""
    last = [0.0]

    def step(key: str, detail: str, fraction: float | None) -> None:
        seen = False
        for s in status["steps"]:
            if s["key"] == key:
                s["status"], s["detail"] = "running", detail
                if fraction is not None:
                    s["fraction"] = round(max(0.0, min(fraction, 0.99)), 3)
                seen = True
            elif not seen and s["status"] in ("pending", "running"):
                s["status"] = "done"
                s.pop("fraction", None)
        if time.time() - last[0] > 1.0:
            last[0] = time.time()
            try:
                _save(path, status)
            except OSError:
                pass
    return step


def _normal_priority() -> None:
    """Windows: run the worker at normal priority. A child process inherits a low priority class from the server
    (for example when Windows has put the server window in efficiency mode), and the check then waits behind the
    3D view and every other program."""
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x20)      # NORMAL_PRIORITY_CLASS
    except Exception:
        pass


def _worker_main(job: dict[str, Any]) -> None:
    """The scan check in its own process (the server stays responsive): reads the model the server wrote,
    runs the check and writes the status file as it goes; the last status says done or failed."""
    _normal_priority()
    target = Path(job["target"])
    status_path = target / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    step = _status_writer(status_path, status)
    try:
        model = json.loads((target / "model.json").read_text(encoding="utf-8"))
        result = run_check(model, Path(job["scan_path"]), target, job["options"], step, job.get("scan_name") or "")
        preview = bool(result.get("preview"))
        for s in status["steps"]:
            if preview and s["key"] not in PREVIEW_STEPS:
                s["status"], s["detail"] = "pending", ""
            else:
                s["status"] = "done"
            s.pop("fraction", None)
        status["state"] = "done"
        status["preview"] = preview
        status["summary"] = result["summary"]
        status["alignment"] = result["alignment"]
    except Exception as exc:
        status["state"] = "failed"
        status["error"] = str(getattr(exc, "detail", exc))
        status["traceback"] = traceback.format_exc()[-2000:]
        for s in status["steps"]:
            if s["status"] == "running":
                s["status"] = "failed"
    finally:
        status["finished_at"] = _now()
        _save(status_path, status)
        try:
            (target / "model.json").unlink()
        except OSError:
            pass


def start(folder: Path, project_id: str, scan: dict[str, Any], options: dict[str, Any],
          load_model_json: Callable[[], bytes]) -> dict[str, Any]:
    """Start the check in the background: a thread hands the model to a worker process and waits for it."""
    scan_id = scan["id"]
    with _LOCK:
        if scan_id in _RUNNING:
            raise RuntimeError("This scan is already being checked.")
        _RUNNING.add(scan_id)
    target = out_dir(folder, scan_id)
    preview = options.get("mode") == "preview"
    status = {"scan_id": scan_id, "project_id": project_id, "state": "running", "started_at": _now(), "finished_at": None,
              "steps": [{"key": k, "label": label, "status": "pending", "detail": ""} for k, label in STEPS],
              "options": options, "error": None, "preview": preview}
    _LIVE[scan_id] = status
    _save(target / "status.json", status)

    def fail(message: str, trace: str = "") -> None:
        status["state"], status["error"], status["finished_at"] = "failed", message, _now()
        if trace:
            status["traceback"] = trace[-2000:]
        for s in status["steps"]:
            if s["status"] == "running":
                s["status"] = "failed"
        _save(target / "status.json", status)

    def work():
        try:
            for name in ("result.json", "report.html", "elements.csv", "pipes.csv", "points.bin", "colors.bin"):
                try:
                    (target / name).unlink()
                except OSError:
                    pass
            status["steps"][0].update(status="running", detail="Getting the model ready…")
            _save(target / "status.json", status)
            (target / "model.json").write_bytes(load_model_json())
            import multiprocessing
            job = {"target": str(target), "scan_path": str(Path(folder) / "scans" / scan["stored_filename"]),
                   "options": options, "scan_name": scan.get("filename") or ""}
            process = multiprocessing.get_context("spawn").Process(target=_worker_main, args=(job,),
                                                                   name=f"scan-check-{scan_id}", daemon=True)
            process.start()
            process.join()
            final = read_status(folder, scan_id) or {}
            if final.get("state") not in ("done", "failed"):
                fail(f"The scan check stopped unexpectedly (exit code {process.exitcode}); the scan may be too big "
                     "for this computer's memory.")
        except Exception as exc:
            fail(str(getattr(exc, "detail", exc)), traceback.format_exc())
        finally:
            with _LOCK:
                _RUNNING.discard(scan_id)
            _LIVE.pop(scan_id, None)

    threading.Thread(target=work, name=f"scan-check-{scan_id}", daemon=True).start()
    return json.loads(json.dumps(status))
