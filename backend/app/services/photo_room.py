"""
Room from photos: photos taken from one spot in a room while turning round (a phone held at about eye height,
each photo overlapping the next) are stitched into a 360-degree panorama, and the room's walls, floor and ceiling
are found in it. The result is a coloured point cloud of the room's surfaces (E57 and PLY) and a DXF floor plan of
the room (walls, level of the floor and of the ceiling), which the project's normal steps turn into the 3D model.

How it works
* Photos are put in the order they were taken (EXIF time, else file name). Each is matched only with the next
  ones (SIFT features on contrast-enhanced grey, ratio test), and the turn between two photos is found from the
  matched view rays alone (the camera only turns: two matches fix a rotation; RANSAC, then least squares).
* The lens: the 35 mm-equivalent focal length in EXIF (most phones write it), refined so that the turns round the
  room add up to one full turn (the loop of photos closes).
* Level: vertical edges in the photos (wall corners, door and window frames) are vertical in the room; the up
  direction is the one all of them meet at. The room's two wall directions come from its horizontal edges.
* The room: a box with walls along those two directions. On the panorama, the line where a wall meets the floor
  and the line where it meets the ceiling follow from the wall's distance; the distances (and the ceiling's height)
  that put those lines on the strongest edges of the panorama are searched for. Sizes come out in units of the
  camera's height, made metric by the camera height (default 1.5 m) or by the ceiling height when it is given.
* A single photo that is already a 360-degree panorama (2:1, equirectangular, from a 360 camera or a phone's photo
  sphere) is used as it is.

Limits: one room, rectangular in plan, photographed from one spot. Furniture is not modelled: it shows in the point
cloud as colour on the walls and floor behind it. Doors and windows are not found. Needs OpenCV
(opencv-python-headless); HEIC photos need pillow-heif.
"""
from __future__ import annotations

import json
import math
import re
import struct
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp"}
VERSION = 1
WORK_LONG = 1400                 # photos are matched at this size (long side, px)
PANO_W = 2048                    # the panorama (equirectangular, 2:1)
SEARCH_W = 1024                  # the room is searched for on a panorama this wide
DEFAULT_CAMERA_HEIGHT_M = 1.5
DEFAULT_F35 = 26.0               # a phone's main camera, when the photo does not say
WALL_THICKNESS_MM = 150.0
MAX_POINTS = 700_000
MIN_PHOTOS = 3
OUTPUT_DIR = "photo_room"

Progress = Callable[[str, float], None]


class PhotoRoomError(ValueError):
    """The photos could not be made into a room (the message says why, for the person)."""


def missing_support() -> str | None:
    """None when the room-from-photos step can run here, else what to install."""
    try:
        import cv2  # noqa: F401
    except Exception:
        return ("Room from photos needs OpenCV: run 'Install photo support.bat' in the project folder "
                "(or: pip install opencv-python-headless) and restart Innoclique.")
    return None


def is_photo(name: str) -> bool:
    return Path(name).suffix.lower() in PHOTO_SUFFIXES


# --------------------------------------------------------------------------------------------------------------
# Photos
# --------------------------------------------------------------------------------------------------------------

def _open_image(path: Path):
    from PIL import Image, ImageOps
    if path.suffix.lower() in (".heic", ".heif"):
        try:
            import pillow_heif  # type: ignore
            pillow_heif.register_heif_opener()
        except Exception as exc:
            raise PhotoRoomError(f"{path.name}: HEIC photos need pillow-heif (pip install pillow-heif), or send them as "
                                 "JPEG (most phones can: Settings > Camera > Formats > Most Compatible).") from exc
    image = Image.open(path)
    exif = {}
    try:
        raw = image.getexif()
        exif = dict(raw)
        exif.update(raw.get_ifd(0x8769))
    except Exception:
        pass
    image = ImageOps.exif_transpose(image).convert("RGB")
    return image, exif


def _exif_time(exif: dict) -> str | None:
    value = exif.get(0x9003) or exif.get(0x0132)
    if not value:
        return None
    sub = str(exif.get(0x9291) or exif.get(0x9290) or "").strip()
    return f"{str(value).strip()}.{sub}" if sub else str(value).strip()


def read_photo(path: Path, name: str | None = None) -> dict[str, Any]:
    """A photo at the working size, with what EXIF says about its lens and time."""
    image, exif = _open_image(Path(path))
    w0, h0 = image.size
    scale = WORK_LONG / max(w0, h0)
    if scale < 1:
        from PIL import Image
        image = image.resize((round(w0 * scale), round(h0 * scale)), Image.LANCZOS)
    rgb = np.asarray(image, dtype=np.uint8)
    h, w = rgb.shape[:2]
    f35 = exif.get(0xA405)
    try:
        f35 = float(f35) if f35 else None
    except (TypeError, ValueError):
        f35 = None
    if f35 is not None and not 8 <= f35 <= 300:
        f35 = None
    return {
        "name": name or Path(path).name, "rgb": rgb, "width": w, "height": h, "original_size": [w0, h0],
        "f35": f35, "time": _exif_time(exif),
        "camera": " ".join(str(exif.get(t, "")).strip() for t in (0x010F, 0x0110)).strip() or None,
        "equirectangular": abs(w0 / h0 - 2.0) < 0.04 and w0 >= 1800,
    }


def _natural_key(name: str):
    """IMG_9 before IMG_10, and 'photo.jpg' before 'photo (1).jpg' (how phones and WhatsApp number copies)."""
    stem = Path(name).stem
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", stem)]


def order_photos(photos: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """The order they were taken: by EXIF time when every photo has one, else by file name."""
    if all(p.get("time") for p in photos) and len({p["time"] for p in photos}) == len(photos):
        return sorted(photos, key=lambda p: (p["time"], _natural_key(p["name"]))), "the time each photo was taken"
    return sorted(photos, key=lambda p: _natural_key(p["name"])), "their file names"


def focal_px(photo: dict[str, Any], f35: float | None = None) -> float:
    """Focal length in pixels from a 35 mm-equivalent focal length (defined on the diagonal: 43.27 mm)."""
    f35 = f35 or photo.get("f35") or DEFAULT_F35
    return f35 * math.hypot(photo["width"], photo["height"]) / 43.27


# --------------------------------------------------------------------------------------------------------------
# Turning round: the rotation of every photo
# --------------------------------------------------------------------------------------------------------------

def _rays(pts: np.ndarray, photo: dict[str, Any], f: float) -> np.ndarray:
    v = np.column_stack([(pts[:, 0] - photo["width"] / 2) / f, (pts[:, 1] - photo["height"] / 2) / f,
                         np.ones(len(pts))])
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def _kabsch(a: np.ndarray, b: np.ndarray, w: np.ndarray | None = None) -> np.ndarray:
    """R with b ~ R a (rows are unit vectors)."""
    m = (b * (w[:, None] if w is not None else 1)).T @ a
    u, _, vt = np.linalg.svd(m)
    d = np.diag([1.0, 1.0, float(np.sign(np.linalg.det(u @ vt)) or 1.0)])
    return u @ d @ vt


def _angle_deg(r: np.ndarray) -> float:
    return math.degrees(math.acos(float(np.clip((np.trace(r) - 1) / 2, -1, 1))))


def _features(photos: list[dict[str, Any]]):
    import cv2
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.01, edgeThreshold=15)
    out = []
    for p in photos:
        grey = clahe.apply(cv2.cvtColor(p["rgb"], cv2.COLOR_RGB2GRAY))
        kps, desc = sift.detectAndCompute(grey, None)
        out.append((np.array([k.pt for k in kps], np.float64).reshape(-1, 2), desc))
    return out


def _matcher():
    import cv2
    return cv2.FlannBasedMatcher({"algorithm": 1, "trees": 4}, {"checks": 64})


def _match_pair(fa, fb, pa, pb, f_scale: float, rng) -> dict[str, Any] | None:
    import cv2
    (pts_a, da), (pts_b, db) = fa, fb
    if da is None or db is None or len(da) < 8 or len(db) < 8:
        return None
    knn = _matcher().knnMatch(da, db, k=2)
    good = [m[0] for m in knn if len(m) == 2 and m[0].distance < 0.8 * m[1].distance]
    if len(good) < 10:
        return None
    ia = np.array([g.queryIdx for g in good]); ib = np.array([g.trainIdx for g in good])
    a = _rays(pts_a[ia], pa, focal_px(pa) * f_scale); b = _rays(pts_b[ib], pb, focal_px(pb) * f_scale)
    thr = math.radians(0.8)
    best = None
    for _ in range(500):
        s = rng.choice(len(good), 2, replace=False)
        if float(np.dot(a[s[0]], a[s[1]])) > 0.9995:
            continue
        r = _kabsch(a[s], b[s])
        inl = np.arccos(np.clip(np.sum((a @ r.T) * b, 1), -1, 1)) < thr
        if best is None or inl.sum() > best[1].sum():
            best = (r, inl)
    if best is None:
        return None
    r, inl = best
    for _ in range(3):
        if inl.sum() < 3:
            return None
        r = _kabsch(a[inl], b[inl])
        inl = np.arccos(np.clip(np.sum((a @ r.T) * b, 1), -1, 1)) < thr
    n = int(inl.sum())
    if n < 12 or n < 0.15 * len(good):
        return None
    return {"R": r, "inliers": n, "matches": len(good), "ia": ia[inl], "ib": ib[inl]}


