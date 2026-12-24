"""
Proper shapes for the things a laser scan holds (machines, benches, racks, screens, vehicles, trees ...), instead
of blocks: each object is rebuilt from the surfaces its points lie on.

* flat horizontal surfaces (bench and table tops, shelves, machine tops, steps)  -> thin slabs,
* flat vertical surfaces (screens, panels, cabinet and machine sides, guards)    -> thin panels,
* straight thin members (legs, rails, frames, uprights, pipes, posts)           -> bars,
* what is left (curved or irregular: motors, tyres, hoses, car bodies, plants)  -> a smooth surface wrapped round
  its points (surface nets on a blurred density grid).

Plants and vehicles are wrapped whole (smooth); a tree is its trunk (a round bar) and its canopy (smooth).
Every part keeps the colour of its points. Only numpy is used.
"""
from __future__ import annotations

import math
import re
from typing import Any

import numpy as np

VOXEL = 0.05                        # m: voxels whose neighbourhood gives the local surface direction
BOX_FACES = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
             [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]
ORGANIC = re.compile(r"\b(tree|hedge|shrub|plant|vehicle|car|van|truck|trailer|person)\b")


def _hex(rgb) -> str:
    r, g, b = (int(max(0, min(255, round(float(c))))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


# ---------------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------------

def _label(keys: np.ndarray, offsets: list[int]) -> np.ndarray:
    from app.services.scan_model import _label_sparse
    return _label_sparse(keys, offsets)


def _offsets26(span) -> list[int]:
    out = []
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for dk in (-1, 0, 1):
                if (di, dj, dk) > (0, 0, 0):
                    out.append(int((di * span[1] + dj) * span[2] + dk))
    return out


def _rects(mask: np.ndarray):
    from app.services.scan_model import _rects as rects
    return rects(mask)


def _close(mask: np.ndarray) -> np.ndarray:
    """Small gaps between scan lines closed (a frame's opening stays open)."""
    from app.services.scan_model import _dilate, _erode
    m = np.pad(mask, 2)
    return _erode(_dilate(m, 1), 1)[2:-2, 2:-2]


def _simple_rects(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """A surface's outline as a few rectangles: its bounding rectangle when it fills most of it, else the larger
    rectangles of the outline (at most 8)."""
    ii, jj = np.nonzero(mask)
    if not len(ii):
        return []
    box = (ii.min(), jj.min(), ii.max() + 1, jj.max() + 1)
    if len(ii) >= 0.7 * (box[2] - box[0]) * (box[3] - box[1]):
        return [box]
    rects = [r for r in _rects(mask) if (r[2] - r[0]) * (r[3] - r[1]) >= 6]
    rects.sort(key=lambda r: -(r[2] - r[0]) * (r[3] - r[1]))
    return rects[:8]


def _box(corners_bottom: list, z0, z1) -> np.ndarray:
    """8 corners (bottom 4 counter-clockwise seen from above, then top) of a prism on a plan quad."""
    cb = np.asarray(corners_bottom, float)
    area = sum(cb[i, 0] * cb[(i + 1) % 4, 1] - cb[(i + 1) % 4, 0] * cb[i, 1] for i in range(4))
    if area < 0:
        cb = cb[::-1]
    z0s = z0 if np.ndim(z0) else [z0] * 4
    z1s = z1 if np.ndim(z1) else [z1] * 4
    return np.array([[x, y, z0s[i]] for i, (x, y) in enumerate(cb)] + [[x, y, z1s[i]] for i, (x, y) in enumerate(cb)])


def _bar(p0: np.ndarray, p1: np.ndarray, w: float, h: float) -> np.ndarray:
    """8 corners of a bar from p0 to p1 (w across, h up), in BOX_FACES order."""
    d = p1 - p0
    length = float(np.linalg.norm(d))
    d = d / length if length > 1e-9 else np.array([0.0, 0.0, 1.0])
    e1 = np.cross(d, [0.0, 0.0, 1.0])
    if np.linalg.norm(e1) < 1e-6:                     # vertical: across x and y
        e1, e2 = np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0])
        a, b = p0[2], p1[2]
        lo, hi = (p0, p1) if a <= b else (p1, p0)
        c = (lo[:2] + hi[:2]) / 2
        corners = [c + (-w / 2, -h / 2), c + (w / 2, -h / 2), c + (w / 2, h / 2), c + (-w / 2, h / 2)]
        return _box(corners, lo[2], hi[2])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(e1, d)
    out = []
    for zs in (-1, 1):
        for end, s in ((p0, -1), (p1, -1), (p1, 1), (p0, 1)):
            out.append(end + e1 * s * w / 2 + e2 * zs * h / 2)
    out = np.array(out)
    bottom = out[:4]
    area = sum(bottom[i, 0] * bottom[(i + 1) % 4, 1] - bottom[(i + 1) % 4, 0] * bottom[i, 1] for i in range(4))
    if area < 0:
        out = np.concatenate([out[:4][::-1], out[4:][::-1]])
    return out


def _cylinder(p0: np.ndarray, p1: np.ndarray, r: float, seg: int = 10) -> tuple[np.ndarray, np.ndarray]:
    """A round bar (prism with ``seg`` sides) from p0 to p1, closed at both ends."""
    d = p1 - p0
    length = float(np.linalg.norm(d))
    d = d / length if length > 1e-9 else np.array([0.0, 0.0, 1.0])
    e1 = np.cross(d, [1.0, 0.0, 0.0]) if abs(d[0]) < 0.9 else np.cross(d, [0.0, 1.0, 0.0])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(d, e1)
    ang = np.linspace(0, 2 * math.pi, seg, endpoint=False)
    ring = np.cos(ang)[:, None] * e1 + np.sin(ang)[:, None] * e2
    verts = np.concatenate([p0 + r * ring, p1 + r * ring, [p0, p1]])
    faces = []
    for i in range(seg):
        j = (i + 1) % seg
        faces += [[i, j, seg + j], [i, seg + j, seg + i], [2 * seg, j, i], [2 * seg + 1, seg + i, seg + j]]
    return verts, np.array(faces)


# ---------------------------------------------------------------------------------------------------------------
# Local surface direction per voxel (PCA of the points round it)
# ---------------------------------------------------------------------------------------------------------------

def _voxel_pca(p: np.ndarray, v: float = VOXEL):
    """Per 5 cm voxel: its key, the PCA (eigenvalues ascending, eigenvectors) of the points in its 3x3x3
    neighbourhood, and each point's voxel."""
    m = p.mean(axis=0)
    q = p - m
    ijk = np.floor((p - p.min(axis=0)) / v).astype(np.int64) + 1
    span = ijk.max(axis=0) + 2
    keys = (ijk[:, 0] * span[1] + ijk[:, 1]) * span[2] + ijk[:, 2]
    uk, inv, n = np.unique(keys, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    cols = [q[:, 0], q[:, 1], q[:, 2], q[:, 0] * q[:, 0], q[:, 0] * q[:, 1], q[:, 0] * q[:, 2],
            q[:, 1] * q[:, 1], q[:, 1] * q[:, 2], q[:, 2] * q[:, 2]]
    S = np.stack([np.bincount(inv, weights=c, minlength=len(uk)) for c in cols], axis=1)
    tot, cnt = S.copy(), n.astype(float).copy()
    for off in _offsets26(span):
        for sgn in (1, -1):
            nb = uk + sgn * off
            idx = np.searchsorted(uk, nb)
            ok = idx < len(uk)
            ok[ok] = uk[idx[ok]] == nb[ok]
            tot[ok] += S[idx[ok]]
            cnt[ok] += n[idx[ok]]
    mu = tot[:, :3] / cnt[:, None]
    C = np.empty((len(uk), 3, 3))
    pairs = {(0, 0): 3, (0, 1): 4, (0, 2): 5, (1, 1): 6, (1, 2): 7, (2, 2): 8}
    for (a, b), k in pairs.items():
        C[:, a, b] = C[:, b, a] = tot[:, k] / cnt - mu[:, a] * mu[:, b]
    ev, evec = np.linalg.eigh(C)
    ev = np.maximum(ev, 1e-12)
    return {"keys": uk, "inv": inv, "count": cnt, "ev": ev, "evec": evec, "span": span}


# ---------------------------------------------------------------------------------------------------------------
# Smooth surface round points: surface nets
# ---------------------------------------------------------------------------------------------------------------

def surface_nets(p: np.ndarray, rgb: np.ndarray, h: float, max_nodes: int = 3_000_000):
    """A smooth closed surface wrapped round the points (their density blurred on an ``h`` grid, the surface at a
    low density level; surface nets with two smoothing passes). Returns (vertices, faces, vertex colours)."""
    span = p.max(axis=0) - p.min(axis=0) + 7 * h
    nodes = float(np.prod(np.ceil(span / h)))
    if nodes > max_nodes:
        h *= (nodes / max_nodes) ** (1 / 3)
    lo = p.min(axis=0) - 3.5 * h
    ijk = np.floor((p - lo) / h).astype(np.int64)
    D = ijk.max(axis=0) + 4
    flat = (ijk[:, 0] * D[1] + ijk[:, 1]) * D[2] + ijk[:, 2]
    G = np.bincount(flat, minlength=int(np.prod(D))).astype(np.float32).reshape(D)
    Cs = [np.bincount(flat, weights=rgb[:, k].astype(float), minlength=int(np.prod(D))).astype(np.float32).reshape(D)
          for k in range(3)]

    def blur(a):
        for axis in range(3):
            a = (np.roll(a, 1, axis) + 2 * a + np.roll(a, -1, axis)) / 4
        return a

    for _ in range(2):
        G = blur(G)
        Cs = [blur(c) for c in Cs]
    occ = G[ijk[:, 0], ijk[:, 1], ijk[:, 2]]
    tau = float(0.35 * np.median(occ))
    inside = G > tau
    if not inside.any():
        return np.zeros((0, 3)), np.zeros((0, 3), np.int64), np.zeros((0, 3))
    cnt = np.zeros(tuple(D - 1), np.int8)
    for a in (0, 1):
        for b in (0, 1):
            for c in (0, 1):
                cnt += inside[a:a + D[0] - 1, b:b + D[1] - 1, c:c + D[2] - 1]
    act = (cnt > 0) & (cnt < 8)
    ci = np.argwhere(act)
    if not len(ci):
        return np.zeros((0, 3)), np.zeros((0, 3), np.int64), np.zeros((0, 3))
    corner = np.array([[a, b, c] for a in (0, 1) for b in (0, 1) for c in (0, 1)])
    edges = [(i, j) for i in range(8) for j in range(i + 1, 8) if np.abs(corner[i] - corner[j]).sum() == 1]
    acc = np.zeros((len(ci), 3))
    num = np.zeros(len(ci))
    for i, j in edges:
        a, b = ci + corner[i], ci + corner[j]
        fa = G[a[:, 0], a[:, 1], a[:, 2]]
        fb = G[b[:, 0], b[:, 1], b[:, 2]]
        cross = (fa > tau) != (fb > tau)
        t = np.where(cross, (tau - fa) / np.where(cross, fb - fa, 1.0), 0.0)
        pos = corner[i] + t[:, None] * (corner[j] - corner[i])
        acc[cross] += pos[cross]
        num[cross] += 1
    local = acc / np.maximum(num, 1)[:, None]
    verts = lo + (ci + local) * h
    vid = np.full(tuple(D - 1), -1, np.int64)
    vid[ci[:, 0], ci[:, 1], ci[:, 2]] = np.arange(len(ci))
    quads = []
    for ax in range(3):
        b_, c_ = (ax + 1) % 3, (ax + 2) % 3
        sl0 = [slice(None)] * 3
        sl1 = [slice(None)] * 3
        sl0[ax] = slice(0, D[ax] - 1)
        sl1[ax] = slice(1, D[ax])
        diff = inside[tuple(sl0)] != inside[tuple(sl1)]
        idx = np.argwhere(diff)
        idx = idx[(idx[:, b_] >= 1) & (idx[:, c_] >= 1) & (idx[:, b_] < D[b_] - 1) & (idx[:, c_] < D[c_] - 1)]
        if not len(idx):
            continue
        inner = inside[idx[:, 0], idx[:, 1], idx[:, 2]]

        def cell(db, dc):
            q = idx.copy()
            q[:, b_] += db
            q[:, c_] += dc
            return vid[q[:, 0], q[:, 1], q[:, 2]]

        v0, v1, v2, v3 = cell(-1, -1), cell(0, -1), cell(0, 0), cell(-1, 0)
        ok = (v0 >= 0) & (v1 >= 0) & (v2 >= 0) & (v3 >= 0)
        qd = np.column_stack([v0, v1, v2, v3])[ok]
        flip = ~inner[ok]
        qd[flip] = qd[flip][:, ::-1]
        quads.append(qd)
    if not quads:
        return np.zeros((0, 3)), np.zeros((0, 3), np.int64), np.zeros((0, 3))
    qd = np.concatenate(quads)
    faces = np.concatenate([qd[:, [0, 1, 2]], qd[:, [0, 2, 3]]])
    # two smoothing passes (each vertex moves half way to the mean of its neighbours)
    e = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]])
    for _ in range(2):
        s = np.zeros_like(verts)
        n = np.zeros(len(verts))
        for a, b in ((0, 1), (1, 0)):
            np.add.at(s, e[:, a], verts[e[:, b]])
            n += np.bincount(e[:, a], minlength=len(verts))
        verts = 0.5 * verts + 0.5 * s / np.maximum(n, 1)[:, None]
    # vertex colours from the blurred colour grid at the vertex's cell
    g = np.maximum(G[ci[:, 0], ci[:, 1], ci[:, 2]], 1e-6)
    vcol = np.stack([Cs[k][ci[:, 0], ci[:, 1], ci[:, 2]] / g for k in range(3)], axis=1)
    bad = ~np.isfinite(vcol).all(axis=1) | (vcol.max(axis=1) <= 0)
    if bad.any() and (~bad).any():
        vcol[bad] = np.median(vcol[~bad], axis=0)
    return verts, faces, np.clip(vcol, 0, 255)


