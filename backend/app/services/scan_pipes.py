"""
Pipes found in a site scan (scan to BIM, Phase 10 extension).

A laser scan of a plant room sees the pipework that architectural drawings leave out. After the scan is placed on
the model, the points the model does not explain are searched for pipes: straight runs of cylinder that are
vertical (risers) or run along the building's grid, with a small fall allowed (drainage).

How: every point gets a surface normal from its neighbours. Seen along a pipe's axis, all the points on the pipe
lie on one circle and their normals point away from its centre, so each point votes for the circle centres it
could belong to, for a range of radii (a Hough transform). Strong votes are checked against the points themselves:
enough points on the circle, from enough of its circumference, along enough length, fitting closely. Each run
found gives its diameter (outer, as scanned: with insulation if insulated) and the nearest nominal size, its length,
height, fall, how much of it the scan saw, and the equipment it ends at. Runs in line are joined across gaps where
something hid them; where two pipes meet, the elbow or tee is inferred.

Limits (said in the report): pipes from about 50 mm across; runs along the grid or vertical (within a few
degrees); bends, valves and flanges are not modelled from the points; what a pipe carries is not known from its
shape.
"""

from __future__ import annotations

import math
from typing import Any, Callable

import numpy as np

VOXEL_MM = 15.0                         # working resolution
MIN_RADIUS, MAX_RADIUS = 22.0, 420.0    # outer radius range searched (about DN40 to DN800 with insulation)
CANDIDATE_MM = 45.0                     # points nearer than this to a modelled surface are the model's, not pipes

# outer diameters of steel pipe (EN 10255 / ASME B36.10, mm) -> nominal size
NOMINAL = [(21.3, "DN15"), (26.9, "DN20"), (33.7, "DN25"), (42.4, "DN32"), (48.3, "DN40"), (60.3, "DN50"),
           (76.1, "DN65"), (88.9, "DN80"), (114.3, "DN100"), (139.7, "DN125"), (168.3, "DN150"), (219.1, "DN200"),
           (273.0, "DN250"), (323.9, "DN300"), (355.6, "DN350"), (406.4, "DN400"), (457.0, "DN450"),
           (508.0, "DN500"), (610.0, "DN600"), (711.0, "DN700"), (813.0, "DN800")]


def nominal_size(od: float) -> tuple[str, bool]:
    """The nominal size whose outer diameter is nearest, and whether it is a close match (within 6 %). Larger than
    every steel size by more than that: probably an insulated pipe."""
    best = min(NOMINAL, key=lambda n: abs(n[0] - od))
    return best[1], abs(best[0] - od) <= 0.06 * best[0]


# ---------------------------------------------------------------------------------------------------------------
# Normals
# ---------------------------------------------------------------------------------------------------------------

def _codes(keys: np.ndarray) -> np.ndarray:
    k = keys + (1 << 20)
    return (k[:, 0] << 42) | (k[:, 1] << 21) | k[:, 2]


def voxel_thin(points: np.ndarray, size: float) -> tuple[np.ndarray, np.ndarray]:
    """One point (the centroid) per voxel; and for each input point, its voxel's index."""
    code = _codes(np.floor(points / size).astype(np.int64))
    uniq, inv = np.unique(code, return_inverse=True)
    inv = inv.reshape(-1)
    count = np.bincount(inv, minlength=len(uniq))
    out = np.column_stack([np.bincount(inv, weights=points[:, i], minlength=len(uniq)) for i in range(3)])
    return out / count[:, None], inv