def _moved_pairs(pairs: dict, n: int, feats) -> list[tuple[int, int]]:
    """
    Pairs of photos that show the same things but not as a turn on the spot: many points match, and they fit a
    camera that moved (epipolar geometry) while no turn fits them.
    """
    import cv2
    out = []
    candidates = ([(i, j) for i in range(n) for j in range(i + 1, n)] if n <= 30
                  else [(i, (i + d) % n) for i in range(n) for d in (1, 2)])
    for i, j in candidates:
        if True:
            if (i, j) in pairs or (j, i) in pairs:
                continue
            (pa, da), (pb, db) = feats[i], feats[j]
            if da is None or db is None or len(da) < 20 or len(db) < 20:
                continue
            knn = _matcher().knnMatch(da, db, k=2)
            good = [m[0] for m in knn if len(m) == 2 and m[0].distance < 0.75 * m[1].distance]
            if len(good) < 60:
                continue
            a = pa[[g.queryIdx for g in good]].astype(np.float32)
            b = pb[[g.trainIdx for g in good]].astype(np.float32)
            _, inl = cv2.findFundamentalMat(a, b, cv2.FM_RANSAC, 2.0, 0.99)
            if inl is not None and int(inl.sum()) >= 30:
                out.append((min(i, j), max(i, j)))
    return sorted(set(out))


def _bridge_gaps(pairs: dict, n: int, feats, photos) -> list[tuple[int, int]]:
    """
    Photos next to each other in the order taken that could not be matched (a plain wall between them) are joined
    by the usual turn between neighbours, so the room is still complete (that join is less exact).
    """
    steps = [m["R"] for (i, j), m in pairs.items() if j == (i + 1) % n]
    if len(steps) < max(2, n // 2) or n < 4:
        return []
    # the average neighbour turn (chordal mean)
    mean = _project_so3(sum(steps))
    bridged = []
    for i in range(n):
        j = (i + 1) % n
        if (i, j) in pairs or (j, i) in pairs:
            continue
        pairs[(i, j)] = {"R": mean, "inliers": 1, "matches": 0, "prior": True,
                         "ia": np.zeros(0, int), "ib": np.zeros(0, int)}
        bridged.append((i, j))
    return bridged


def _pair_rotation(match, fa, fb, pa, pb, f_scale: float) -> tuple[np.ndarray, float]:
    if match.get("prior"):
        return match["R"], 0.0
    a = _rays(fa[0][match["ia"]], pa, focal_px(pa) * f_scale)
    b = _rays(fb[0][match["ib"]], pb, focal_px(pb) * f_scale)
    r = _kabsch(a, b)
    err = np.arccos(np.clip(np.sum((a @ r.T) * b, 1), -1, 1))
    return r, float(np.mean(err))


def _project_so3(m: np.ndarray) -> np.ndarray:
    u, _, vt = np.linalg.svd(m)
    d = np.diag([1.0, 1.0, float(np.sign(np.linalg.det(u @ vt)) or 1.0)])
    return u @ d @ vt


def solve_rotations(photos: list[dict[str, Any]], report: Progress | None = None) -> dict[str, Any]:
    """
    Camera-to-world rotations (OpenCV camera axes: x right, y down, z forward; the world is the first photo's
    camera), a focal scale common to all photos, and how the photos were linked.
    """
    report = report or (lambda *_: None)
    n = len(photos)
    rng = np.random.default_rng(1)
    report("Finding matching points in the photos", 0.05)
    feats = _features(photos)
    pairs: dict[tuple[int, int], dict[str, Any]] = {}
    tried = 0
    if n <= 30:      # every pair: photos taken in two rounds (tilted up, then down) overlap out of order
        candidates = [(i, j) for i in range(n) for j in range(i + 1, n)]
    else:
        candidates = sorted({(i, (i + d) % n) for i in range(n) for d in range(1, 4) if (i + d) % n != i})
    for i, j in candidates:
        tried += 1
        report(f"Matching photo {i + 1} with photo {j + 1}", 0.05 + 0.45 * tried / max(1, len(candidates)))
        m = _match_pair(feats[i], feats[j], photos[i], photos[j], 1.0, rng)
        if m is not None and 2.0 <= _angle_deg(m["R"]) <= 150.0:
            pairs[(i, j)] = m
    moved = _moved_pairs(pairs, n, feats)
    bridged = _bridge_gaps(pairs, n, feats, photos)
    # keep the best-supported link of photos (a spanning tree by matched points, then every pair as a check)
    parent = list(range(n))

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    tree = []
    for (i, j), m in sorted(pairs.items(), key=lambda kv: -kv[1]["inliers"]):
        if root(i) != root(j):
            parent[root(i)] = root(j)
            tree.append((i, j))
    groups: dict[int, list[int]] = {}
    for k in range(n):
        groups.setdefault(root(k), []).append(k)
    used = max(groups.values(), key=len)
    if len(used) < 2:
        raise PhotoRoomError("No two photos could be matched: each photo should overlap the next by about a third, "
                             "taken from the same spot while turning round.")
    used_set = set(used)
    links = {k: v for k, v in pairs.items() if k[0] in used_set and k[1] in used_set}

    # does the set of turns close a loop (a cycle in the links)? then the focal length can be checked
    closes = len(links) >= len(used)

    def solve(f_scale: float):
        rel = {k: _pair_rotation(m, feats[k[0]], feats[k[1]], photos[k[0]], photos[k[1]], f_scale) for k, m in links.items()}
        cams = {used[0]: np.eye(3)}
        pending = [(i, j) for i, j in tree if i in used_set]
        while pending:
            rest = []
            for i, j in pending:
                if i in cams and j not in cams:
                    cams[j] = cams[i] @ rel[(i, j)][0].T          # ray_j = R_ij ray_i ; world = C ray
                elif j in cams and i not in cams:
                    cams[i] = cams[j] @ rel[(i, j)][0]
                elif i not in cams or j not in cams:
                    rest.append((i, j))
            if len(rest) == len(pending):
                break
            pending = rest
        for _ in range(60):                                          # chordal averaging over every link
            new = {}
            for k in cams:
                if k == used[0]:
                    new[k] = cams[k]
                    continue
                acc = np.zeros((3, 3)); weight = 0.0
                for (i, j), (r, _) in rel.items():
                    w = links[(i, j)]["inliers"]
                    if i == k and j in cams:
                        acc += w * (cams[j] @ r); weight += w
                    elif j == k and i in cams:
                        acc += w * (cams[i] @ r.T); weight += w
                new[k] = _project_so3(acc / weight) if weight else cams[k]
            cams = new
        resid = []
        for (i, j), (r, _) in rel.items():
            resid.append(_angle_deg((cams[j].T @ cams[i]) @ r.T))
        pair_err = float(np.mean([e for _, e in rel.values()]))
        return cams, float(np.mean(resid)), float(np.max(resid)), pair_err

    report("Working out the lens and the turn between photos", 0.55)
    f_scale = 1.0
    f_source = "EXIF" if all(p.get("f35") for p in photos) else "assumed (26 mm equivalent)"
    if closes:
        lo, hi = (0.85, 1.18) if f_source == "EXIF" else (0.6, 1.6)

        def cost(s):
            _, mean_r, _, pair_err = solve(s)
            return mean_r + 30 * math.degrees(pair_err)
        a, b = lo, hi
        g = (math.sqrt(5) - 1) / 2
        c, d = b - g * (b - a), a + g * (b - a)
        fc, fd = cost(c), cost(d)
        for _ in range(16):
            if fc < fd:
                b, d, fd = d, c, fc
                c = b - g * (b - a); fc = cost(c)
            else:
                a, c, fc = c, d, fd
                d = a + g * (b - a); fd = cost(d)
        f_scale = (a + b) / 2
    cams, mean_resid, max_resid, pair_err = solve(f_scale)
    for _ in range(3):
        rel = {k: _pair_rotation(m, feats[k[0]], feats[k[1]], photos[k[0]], photos[k[1]], f_scale)[0] for k, m in links.items()}
        bad = [k for k, r in rel.items() if _angle_deg((cams[k[1]].T @ cams[k[0]]) @ r.T) > 2.0 and k not in tree]
        if not bad:
            break
        for k in bad:
            links.pop(k)
        cams, mean_resid, max_resid, pair_err = solve(f_scale)
    return {
        "R": cams, "used": used, "f_scale": f_scale, "f_source": f_source, "closes": closes,
        "links": [{"a": photos[i]["name"], "b": photos[j]["name"], "matched_points": m["inliers"]}
                  for (i, j), m in sorted(links.items())],
        "loop_error_deg": mean_resid, "worst_link_error_deg": max_resid,
        "dropped": [photos[k]["name"] for k in range(n) if k not in used_set],
        "bridged": [f"{photos[i]['name']} - {photos[j]['name']}" for i, j in bridged],
        "moved": [f"{photos[i]['name']} - {photos[j]['name']}" for i, j in moved],
    }


# --------------------------------------------------------------------------------------------------------------
# Level and the room's wall directions, from the straight edges in the photos
# --------------------------------------------------------------------------------------------------------------

def _segments(photos, cams, f_scale):
    """Straight edges of every photo as great-circle normals in the world, with their length (px) and whether
    they run up-down in the photo."""
    import cv2
    lsd = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
    normals, weights, upright = [], [], []
    for k, c in cams.items():
        p = photos[k]
        grey = cv2.cvtColor(p["rgb"], cv2.COLOR_RGB2GRAY)
        lines = lsd.detect(grey)[0]
        if lines is None:
            continue
        lines = lines.reshape(-1, 4).astype(np.float64)
        length = np.hypot(lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1])
        keep = length > 0.04 * max(p["width"], p["height"])
        lines, length = lines[keep], length[keep]
        if not len(lines):
            continue
        f = focal_px(p) * f_scale
        r1 = _rays(lines[:, :2], p, f); r2 = _rays(lines[:, 2:], p, f)
        nrm = np.cross(r1, r2)
        nrm /= np.linalg.norm(nrm, axis=1, keepdims=True)
        normals.append(nrm @ c.T)
        weights.append(length)
        dx, dy = lines[:, 2] - lines[:, 0], lines[:, 3] - lines[:, 1]
        upright.append(np.abs(dy) > 2.0 * np.abs(dx))
    if not normals:
        return np.zeros((0, 3)), np.zeros(0), np.zeros(0, bool)
    return np.vstack(normals), np.concatenate(weights), np.concatenate(upright)