# ---------------------------------------------------------------------------------------------------------------
# An object rebuilt from its surfaces
# ---------------------------------------------------------------------------------------------------------------

class _Builder:
    """Collects the parts of one object (boxes, bars, smooth surfaces), each with a colour."""

    def __init__(self):
        self.verts: list[np.ndarray] = []
        self.faces: list[np.ndarray] = []
        self.face_rgb: list[np.ndarray] = []
        self.n = 0
        self.counts = {"slabs": 0, "panels": 0, "bars": 0, "smooth": 0}

    def add(self, verts: np.ndarray, faces: np.ndarray, rgb) -> None:
        faces = np.asarray(faces, np.int64)
        if not len(faces):
            return
        self.verts.append(np.asarray(verts, float))
        self.faces.append(faces + self.n)
        rgb = np.asarray(rgb, float)
        self.face_rgb.append(np.repeat(rgb[None], len(faces), 0) if rgb.ndim == 1 else rgb)
        self.n += len(verts)

    def box(self, corners: np.ndarray, rgb, kind: str) -> None:
        self.add(corners, np.array(BOX_FACES), rgb)
        self.counts[kind] += 1

    def mesh(self) -> dict[str, Any] | None:
        if not self.faces:
            return None
        from app.services.scan_model import _palette
        verts = np.concatenate(self.verts)
        faces = np.concatenate(self.faces)
        frgb = np.concatenate(self.face_rgb)
        sample = frgb if len(frgb) <= 20000 else frgb[np.linspace(0, len(frgb) - 1, 20000).astype(int)]
        palette, _ = _palette(sample, most=6)
        d = ((frgb[:, None, :] - palette[None]) ** 2).sum(axis=2)
        which = d.argmin(axis=1)
        parts = []
        for k in np.unique(which):
            parts.append({"color": _hex(palette[k]), "opacity": 1.0, "faces": faces[which == k].tolist()})
        weights = np.bincount(which, minlength=len(palette))
        return {"vertices": np.round(verts, 4).tolist(), "faces": faces.tolist(),
                "parts": parts if len(parts) > 1 else None, "colour": _hex(palette[int(np.argmax(weights))])}