def planar_cells(points: np.ndarray, cell: float = 200.0) -> np.ndarray:
    """For each point, whether its cell holds only a flat surface. In each cell a quadric h = a u^2 + b uv + c v^2 +
    d u + e v + f is fitted in the cell's own frame (h along the direction of least spread): the surface is flat when
    it spreads in two directions, the quadric fits it closely and it bends less than the largest pipe would. A pipe
    seen as a thin strip (too few points across to show its curve) is never counted as flat."""
    code = _codes(np.floor(points / cell).astype(np.int64))
    uniq, inv = np.unique(code, return_inverse=True)
    inv = inv.reshape(-1)
    m = len(uniq)
    count = np.bincount(inv, minlength=m).astype(float)
    mean = np.column_stack([np.bincount(inv, weights=points[:, i], minlength=m) for i in range(3)]) / count[:, None]
    rel = points - mean[inv]
    cov = np.zeros((m, 3, 3))
    for i in range(3):
        for j in range(i, 3):
            cov[:, i, j] = cov[:, j, i] = np.bincount(inv, weights=rel[:, i] * rel[:, j], minlength=m) / count
    val, vec = np.linalg.eigh(cov)                       # ascending: vec[..., 0] is the direction of least spread
    spread2 = np.sqrt(np.maximum(val[:, 1], 0.0))
    u = np.einsum("ij,ij->i", rel, vec[inv, :, 2])
    v = np.einsum("ij,ij->i", rel, vec[inv, :, 1])
    h = np.einsum("ij,ij->i", rel, vec[inv, :, 0])
    cols = [u * u, u * v, v * v, u, v, np.ones_like(u)]
    ata = np.zeros((m, 6, 6))
    atb = np.zeros((m, 6))
    for i in range(6):
        atb[:, i] = np.bincount(inv, weights=cols[i] * h, minlength=m)
        for j in range(i, 6):
            ata[:, i, j] = ata[:, j, i] = np.bincount(inv, weights=cols[i] * cols[j], minlength=m)
    ok = (count >= 8) & (spread2 >= 35.0)
    coef = np.zeros((m, 6))
    if ok.any():
        reg = np.eye(6) * 1e-6 * (np.trace(ata[ok], axis1=1, axis2=2)[:, None, None] + 1.0)
        coef[ok] = np.linalg.solve(ata[ok] + reg, atb[ok][..., None])[..., 0]
    res = h - np.einsum("ij,ij->i", np.column_stack(cols), coef[inv])
    rms = np.sqrt(np.bincount(inv, weights=res * res, minlength=m) / count)
    hess = np.stack([np.stack([2 * coef[:, 0], coef[:, 1]], -1), np.stack([coef[:, 1], 2 * coef[:, 2]], -1)], -2)
    bend = np.abs(np.linalg.eigvalsh(hess)).max(axis=1)  # ~ 1 / radius of curvature
    flat = ok & (rms < 4.0) & (bend < 1.0 / (1.5 * MAX_RADIUS))
    return flat[inv]


def normals(points: np.ndarray, size: float = VOXEL_MM) -> tuple[np.ndarray, np.ndarray]:
    """A unit normal for each point (one per voxel of ``size``) from the points in the 3 x 3 x 3 voxels around it,
    and how many points that was."""
    keys = np.floor(points / size).astype(np.int64)
    off = keys.min(axis=0) - 2
    k = keys - off
    span = k.max(axis=0) + 3
    code = (k[:, 0] * span[1] + k[:, 1]) * span[2] + k[:, 2]
    order = np.argsort(code)
    sorted_code = code[order]
    sums = np.zeros((len(points), 10))
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                nb = ((k[:, 0] + dx) * span[1] + (k[:, 1] + dy)) * span[2] + (k[:, 2] + dz)
                pos = np.searchsorted(sorted_code, nb)
                pos = np.minimum(pos, len(sorted_code) - 1)
                hit = sorted_code[pos] == nb
                j = order[pos[hit]]
                p = points[j] - points[hit]                  # relative to the point itself: well conditioned
                rows = np.flatnonzero(hit)
                sums[rows, 0] += 1
                sums[rows, 1:4] += p
                sums[rows, 4] += p[:, 0] * p[:, 0]
                sums[rows, 5] += p[:, 0] * p[:, 1]
                sums[rows, 6] += p[:, 0] * p[:, 2]
                sums[rows, 7] += p[:, 1] * p[:, 1]
                sums[rows, 8] += p[:, 1] * p[:, 2]
                sums[rows, 9] += p[:, 2] * p[:, 2]
    n = sums[:, 0:1]
    mean = sums[:, 1:4] / n
    cov = np.empty((len(points), 3, 3))
    cov[:, 0, 0] = sums[:, 4] / n[:, 0] - mean[:, 0] ** 2
    cov[:, 0, 1] = cov[:, 1, 0] = sums[:, 5] / n[:, 0] - mean[:, 0] * mean[:, 1]
    cov[:, 0, 2] = cov[:, 2, 0] = sums[:, 6] / n[:, 0] - mean[:, 0] * mean[:, 2]
    cov[:, 1, 1] = sums[:, 7] / n[:, 0] - mean[:, 1] ** 2
    cov[:, 1, 2] = cov[:, 2, 1] = sums[:, 8] / n[:, 0] - mean[:, 1] * mean[:, 2]
    cov[:, 2, 2] = sums[:, 9] / n[:, 0] - mean[:, 2] ** 2
    _, vec = np.linalg.eigh(cov)
    return vec[:, :, 0], sums[:, 0].astype(int)


# ---------------------------------------------------------------------------------------------------------------
# Circles
# ---------------------------------------------------------------------------------------------------------------