def level_and_axes(photos, cams, f_scale) -> dict[str, Any]:
    """
    The rotation Q from the first photo's camera axes to the room's axes (x and y along the walls, z up), how much
    the vertical edges support the level, and the walls' direction.
    """
    # first guess: a phone is held without much sideways tilt, so every photo's x axis is level
    xs = np.array([c[:, 0] for c in cams.values()])
    w, v = np.linalg.eigh(xs.T @ xs)
    up = v[:, 0]
    downs = np.array([c[:, 1] for c in cams.values()])
    if float(np.mean(downs @ up)) > 0:
        up = -up
    normals, weights, upright = _segments(photos, cams, f_scale)
    level_source = "the photos' sideways level"
    vertical_edges = 0
    if len(normals):
        cand = upright
        guess = up.copy()
        for limit in (8.0, 4.0, 2.0, 2.0):
            inl = cand & (np.abs(normals @ guess) < math.sin(math.radians(limit)))
            if inl.sum() < 8:
                break
            m = (normals[inl] * weights[inl, None]).T @ normals[inl]
            ev, evec = np.linalg.eigh(m)
            new = evec[:, 0]
            if float(new @ guess) < 0:
                new = -new
            guess = new
        if math.degrees(math.acos(float(np.clip(guess @ up, -1, 1)))) < 12 and inl.sum() >= 8:
            up = guess
            vertical_edges = int(inl.sum())
            level_source = f"{vertical_edges} vertical edges in the photos"
    # the walls' directions: horizontal edges (not vertical ones) point along them
    e1 = np.cross(up, [0.0, 0.0, 1.0]) if abs(up[2]) < 0.9 else np.cross(up, [1.0, 0.0, 0.0])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(up, e1)
    theta = 0.0
    edges_used = 0
    if len(normals):
        dirs = np.cross(normals, up)
        mag = np.linalg.norm(dirs, axis=1)
        ok = (np.abs(normals @ up) > math.sin(math.radians(12))) & (mag > 0.2) & ~upright
        if ok.sum() >= 5:
            d = dirs[ok] / mag[ok, None]
            ang = np.degrees(np.arctan2(d @ e2, d @ e1)) % 90.0
            hist, _ = np.histogram(ang, bins=180, range=(0, 90), weights=weights[ok] * mag[ok])
            kernel = np.exp(-0.5 * (np.arange(-6, 7) / 2.0) ** 2)
            smooth = np.convolve(np.concatenate([hist[-6:], hist, hist[:6]]), kernel, "same")[6:-6]
            peak = int(np.argmax(smooth))
            centre = (peak + 0.5) * 0.5
            near = np.abs(((ang - centre + 45) % 90) - 45) < 1.5
            if near.any():
                theta = centre + float(np.average(((ang[near] - centre + 45) % 90) - 45, weights=weights[ok][near]))
            else:
                theta = centre
            edges_used = int(near.sum())
    x_axis = math.cos(math.radians(theta)) * e1 + math.sin(math.radians(theta)) * e2
    y_axis = np.cross(up, x_axis)
    q = np.vstack([x_axis, y_axis, up])          # world (first camera) -> room axes
    return {"Q": q, "level_source": level_source, "vertical_edges": vertical_edges, "wall_edges": edges_used}


# --------------------------------------------------------------------------------------------------------------
# Panorama
# --------------------------------------------------------------------------------------------------------------

def pano_directions(width: int) -> np.ndarray:
    """Unit view directions (room axes, z up) of every pixel of a 2:1 panorama; turning right goes left to right."""
    height = width // 2
    lon = math.pi - 2 * math.pi * (np.arange(width) + 0.5) / width
    lat = math.pi / 2 - math.pi * (np.arange(height) + 0.5) / height
    lon, lat = np.meshgrid(lon, lat)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], -1)


def build_panorama(photos, cams, f_scale, q, width: int = PANO_W) -> tuple[np.ndarray, np.ndarray]:
    """Blend the photos into an equirectangular panorama (float RGB 0-1) and where it has data."""
    import cv2
    height = width // 2
    dirs = pano_directions(width).reshape(-1, 3)
    acc = np.zeros((height * width, 3), np.float32)
    wsum = np.zeros(height * width, np.float32)
    gains = _gains(photos, cams, f_scale, q)
    for k, c in cams.items():
        p = photos[k]
        f = focal_px(p) * f_scale
        d = dirs @ (q @ c)                          # room axes -> this camera
        front = d[:, 2] > 0.05
        u = np.full(len(d), -1.0, np.float32); v = np.full(len(d), -1.0, np.float32)
        u[front] = (f * d[front, 0] / d[front, 2] + p["width"] / 2).astype(np.float32)
        v[front] = (f * d[front, 1] / d[front, 2] + p["height"] / 2).astype(np.float32)
        inside = front & (u >= 0) & (u <= p["width"] - 1) & (v >= 0) & (v <= p["height"] - 1)
        img = p["rgb"].astype(np.float32) / 255.0 * gains.get(k, 1.0)
        sample = cv2.remap(img, u.reshape(height, width), v.reshape(height, width), cv2.INTER_LINEAR,
                           borderMode=cv2.BORDER_CONSTANT).reshape(-1, 3)
        edge = np.minimum.reduce([u, p["width"] - 1 - u, v, p["height"] - 1 - v]) / (0.5 * min(p["width"], p["height"]))
        w = np.where(inside, np.clip(edge, 0, 1) ** 2 + 1e-4, 0).astype(np.float32)
        acc += sample * w[:, None]
        wsum += w
    mask = wsum > 0
    pano = np.zeros_like(acc)
    pano[mask] = acc[mask] / wsum[mask, None]
    return np.clip(pano.reshape(height, width, 3), 0, 1), mask.reshape(height, width)