def _plan_axes(p: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The object's own plan directions: the turn (0-90 degrees) at which its points crowd into the fewest narrow
    bands across both directions (its faces and edges line up), not the spread of the points (an object seen from
    two sides leans that)."""
    xy = p[:, :2] - p[:, :2].mean(axis=0)
    if len(xy) < 3:
        return np.array([1.0, 0.0]), np.array([0.0, 1.0])
    if len(xy) > 6000:
        xy = xy[np.linspace(0, len(xy) - 1, 6000).astype(int)]
    best, best_a = -1.0, 0.0
    for a in np.radians(np.arange(0.0, 90.0, 1.5)):
        u = np.array([math.cos(a), math.sin(a)])
        w = np.array([-u[1], u[0]])
        score = 0.0
        for v in (xy @ u, xy @ w):
            h = np.bincount(np.floor((v - v.min()) / 0.02).astype(np.int64))
            score += float((h.astype(float) ** 2).sum())
        if score > best:
            best, best_a = score, a
    u = np.array([math.cos(best_a), math.sin(best_a)])
    return u, np.array([-u[1], u[0]])


def _slabs(p, rgb, pca, used, B: _Builder, u, w) -> None:
    """Flat horizontal surfaces -> slabs (rectangles in the object's plan axes)."""
    ev, evec = pca["ev"], pca["evec"]
    normal = evec[:, :, 0]
    planar = (ev[:, 0] < 0.12 * ev[:, 1]) & (ev[:, 1] > 0.15 * ev[:, 2])
    horiz = planar & (np.abs(normal[:, 2]) > 0.9) & ~used
    if horiz.sum() < 8:
        return
    keys = pca["keys"][horiz]
    lab = _label(keys, _offsets26(pca["span"]))
    vox_ids = np.nonzero(horiz)[0]
    inv = pca["inv"]
    order = np.argsort(inv, kind="stable")
    starts = np.searchsorted(inv[order], np.arange(len(pca["keys"]) + 1))
    v = VOXEL
    for c in range(lab.max() + 1):
        vids = vox_ids[lab == c]
        if len(vids) < 10:
            continue
        pts_idx = np.concatenate([order[starts[i]:starts[i + 1]] for i in vids])
        q = p[pts_idx]
        z = q[:, 2]
        z_top = float(np.percentile(z, 90))
        t = float(np.clip(np.percentile(z, 95) - np.percentile(z, 5), 0.025, 0.08))
        s_, t_ = q[:, :2] @ u, q[:, :2] @ w
        s0, t0 = s_.min(), t_.min()
        mi = np.floor((s_ - s0) / v).astype(np.int64)
        mj = np.floor((t_ - t0) / v).astype(np.int64)
        mask = np.zeros((mi.max() + 1, mj.max() + 1), bool)
        mask[mi, mj] = True
        mask = _close(mask)
        rects = _simple_rects(mask)
        colour = np.median(rgb[pts_idx], axis=0)
        for i0, j0, i1, j1 in rects:
            corners = []
            for a, b in ((i0, j0), (i1, j0), (i1, j1), (i0, j1)):
                sa, tb = s0 + a * v, t0 + b * v
                corners.append(u * sa + w * tb)
            B.box(_box(corners, z_top - t, z_top), colour, "slabs")
        used[vids] = True


def _panels(p, rgb, pca, used, B: _Builder) -> None:
    """Flat vertical surfaces -> panels (rectangles in their plane, 3 cm thick)."""
    ev, evec = pca["ev"], pca["evec"]
    normal = evec[:, :, 0].copy()
    planar = (ev[:, 0] < 0.12 * ev[:, 1]) & (ev[:, 1] > 0.15 * ev[:, 2])
    vert = planar & (np.abs(normal[:, 2]) < 0.3) & ~used
    if vert.sum() < 8:
        return
    vox_ids = np.nonzero(vert)[0]
    nxy = normal[vox_ids, :2]
    nxy /= np.maximum(np.linalg.norm(nxy, axis=1), 1e-9)[:, None]
    ang = np.mod(np.arctan2(nxy[:, 1], nxy[:, 0]), math.pi)
    abin = np.floor(ang / math.radians(12)).astype(np.int64) % 15
    inv = pca["inv"]
    order = np.argsort(inv, kind="stable")
    starts = np.searchsorted(inv[order], np.arange(len(pca["keys"]) + 1))
    cen = np.zeros((len(pca["keys"]), 3))
    cnt = np.bincount(inv, minlength=len(pca["keys"])).astype(float)
    for k in range(3):
        cen[:, k] = np.bincount(inv, weights=p[:, k], minlength=len(pca["keys"])) / np.maximum(cnt, 1)
    v = VOXEL
    for b in np.unique(abin):
        a_mid = (b + 0.5) * math.radians(12)
        n = np.array([math.cos(a_mid), math.sin(a_mid)])
        sel = vox_ids[abin == b]
        d = cen[sel, :2] @ n
        dbin = np.floor(d / 0.06).astype(np.int64)
        for db in np.unique(dbin):
            grp = sel[(dbin == db) | (dbin == db + 1)]
            grp = grp[~used[grp]]
            if len(grp) < 10:
                continue
            lab = _label(pca["keys"][grp], _offsets26(pca["span"]))
            for c in range(lab.max() + 1):
                vids = grp[lab == c]
                if len(vids) < 10:
                    continue
                pts_idx = np.concatenate([order[starts[i]:starts[i + 1]] for i in vids])
                q = p[pts_idx]
                qq = q[:, :2] - q[:, :2].mean(axis=0)
                _, vecs = np.linalg.eigh(qq.T @ qq)
                nn = vecs[:, 0]
                uu = np.array([-nn[1], nn[0]])
                off = float(np.median(q[:, :2] @ nn))
                s_ = q[:, :2] @ uu
                z = q[:, 2]
                s0, z0 = s_.min(), z.min()
                mi = np.floor((s_ - s0) / v).astype(np.int64)
                mj = np.floor((z - z0) / v).astype(np.int64)
                mask = np.zeros((mi.max() + 1, mj.max() + 1), bool)
                mask[mi, mj] = True
                mask = _close(mask)
                rects = _simple_rects(mask)
                colour = np.median(rgb[pts_idx], axis=0)
                for i0, j0, i1, j1 in rects:
                    sa, sb = s0 + i0 * v, s0 + i1 * v
                    za, zb = z0 + j0 * v, z0 + j1 * v
                    corners = [uu * sa + nn * (off - 0.015), uu * sb + nn * (off - 0.015),
                               uu * sb + nn * (off + 0.015), uu * sa + nn * (off + 0.015)]
                    B.box(_box(corners, za, zb), colour, "panels")
                used[vids] = True


def _bars(p, rgb, pca, used, B: _Builder) -> None:
    """Straight thin members -> bars: a line seeded by a voxel's own direction, kept when a run of at least
    30 cm of points follows it within 3.5 cm."""
    ev, evec = pca["ev"], pca["evec"]
    linear = (ev[:, 2] > 5.0 * ev[:, 1]) & ~used
    if linear.sum() < 5:
        return
    inv = pca["inv"]
    cand_pts = np.nonzero(linear[inv])[0]
    if len(cand_pts) < 20:
        return
    q = p[cand_pts]
    free = np.ones(len(q), bool)
    vox_of = inv[cand_pts]
    seeds = np.nonzero(linear)[0]
    rng = np.random.default_rng(5)
    rng.shuffle(seeds)
    cen = {}
    fails = 0
    for s in seeds:
        if fails > 60 or free.sum() < 15:
            break
        if not linear[s] or used[s]:
            continue
        mine = vox_of == s
        if not (mine & free).any():
            continue
        c = q[mine].mean(axis=0)
        d = evec[s, :, 2]
        rel = q - c
        t = rel @ d
        perp = np.linalg.norm(rel - t[:, None] * d, axis=1)
        on = free & (perp < 0.035)
        if on.sum() < 10:
            fails += 1
            continue
        m0 = q[on].mean(axis=0)
        d = np.linalg.svd(q[on] - m0, full_matrices=False)[2][0]
        rel = q - m0
        t = rel @ d
        perp = np.linalg.norm(rel - t[:, None] * d, axis=1)
        on = free & (perp < 0.035)
        idx = np.nonzero(on)[0]
        ti = t[idx]
        o = np.argsort(ti)
        idx, ti = idx[o], ti[o]
        best = None
        for run in np.split(np.arange(len(idx)), np.nonzero(np.diff(ti) > 0.1)[0] + 1):
            if len(run) < 2:
                continue
            length = ti[run[-1]] - ti[run[0]]
            if length >= 0.3 and len(run) >= 10 * length and (best is None or length > best[1]):
                best = (run, length)
        if best is None:
            fails += 1
            continue
        run, _ = best
        mem = idx[run]
        e1 = np.cross(d, [0.0, 0.0, 1.0])
        e1 = e1 / np.linalg.norm(e1) if np.linalg.norm(e1) > 1e-6 else np.array([1.0, 0.0, 0.0])
        e2 = np.cross(e1, d)
        rel_m = q[mem] - m0
        pp = rel_m - (rel_m @ d)[:, None] * d
        a1, a2 = pp @ e1, pp @ e2
        w_ = float(np.clip(np.percentile(a1, 95) - np.percentile(a1, 5) + 0.015, 0.02, 0.15))
        h_ = float(np.clip(np.percentile(a2, 95) - np.percentile(a2, 5) + 0.015, 0.02, 0.15))
        off = e1 * float(np.mean(a1)) + e2 * float(np.mean(a2))
        p0, p1 = m0 + d * ti[run[0]] + off, m0 + d * ti[run[-1]] + off
        B.box(_bar(p0, p1, w_, h_), np.median(rgb[cand_pts[mem]], axis=0), "bars")
        free[mem] = False
        used[np.unique(vox_of[mem])] = True
        fails = 0


def _rest(p, rgb, pca, used, B: _Builder, size: float) -> None:
    """What no flat surface or member explains: small bits as boxes, larger ones as a smooth surface."""
    left = ~used[pca["inv"]]
    if left.sum() < 15:
        return
    q, c = p[left], rgb[left]
    v = 0.08
    ijk = np.floor((q - q.min(axis=0)) / v).astype(np.int64) + 1
    span = ijk.max(axis=0) + 2
    keys = (ijk[:, 0] * span[1] + ijk[:, 1]) * span[2] + ijk[:, 2]
    uk, inv = np.unique(keys, return_inverse=True)
    inv = inv.reshape(-1)
    lab = _label(uk, _offsets26(span))[inv]
    for g in range(lab.max() + 1):
        sel = lab == g
        if sel.sum() < 8:
            continue
        qq, cc = q[sel], c[sel]
        ext = qq.max(axis=0) - qq.min(axis=0)
        if ext.max() < 0.25 or sel.sum() < 60:
            u, w = _plan_axes(qq)
            s_, t_ = qq[:, :2] @ u, qq[:, :2] @ w
            corners = [u * s_.min() + w * t_.min(), u * s_.max() + w * t_.min(), u * s_.max() + w * t_.max(),
                       u * s_.min() + w * t_.max()]
            B.box(_box(corners, qq[:, 2].min(), max(qq[:, 2].max(), qq[:, 2].min() + 0.02)),
                  np.median(cc, axis=0), "smooth")
            continue
        h = float(np.clip(ext.max() / 30.0, 0.04, 0.12))
        verts, faces, vcol = surface_nets(qq, cc, h)
        if len(faces):
            B.add(verts, faces, vcol[faces].mean(axis=1))
            B.counts["smooth"] += 1


def _manhattan(p: np.ndarray, rgb: np.ndarray, B: _Builder) -> np.ndarray:
    """Flat surfaces along the object's own three axes (its plan's main directions and up): the most crowded
    5 cm thick layer of points across an axis, split into connected patches, each patch drawn as a few
    rectangles (a plate; a narrow one is a bar). Repeated while layers hold enough points. Returns which points
    the plates and bars take."""
    u, w = _plan_axes(p)
    R = np.array([[u[0], u[1], 0.0], [w[0], w[1], 0.0], [0.0, 0.0, 1.0]])
    q = p @ R.T
    n = len(q)
    used = np.zeros(n, bool)
    tried = np.zeros((3, n), bool)
    boxes: list = []
    need = max(25, int(0.008 * n))
    cell = 0.05
    from app.services.scan_model import _mask_label
    for _ in range(300):
        best = None
        for ax in (2, 0, 1):
            ok = ~used & ~tried[ax]
            if ok.sum() < need:
                continue
            vals = q[ok, ax]
            b0 = math.floor(vals.min() / 0.01)
            h = np.bincount(np.floor(vals / 0.01).astype(np.int64) - b0)
            hs = np.convolve(h, np.ones(7), "same")
            k = int(np.argmax(hs))
            if hs[k] >= need and (best is None or hs[k] > best[0]):
                best = (hs[k], ax, (k + b0 + 0.5) * 0.01)
        if best is None:
            break
        _, ax, c = best
        band = ~used & ~tried[ax] & (np.abs(q[:, ax] - c) <= 0.035)
        tried[ax, band] = True
        idx = np.nonzero(band)[0]
        a1, a2 = [x for x in (0, 1, 2) if x != ax]
        lo1, lo2 = q[idx, a1].min(), q[idx, a2].min()
        mi = np.floor((q[idx, a1] - lo1) / cell).astype(np.int64)
        mj = np.floor((q[idx, a2] - lo2) / cell).astype(np.int64)
        mask = np.zeros((mi.max() + 1, mj.max() + 1), bool)
        mask[mi, mj] = True
        lab = _mask_label(_close(mask))
        if lab.max() < 0:
            continue
        plab = lab[mi, mj]
        for g in range(lab.max() + 1):
            cells = lab == g
            mine = idx[plab == g]
            if cells.sum() < 6 or len(mine) < 15:
                continue
            taken = False
            th = float(np.clip(np.percentile(q[mine, ax], 90) - np.percentile(q[mine, ax], 10), 0.02, 0.05))
            centre = float(np.median(q[mine, ax]))
            colour = np.median(rgb[mine], axis=0)
            for i0, j0, i1, j1 in _simple_rects(cells):
                r1 = (lo1 + i0 * cell, lo1 + i1 * cell)
                r2 = (lo2 + j0 * cell, lo2 + j1 * cell)
                w1, w2 = r1[1] - r1[0], r2[1] - r2[0]
                t = th
                kind = "slabs" if ax == 2 else "panels"
                if min(w1, w2) <= 0.1:                      # a narrow strip: a bar, as thick as it is wide
                    if max(w1, w2) < 0.3:
                        continue                            # a short slice of a slanted or curved surface
                    t = max(th, min(w1, w2))
                    kind = "bars"
                lo3, hi3 = centre - t / 2, centre + t / 2
                box = np.zeros((2, 3))
                box[0, ax], box[1, ax] = lo3, hi3
                box[0, a1], box[1, a1] = r1
                box[0, a2], box[1, a2] = r2
                boxes.append((box, colour, kind))
                taken = True
            if taken:
                used[mine] = True
    for box, colour, kind in _join_bars(boxes):
        (s0, t0, z0), (s1, t1, z1) = box
        corners = [u * s0 + w * t0, u * s1 + w * t0, u * s1 + w * t1, u * s0 + w * t1]
        B.box(_box(corners, z0, z1), colour, kind)
    return used


def _join_bars(boxes: list) -> list:
    """Bars on one line with short gaps between them (a rail or frame member the scan saw in pieces) joined into
    one bar."""
    bars = [b for b in boxes if b[2] == "bars"]
    rest = [b for b in boxes if b[2] != "bars"]
    out = []
    groups: dict[tuple, list] = {}
    for box, colour, kind in bars:
        ext = box[1] - box[0]
        ax = int(np.argmax(ext))                                   # the bar's long axis
        others = [a for a in (0, 1, 2) if a != ax]
        key = (ax,) + tuple(int(round((box[0][a] + box[1][a]) / 2 / 0.04)) for a in others)
        groups.setdefault(key, []).append((box, colour))
    for key, items in groups.items():
        ax = key[0]
        items.sort(key=lambda it: it[0][0][ax])
        cur_box, cur_col = items[0][0].copy(), items[0][1]
        for box, colour in items[1:]:
            if box[0][ax] - cur_box[1][ax] <= 0.4:
                cur_box[0] = np.minimum(cur_box[0], box[0])
                cur_box[1] = np.maximum(cur_box[1], box[1])
            else:
                out.append((cur_box, cur_col, "bars"))
                cur_box, cur_col = box.copy(), colour
        out.append((cur_box, cur_col, "bars"))
    return rest + out


def _leftovers(p: np.ndarray, rgb: np.ndarray, B: _Builder, size: float) -> None:
    """Points no plate or bar took: small bits as boxes, larger ones as a smooth surface."""
    if len(p) < 15:
        return
    v = 0.08
    ijk = np.floor((p - p.min(axis=0)) / v).astype(np.int64) + 1
    span = ijk.max(axis=0) + 2
    keys = (ijk[:, 0] * span[1] + ijk[:, 1]) * span[2] + ijk[:, 2]
    uk, inv = np.unique(keys, return_inverse=True)
    lab = _label(uk, _offsets26(span))[inv.reshape(-1)]
    for g in range(lab.max() + 1):
        sel = lab == g
        if sel.sum() < 10:
            continue
        qq, cc = p[sel], rgb[sel]
        ext = qq.max(axis=0) - qq.min(axis=0)
        if sel.sum() < 40:
            continue                                   # a few stray points round the plates, not a part
        if ext.max() < 0.3 or sel.sum() < 120:
            u, w = _plan_axes(qq)
            s_, t_ = qq[:, :2] @ u, qq[:, :2] @ w
            corners = [u * s_.min() + w * t_.min(), u * s_.max() + w * t_.min(), u * s_.max() + w * t_.max(),
                       u * s_.min() + w * t_.max()]
            B.box(_box(corners, qq[:, 2].min(), max(qq[:, 2].max(), qq[:, 2].min() + 0.02)),
                  np.median(cc, axis=0), "smooth")
            continue
        verts, faces, vcol = surface_nets(qq, cc, float(np.clip(ext.max() / 30.0, 0.04, 0.1)))
        if len(faces):
            B.add(verts, faces, vcol[faces].mean(axis=1))
            B.counts["smooth"] += 1


def _upright(p: np.ndarray, rgb: np.ndarray, B: _Builder) -> bool:
    """A pole, post, bollard or bottle: a round upright fitted to its points (centre and radius from the lower
    part), and a box for a head wider than the pole (a lamp, a sign) on top. False when it is not round."""
    z0, z1 = float(p[:, 2].min()), float(p[:, 2].max())
    h = z1 - z0
    if h < 0.4:
        return False
    shaft = p[:, 2] < z0 + 0.8 * h
    if shaft.sum() < 15:
        return False
    xy = p[shaft, :2]
    c = np.median(xy, axis=0)
    d = np.linalg.norm(xy - c, axis=1)
    r = float(np.clip(np.percentile(d, 70), 0.025, 0.45))
    if np.percentile(d, 95) > 2.5 * r + 0.05:
        return False                                       # not one round upright
    head = p[:, 2] >= z0 + 0.8 * h
    top = z1
    if head.sum() >= 15:
        hx = p[head, :2]
        if np.max(np.linalg.norm(hx - c, axis=1)) > r + 0.15:  # a lamp or sign wider than the pole
            u, w = _plan_axes(p[head])
            s_, t_ = hx @ u, hx @ w
            corners = [u * s_.min() + w * t_.min(), u * s_.max() + w * t_.min(), u * s_.max() + w * t_.max(),
                       u * s_.min() + w * t_.max()]
            hz = p[head, 2]
            B.box(_box(corners, float(np.percentile(hz, 5)), float(hz.max())), np.median(rgb[head], axis=0), "panels")
            top = float(np.percentile(hz, 5)) + 0.05
    verts, faces = _cylinder(np.array([c[0], c[1], z0]), np.array([c[0], c[1], top]), r, seg=12)
    B.add(verts, faces, np.median(rgb[shaft], axis=0))
    B.counts["bars"] += 1
    return True


def _fit_box(p: np.ndarray, tol: float = 0.04):
    """The object as one solid box (a carton, pallet load, cabinet, boxy machine): its oriented box in plan (main
    directions) and height, kept when most points lie on the box's faces and the faces the scan could see are
    covered. Returns (corners, share of points on the faces) or None."""
    if len(p) < 30:
        return None
    u, w = _plan_axes(p)
    s_, t_, z = p[:, :2] @ u, p[:, :2] @ w, p[:, 2]
    lo = np.array([np.percentile(s_, 1), np.percentile(t_, 1), z.min()])
    hi = np.array([np.percentile(s_, 99), np.percentile(t_, 99), np.percentile(z, 99.5)])
    size = hi - lo
    if size.min() < 0.08:
        return None
    d = np.stack([np.abs(s_ - lo[0]), np.abs(s_ - hi[0]), np.abs(t_ - lo[1]), np.abs(t_ - hi[1]), np.abs(z - hi[2])],
                 axis=1)
    near = d.min(axis=1) < tol
    share = float(near.mean())
    if share < 0.85:
        return None
    # the top and at least two sides must hold points over most of their area (not a frame or an open rack)
    face = d.argmin(axis=1)
    covered = []
    for f, (a1, a2, n1, n2) in enumerate(((t_, z, size[1], size[2]), (t_, z, size[1], size[2]), (s_, z, size[0], size[2]),
                                          (s_, z, size[0], size[2]), (s_, t_, size[0], size[1]))):
        sel = near & (face == f)
        if sel.sum() < 5:
            covered.append(0.0)
            continue
        cells = np.unique(np.column_stack([np.floor((a1[sel] - a1[sel].min()) / 0.1),
                                           np.floor((a2[sel] - a2[sel].min()) / 0.1)]), axis=0)
        covered.append(len(cells) / max(1.0, math.ceil(n1 / 0.1) * math.ceil(n2 / 0.1)))
    if covered[4] < 0.5 or sorted(covered[:4])[-2] < 0.5:
        return None
    corners = [u * lo[0] + w * lo[1], u * hi[0] + w * lo[1], u * hi[0] + w * hi[1], u * lo[0] + w * hi[1]]
    return _box(corners, lo[2], hi[2]), share


def _fit_cylinder(p: np.ndarray, tol: float = 0.04):
    """The object as one upright cylinder (a tank, drum, vessel, round column): a circle fitted to its points in
    plan, kept when most points lie on the round face. Returns (centre, radius, z0, z1, share) or None."""
    if len(p) < 40:
        return None
    z0, z1 = float(p[:, 2].min()), float(np.percentile(p[:, 2], 99.5))
    if z1 - z0 < 0.3:
        return None
    xy = p[:, :2]
    A = np.column_stack([2 * xy, np.ones(len(xy))])
    b = (xy ** 2).sum(axis=1)
    try:
        sol, *_ = np.linalg.lstsq(A, b, rcond=None)
    except np.linalg.LinAlgError:
        return None
    c = sol[:2]
    r2 = sol[2] + c @ c
    if r2 <= 0:
        return None
    r = math.sqrt(r2)
    if r < 0.05 or r > 3.0:
        return None
    d = np.abs(np.linalg.norm(xy - c, axis=1) - r)
    top = p[:, 2] > z1 - tol
    on = (d < tol) | (top & (np.linalg.norm(xy - c, axis=1) < r + tol))
    share = float(on.mean())
    if share < 0.85:
        return None
    ang = np.arctan2(xy[:, 1] - c[1], xy[:, 0] - c[0])
    arc = len(np.unique(np.floor((ang + math.pi) / (2 * math.pi) * 24))) / 24.0
    if arc < 0.3:                                   # a sliver of a circle is any curved thing, not a cylinder
        return None
    return c, r, z0, z1, share


def object_shape(p: np.ndarray, rgb: np.ndarray, kind: str = "") -> dict[str, Any] | None:
    """The mesh of one object from its points (metres) and colours. Man-made things: plates and bars on the flat
    surfaces along the object's own axes (tops, shelves, sides, screens, legs, rails), the few points left as small
    boxes or smooth parts; when flat surfaces explain little of it, one smooth surface. Plants and vehicles are
    wrapped whole (smooth); a tree is a round trunk and a smooth canopy. Returns vertices, faces, parts (colours),
    colour and a sentence on how it was built."""
    if len(p) < 10:
        return None
    rgb = np.asarray(rgb, float)
    B = _Builder()
    ext = p.max(axis=0) - p.min(axis=0)
    size = float(ext.max())
    k = kind.lower()
    if "tree" in k:
        green = (rgb[:, 1] > rgb[:, 0] + 20) & (rgb[:, 1] > rgb[:, 2] + 15)
        canopy = green | (p[:, 2] > np.percentile(p[:, 2], 40))
        trunk = ~canopy
        if trunk.sum() >= 20:
            t = p[trunk]
            c = t[:, :2].mean(axis=0)
            r = float(np.clip(np.median(np.linalg.norm(t[:, :2] - c, axis=1)), 0.05, 0.6))
            z_top = float(p[canopy, 2].min()) + 0.3 if canopy.any() else float(t[:, 2].max())
            verts, faces = _cylinder(np.array([c[0], c[1], t[:, 2].min()]), np.array([c[0], c[1], z_top]), r)
            B.add(verts, faces, np.median(rgb[trunk], axis=0))
            B.counts["bars"] += 1
        if canopy.sum() >= 20:
            verts, faces, vcol = surface_nets(p[canopy], rgb[canopy], float(np.clip(size / 30.0, 0.08, 0.25)))
            B.add(verts, faces, vcol[faces].mean(axis=1))
            B.counts["smooth"] += 1
        how = "a round trunk and a smooth canopy wrapped round its points"
    elif re.search(r"\b(pole|post|bollard|cylinder)\b", k) and _upright(p, rgb, B):
        how = "a round upright (and the head on top) fitted to its points"
    elif ORGANIC.search(k):
        verts, faces, vcol = surface_nets(p, rgb, float(np.clip(size / 35.0, 0.05, 0.15)))
        B.add(verts, faces, vcol[faces].mean(axis=1))
        B.counts["smooth"] += 1
        how = "a smooth surface wrapped round its points"
    elif (cyl := _fit_cylinder(p)) is not None:
        c, r, z0, z1, share = cyl
        verts, faces = _cylinder(np.array([c[0], c[1], z0]), np.array([c[0], c[1], z1]), r, seg=24)
        B.add(verts, faces, np.median(rgb, axis=0))
        B.counts["bars"] += 1
        how = f"one upright cylinder (Ø {2 * r * 1000:.0f} mm; {share:.0%} of its points on the fitted surface)"
    elif (bx := _fit_box(p)) is not None:
        corners, share = bx
        B.box(corners, np.median(rgb, axis=0), "slabs")
        how = f"one solid box ({share:.0%} of its points on the fitted faces)"
    else:
        used = _manhattan(p, rgb, B)
        if used.mean() < 0.55:                     # mostly curved or irregular: one smooth surface reads better
            B = _Builder()
            verts, faces, vcol = surface_nets(p, rgb, float(np.clip(size / 35.0, 0.04, 0.12)))
            B.add(verts, faces, vcol[faces].mean(axis=1))
            B.counts["smooth"] += 1
            how = "a smooth surface wrapped round its points (few flat surfaces)"
        else:
            _leftovers(p[~used], rgb[~used], B, size)
            c = B.counts
            bits = [f"{c['slabs']} plate(s) on flat tops and shelves" if c["slabs"] else "",
                    f"{c['panels']} plate(s) on its sides" if c["panels"] else "",
                    f"{c['bars']} bar(s) (legs, rails, frames)" if c["bars"] else "",
                    f"{c['smooth']} small or curved part(s)" if c["smooth"] else ""]
            how = ", ".join(b for b in bits if b) or "its points"
    mesh = B.mesh()
    if mesh is None:
        return None
    mesh["how"] = how
    mesh["counts"] = dict(B.counts)
    return mesh