def fit_circle(p: np.ndarray, c0: np.ndarray, r0: float, rounds: int = 8) -> tuple[np.ndarray, float, float]:
    """Geometric least-squares circle (Gauss-Newton from c0, r0): centre, radius, RMS residual."""
    c, r = np.array(c0, float), float(r0)
    for _ in range(rounds):
        d = p - c
        dist = np.hypot(d[:, 0], d[:, 1])
        dist[dist < 1e-6] = 1e-6
        res = dist - r
        J = np.column_stack([-d[:, 0] / dist, -d[:, 1] / dist, -np.ones(len(p))])
        try:
            step, *_ = np.linalg.lstsq(J, -res, rcond=None)
        except np.linalg.LinAlgError:
            break
        c += step[:2]
        r += step[2]
        if np.abs(step).max() < 0.05:
            break
    d = p - c
    res = np.hypot(d[:, 0], d[:, 1]) - r
    return c, float(r), float(np.sqrt(np.mean(res ** 2)))


def _radii() -> np.ndarray:
    out = [MIN_RADIUS]
    while out[-1] < MAX_RADIUS:
        out.append(out[-1] * 1.12)
    return np.array(out)


def _hough(p2: np.ndarray, n2: np.ndarray, radii: np.ndarray) -> list[tuple[float, float, float, int]]:
    """Votes for circle centres: (cx, cy, r, votes), the strongest first."""
    peaks = []
    for r in radii:
        q = float(np.clip(0.18 * r, 6.0, 40.0))
        votes = []
        for sign in (1.0, -1.0):
            c = p2 + sign * r * n2
            votes.append(np.floor(c / q).astype(np.int64))
        cells = np.concatenate(votes)
        if not len(cells):
            continue
        lo = cells.min(axis=0)
        cells -= lo
        width = int(cells[:, 1].max()) + 3
        code = cells[:, 0] * width + cells[:, 1]
        uniq, counts = np.unique(code, return_counts=True)
        # a centre usually splits its votes over neighbouring cells: score each cell with its 3 x 3 neighbourhood
        lookup = dict(zip(uniq.tolist(), counts.tolist()))
        need = max(12, int(0.5 * r / VOXEL_MM * 3))    # ~a 45 mm long, 90 degree patch
        strong = uniq[counts >= max(4, need // 6)]
        for cell in strong.tolist():
            total = sum(lookup.get(cell + dx * width + dy, 0) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
            if total >= need:
                i, j = divmod(cell, width)
                peaks.append((float((i + lo[0] + 0.5) * q), float((j + lo[1] + 0.5) * q), float(r), int(total)))
    peaks.sort(key=lambda t: -t[3])
    # one peak per circle: a centre splits its votes over neighbouring cells and radii, so drop any peak close to a
    # stronger one of a similar size
    kept: list[tuple[float, float, float, int]] = []
    grid: dict[tuple[int, int], list[int]] = {}
    cell = 100.0
    for cx, cy, r, v in peaks:
        gx, gy = int(math.floor(cx / cell)), int(math.floor(cy / cell))
        reach = max(20.0, 0.5 * r)
        span = int(math.ceil(reach / cell))
        clash = False
        for i in range(gx - span, gx + span + 1):
            for j in range(gy - span, gy + span + 1):
                for k in grid.get((i, j), ()):
                    kx, ky, kr, _ = kept[k]
                    if 0.74 < kr / r < 1.35 and math.hypot(kx - cx, ky - cy) < max(20.0, 0.5 * min(r, kr)):
                        clash = True
                        break
                if clash:
                    break
            if clash:
                break
        if not clash:
            grid.setdefault((gx, gy), []).append(len(kept))
            kept.append((cx, cy, r, v))
    return kept


# ---------------------------------------------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------------------------------------------

def _axes(angle_deg: float) -> list[tuple[str, np.ndarray, np.ndarray, np.ndarray]]:
    """(name, axis, e1, e2): vertical, and the two plan directions of the building's grid."""
    a = math.radians(angle_deg)
    u = np.array([math.cos(a), math.sin(a), 0.0])
    v = np.array([-math.sin(a), math.cos(a), 0.0])
    z = np.array([0.0, 0.0, 1.0])
    return [("vertical", z, u, v), ("grid-x", u, v, z), ("grid-y", v, u, z)]


FALLS = (0.005, -0.005, 0.01, -0.01, 0.015, -0.015, 0.02, -0.02, 0.025, -0.025, 0.03, -0.03)
FALL_MAX_RADIUS = 170.0                   # pipes laid to a fall (drains): up to DN300


def _best_fall(p2: np.ndarray, n2: np.ndarray, w: np.ndarray, free: np.ndarray, c: np.ndarray, r: float, tol: float,
               seed: np.ndarray) -> tuple[float, float]:
    """For a circle found looking along a plan direction: the fall (rise per mm along the pipe) whose sloping centre
    line, through the circle where it was found, holds the most points on the pipe's surface; 0 unless a fall holds
    clearly more (a third more) than level does. Returns (fall, the position along the pipe it is measured from)."""
    wref = float(np.median(w[seed]))
    lateral = np.abs(p2[:, 0] - c[0]) < r + tol
    cand = np.flatnonzero(free & lateral)
    if len(cand) < 30:
        return 0.0, wref
    q, nq, wq = p2[cand], n2[cand], w[cand] - wref

    def count(fall: float) -> int:
        d = q - c
        d[:, 1] -= fall * wq
        dist = np.hypot(d[:, 0], d[:, 1])
        radial = d / np.maximum(dist, 1e-6)[:, None]
        return int(((np.abs(dist - r) < tol) & (np.abs((radial * nq).sum(axis=1)) > 0.75)).sum())

    level = count(0.0)
    best, fall = level, 0.0
    for f in FALLS:
        n = count(f)
        if n > best:
            best, fall = n, f
    return (fall, wref) if best >= 1.33 * max(level, 1) else (0.0, wref)


def detect_pipes(points: np.ndarray, explained: Callable[[np.ndarray], np.ndarray], angle_deg: float,
                 log: list[str], progress: Callable[[str, float], None] | None = None,
                 equipment: list[dict[str, Any]] | None = None, levels: list[dict[str, Any]] | None = None
                 ) -> dict[str, Any]:
    """Pipes in ``points`` (placed scan, drawing frame, mm). ``explained(pts)`` says which points lie on the model.
    Returns {"pipes": [...], "fittings": [...], "inliers": mask over the working points, "points": working points}."""
    step = progress or (lambda text, f: None)
    if len(points) < 200:
        return {"pipes": [], "fittings": [], "points": np.zeros((0, 3)), "inliers": np.zeros(0, bool)}
    step("Pipes: setting aside flat surfaces", 0.0)
    coarse, _ = voxel_thin(points, 40.0)
    off_model = ~explained(coarse)
    coarse = coarse[off_model]
    if len(coarse) < 50:
        log.append("pipes: no points left that the model does not explain")
        return {"pipes": [], "fittings": [], "points": coarse, "inliers": np.zeros(len(coarse), bool)}
    curved = coarse[~planar_cells(coarse)]
    if len(curved) < 50:
        log.append("pipes: the points the model does not explain are all on flat surfaces")
        return {"pipes": [], "fittings": [], "points": curved, "inliers": np.zeros(len(curved), bool)}
    # the full-resolution points in the 40 mm voxels kept
    keep_code = np.unique(_codes(np.floor(curved / 40.0).astype(np.int64)))
    fine = points[np.isin(_codes(np.floor(points / 40.0).astype(np.int64)), keep_code)]
    work, _ = voxel_thin(fine, VOXEL_MM)
    step(f"Pipes: surface directions of {len(work):,} points", 0.15)
    nrm, support = normals(work)
    good = support >= 6
    used = np.zeros(len(work), dtype=bool)
    radii = _radii()
    runs: list[dict[str, Any]] = []
    for k, (name, axis, e1, e2) in enumerate(_axes(angle_deg)):
        step(f"Pipes: looking along the {name.replace('grid-', 'grid ')} direction", 0.25 + 0.2 * k)
        sel = np.flatnonzero(good & ~used & (np.abs(nrm @ axis) < 0.3))
        if len(sel) < 50:
            continue
        p = work[sel]
        p2 = np.column_stack([p @ e1, p @ e2])
        n2 = np.column_stack([nrm[sel] @ e1, nrm[sel] @ e2])
        n2 /= np.linalg.norm(n2, axis=1, keepdims=True) + 1e-9
        w = p @ axis
        local_used = np.zeros(len(sel), dtype=bool)
        for cx, cy, r, votes in _hough(p2, n2, radii)[:1500]:
            free = ~local_used
            d = p2 - (cx, cy)
            dist = np.hypot(d[:, 0], d[:, 1])
            tol = max(10.0, 0.12 * r)
            near = free & (np.abs(dist - r) < tol)
            if near.sum() < 30:
                continue
            radial = d / np.maximum(dist, 1e-6)[:, None]
            near &= np.abs((radial * n2).sum(axis=1)) > 0.8
            if near.sum() < 30:
                continue
            c, rr, rms = fit_circle(p2[near], np.array([cx, cy]), r)
            if not (MIN_RADIUS * 0.9 <= rr <= MAX_RADIUS * 1.05):
                continue
            d = p2 - c
            dist = np.hypot(d[:, 0], d[:, 1])
            tol = max(8.0, 0.08 * rr)
            radial = d / np.maximum(dist, 1e-6)[:, None]
            on = free & (np.abs(dist - rr) < tol) & (np.abs((radial * n2).sum(axis=1)) > 0.75)
            idx = np.flatnonzero(on)
            if len(idx) < 30:
                continue
            # a pipe laid to a fall: the circle is where it crosses the level of this centre; follow it along its fall
            fall, wref, q2, keep_w = 0.0, 0.0, p2, None
            if name != "vertical" and rr <= FALL_MAX_RADIUS:
                fall, wref = _best_fall(p2, n2, w, free, c, rr, tol, idx)
                if fall:
                    q2 = p2.copy()
                    q2[:, 1] -= fall * (w - wref)
                    # with the fall taken out the pipe is a clean circle again: find it afresh (the circle it was
                    # first seen as is often the wrong size, fitted to the smear the fall leaves)
                    box = free & (np.abs(q2[:, 0] - c[0]) < rr + 250) & (np.abs(q2[:, 1] - c[1]) < rr + 250)
                    li = np.flatnonzero(box)
                    again = _hough(q2[li], n2[li], radii[radii <= FALL_MAX_RADIUS * 1.15]) if len(li) >= 30 else []
                    if not again:
                        continue
                    cx, cy, r0, _ = again[0]
                    d = q2[li] - (cx, cy)
                    dist = np.hypot(d[:, 0], d[:, 1])
                    radial = d / np.maximum(dist, 1e-6)[:, None]
                    near = (np.abs(dist - r0) < max(10.0, 0.12 * r0)) & (np.abs((radial * n2[li]).sum(axis=1)) > 0.8)
                    if near.sum() < 30:
                        continue
                    c, rr, _ = fit_circle(q2[li][near], np.array([cx, cy]), r0)
                    tol = max(8.0, 0.08 * rr)
                    d = q2 - c
                    dist = np.hypot(d[:, 0], d[:, 1])
                    radial = d / np.maximum(dist, 1e-6)[:, None]
                    idx = np.flatnonzero(free & (np.abs(dist - rr) < tol) & (np.abs((radial * n2).sum(axis=1)) > 0.75))
                    keep_w = wref
            for run in _split_runs(idx, w, rr):
                if keep_w is not None and not (w[run].min() <= keep_w <= w[run].max()):
                    continue                                   # only the stretch through the circle found
                seg = _segment(run, p, q2, w, n2, c, rr, axis, e1, e2, name, fall, wref)
                if seg is None:
                    continue
                # an edge (the end of a thin wall, a corner) fits a circle where it bends, but its faces carry on
                # past it; a pipe has clear space around it
                ws = w[run]
                d = q2 - c
                dist = np.hypot(d[:, 0], d[:, 1])
                band = max(20.0, 0.4 * rr)
                around = free & (w >= ws.min()) & (w <= ws.max()) & (dist > rr + tol) & (dist < rr + tol + band)
                if around.sum() > 0.3 * len(run):
                    continue
                local_used[run] = True
                used[sel[run]] = True
                runs.append(seg)
    step("Pipes: joining runs and finding where they meet", 0.85)
    pipes = _join(runs)
    fittings = _fittings(pipes)
    order = sorted(range(len(pipes)), key=lambda k: (-pipes[k]["radius"], -pipes[k]["length_mm"]))
    for rank, k in enumerate(order):
        pipes[k]["id"] = f"pipe-{rank + 1}"
    _describe(pipes, fittings, equipment or [], levels or [])
    pipes.sort(key=lambda q: int(q["id"].split("-")[1]))
    total = sum(q["length_mm"] for q in pipes) / 1000
    log.append(f"pipes: {len(pipes)} runs ({total:.1f} m) and {len(fittings)} inferred fittings in "
               f"{len(work):,} points the model does not explain")
    return {"pipes": pipes, "fittings": fittings, "points": work, "inliers": used}


def _split_runs(idx: np.ndarray, w: np.ndarray, r: float) -> list[np.ndarray]:
    order = idx[np.argsort(w[idx])]
    ws = w[order]
    gap = max(250.0, 2.5 * r)
    cuts = np.flatnonzero(np.diff(ws) > gap) + 1
    return [part for part in np.split(order, cuts) if len(part) >= 30]


def _segment(run, p, p2, w, n2, c, r, axis, e1, e2, name, fall: float = 0.0, wref: float = 0.0
             ) -> dict[str, Any] | None:
    """A run of points on one circle (``p2`` with any fall taken out) as a straight pipe, or None when it does not
    look like one: too short, too little of the circumference (at least 75 degrees in one piece, 90 in all), seen
    along too little of its length, or fitting the circle loosely."""
    ws = w[run]
    w0, w1 = float(ws.min()), float(ws.max())
    length = w1 - w0
    if length < max(300.0, 2.0 * r):
        return None
    d = p2[run] - c
    ang = np.arctan2(d[:, 1], d[:, 0])
    arc_bins = np.unique(np.floor((ang + math.pi) / (2 * math.pi) * 24).astype(int) % 24)
    arc = len(arc_bins) / 24.0
    if arc < 6 / 24:                                       # less than 90 degrees of the circumference
        return None
    occupied = np.zeros(48, dtype=bool)
    occupied[arc_bins] = True
    occupied[arc_bins + 24] = True
    longest = max((int(g.sum()) for g in np.split(occupied, np.flatnonzero(~occupied))), default=0)
    if min(longest, 24) < 5:
        return None
    along = np.unique(np.floor((ws - w0) / 100.0).astype(int))
    seen = min(1.0, len(along) / max(1.0, math.ceil(length / 100.0)))
    if seen < 0.35:
        return None
    # the centre at both ends (a pipe with a fall, or one slightly out of plumb): circles fitted to its first and
    # last thirds, joined by a straight line
    centre0 = centre1 = c
    if length > 1500:
        ends = []
        for mask in ((ws - w0) < length / 3, (ws - w0) > 2 * length / 3):
            if mask.sum() >= 20:
                cc, _, _ = fit_circle(p2[run][mask], c, r, rounds=6)
                ends.append((float(np.mean(ws[mask])), cc))
        if len(ends) == 2 and ends[1][0] - ends[0][0] > 1:
            drift = (ends[1][1] - ends[0][1]) / (ends[1][0] - ends[0][0])
            if np.linalg.norm(drift) <= 0.06:                 # at most a 6 % fall or lean
                centre0 = ends[0][1] + drift * (w0 - ends[0][0])
                centre1 = ends[0][1] + drift * (w1 - ends[0][0])
    rms = float(np.sqrt(np.mean((np.hypot(d[:, 0], d[:, 1]) - r) ** 2)))
    if rms > max(4.0, 0.05 * r):                          # a flat patch near a circle fits it loosely
        return None
    # the surface turns with the circle: its directions point away from the centre (a corner's two faces each
    # face one way, so most of their points are well off the radial direction)
    dist = np.maximum(np.hypot(d[:, 0], d[:, 1]), 1e-6)
    turn = float(np.degrees(np.median(np.arccos(np.clip(np.abs((d * n2[run]).sum(axis=1)) / dist, 0, 1)))))
    # the arc is there all along the pipe, not built up from different parts of the circle at different places
    # along it (the smear a sloping or curving surface leaves when it is looked at end on)
    window = max(600.0, 3.0 * r)
    slot = np.floor((ws - w0) / window).astype(int)
    bins = np.floor((ang + math.pi) / (2 * math.pi) * 24).astype(int) % 24
    local = []
    for k in np.unique(slot):
        m = slot == k
        if m.sum() >= 10:
            local.append(len(np.unique(bins[m])))
    local_arc = float(np.median(local)) / 24.0 if local else 0.0
    if turn > 4.0 + 200.0 / r or local_arc < 4 / 24:
        return None
    centre0 = centre0 + np.array([0.0, fall * (w0 - wref)])
    centre1 = centre1 + np.array([0.0, fall * (w1 - wref)])
    start = centre0[0] * e1 + centre0[1] * e2 + w0 * axis
    end = centre1[0] * e1 + centre1[1] * e2 + w1 * axis
    return {"start": start, "end": end, "radius": r, "rms": rms, "arc": arc, "seen": seen, "points": int(len(run)),
            "axis": name, "length": length}


def _join(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Runs in line with each other (same axis and size, a gap of up to 1.5 m between them) become one pipe."""
    pipes = []
    for s in runs:
        d = s["end"] - s["start"]
        pipes.append({"parts": [s], "start": s["start"].copy(), "end": s["end"].copy(),
                      "dir": d / (np.linalg.norm(d) + 1e-9), "radius": s["radius"], "axis_name": s["axis"],
                      "length_mm": float(np.linalg.norm(d))})

    def mergeable(q, s) -> bool:
        if q["axis_name"] != s["axis_name"] or abs(q["radius"] - s["radius"]) > max(8.0, 0.12 * s["radius"]):
            return False
        qu = q["dir"]
        for point in (s["start"], s["end"]):
            off = point - q["start"]
            if np.linalg.norm(off - (off @ qu) * qu) > max(25.0, 0.25 * s["radius"]) + 0.02 * abs(off @ qu):
                return False
        a0, a1 = sorted(((s["start"] - q["start"]) @ qu, (s["end"] - q["start"]) @ qu))
        return max(a0 - q["length_mm"], -a1, 0.0) <= 1500

    changed = True
    while changed:
        changed = False
        pipes.sort(key=lambda q: -sum(p["points"] for p in q["parts"]))
        for i in range(len(pipes)):
            for j in range(i + 1, len(pipes)):
                q, s = pipes[i], pipes[j]
                if not mergeable(q, s):
                    continue
                qu = q["dir"]
                a0, a1 = sorted(((s["start"] - q["start"]) @ qu, (s["end"] - q["start"]) @ qu))
                lo, hi = min(a0, 0.0), max(a1, q["length_mm"])
                q["parts"] += s["parts"]
                # the axis through the ends of all the parts (keeps a fall)
                ends = np.array([p[k] for p in q["parts"] for k in ("start", "end")])
                centre = ends.mean(axis=0)
                _, _, vt = np.linalg.svd(ends - centre)
                u = vt[0] if vt[0] @ qu > 0 else -vt[0]
                t = (ends - centre) @ u
                q["start"], q["end"] = centre + t.min() * u, centre + t.max() * u
                q["dir"], q["length_mm"] = u, float(t.max() - t.min())
                q["radius"] = float(np.average([p["radius"] for p in q["parts"]],
                                               weights=[p["points"] for p in q["parts"]]))
                del pipes[j]
                changed = True
                break
            if changed:
                break
    out = []
    for q in pipes:
        parts = q["parts"]
        weight = np.array([s["points"] for s in parts], float)
        seen_len = sum(s["length"] * s["seen"] for s in parts)
        arc = float(np.average([s["arc"] for s in parts], weights=weight))
        rms = float(np.average([s["rms"] for s in parts], weights=weight))
        length = max(q["length_mm"], 1.0)
        out.append({"start": q["start"], "end": q["end"], "dir": q["dir"], "radius": q["radius"],
                    "axis_name": q["axis_name"], "length_mm": length, "seen_length_mm": min(seen_len, length),
                    "arc": arc, "rms": rms, "points": int(weight.sum()), "parts": len(parts), "inferred": []})
    return out


def _closest(p0, u0, p1, u1):
    """Parameters of the closest points of two lines."""
    w = p0 - p1
    a, b, c = u0 @ u0, u0 @ u1, u1 @ u1
    d, e = u0 @ w, u1 @ w
    den = a * c - b * b
    if abs(den) < 1e-9:
        return None
    return (b * e - c * d) / den, (a * e - b * d) / den


def _fittings(pipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Where two pipes meet at an angle: an elbow (both end there) or a tee (one ends on the other's run). The pipes
    are extended to the meeting point; the extensions are marked as inferred."""
    fittings = []
    for i in range(len(pipes)):
        for j in range(i + 1, len(pipes)):
            a, b = pipes[i], pipes[j]
            if abs(a["dir"] @ b["dir"]) > 0.35:
                continue
            t = _closest(a["start"], a["dir"], b["start"], b["dir"])
            if t is None:
                continue
            ta, tb = t
            pa = a["start"] + ta * a["dir"]
            pb = b["start"] + tb * b["dir"]
            if np.linalg.norm(pa - pb) > max(a["radius"], b["radius"]) * 0.8 + 40:
                continue
            reach = max(2.5 * (a["radius"] + b["radius"]), 500.0)
            ea = min(abs(ta), abs(ta - a["length_mm"]))          # how far the meeting point is from a's ends
            eb = min(abs(tb), abs(tb - b["length_mm"]))
            inside_a = -reach < ta < a["length_mm"] + reach
            inside_b = -reach < tb < b["length_mm"] + reach
            if not (inside_a and inside_b):
                continue
            mid_a = 0 < ta < a["length_mm"] and ea > reach
            mid_b = 0 < tb < b["length_mm"] and eb > reach
            if ea <= reach and eb <= reach:
                kind = "elbow"
            elif ea <= reach and mid_b or eb <= reach and mid_a:
                kind = "tee"
            else:
                continue
            point = (pa + pb) / 2
            for q, tq in ((a, ta), (b, tb)):
                if tq < 0:
                    q["inferred"].append(float(-tq))
                    q["start"] = q["start"] + tq * q["dir"]
                    q["length_mm"] -= tq
                elif tq > q["length_mm"]:
                    q["inferred"].append(float(tq - q["length_mm"]))
                    q["length_mm"] = tq
                    q["end"] = q["start"] + tq * q["dir"]
            fittings.append({"kind": kind, "point": point, "pipes": (i, j),
                             "radius": max(a["radius"], b["radius"])})
    return fittings


def _describe(pipes: list[dict[str, Any]], fittings: list[dict[str, Any]], equipment: list[dict[str, Any]],
              levels: list[dict[str, Any]]) -> None:
    """Turn the geometry into what the viewer and the reports show."""
    for q in pipes:
        od = 2 * q["radius"]
        size, exact = nominal_size(od)
        d = q["end"] - q["start"]
        horiz = math.hypot(d[0], d[1])
        rise = d[2]
        if q["axis_name"] == "vertical":
            orientation, slope = "vertical", None
        else:
            slope = abs(rise) / max(horiz, 1.0) * 100
            orientation = "horizontal" if slope < 0.25 else "falling"
        zmid = float((q["start"][2] + q["end"][2]) / 2)
        level = None
        for lv in sorted(levels, key=lambda s: s["base"]):
            if zmid >= lv["base"] - 200:
                level = lv
        arc_deg = round(q["arc"] * 360)
        seen = q["seen_length_mm"] / q["length_mm"]
        observed = seen * q["arc"]
        conf = "high" if q["arc"] >= 0.33 and seen >= 0.6 and q["rms"] <= max(4.0, 0.05 * q["radius"]) else \
            "medium" if q["arc"] >= 0.2 and seen >= 0.4 else "low"
        q.update({
            "start_mm": [round(float(v), 1) for v in q.pop("start")],
            "end_mm": [round(float(v), 1) for v in q.pop("end")],
            "diameter_mm": round(od, 1), "nominal": size if exact else f"{size} (insulated?)" if od > 60 else size,
            "nominal_match": exact, "orientation": orientation,
            "slope_pct": round(slope, 2) if slope is not None else None,
            "length_mm": round(q["length_mm"], 0), "seen_length_mm": round(q["seen_length_mm"], 0),
            "arc_deg": arc_deg, "observed_fraction": round(observed, 3), "fit_rms_mm": round(q["rms"], 1),
            "centreline_mm": round(zmid, 0), "level": level["level"] if level else None,
            "height_above_floor_mm": round(zmid - level["base"], 0) if level else None,
            "confidence": conf, "inferred_mm": round(sum(q.pop("inferred")), 0),
            "connects_to": [], "source": "scan",
        })
        q.pop("dir", None)
        q.pop("radius", None)
        q.pop("arc", None)
        q.pop("rms", None)
        q.pop("seen_length_mm", None)
        q["seen_length_mm"] = round(seen * q["length_mm"], 0)
    for f in fittings:
        f["point_mm"] = [round(float(v), 1) for v in f.pop("point")]
        f["pipes"] = [pipes[k]["id"] for k in f["pipes"]]
        f["diameter_mm"] = round(2 * f.pop("radius"), 1)
        f["inferred"] = True
    # equipment at either end (within 0.8 m of its box)
    for q in pipes:
        for end in (q["start_mm"], q["end_mm"]):
            for eq in equipment:
                if _box_distance(end, eq) <= 800 and eq["title"] not in q["connects_to"]:
                    q["connects_to"].append(eq["title"])


def _box_distance(p, eq) -> float:
    dx, dy = p[0] - eq["cx"], p[1] - eq["cy"]
    a = abs(dx * eq["ux"] + dy * eq["uy"]) - eq["hl"]
    b = abs(-dx * eq["uy"] + dy * eq["ux"]) - eq["hw"]
    c = max(eq["z0"] - p[2], p[2] - eq["z1"], 0.0)
    return math.sqrt(max(a, 0) ** 2 + max(b, 0) ** 2 + c ** 2)


def near_pipes(points: np.ndarray, pipes: list[dict[str, Any]], margin: float = 60.0) -> np.ndarray:
    """Which points lie on a pipe found (within its radius plus margin of its axis)."""
    out = np.zeros(len(points), dtype=bool)
    for q in pipes:
        a, b = np.array(q["start_mm"]), np.array(q["end_mm"])
        d = b - a
        L = float(np.linalg.norm(d))
        if L < 1:
            continue
        u = d / L
        lo = np.minimum(a, b) - q["diameter_mm"] / 2 - margin
        hi = np.maximum(a, b) + q["diameter_mm"] / 2 + margin
        box = np.all((points >= lo) & (points <= hi), axis=1)
        idx = np.flatnonzero(box & ~out)
        if not len(idx):
            continue
        v = points[idx] - a
        t = np.clip(v @ u, 0, L)
        r = np.linalg.norm(v - t[:, None] * u, axis=1)
        out[idx[r <= q["diameter_mm"] / 2 + margin]] = True
    return out