def _gains(photos, cams, f_scale, q) -> dict[int, float]:
    """Brightness of each photo matched to its neighbours (phones change exposure as they turn)."""
    width = 256
    height = width // 2
    dirs = pano_directions(width).reshape(-1, 3)
    lum = {}
    for k, c in cams.items():
        p = photos[k]
        f = focal_px(p) * f_scale
        d = dirs @ (q @ c)
        front = d[:, 2] > 0.05
        u = np.where(front, f * d[:, 0] / np.where(front, d[:, 2], 1) + p["width"] / 2, -1)
        v = np.where(front, f * d[:, 1] / np.where(front, d[:, 2], 1) + p["height"] / 2, -1)
        ok = front & (u >= 0) & (u < p["width"] - 1) & (v >= 0) & (v < p["height"] - 1)
        val = np.full(len(d), np.nan)
        grey = p["rgb"].mean(axis=2) / 255.0
        val[ok] = grey[v[ok].astype(int), u[ok].astype(int)]
        lum[k] = val
    keys = list(cams)
    rows, rhs = [], []
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            both = np.isfinite(lum[keys[a]]) & np.isfinite(lum[keys[b]])
            if both.sum() < 50:
                continue
            ma, mb = float(np.mean(lum[keys[a]][both])), float(np.mean(lum[keys[b]][both]))
            if ma < 0.02 or mb < 0.02:
                continue
            row = np.zeros(len(keys)); row[a], row[b] = 1, -1
            rows.append(row * math.sqrt(both.sum())); rhs.append(math.log(mb / ma) * math.sqrt(both.sum()))
    if not rows:
        return {}
    reg = np.eye(len(keys)) * math.sqrt(max(1.0, np.mean([r[r != 0].__abs__().mean() for r in rows]) ** 2 * 0.05))
    a_mat = np.vstack(rows + list(reg)); b_vec = np.concatenate([rhs, np.zeros(len(keys))])
    logs = np.linalg.lstsq(a_mat, b_vec, rcond=None)[0]
    return {k: float(np.clip(math.exp(g), 0.6, 1.6)) for k, g in zip(keys, logs)}


def read_equirectangular(photo: dict[str, Any], path: Path) -> tuple[np.ndarray, np.ndarray]:
    """A 360-degree panorama photo as the panorama (the room's axes are found later from its edges)."""
    image, _ = _open_image(path)
    from PIL import Image
    image = image.resize((PANO_W, PANO_W // 2), Image.LANCZOS)
    pano = np.asarray(image, dtype=np.float32) / 255.0
    grey = pano.mean(axis=2)
    return pano, grey > -1


# --------------------------------------------------------------------------------------------------------------
# The room box
# --------------------------------------------------------------------------------------------------------------

WALL_NORMALS = (0.0, math.pi / 2, math.pi, 3 * math.pi / 2)      # +x, +y, -x, -y
CORNER_WEIGHT = 0.25                  # a wall corner's vertical edge, per row it is in view (door frames
                                      # and furniture edges look the same, so it only tips close calls)


def _search_maps(pano: np.ndarray, mask: np.ndarray, width: int):
    import cv2
    height = width // 2
    small = cv2.resize(pano, (width, height), interpolation=cv2.INTER_AREA)
    m = cv2.resize(mask.astype(np.uint8), (width, height), interpolation=cv2.INTER_NEAREST) > 0
    m = cv2.erode(m.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    lab = cv2.cvtColor((small * 255).astype(np.uint8), cv2.COLOR_RGB2LAB).astype(np.float32)
    lab[..., 0] *= 1.0
    lab[..., 1:] *= 1.5                      # a change of colour (wall to floor) counts as much as one of brightness
    lab = cv2.GaussianBlur(lab, (0, 0), 1.2)
    gx = np.stack([cv2.Sobel(lab[..., c], cv2.CV_32F, 1, 0, ksize=3) for c in range(3)], -1) / 8
    gy = np.stack([cv2.Sobel(lab[..., c], cv2.CV_32F, 0, 1, ksize=3) for c in range(3)], -1) / 8
    mag = np.sqrt((gx ** 2 + gy ** 2).sum(-1))
    cap = float(np.percentile(mag[m], 97)) if m.any() else 1.0
    return gx, gy, m, max(cap, 1e-3)


def _curve_rows(dist: np.ndarray, cosk: np.ndarray, height: int, upper: bool) -> np.ndarray:
    """Panorama rows (float) of the line a wall at horizontal distance `dist` (columns: cos of the angle to the
    wall's normal) makes with a plane one unit below (upper=False) or above (upper=True) the camera."""
    lat = np.arctan(cosk[None, :] / dist[:, None])
    if not upper:
        lat = -lat
    return (math.pi / 2 - lat) / math.pi * height - 0.5


def _responses(rows: np.ndarray, gx, gy, mask, cap, valid_cols: np.ndarray) -> np.ndarray:
    """How strongly the panorama has an edge along each curve (one curve per row of `rows`), per column, 0-1."""
    height, width = mask.shape
    n = rows.shape[0]
    cols = np.broadcast_to(np.arange(width), rows.shape)
    slope = np.gradient(rows, axis=1)
    r0 = np.floor(rows).astype(int)
    t = (rows - r0).astype(np.float32)
    ok = valid_cols[None, :] & (r0 >= 1) & (r0 < height - 2)
    r0c = np.clip(r0, 0, height - 2)

    def sample(a):
        return a[r0c, cols] * (1 - t)[..., None] + a[r0c + 1, cols] * t[..., None]
    sx, sy = sample(gx), sample(gy)
    norm = np.sqrt(1 + slope ** 2)
    resp = np.sqrt(((-slope[..., None] * sx + sy) ** 2).sum(-1)) / norm
    ok &= mask[r0c, cols] & mask[np.clip(r0c + 1, 0, height - 1), cols]
    out = np.where(ok, np.minimum(resp / cap, 1.0), 0.0).astype(np.float32)
    return out.reshape(n, width)


def find_room(pano: np.ndarray, mask: np.ndarray, report: Progress | None = None, evaluate=None) -> dict[str, Any]:
    """
    The room box in units of the camera's height above the floor: distances to the +x, +y, -x, -y walls and the
    ceiling's height above the camera, with how well the panorama's edges support it.
    """
    report = report or (lambda *_: None)
    width = SEARCH_W
    height = width // 2
    gx, gy, m, cap = _search_maps(pano, mask, width)
    lon = math.pi - 2 * math.pi * (np.arange(width) + 0.5) / width
    grid = np.exp(np.linspace(math.log(0.3), math.log(16.0), 200))
    q = grid[1] / grid[0]
    floor_resp, ceil_resp, cosks = [], [], []
    for phi in WALL_NORMALS:
        cosk = np.cos(lon - phi)
        vis = cosk > 0.03
        cosks.append(np.where(vis, cosk, np.nan))
        rows_f = _curve_rows(grid, np.where(vis, cosk, 1.0), height, upper=False)
        rows_c = _curve_rows(grid, np.where(vis, cosk, 1.0), height, upper=True)
        floor_resp.append(_responses(rows_f, gx, gy, m, cap, vis))
        ceil_resp.append(_responses(rows_c, gx, gy, m, cap, vis))
    floor_resp = np.array(floor_resp); ceil_resp = np.array(ceil_resp)   # (wall, distance, column)
    cosks = np.array(cosks)
    # vertical edges (wall corners) per column, between the ceiling and the floor lines
    vert = np.minimum(np.sqrt((gx ** 2).sum(-1)) / cap, 1.0) * m
    cum = np.vstack([np.zeros((1, width)), np.cumsum(vert, axis=0)])
    report("Looking for the walls, floor and ceiling", 0.7)

    def assign(idx: list[int]) -> tuple[np.ndarray, np.ndarray]:
        dist = np.where(np.isnan(cosks), np.inf, grid[np.array(idx)][:, None] / np.where(np.isnan(cosks), 1, cosks))
        return np.argmin(dist, axis=0), np.min(dist, axis=0)

    def total(idx: list[int], shift: int, detail: bool = False):
        wall, r = assign(idx)
        cols = np.arange(width)
        fi = np.array(idx)[wall]
        ci = fi - shift
        f = floor_resp[wall, fi, cols]
        c = np.where((ci >= 0) & (ci < len(grid)), ceil_resp[wall, np.clip(ci, 0, len(grid) - 1), cols], 0)
        score = float(f.sum() + c.sum())
        corners = np.nonzero(wall != np.roll(wall, 1))[0]
        cscore = 0.0
        for u in corners:
            rr = r[u]
            if not np.isfinite(rr):
                continue
            ceil_lat = math.atan(_ratio(shift, q) / rr)
            floor_lat = -math.atan(1.0 / rr)
            v0 = int((math.pi / 2 - ceil_lat) / math.pi * height); v1 = int((math.pi / 2 - floor_lat) / math.pi * height)
            v0, v1 = max(0, v0), min(height, v1)
            if v1 - v0 < 4:
                continue
            best = 0.0
            for du in (-1, 0, 1):
                col = (u + du) % width
                col_mask = m[v0:v1, col]
                if col_mask.mean() < 0.5:
                    continue
                best = max(best, float((cum[v1, col] - cum[v0, col]) / (v1 - v0)))
            cscore += best * CORNER_WEIGHT * (v1 - v0)
        if detail:
            return score + cscore, f, c, wall
        return score + cscore

    if evaluate is not None:
        out = []
        for b in evaluate:
            idx = [int(np.argmin(np.abs(np.log(grid / b[k])))) for k in ("east", "north", "west", "south")]
            sh = int(round(math.log(b["ceiling"]) / math.log(q)))
            sc, f, c, wall = total(idx, sh, detail=True)
            out.append((sc, float(f.sum()), float(c.sum()), sc - float(f.sum()) - float(c.sum())))
        return out
    shift_list = list(range(int(math.floor(math.log(0.15) / math.log(q))), int(math.ceil(math.log(4.0) / math.log(q))) + 1))
    n = len(grid)
    safe_cos = np.where(np.isnan(cosks), 1.0, cosks)
    visible = ~np.isnan(cosks)
    cols = np.arange(width)

    def wall_terms(k: int, shift: int) -> np.ndarray:
        """Per distance index and column: wall k's floor and ceiling line support (distance, column)."""
        ci = np.arange(n) - shift
        ceil = np.zeros_like(floor_resp[k])
        ok = (ci >= 0) & (ci < n)
        ceil[ok] = ceil_resp[k][ci[ok]]
        return floor_resp[k] + ceil

    def descend(idx: list[int], shift: int, terms: list[np.ndarray]) -> tuple[float, list[int]]:
        """Coordinate descent: each wall in turn takes the distance (any) that gives the most support."""
        idx = list(idx)
        for _ in range(6):
            moved = False
            for k in range(4):
                others = [j for j in range(4) if j != k]
                d_other = np.full(width, np.inf); s_other = np.zeros(width)
                for j in others:
                    dj = np.where(visible[j], grid[idx[j]] / safe_cos[j], np.inf)
                    closer = dj < d_other
                    d_other[closer] = dj[closer]
                    s_other[closer] = terms[j][idx[j], cols][closer]
                dk = np.where(visible[k][None, :], grid[:, None] / safe_cos[k][None, :], np.inf)
                mine = dk < d_other[None, :]
                total_k = np.where(mine, terms[k], s_other[None, :]).sum(axis=1)
                i = int(np.argmax(total_k))
                if i != idx[k] and total_k[i] > total_k[idx[k]] + 1e-6:
                    idx[k] = i
                    moved = True
            if not moved:
                break
        return _fast_total(idx, shift, floor_resp, ceil_resp, cosks, grid), idx

    found = []
    starts_equal = [int(np.argmin(np.abs(grid - v))) for v in (1.0, 1.6, 2.5)]
    for si, shift in enumerate(shift_list):
        if si % 8 == 0:
            report("Looking for the walls, floor and ceiling", 0.7 + 0.15 * si / len(shift_list))
        terms = [wall_terms(k, shift) for k in range(4)]
        for init in [_initial(floor_resp, ceil_resp, cosks, shift, n)] + [[v] * 4 for v in starts_equal]:
            score, idx = descend(init, shift, terms)
            found.append((score, idx, shift))
    found.sort(key=lambda t: -t[0])
    # the best few, scored with the corners too, then refined one step at a time
    seen, short = set(), []
    for score, idx, shift in found:
        key = (tuple(idx), shift)
        if key in seen:
            continue
        seen.add(key)
        short.append((total(idx, shift), idx, shift))
        if len(short) >= 12:
            break
    best = max(short, key=lambda t: t[0])
    for _ in range(3):
        improved = False
        _, idx, shift = best
        for sh in (shift - 1, shift, shift + 1):
            for k in range(4):
                for i in range(max(0, idx[k] - 3), min(n, idx[k] + 4)):
                    trial = list(idx); trial[k] = i
                    s2 = total(trial, sh)
                    if s2 > best[0] + 1e-6:
                        best = (s2, trial, sh); improved = True
        if not improved:
            break
    score, f, c, wall = total(best[1], best[2], detail=True)
    idx, shift = best[1], best[2]
    dists = [float(grid[i]) for i in idx]
    ceiling = _ratio(shift, q)
    visible_cols = m.any(axis=0)
    floor_support = float(np.mean(f[visible_cols] > 0.25)) if visible_cols.any() else 0.0
    ceil_support = float(np.mean(c[visible_cols] > 0.25)) if visible_cols.any() else 0.0
    # how much of each line the photos show at all
    _, r = assign(idx)
    rows_f = np.clip(((math.pi / 2 + np.arctan(1 / r)) / math.pi * height).astype(int), 0, height - 1)
    rows_c = np.clip(((math.pi / 2 - np.arctan(ceiling / r)) / math.pi * height).astype(int), 0, height - 1)
    floor_in_view = float(np.mean(m[rows_f, cols]))
    ceiling_in_view = float(np.mean(m[rows_c, cols]))
    lowest = np.array([np.nonzero(m[:, u])[0].max() if m[:, u].any() else 0 for u in range(width)])
    lowest_lat = float(np.median(90 - 180 * (lowest + 0.5) / height))
    return {"east": dists[0], "north": dists[1], "west": dists[2], "south": dists[3], "ceiling": ceiling,
            "floor_support": floor_support, "ceiling_support": ceil_support, "score": score / width,
            "floor_in_view": floor_in_view, "ceiling_in_view": ceiling_in_view, "lowest_view_deg": lowest_lat}


def _ratio(shift: int, q: float) -> float:
    """The ceiling's height above the camera (camera heights) for a shift on the distance grid."""
    return float(q ** shift)


def _fast_total(idx, shift, floor_resp, ceil_resp, cosks, grid) -> float:
    dist = np.where(np.isnan(cosks), np.inf, grid[np.array(idx)][:, None] / np.where(np.isnan(cosks), 1, cosks))
    wall = np.argmin(dist, axis=0)
    cols = np.arange(cosks.shape[1])
    fi = np.array(idx)[wall]
    ci = fi - shift
    f = floor_resp[wall, fi, cols]
    c = np.where((ci >= 0) & (ci < len(grid)), ceil_resp[wall, np.clip(ci, 0, len(grid) - 1), cols], 0)
    return float(f.sum() + c.sum())


def _initial(floor_resp, ceil_resp, cosks, shift, n) -> list[int]:
    """Each wall's distance from the columns facing it (within 25 degrees of its normal), floor and ceiling lines."""
    idx = []
    for k in range(4):
        cols = np.nan_to_num(cosks[k], nan=0) > math.cos(math.radians(25))
        f = floor_resp[k][:, cols].sum(axis=1)
        c = np.zeros(n)
        lo = max(0, shift); hi = min(n, n + shift)
        if hi > lo:
            c[lo:hi] = ceil_resp[k][lo - shift:hi - shift][:, cols].sum(axis=1)
        idx.append(int(np.argmax(f + c)))
    return idx


# --------------------------------------------------------------------------------------------------------------
# Outputs
# --------------------------------------------------------------------------------------------------------------

DEFAULT_CEILING_HEIGHT_M = 2.7
CEILING_RATIO_RANGE = (0.3, 1.8)     # (ceiling - camera) / camera height in rooms: 2.0-4.2 m ceilings at 1.5 m


def floor_lines_reliable(box: dict[str, Any]) -> bool:
    """The room's floor lines can fix its size: the photos show them and they give a plausible ceiling."""
    return (box.get("floor_in_view", 1.0) >= 0.5 and box["floor_support"] >= 0.3
            and CEILING_RATIO_RANGE[0] <= box["ceiling"] <= CEILING_RATIO_RANGE[1])


def metric_room(box: dict[str, Any], camera_height_m: float | None, ceiling_height_m: float | None) -> dict[str, Any]:
    """
    Sizes in mm. With the floor lines in view, distances are in camera heights (the camera height given, or
    1.5 m) and the ceiling height follows; a given ceiling height then sets the scale instead. Without them, the
    ceiling lines give the room's shape in units of the ceiling's height above the camera (ceiling height given
    or 2.7 m, minus the camera height).
    """
    notes = []
    if floor_lines_reliable(box):
        ratio = box["ceiling"]
        if ceiling_height_m:
            h = ceiling_height_m * 1000.0 / (1.0 + ratio)
            scale_source = f"the ceiling height {ceiling_height_m:.2f} m (given)"
        else:
            h = (camera_height_m or DEFAULT_CAMERA_HEIGHT_M) * 1000.0
            scale_source = (f"the camera height {h / 1000:.2f} m" + ("" if camera_height_m else " (assumed)"))
        unit = h
        ceiling_mm = (1.0 + ratio) * h
        basis = "floor and ceiling lines"
    else:
        h = (camera_height_m or DEFAULT_CAMERA_HEIGHT_M) * 1000.0
        ceiling_mm = (ceiling_height_m or DEFAULT_CEILING_HEIGHT_M) * 1000.0
        if ceiling_mm - h < 300:
            h = ceiling_mm * 0.55
        unit = (ceiling_mm - h) / box["ceiling"]       # one 'camera height' of the box, from the ceiling lines
        scale_source = (f"the ceiling height {ceiling_mm / 1000:.2f} m" + ("" if ceiling_height_m else " (assumed)")
                        + f" and the camera height {h / 1000:.2f} m" + ("" if camera_height_m else " (assumed)"))
        basis = "ceiling lines (the photos do not show where the walls meet the floor)"
        notes.append("The photos hardly show the floor: the size comes from the ceiling lines and the heights. Enter "
                     "the real ceiling height, or retake the photos holding the phone upright (or with its 0.5x lens) "
                     "so each one shows the floor and the ceiling.")
    room = {
        "width_mm": (box["east"] + box["west"]) * unit,      # along x
        "length_mm": (box["north"] + box["south"]) * unit,   # along y
        "ceiling_height_mm": ceiling_mm,
        "camera_height_mm": h,
        "camera_xy_mm": [box["west"] * unit, box["south"] * unit],
        "scale_source": scale_source,
        "basis": basis,
        "notes": notes,
    }
    room["floor_area_m2"] = room["width_mm"] * room["length_mm"] / 1e6
    return room


def room_points(pano: np.ndarray, mask: np.ndarray, room: dict[str, Any], max_points: int = MAX_POINTS):
    """The panorama's pixels put on the room's walls, floor and ceiling: points (m, plan frame: x east from the
    west wall, y north from the south wall, z up from the floor) and their colours."""
    height, width = mask.shape
    dirs = pano_directions(width)
    cx, cy = room["camera_xy_mm"]
    h = room["camera_height_mm"]
    w, ln, ch = room["width_mm"], room["length_mm"], room["ceiling_height_mm"]
    dx, dy, dz = dirs[..., 0], dirs[..., 1], dirs[..., 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        ts = np.stack([
            np.where(dx > 1e-9, (w - cx) / dx, np.inf), np.where(dx < -1e-9, -cx / dx, np.inf),
            np.where(dy > 1e-9, (ln - cy) / dy, np.inf), np.where(dy < -1e-9, -cy / dy, np.inf),
            np.where(dz < -1e-9, -h / dz, np.inf), np.where(dz > 1e-9, (ch - h) / dz, np.inf)])
    t = ts.min(axis=0)
    ok = mask & np.isfinite(t)
    pts = np.stack([cx + dx * t, cy + dy * t, h + dz * t], -1)[ok] / 1000.0
    col = (pano[ok] * 255).astype(np.uint8)
    # equal-area thinning: a panorama row near the poles covers less of the view
    weight = np.cos(np.radians(90 - 180 * (np.arange(height) + 0.5) / height))
    wmap = np.broadcast_to(weight[:, None], mask.shape)[ok]
    keep_prob = np.clip(wmap * max_points / max(1.0, wmap.sum()), 0, 1)
    rng = np.random.default_rng(0)
    pick = rng.random(len(pts)) < keep_prob
    return pts[pick].astype(np.float64), col[pick]


def write_ply(path: Path, xyz: np.ndarray, rgb: np.ndarray) -> None:
    rec = np.zeros(len(xyz), dtype=[("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("r", "u1"), ("g", "u1"), ("b", "u1")])
    rec["x"], rec["y"], rec["z"] = xyz[:, 0], xyz[:, 1], xyz[:, 2]
    rec["r"], rec["g"], rec["b"] = rgb[:, 0], rgb[:, 1], rgb[:, 2]
    head = (f"ply\nformat binary_little_endian 1.0\ncomment Innoclique room from photos\nelement vertex {len(xyz)}\n"
            "property float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\n"
            "property uchar blue\nend_header\n").encode("ascii")
    with Path(path).open("wb") as f:
        f.write(head)
        f.write(rec.tobytes())


def write_e57(path: Path, xyz: np.ndarray, rgb: np.ndarray, name: str, description: str) -> None:
    """An E57 file (one scan: scaled-integer coordinates in metres, 1 mm step, 8-bit colour)."""
    xyz = np.asarray(xyz, dtype=np.float64)
    rgb = np.asarray(rgb, dtype=np.uint8)
    n = len(xyz)
    page, per, packet = 1024, 1020, 2048
    step = 0.001
    fields = []
    for i, nm in enumerate(("cartesianX", "cartesianY", "cartesianZ")):
        raw = np.round(xyz[:, i] / step).astype(np.int64)
        mn, mx = int(raw.min()), int(raw.max())
        bits = max(1, math.ceil(math.log2(mx - mn + 1)))
        fields.append((f'<{nm} type="ScaledInteger" minimum="{mn}" maximum="{mx}" scale="{step}" offset="0"/>', bits, raw - mn))
    for i, nm in enumerate(("colorRed", "colorGreen", "colorBlue")):
        fields.append((f'<{nm} type="Integer" minimum="0" maximum="255"/>', 8, rgb[:, i].astype(np.int64)))

    def pack(values, bits):
        out = bytearray()
        for a in range(0, len(values), 1 << 20):
            v = np.asarray(values[a:a + (1 << 20)], dtype=np.uint64)
            mbits = ((v[:, None] >> np.arange(bits, dtype=np.uint64)) & np.uint64(1)).astype(np.uint8)
            out += np.packbits(mbits.reshape(-1), bitorder="little").tobytes()
        return bytes(out)
    streams = [(bits, pack(vals, bits)) for _, bits, vals in fields]
    logical = bytearray(48)
    section_at = len(logical); logical += bytes(32)
    data_at = len(logical)
    for start in range(0, n, packet):
        stop = min(n, start + packet)
        bufs = [data[(start * bits) // 8: len(data) if stop == n else (stop * bits) // 8] for bits, data in streams]
        body = struct.pack("<BBHH", 1, 0, 0, len(bufs)) + struct.pack(f"<{len(bufs)}H", *map(len, bufs)) + b"".join(bufs)
        while len(body) % 4:
            body += b"\0"
        body = body[:2] + struct.pack("<H", len(body) - 1) + body[4:]
        logical += body
    section_len = len(logical) - section_at

    def phys(lg):
        return (lg // per) * page + lg % per
    logical[section_at:section_at + 32] = bytes([1]) + bytes(7) + struct.pack("<QQQ", section_len, phys(data_at), 0)

    def guid():
        return "{" + str(uuid.uuid4()).upper() + "}"
    lo, hi = xyz.min(axis=0), xyz.max(axis=0)
    now = datetime.now(timezone.utc)
    gps = (now - datetime(1980, 1, 6, tzinfo=timezone.utc)).total_seconds() + 18
    proto = "".join(f[0] for f in fields)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<e57Root type="Structure" xmlns="http://www.astm.org/COMMITTEE/E57/2010-e57-v1.0">'
           '<formatName type="String"><![CDATA[ASTM E57 3D Imaging Data File]]></formatName>'
           f'<guid type="String"><![CDATA[{guid()}]]></guid>'
           '<versionMajor type="Integer">1</versionMajor><versionMinor type="Integer"/>'
           '<e57LibraryVersion type="String"><![CDATA[Innoclique point cloud writer]]></e57LibraryVersion>'
           f'<creationDateTime type="Structure"><dateTimeValue type="Float">{gps}</dateTimeValue>'
           '<isAtomicClockReferenced type="Integer"/></creationDateTime>'
           '<coordinateMetadata type="String"><![CDATA[Room plan coordinates (metres; X east from the west wall, '
           'Y north from the south wall, Z up from the floor)]]></coordinateMetadata>'
           '<data3D type="Vector" allowHeterogeneousChildren="1"><vectorChild type="Structure">'
           f'<guid type="String"><![CDATA[{guid()}]]></guid>'
           f'<name type="String"><![CDATA[{name}]]></name>'
           f'<description type="String"><![CDATA[{description}]]></description>'
           '<sensorVendor type="String"><![CDATA[Innoclique]]></sensorVendor>'
           '<sensorModel type="String"><![CDATA[room from photos]]></sensorModel>'
           f'<cartesianBounds type="Structure"><xMinimum type="Float">{lo[0]}</xMinimum><xMaximum type="Float">{hi[0]}</xMaximum>'
           f'<yMinimum type="Float">{lo[1]}</yMinimum><yMaximum type="Float">{hi[1]}</yMaximum>'
           f'<zMinimum type="Float">{lo[2]}</zMinimum><zMaximum type="Float">{hi[2]}</zMaximum></cartesianBounds>'
           '<colorLimits type="Structure"><colorRedMinimum type="Integer"/><colorRedMaximum type="Integer">255</colorRedMaximum>'
           '<colorGreenMinimum type="Integer"/><colorGreenMaximum type="Integer">255</colorGreenMaximum>'
           '<colorBlueMinimum type="Integer"/><colorBlueMaximum type="Integer">255</colorBlueMaximum></colorLimits>'
           '<pose type="Structure"><rotation type="Structure"><w type="Float">1</w><x type="Float">0</x><y type="Float">0</y>'
           '<z type="Float">0</z></rotation><translation type="Structure"><x type="Float">0</x><y type="Float">0</y>'
           '<z type="Float">0</z></translation></pose>'
           f'<points type="CompressedVector" fileOffset="{phys(section_at)}" recordCount="{n}">'
           f'<prototype type="Structure">{proto}</prototype><codecs type="Vector" allowHeterogeneousChildren="1"/></points>'
           '</vectorChild></data3D><images2D type="Vector" allowHeterogeneousChildren="1"/></e57Root>')
    xml_at = len(logical)
    xb = xml.encode("utf-8")
    logical += xb
    while len(logical) % per:
        logical += b"\0"
    total = (len(logical) // per) * page
    logical[0:48] = b"ASTM-E57" + struct.pack("<IIQQQQ", 1, 0, total, phys(xml_at), len(xb), page)
    table = np.zeros(256, dtype=np.uint32)
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table[i] = c
    pages = np.frombuffer(bytes(logical), dtype=np.uint8).reshape(-1, per)
    crc = np.full(len(pages), 0xFFFFFFFF, dtype=np.uint32)
    for k in range(per):
        crc = table[(crc ^ pages[:, k]) & 0xFF] ^ (crc >> np.uint32(8))
    crc ^= np.uint32(0xFFFFFFFF)
    out = np.concatenate([pages, crc.astype("<u4").view(np.uint8).reshape(-1, 4)], axis=1)
    Path(path).write_bytes(out.tobytes())


def write_dxf(path: Path, room: dict[str, Any], name: str) -> None:
    """The room's floor plan: four walls (inner faces where they were found), its name, size and floor and
    ceiling levels, in millimetres."""
    import ezdxf
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    for layer, colour in (("A-WALL", 7), ("A-AREA-IDEN", 3), ("A-ANNO-TEXT", 2), ("A-ANNO-LEVL", 4)):
        doc.layers.add(layer, color=colour)
    w, ln, t = room["width_mm"], room["length_mm"], WALL_THICKNESS_MM
    rects = [(-t, -t, 0, ln + t), (w, -t, w + t, ln + t), (0, -t, w, 0), (0, ln, w, ln + t)]
    for x0, y0, x1, y1 in rects:
        msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True, dxfattribs={"layer": "A-WALL"})
    hgt = max(120.0, min(w, ln) / 18)
    label = re.sub(r"\s+", " ", name).strip().upper() or "ROOM"
    msp.add_text(label, height=hgt, dxfattribs={"layer": "A-AREA-IDEN"}).set_placement(
        (w / 2, ln / 2 + hgt), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    msp.add_text(f"{w / 1000:.2f} x {ln / 1000:.2f} M", height=hgt * 0.6, dxfattribs={"layer": "A-ANNO-TEXT"}).set_placement(
        (w / 2, ln / 2 - hgt * 0.4), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    ffl = "FFL +0.000"
    msp.add_text(ffl, height=hgt * 0.6, dxfattribs={"layer": "A-ANNO-LEVL"}).set_placement(
        (w / 2, ln / 2 - hgt * 1.4), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    msp.add_text(ffl, height=hgt * 0.5, dxfattribs={"layer": "A-ANNO-LEVL"}).set_placement(
        (w + t + 300, -t), align=ezdxf.enums.TextEntityAlignment.LEFT)
    msp.add_text(f"CEILING FFL +{room['ceiling_height_mm'] / 1000:.3f}", height=hgt * 0.5,
                 dxfattribs={"layer": "A-ANNO-LEVL"}).set_placement((w + t + 300, -t + hgt), align=ezdxf.enums.TextEntityAlignment.LEFT)
    msp.add_text("ROOM FROM PHOTOS - FLOOR PLAN", height=hgt * 0.7, dxfattribs={"layer": "A-ANNO-TEXT"}).set_placement(
        (0, -t - hgt * 2.5), align=ezdxf.enums.TextEntityAlignment.LEFT)
    doc.saveas(str(path))


def overlay(pano: np.ndarray, mask: np.ndarray, box: dict[str, Any], width: int = 1600) -> np.ndarray:
    """The panorama with the room's floor and ceiling lines and corners drawn on it (RGB uint8)."""
    import cv2
    height = width // 2
    img = cv2.resize((pano * 255).astype(np.uint8), (width, height), interpolation=cv2.INTER_AREA)
    m = cv2.resize(mask.astype(np.uint8), (width, height), interpolation=cv2.INTER_NEAREST) > 0
    img[~m] = (img[~m] * 0.25 + np.array([40, 40, 48]) * 0.75).astype(np.uint8)
    lon = math.pi - 2 * math.pi * (np.arange(width) + 0.5) / width
    dists = [box["east"], box["north"], box["west"], box["south"]]
    r = np.full(width, np.inf); wall = np.zeros(width, int)
    for k, phi in enumerate(WALL_NORMALS):
        c = np.cos(lon - phi)
        d = np.where(c > 1e-6, dists[k] / np.where(c > 1e-6, c, 1), np.inf)
        better = d < r
        r[better] = d[better]; wall[better] = k
    fl = (math.pi / 2 + np.arctan(1 / r)) / math.pi * height
    cl = (math.pi / 2 - np.arctan(box["ceiling"] / r)) / math.pi * height
    for rows, colour in ((fl, (255, 196, 0)), (cl, (0, 200, 255))):
        pts = np.stack([np.arange(width), rows], 1).astype(np.int32)
        for a in range(width - 1):
            if wall[a] == wall[a + 1]:
                cv2.line(img, tuple(int(x) for x in pts[a]), tuple(int(x) for x in pts[a + 1]), colour, 2, cv2.LINE_AA)
    for u in np.nonzero(wall != np.roll(wall, 1))[0]:
        cv2.line(img, (int(u), int(cl[u])), (int(u), int(fl[u])), (255, 80, 80), 2, cv2.LINE_AA)
    return img


# --------------------------------------------------------------------------------------------------------------
# The whole step
# --------------------------------------------------------------------------------------------------------------

def settings_of(project: dict[str, Any]) -> dict[str, Any]:
    s = dict(project.get("photo_room_settings") or {})
    cam = s.get("camera_height_m")
    ceil = s.get("ceiling_height_m")
    return {"camera_height_m": float(cam) if cam else None, "ceiling_height_m": float(ceil) if ceil else None}


def photos_fingerprint(project: dict[str, Any]) -> str:
    import hashlib
    h = hashlib.sha1(f"v{VERSION}".encode())
    for p in project.get("photos") or []:
        h.update(f"{p['id']}|{p.get('size_bytes')}\n".encode())
    return h.hexdigest()


def run(folder: Path, project: dict[str, Any], report: Progress | None = None) -> dict[str, Any]:
    """
    The room from the project's photos; writes <project>/artifacts/photo_room/ (panorama, overlay, result.json,
    points.e57, points.ply, room.dxf) and returns the result. Stitching is reused when only the heights change.
    """
    report = report or (lambda *_: None)
    problem = missing_support()
    if problem:
        raise PhotoRoomError(problem)
    started = time.time()
    folder = Path(folder)
    out = folder / "artifacts" / OUTPUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    records = project.get("photos") or []
    if not records:
        raise PhotoRoomError("The project has no photos.")
    settings = settings_of(project)
    fingerprint = photos_fingerprint(project)
    cache = out / "stitch.npz"
    meta_path = out / "stitch.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    if cache.is_file() and meta.get("fingerprint") == fingerprint:
        report("Reusing the panorama made from the photos", 0.6)
        data = np.load(cache)
        pano, mask = data["pano"].astype(np.float32) / 255.0, data["mask"]
        stitch = meta["stitch"]
    else:
        photos = []
        for k, rec in enumerate(records):
            report(f"Reading photo {k + 1} of {len(records)}", 0.02 * k / max(1, len(records)))
            path = folder / "photos" / rec["stored_filename"]
            try:
                photos.append({**read_photo(path, rec["filename"]), "path": path})
            except PhotoRoomError:
                raise
            except Exception as exc:
                raise PhotoRoomError(f"{rec['filename']}: not a readable photo ({type(exc).__name__}).") from exc
        panoramas = [p for p in photos if p["equirectangular"]]
        if panoramas:
            pano, mask = read_equirectangular(panoramas[0], panoramas[0]["path"])
            stitch = {"source": "panorama", "photos": [panoramas[0]["name"]], "order": "one 360-degree panorama",
                      "notes": ["A 360-degree panorama photo was used as it is."]
                      + ([f"{len(photos) - 1} other photo(s) not used."] if len(photos) > 1 else [])}
            pano, mask, level = _level_panorama(pano, mask)
            stitch["level_source"] = level
        else:
            if len(photos) < MIN_PHOTOS:
                raise PhotoRoomError(f"Upload at least {MIN_PHOTOS} photos of the room (about 10-16), taken from one spot "
                                     "while turning round, each overlapping the next by about a third.")
            photos, order = order_photos(photos)
            solved = solve_rotations(photos, report)
            report("Levelling the photos and finding the walls' direction", 0.6)
            axes = level_and_axes(photos, solved["R"], solved["f_scale"])
            report("Stitching the 360-degree panorama", 0.64)
            pano, mask = build_panorama(photos, solved["R"], solved["f_scale"], axes["Q"])
            coverage = float(mask[: mask.shape[0] // 2].any(axis=0).mean())
            notes = []
            if solved["dropped"]:
                notes.append(f"Not matched to the others, left out: {', '.join(solved['dropped'])}.")
            if solved["moved"]:
                notes.append(f"The phone seems to have moved between some photos ({'; '.join(solved['moved'][:4])}"
                             f"{' ...' if len(solved['moved']) > 4 else ''}): the view shifts instead of only turning. "
                             "Stand on one spot and turn the phone round its own lens.")
            if solved["bridged"]:
                notes.append(f"No matching points between {'; '.join(solved['bridged'])} (a plain wall?): joined with "
                             "the usual turn between photos, so the panorama is less exact there. More overlap helps.")
            if not solved["closes"]:
                notes.append("The photos do not go all the way round (or the last does not overlap the first): the "
                             "lens was not checked and part of the room may be missing.")
            if coverage < 0.95:
                notes.append(f"The photos cover {coverage * 100:.0f}% of the way round.")
            stitch = {
                "source": "photos", "photos": [photos[k]["name"] for k in solved["used"]], "order": order,
                "focal_35mm": round((photos[0].get("f35") or DEFAULT_F35) * solved["f_scale"], 1),
                "focal_source": solved["f_source"], "loop_closes": solved["closes"],
                "loop_error_deg": round(solved["loop_error_deg"], 3), "links": solved["links"],
                "dropped": solved["dropped"], "bridged": solved["bridged"], "moved": solved["moved"],
                "level_source": axes["level_source"],
                "vertical_edges": axes["vertical_edges"], "wall_edges": axes["wall_edges"],
                "coverage": round(coverage, 3), "notes": notes,
                "camera": photos[0].get("camera"),
            }
        np.savez_compressed(cache, pano=(pano * 255).astype(np.uint8), mask=mask)
        meta_path.write_text(json.dumps({"fingerprint": fingerprint, "stitch": stitch}, indent=1), encoding="utf-8")
        _save_jpeg(out / "panorama.jpg", (pano * 255).astype(np.uint8), 2048)
    box = find_room(pano, mask, report)
    room = metric_room(box, settings["camera_height_m"], settings["ceiling_height_m"])
    report("Making the point cloud and the floor plan", 0.92)
    xyz, rgb = room_points(pano, mask, room)
    name = project.get("name") or "Room"
    write_e57(out / "points.e57", xyz, rgb, f"{name} (room from photos)",
              "Room surfaces from photos taken from one spot (not a laser scan): the panorama's colours on the "
              "room's walls, floor and ceiling")
    write_ply(out / "points.ply", xyz, rgb)
    write_dxf(out / "room.dxf", room, name)
    _save_jpeg(out / "overlay.jpg", overlay(pano, mask, box), 1600)
    confidence = _confidence(box, stitch)
    if box.get("lowest_view_deg", -90) > -38 and floor_lines_reliable(box):
        room["notes"].append("The photos show little of the floor: hold the phone upright (or use its 0.5x lens) so each "
                             "photo shows where the wall meets the floor and the ceiling.")
    result = {
        "version": VERSION, "fingerprint": fingerprint, "settings": settings, "stitch": stitch,
        "box": box, "room": {k: (round(v, 1) if isinstance(v, float) else v) for k, v in room.items()},
        "points": int(len(xyz)), "confidence": confidence, "seconds": round(time.time() - started, 1),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "limits": ["One rectangular room photographed from one spot; furniture shows as colour on the walls and floor, "
                   "doors and windows are not found.",
                   "Sizes are worked out from the camera height (or the ceiling height when given): enter the real one "
                   "to make them exact."],
    }
    (out / "result.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    return result


def _confidence(box: dict[str, Any], stitch: dict[str, Any]) -> dict[str, Any]:
    weak_stitch = (len(stitch.get("bridged") or []) >= 2 or len(stitch.get("moved") or []) >= 2
                   or (stitch.get("source") == "photos" and stitch.get("coverage", 1.0) < 0.9))
    if not floor_lines_reliable(box) or weak_stitch:
        return {"level": "poor", "value": 0.2, "floor_lines_found": round(box["floor_support"], 2),
                "ceiling_lines_found": round(box["ceiling_support"], 2)}
    score = min(box["floor_support"], 1.0) * 0.4 + min(box["ceiling_support"], 1.0) * 0.4
    score += 0.2 if stitch.get("loop_closes", stitch.get("source") == "panorama") else 0.0
    if stitch.get("dropped"):
        score -= 0.1
    level = "good" if score >= 0.6 else "fair" if score >= 0.4 else "poor"
    return {"level": level, "value": round(max(0.0, score), 2),
            "floor_lines_found": round(box["floor_support"], 2), "ceiling_lines_found": round(box["ceiling_support"], 2)}


def _save_jpeg(path: Path, rgb: np.ndarray, width: int) -> None:
    from PIL import Image
    image = Image.fromarray(rgb)
    if image.width > width:
        image = image.resize((width, round(image.height * width / image.width)), Image.LANCZOS)
    image.save(path, quality=88)


def _level_panorama(pano: np.ndarray, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray, str]:
    """A ready panorama: turned so its walls run along the axes (found from its horizontal edges)."""
    import cv2
    width = pano.shape[1]
    height = width // 2
    # cube faces as photos of a 90-degree camera, so the straight-edge finder can be used
    faces, cams = [], {}
    f = 512 / 2
    for k, yaw in enumerate((0, 90, 180, 270)):
        a = math.radians(yaw)
        fwd = np.array([math.cos(a), math.sin(a), 0.0]); right = np.array([math.sin(a), -math.cos(a), 0.0])
        down = np.array([0.0, 0.0, -1.0])
        c = np.stack([right, down, fwd], 1)
        u, v = np.meshgrid(np.arange(512) + 0.5 - 256, np.arange(512) + 0.5 - 256)
        d = np.stack([u / f, v / f, np.ones_like(u)], -1) @ c.T
        d /= np.linalg.norm(d, axis=-1, keepdims=True)
        lon = np.arctan2(d[..., 1], d[..., 0]); lat = np.arcsin(d[..., 2])
        px = ((math.pi - lon) / (2 * math.pi) * width - 0.5) % width
        py = (math.pi / 2 - lat) / math.pi * height - 0.5
        face = cv2.remap((pano * 255).astype(np.uint8), px.astype(np.float32), py.astype(np.float32), cv2.INTER_LINEAR)
        faces.append({"name": f"face{k}", "rgb": face, "width": 512, "height": 512, "f35": 43.27 * f / math.hypot(512, 512)})
        cams[k] = c
    axes = level_and_axes(faces, cams, 1.0)
    q = axes["Q"]
    dirs = pano_directions(width).reshape(-1, 3) @ q          # room axes -> panorama's own axes
    lon = np.arctan2(dirs[:, 1], dirs[:, 0]); lat = np.arcsin(np.clip(dirs[:, 2], -1, 1))
    px = (((math.pi - lon) / (2 * math.pi) * width - 0.5) % width).astype(np.float32).reshape(height, width)
    py = ((math.pi / 2 - lat) / math.pi * height - 0.5).astype(np.float32).reshape(height, width)
    turned = cv2.remap(pano, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    return np.clip(turned, 0, 1), np.ones((height, width), bool), axes["level_source"]
