"""Reading site scans (point clouds) for the scan check (Phase 10).

Every reader streams the file and keeps an even sample of at most ``budget`` points, so a scan of hundreds of
millions of points is read in bounded memory. The coordinates come back as float64 in the file's own units and
axes; scan_validation works out the units, the up axis and the placement against the model.

Formats: E57 (ASTM E2807; pye57 when installed, otherwise the built-in reader), LAS (built in) and LAZ (needs
laspy with lazrs), PLY (ASCII and binary), PCD (ASCII and binary), PTS / XYZ / TXT / CSV (text, x y z first).
"""

from __future__ import annotations

import io
import math
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

SCAN_SUFFIXES = {".e57", ".las", ".laz", ".ply", ".pcd", ".pts", ".xyz", ".txt", ".csv"}
# The ones the project's main drop zone takes as scans (.txt and .csv there are more likely notes or tables).
DROP_ZONE_SCAN_SUFFIXES = {".e57", ".las", ".laz", ".ply", ".pcd", ".pts", ".xyz"}
DEFAULT_BUDGET = 8_000_000

Progress = Callable[[float], None]


class ScanReadError(ValueError):
    """The file cannot be read as a point cloud; the message says why and what to do."""


@dataclass
class ScanCloud:
    points: np.ndarray                  # (n, 3) float64, file units and axes
    total_points: int                   # points in the file (before sampling)
    file_format: str
    units_hint: str | None = None       # 'm' when the format fixes it (E57)
    notes: list[str] = field(default_factory=list)
    colors: np.ndarray | None = None    # (n, 3) uint8 RGB of the same points, when the scan has colour


def _rgb8(values: np.ndarray, sixteen_bit: bool | None = None) -> np.ndarray:
    """Colour values to 0-255: 8-bit as they are, 16-bit (LAS, some PLY) divided by 256, 0-1 floats times 255."""
    v = np.asarray(values, dtype=np.float64)
    if v.size == 0:
        return np.zeros((0, 3), dtype=np.uint8)
    top = float(np.nanmax(v))
    if sixteen_bit or (sixteen_bit is None and top > 255):
        v = v / 256.0
    elif v.dtype.kind == "f" and top <= 1.0 and sixteen_bit is None and np.issubdtype(np.asarray(values).dtype, np.floating):
        v = v * 255.0
    return np.clip(np.nan_to_num(v, nan=160.0), 0, 255).astype(np.uint8)


class _Sampler:
    """Keeps about ``budget`` of ``total`` points, evenly spread over the file (random, reproducible)."""

    def __init__(self, total: int | None, budget: int):
        self.keep = 1.0 if not total or total <= budget else budget / total
        self.rng = np.random.default_rng(57)
        self.parts: list[np.ndarray] = []
        self.colour_parts: list[np.ndarray | None] = []
        self.has_colour = False
        self.kept = 0
        self.budget = budget
        self.colours: np.ndarray | None = None

    def add(self, xyz: np.ndarray, rgb: np.ndarray | None = None) -> None:
        """Points, and their colours (uint8 RGB) when the scan has them."""
        if not len(xyz):
            return
        xyz = np.asarray(xyz, dtype=np.float64)
        good = np.isfinite(xyz).all(axis=1)
        xyz = xyz[good]
        if rgb is not None:
            rgb = np.asarray(rgb, dtype=np.uint8)[good]
        if self.keep < 1.0:
            pick = self.rng.random(len(xyz)) < self.keep
            xyz = xyz[pick]
            if rgb is not None:
                rgb = rgb[pick]
        self.parts.append(xyz)
        self.colour_parts.append(rgb)
        self.has_colour = self.has_colour or rgb is not None
        self.kept += len(xyz)

    def result(self) -> np.ndarray:
        if not self.parts:
            return np.zeros((0, 3))
        out = np.concatenate(self.parts)
        colours = None
        if self.has_colour:
            colours = np.concatenate([c if c is not None else np.full((len(p), 3), 160, dtype=np.uint8)
                                      for p, c in zip(self.parts, self.colour_parts)])
        if len(out) > self.budget * 1.15:                 # an under-estimated count: thin evenly
            pick = self.rng.random(len(out)) < self.budget / len(out)
            out = out[pick]
            colours = colours[pick] if colours is not None else None
        self.colours = colours
        return out

    def cloud(self, total: int, file_format: str, **kw) -> "ScanCloud":
        points = self.result()
        return ScanCloud(points, total, file_format, colors=self.colours, **kw)


def read_scan(path: Path, budget: int = DEFAULT_BUDGET, progress: Progress | None = None) -> ScanCloud:
    """Read a scan file into an even sample of at most ``budget`` points."""
    path = Path(path)
    suffix = path.suffix.lower()
    report = progress or (lambda fraction: None)
    if suffix == ".e57":
        cloud = _read_e57(path, budget, report)
    elif suffix == ".las":
        cloud = _read_las(path, budget, report)
    elif suffix == ".laz":
        cloud = _read_laz(path, budget, report)
    elif suffix == ".ply":
        cloud = _read_ply(path, budget, report)
    elif suffix == ".pcd":
        cloud = _read_pcd(path, budget, report)
    elif suffix in {".pts", ".xyz", ".txt", ".csv"}:
        cloud = _read_text(path, budget, report)
    else:
        raise ScanReadError(f"{suffix or 'This file type'} is not a scan format this tool reads "
                            "(E57, LAS, LAZ, PLY, PCD, PTS, XYZ, TXT or CSV).")
    if len(cloud.points) < 1000:
        raise ScanReadError(f"Only {len(cloud.points)} usable points were found in the file; a scan needs many more.")
    report(1.0)
    return cloud


# ---------------------------------------------------------------------------------------------------------------
# LAS / LAZ
# ---------------------------------------------------------------------------------------------------------------

def _read_las(path: Path, budget: int, report: Progress) -> ScanCloud:
    with path.open("rb") as f:
        head = f.read(375)
    if head[:4] != b"LASF":
        raise ScanReadError("Not a LAS file (the LASF signature is missing).")
    version = (head[24], head[25])
    data_offset = struct.unpack_from("<I", head, 96)[0]
    fmt = head[104]
    if fmt & 0x80 or fmt & 0x40:
        return _read_laz(path, budget, report)        # a compressed (LAZ) file named .las
    record = struct.unpack_from("<H", head, 105)[0]
    count = struct.unpack_from("<I", head, 107)[0]
    if version >= (1, 4) and len(head) >= 255:
        count = struct.unpack_from("<Q", head, 247)[0] or count
    scale = np.array(struct.unpack_from("<3d", head, 131))
    offset = np.array(struct.unpack_from("<3d", head, 155))
    size = path.stat().st_size
    count = min(count, (size - data_offset) // max(record, 1)) if record else 0
    if count <= 0 or record < 12:
        raise ScanReadError("The LAS file holds no points.")
    colour_at = {2: 20, 3: 28, 5: 28, 7: 30, 8: 30, 10: 30}.get(fmt & 0x3F)
    if colour_at is not None and record >= colour_at + 6:
        dtype = np.dtype({"names": ["x", "y", "z", "r", "g", "b"], "formats": ["<i4"] * 3 + ["<u2"] * 3,
                          "offsets": [0, 4, 8, colour_at, colour_at + 2, colour_at + 4], "itemsize": record})
    else:
        colour_at = None
        dtype = np.dtype([("x", "<i4"), ("y", "<i4"), ("z", "<i4"), ("rest", f"V{record - 12}")])
    table = np.memmap(path, dtype=dtype, mode="r", offset=data_offset, shape=(count,))
    sampler = _Sampler(count, budget)
    step = 2_000_000
    sixteen = None
    for start in range(0, count, step):
        part = table[start:start + step]
        xyz = np.column_stack([part["x"], part["y"], part["z"]]).astype(np.float64) * scale + offset
        rgb = None
        if colour_at is not None:
            raw = np.column_stack([part["r"], part["g"], part["b"]])
            if sixteen is None:
                sixteen = bool(raw.max() > 255)      # LAS colours are 16-bit, though some writers use 0-255
            rgb = _rgb8(raw, sixteen)
        sampler.add(xyz, rgb)
        report(min(start + step, count) / count)
    del table
    return sampler.cloud(count, f"LAS {version[0]}.{version[1]}")


def _read_laz(path: Path, budget: int, report: Progress) -> ScanCloud:
    try:
        import laspy  # type: ignore
    except ImportError:
        raise ScanReadError("LAZ is a compressed format that needs the laspy and lazrs packages. Double-click "
                            "'Install scan support' in the project folder, or export the scan as E57 or LAS.") from None
    try:
        with laspy.open(str(path)) as reader:
            count = int(reader.header.point_count)
            sampler = _Sampler(count, budget)
            done = 0
            names = set(reader.header.point_format.dimension_names)
            sixteen = None
            for chunk in reader.chunk_iterator(2_000_000):
                rgb = None
                if {"red", "green", "blue"} <= names:
                    raw = np.column_stack([np.asarray(chunk.red), np.asarray(chunk.green), np.asarray(chunk.blue)])
                    if sixteen is None and len(raw):
                        sixteen = bool(raw.max() > 255)
                    rgb = _rgb8(raw, sixteen)
                sampler.add(np.column_stack([np.asarray(chunk.x), np.asarray(chunk.y), np.asarray(chunk.z)]), rgb)
                done += len(chunk)
                report(done / max(count, 1))
    except Exception as exc:  # laspy raises its own error types
        raise ScanReadError(f"The LAZ file could not be read: {exc}. Is lazrs installed (Install scan support)?") from exc
    return sampler.cloud(count, "LAZ")


# ---------------------------------------------------------------------------------------------------------------
# PLY
# ---------------------------------------------------------------------------------------------------------------

_PLY_TYPES = {
    "char": "i1", "int8": "i1", "uchar": "u1", "uint8": "u1", "short": "i2", "int16": "i2", "ushort": "u2",
    "uint16": "u2", "int": "i4", "int32": "i4", "uint": "u4", "uint32": "u4", "float": "f4", "float32": "f4",
    "double": "f8", "float64": "f8",
}


def _read_header_lines(path: Path, end_marker: Callable[[str], bool], limit: int = 200) -> tuple[list[str], int]:
    lines, offset = [], 0
    with path.open("rb") as f:
        for _ in range(limit):
            raw = f.readline()
            if not raw:
                break
            offset += len(raw)
            text = raw.decode("ascii", errors="replace").strip()
            lines.append(text)
            if end_marker(text):
                return lines, offset
    raise ScanReadError("The file header could not be read.")


def _read_ply(path: Path, budget: int, report: Progress) -> ScanCloud:
    lines, data_offset = _read_header_lines(path, lambda t: t == "end_header")
    if not lines or lines[0] != "ply":
        raise ScanReadError("Not a PLY file.")
    fmt, elements, current = None, [], None
    for line in lines[1:]:
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "format":
            fmt = parts[1]
        elif parts[0] == "element":
            current = {"name": parts[1], "count": int(parts[2]), "props": []}
            elements.append(current)
        elif parts[0] == "property" and current is not None:
            if parts[1] == "list":
                current["props"].append(("list", parts[-1]))
            else:
                current["props"].append((parts[1], parts[2]))
    vertex = next((e for e in elements if e["name"] == "vertex"), None)
    if vertex is None or not vertex["count"]:
        raise ScanReadError("The PLY file has no vertices.")
    if elements[0] is not vertex:
        raise ScanReadError("The PLY file lists another element before its vertices; export the points only.")
    names = [name for _, name in vertex["props"]]
    if any(kind == "list" for kind, _ in vertex["props"]):
        raise ScanReadError("The PLY vertices carry list properties; export plain x, y, z points.")
    try:
        ix, iy, iz = names.index("x"), names.index("y"), names.index("z")
    except ValueError:
        raise ScanReadError("The PLY vertices have no x, y, z properties.") from None
    count = vertex["count"]
    sampler = _Sampler(count, budget)
    colour_names = next((c for c in (("red", "green", "blue"), ("r", "g", "b"),
                                     ("diffuse_red", "diffuse_green", "diffuse_blue")) if set(c) <= set(names)), None)
    kinds = dict((name, kind) for kind, name in vertex["props"])
    colour_float = colour_names is not None and _PLY_TYPES[kinds[colour_names[0]]].startswith("f")
    colour_16 = colour_names is not None and _PLY_TYPES[kinds[colour_names[0]]] in ("u2", "i2")

    def colours(values: np.ndarray) -> np.ndarray:
        if colour_float:
            return _rgb8(np.asarray(values, dtype=np.float64) * (255.0 if np.nanmax(values) <= 1.0 else 1.0), False)
        return _rgb8(values, colour_16)

    if fmt == "ascii":
        cols = (ix, iy, iz) + (tuple(names.index(c) for c in colour_names) if colour_names else ())
        with path.open("rb") as f:
            f.seek(data_offset)
            done = 0
            while done < count:
                block = [f.readline() for _ in range(min(1_000_000, count - done))]
                block = [b for b in block if b.strip()]
                if not block:
                    break
                values = np.loadtxt(io.BytesIO(b"".join(block)), usecols=cols, ndmin=2)
                sampler.add(values[:, :3], colours(values[:, 3:6]) if colour_names else None)
                done += len(block)
                report(done / count)
        return sampler.cloud(count, "PLY (ASCII)")
    if fmt not in {"binary_little_endian", "binary_big_endian"}:
        raise ScanReadError(f"PLY format '{fmt}' is not supported.")
    order = "<" if fmt == "binary_little_endian" else ">"
    dtype = np.dtype([(name, order + _PLY_TYPES[kind]) for kind, name in vertex["props"]])
    table = np.memmap(path, dtype=dtype, mode="r", offset=data_offset, shape=(count,))
    step = 2_000_000
    for start in range(0, count, step):
        part = table[start:start + step]
        rgb = colours(np.column_stack([part[c] for c in colour_names])) if colour_names else None
        sampler.add(np.column_stack([part["x"], part["y"], part["z"]]).astype(np.float64), rgb)
        report(min(start + step, count) / count)
    del table
    return sampler.cloud(count, "PLY (binary)")


# ---------------------------------------------------------------------------------------------------------------
# PCD
# ---------------------------------------------------------------------------------------------------------------

def _read_pcd(path: Path, budget: int, report: Progress) -> ScanCloud:
    lines, data_offset = _read_header_lines(path, lambda t: t.upper().startswith("DATA"))
    header: dict[str, list[str]] = {}
    for line in lines:
        if line and not line.startswith("#"):
            parts = line.split()
            header[parts[0].upper()] = parts[1:]
    fields = header.get("FIELDS", [])
    if not {"x", "y", "z"} <= set(fields):
        raise ScanReadError("The PCD file has no x, y, z fields.")
    count = int((header.get("POINTS") or ["0"])[0])
    data = (header.get("DATA") or [""])[0].lower()
    sampler = _Sampler(count, budget)
    colour_field = "rgb" if "rgb" in fields else "rgba" if "rgba" in fields else None

    def unpack(packed: np.ndarray) -> np.ndarray:
        """PCL packs colour as 0x00RRGGBB in the bits of a float (or a uint32)."""
        bits = np.asarray(packed).astype(np.float32).view(np.uint32) if np.asarray(packed).dtype.kind == "f" \
            else np.asarray(packed).astype(np.uint32)
        return np.column_stack([(bits >> 16) & 255, (bits >> 8) & 255, bits & 255]).astype(np.uint8)

    if data == "ascii":
        cols = (fields.index("x"), fields.index("y"), fields.index("z")) + \
            ((fields.index(colour_field),) if colour_field else ())
        with path.open("rb") as f:
            f.seek(data_offset)
            done = 0
            while True:
                block = [f.readline() for _ in range(1_000_000)]
                block = [b for b in block if b.strip()]
                if not block:
                    break
                values = np.loadtxt(io.BytesIO(b"".join(block)), usecols=cols, ndmin=2)
                sampler.add(values[:, :3], unpack(values[:, 3]) if colour_field else None)
                done += len(block)
                report(done / max(count, 1))
        return sampler.cloud(count, "PCD (ASCII)")
    if data != "binary":
        raise ScanReadError("Compressed PCD (binary_compressed) is not supported; save it as binary or ASCII PCD.")
    sizes = [int(v) for v in header.get("SIZE", [])]
    types = header.get("TYPE", [])
    counts = [int(v) for v in header.get("COUNT", ["1"] * len(fields))]
    kinds = {"F": "f", "I": "i", "U": "u"}
    dtype = np.dtype([(name, f"<{kinds[t]}{s}", (c,) if c > 1 else ())
                      for name, s, t, c in zip(fields, sizes, types, counts)])
    table = np.memmap(path, dtype=dtype, mode="r", offset=data_offset, shape=(count,))
    step = 2_000_000
    for start in range(0, count, step):
        part = table[start:start + step]
        rgb = unpack(np.asarray(part[colour_field]).reshape(len(part), -1)[:, 0]) if colour_field else None
        sampler.add(np.column_stack([part["x"], part["y"], part["z"]]).astype(np.float64), rgb)
        report(min(start + step, count) / count)
    del table
    return sampler.cloud(count, "PCD (binary)")


# ---------------------------------------------------------------------------------------------------------------
# PTS / XYZ / TXT / CSV
# ---------------------------------------------------------------------------------------------------------------

def _numbers(line: bytes) -> list[float] | None:
    parts = line.replace(b",", b" ").replace(b";", b" ").replace(b"\t", b" ").split()
    try:
        return [float(p) for p in parts]
    except ValueError:
        return None


def _read_text(path: Path, budget: int, report: Progress) -> ScanCloud:
    size = path.stat().st_size
    with path.open("rb") as f:
        sample_lines = [f.readline() for _ in range(50)]
    data_lines = [line for line in sample_lines if line.strip()]
    first_data = next((i for i, line in enumerate(data_lines) if (n := _numbers(line)) and len(n) >= 3), None)
    if first_data is None:
        raise ScanReadError("No line with x y z numbers was found at the start of the file.")
    widths = [len(line) for line in data_lines[first_data:] if _numbers(line)]
    estimate = int(size / (sum(widths) / len(widths))) if widths else 0
    keep_every = max(1, estimate // budget)
    sampler = _Sampler(None, budget)
    with path.open("rb") as f:
        done = read = 0
        batch: list[bytes] = []
        for number, line in enumerate(f):
            read += len(line)
            if number % keep_every:
                continue
            batch.append(line)
            if len(batch) >= 500_000:
                done += _take_text_batch(batch, sampler)
                batch = []
                report(min(read / size, 0.99))
        if batch:
            done += _take_text_batch(batch, sampler)
    total = estimate if keep_every > 1 else done
    name = {".pts": "PTS", ".xyz": "XYZ", ".txt": "TXT", ".csv": "CSV"}[path.suffix.lower()]
    return sampler.cloud(total, f"{name} text")


def _take_text_batch(lines: list[bytes], sampler: _Sampler) -> int:
    """x y z, and the colour when a row ends with three 0-255 whole numbers: x y z r g b (XYZ, TXT, CSV) or
    x y z intensity r g b (PTS)."""
    text = b"".join(lines).replace(b",", b" ").replace(b";", b" ").replace(b"\t", b" ")
    rows = [parts for line in text.split(b"\n") if len(parts := line.split()) >= 3]
    if not rows:
        return 0
    width = len(rows[len(rows) // 2])
    keep = 7 if width >= 7 else 6 if width == 6 else 3
    try:
        values = np.loadtxt(io.BytesIO(b"\n".join(b" ".join(r[:keep]) for r in rows)), ndmin=2)
    except ValueError:                            # a header, a stray word or uneven rows: parse line by line
        good = [v[:3] for r in rows if (v := _numbers(b" ".join(r))) and len(v) >= 3]
        values = np.array(good, dtype=np.float64).reshape(-1, 3)
    rgb = None
    if values.shape[1] >= 6:
        tail = values[:, -3:]
        if np.all((tail >= 0) & (tail <= 255) & (tail == np.round(tail))):
            rgb = tail.astype(np.uint8)
    sampler.add(values[:, :3], rgb)
    return len(values)


# ---------------------------------------------------------------------------------------------------------------
# E57
# ---------------------------------------------------------------------------------------------------------------

def _read_e57(path: Path, budget: int, report: Progress) -> ScanCloud:
    try:
        import pye57  # type: ignore
    except ImportError:
        pye57 = None
    if pye57 is not None:
        try:
            return _read_e57_pye57(pye57, path, budget, report)
        except Exception:
            pass                                  # the built-in reader below tries next
    return E57Reader(path).read(budget, report)


def _read_e57_pye57(pye57, path: Path, budget: int, report: Progress) -> ScanCloud:
    e57 = pye57.E57(str(path))
    counts = [int(e57.get_header(i).point_count) for i in range(e57.scan_count)]
    total = sum(counts)
    sampler = _Sampler(total, budget)
    for i in range(e57.scan_count):
        try:
            data = e57.read_scan(i, colors=True, ignore_missing_fields=True, transform=True)
        except TypeError:
            data = e57.read_scan(i, ignore_missing_fields=True, transform=True)
        xyz = np.column_stack([data["cartesianX"], data["cartesianY"], data["cartesianZ"]])
        rgb = None
        if all(data.get(k) is not None and len(data.get(k)) == len(xyz) for k in ("colorRed", "colorGreen", "colorBlue")):
            rgb = _rgb8(np.column_stack([data["colorRed"], data["colorGreen"], data["colorBlue"]]))
        state = data.get("cartesianInvalidState")
        if state is not None:
            keep = np.asarray(state) == 0
            xyz = xyz[keep]
            rgb = rgb[keep] if rgb is not None else None
        sampler.add(xyz, rgb)
        report((i + 1) / e57.scan_count)
    return sampler.cloud(total, "E57 (pye57)", units_hint="m")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(node, name):
    for c in node:
        if _local(c.tag) == name:
            return c
    return None


def _number(node, default=0.0) -> float:
    try:
        return float(node.text) if node is not None and node.text and node.text.strip() else default
    except ValueError:
        return default


class E57Reader:
    """A streaming reader for ASTM E2807 (E57) point clouds: cartesian or spherical points, Float, Integer and
    ScaledInteger fields, each scan's pose applied. Paged file with CRC words; bit-packed compressed vectors."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.f = self.path.open("rb")
        head = self.f.read(48)
        if len(head) < 48 or head[:8] != b"ASTM-E57":
            raise ScanReadError("Not an E57 file (the ASTM-E57 signature is missing).")
        (_, _, self.length, xml_offset, xml_length, self.page) = struct.unpack("<IIQQQQ", head[8:48])
        if self.page < 64 or self.page > 1 << 24:
            raise ScanReadError("The E57 file header is damaged (page size).")
        self.data_per_page = self.page - 4
        xml = self.read_logical(xml_offset, xml_length)
        try:
            self.root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise ScanReadError(f"The E57 file's XML section could not be read: {exc}") from exc

    def close(self) -> None:
        self.f.close()

    # physical file offsets skip the 4-byte CRC at the end of every page
    def physical_to_logical(self, physical: int) -> int:
        return (physical // self.page) * self.data_per_page + physical % self.page

    def logical_to_physical(self, logical: int) -> int:
        return (logical // self.data_per_page) * self.page + logical % self.data_per_page

    def read_logical(self, physical_start: int, length: int) -> bytes:
        out = bytearray()
        logical = self.physical_to_logical(physical_start)
        while len(out) < length:
            physical = self.logical_to_physical(logical)
            room = self.data_per_page - (physical % self.page)
            take = min(room, length - len(out))
            self.f.seek(physical)
            chunk = self.f.read(take)
            if len(chunk) < take:
                raise ScanReadError("The E57 file ends early (it may be incomplete).")
            out += chunk
            logical += take
        return bytes(out)

    def scans(self) -> list:
        data3d = _child(self.root, "data3D")
        return [c for c in data3d] if data3d is not None else []

    def read(self, budget: int, report: Progress) -> ScanCloud:
        scans = self.scans()
        if not scans:
            raise ScanReadError("The E57 file holds no 3D scans (data3D is empty).")
        totals = []
        for scan in scans:
            points = _child(scan, "points")
            totals.append(int(points.get("recordCount", "0")) if points is not None else 0)
        total = sum(totals)
        sampler = _Sampler(total, budget)
        notes: list[str] = []
        done = 0
        try:
            for scan, count in zip(scans, totals):
                if not count:
                    continue
                for xyz, rgb in self._scan_points(scan, count):
                    sampler.add(xyz, rgb)
                    done += len(xyz)
                    report(min(done / max(total, 1), 0.99))
        finally:
            self.close()
        if len(scans) > 1:
            notes.append(f"{len(scans)} scan positions, combined with each one's pose.")
        return sampler.cloud(total, "E57", units_hint="m", notes=notes)

    def _scan_points(self, scan, count: int) -> Iterator[np.ndarray]:
        points = _child(scan, "points")
        proto = _child(points, "prototype")
        fields = []
        for node in proto:
            kind = node.get("type")
            name = _local(node.tag)
            if kind == "Float":
                fields.append({"name": name, "kind": "float",
                               "size": 4 if node.get("precision", "double") == "single" else 8})
            elif kind in {"Integer", "ScaledInteger"}:
                lo = int(node.get("minimum", str(-(1 << 63))))
                hi = int(node.get("maximum", str((1 << 63) - 1)))
                bits = max(0, math.ceil(math.log2(hi - lo + 1))) if hi > lo else 0
                fields.append({"name": name, "kind": "int", "min": lo, "bits": bits,
                               "scale": float(node.get("scale", "1")) if kind == "ScaledInteger" else 1.0,
                               "offset": float(node.get("offset", "0")) if kind == "ScaledInteger" else 0.0})
            else:
                fields.append({"name": name, "kind": "skip"})
        names = [f["name"] for f in fields]
        if {"cartesianX", "cartesianY", "cartesianZ"} <= set(names):
            wanted, spherical = ["cartesianX", "cartesianY", "cartesianZ"], False
        elif {"sphericalRange", "sphericalAzimuth", "sphericalElevation"} <= set(names):
            wanted, spherical = ["sphericalRange", "sphericalAzimuth", "sphericalElevation"], True
        else:
            raise ScanReadError("An E57 scan has neither cartesian nor spherical coordinates.")
        state_name = "sphericalInvalidState" if spherical else "cartesianInvalidState"
        if state_name in names:
            wanted.append(state_name)
        colour = ["colorRed", "colorGreen", "colorBlue"] if {"colorRed", "colorGreen", "colorBlue"} <= set(names) else []
        wanted += colour
        # the colour range: the scan's colorLimits, else each field's own range
        limits = _child(scan, "colorLimits")
        span = []
        for name in colour:
            spec = next(f for f in fields if f["name"] == name)
            lo_node = _child(limits, name + "Minimum") if limits is not None else None
            hi_node = _child(limits, name + "Maximum") if limits is not None else None
            # an E57 number element with no text is 0
            lo = _number(lo_node, 0.0) if lo_node is not None else None
            hi = _number(hi_node, 0.0) if hi_node is not None else None
            if lo is None or hi is None:
                lo, hi = (spec.get("min", 0), spec["min"] + (1 << spec["bits"]) - 1) if spec["kind"] == "int" else (0.0, 1.0)
            span.append((float(lo), float(hi) if float(hi) > float(lo) else float(lo) + 1.0))
        rotation, translation = self._pose(scan)

        # section header (32 bytes): id, reserved, logical length, data and index offsets
        header = self.read_logical(int(points.get("fileOffset")), 32)
        section_id, section_length, data_offset, _ = header[0], *struct.unpack("<QQQ", header[8:32])
        if section_id != 1:
            raise ScanReadError("An E57 compressed-vector section is damaged.")
        section_start = self.physical_to_logical(int(points.get("fileOffset")))
        logical = self.physical_to_logical(data_offset)
        section_end = section_start + section_length
        streams = {f["name"]: _Stream(f) for f in fields if f["name"] in wanted}
        out_count = 0
        while logical < section_end and out_count < count:
            head = self.read_logical(self.logical_to_physical(logical), 4)
            packet_type = head[0]
            packet_length = struct.unpack("<H", head[2:4])[0] + 1
            if packet_type == 1:
                body = self.read_logical(self.logical_to_physical(logical), packet_length)
                stream_count = struct.unpack("<H", body[4:6])[0]
                lengths = struct.unpack(f"<{stream_count}H", body[6:6 + 2 * stream_count])
                at = 6 + 2 * stream_count
                for spec, length in zip(fields, lengths):
                    if spec["name"] in streams:
                        streams[spec["name"]].feed(body[at:at + length])
                    at += length
                ready = min(s.available() for s in streams.values())
                ready = min(ready, count - out_count)
                if ready > 0:
                    cols = {name: s.take(ready) for name, s in streams.items()}
                    out_count += ready
                    rgb = None
                    if colour:
                        rgb = np.column_stack([(cols[n] - lo) / (hi - lo) * 255.0 for n, (lo, hi) in zip(colour, span)])
                        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
                        if state_name in cols:
                            rgb = rgb[cols[state_name] == 0]
                    yield self._to_xyz(cols, wanted, spherical, state_name, rotation, translation), rgb
            elif packet_type not in (0, 2):
                raise ScanReadError("An E57 data packet is damaged.")
            logical += packet_length

    @staticmethod
    def _pose(scan) -> tuple[np.ndarray | None, np.ndarray]:
        pose = _child(scan, "pose")
        if pose is None:
            return None, np.zeros(3)
        rot = _child(pose, "rotation")
        tra = _child(pose, "translation")
        translation = np.array([_number(_child(tra, k)) for k in "xyz"]) if tra is not None else np.zeros(3)
        if rot is None:
            return None, translation
        w, x, y, z = (_number(_child(rot, k), 1.0 if k == "w" else 0.0) for k in "wxyz")
        norm = math.sqrt(w * w + x * x + y * y + z * z) or 1.0
        w, x, y, z = w / norm, x / norm, y / norm, z / norm
        matrix = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ])
        return (None if np.allclose(matrix, np.eye(3)) else matrix), translation

    @staticmethod
    def _to_xyz(cols, wanted, spherical, state_name, rotation, translation) -> np.ndarray:
        a, b, c = (cols[n] for n in wanted[:3])
        if spherical:
            r, az, el = a, b, c
            xyz = np.column_stack([r * np.cos(el) * np.cos(az), r * np.cos(el) * np.sin(az), r * np.sin(el)])
        else:
            xyz = np.column_stack([a, b, c])
        if state_name in cols:
            xyz = xyz[cols[state_name] == 0]
        if rotation is not None:
            xyz = xyz @ rotation.T
        return xyz + translation


class _Stream:
    """One field's bytestream across packets: floats, or bit-packed integers (least significant bit first)."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.buffer = bytearray()
        self.bit_offset = 0              # integers: bits of buffer[0] already used
        self.values: list[np.ndarray] = []
        self.count = 0

    def feed(self, data: bytes) -> None:
        self.buffer += data
        spec = self.spec
        if spec["kind"] == "float":
            n = len(self.buffer) // spec["size"]
            if n:
                dtype = "<f4" if spec["size"] == 4 else "<f8"
                vals = np.frombuffer(bytes(self.buffer[:n * spec["size"]]), dtype=dtype).astype(np.float64)
                del self.buffer[:n * spec["size"]]
                self._push(vals)
        elif spec["kind"] == "int":
            bits = spec["bits"]
            if bits == 0:
                return                       # a constant: supplied on demand in take()
            total_bits = len(self.buffer) * 8 - self.bit_offset
            n = total_bits // bits
            if not n:
                return
            raw = np.unpackbits(np.frombuffer(bytes(self.buffer), dtype=np.uint8), bitorder="little")
            used = raw[self.bit_offset:self.bit_offset + n * bits].reshape(n, bits)
            width = 64 if bits > 32 else 32
            padded = np.zeros((n, width), dtype=np.uint8)
            padded[:, :bits] = used
            packed = np.packbits(padded, axis=1, bitorder="little")
            ints = packed.view("<u8" if width == 64 else "<u4").reshape(n).astype(np.float64)
            vals = (ints + spec["min"]) * spec["scale"] + spec["offset"]
            consumed = self.bit_offset + n * bits
            del self.buffer[:consumed // 8]
            self.bit_offset = consumed % 8
            self._push(vals)

    def _push(self, vals: np.ndarray) -> None:
        self.values.append(vals)
        self.count += len(vals)

    def available(self) -> int:
        if self.spec["kind"] == "int" and self.spec["bits"] == 0:
            return 1 << 62
        return self.count

    def take(self, n: int) -> np.ndarray:
        spec = self.spec
        if spec["kind"] == "int" and spec["bits"] == 0:
            return np.full(n, spec["min"] * spec["scale"] + spec["offset"], dtype=np.float64)
        joined = np.concatenate(self.values) if len(self.values) > 1 else self.values[0]
        out, rest = joined[:n], joined[n:]
        self.values = [rest] if len(rest) else []
        self.count = len(rest)
        return out


# ---------------------------------------------------------------------------------------------------------------
# Writers (for tests and sample files)
# ---------------------------------------------------------------------------------------------------------------

def write_las(path: Path, xyz: np.ndarray, scale: float = 0.001) -> None:
    """A minimal LAS 1.2 file, point format 0."""
    xyz = np.asarray(xyz, dtype=np.float64)
    offset = np.floor(xyz.min(axis=0))
    ints = np.round((xyz - offset) / scale).astype("<i4")
    header = bytearray(227)
    header[0:4] = b"LASF"
    header[24], header[25] = 1, 2
    header[26:58] = b"Innoclique".ljust(32, b"\0")
    header[58:90] = b"scan_io.write_las".ljust(32, b"\0")
    struct.pack_into("<H", header, 94, 227)
    struct.pack_into("<I", header, 96, 227)
    struct.pack_into("<I", header, 100, 0)
    header[104] = 0
    struct.pack_into("<H", header, 105, 20)
    struct.pack_into("<I", header, 107, len(xyz))
    struct.pack_into("<3d", header, 131, scale, scale, scale)
    struct.pack_into("<3d", header, 155, *offset)
    hi, lo = xyz.max(axis=0), xyz.min(axis=0)
    struct.pack_into("<6d", header, 179, hi[0], lo[0], hi[1], lo[1], hi[2], lo[2])
    records = np.zeros(len(xyz), dtype=[("x", "<i4"), ("y", "<i4"), ("z", "<i4"), ("rest", "V8")])
    records["x"], records["y"], records["z"] = ints[:, 0], ints[:, 1], ints[:, 2]
    with Path(path).open("wb") as f:
        f.write(header)
        f.write(records.tobytes())


def write_ply(path: Path, xyz: np.ndarray, binary: bool = True) -> None:
    xyz = np.asarray(xyz, dtype=np.float32)
    head = (f"ply\nformat {'binary_little_endian' if binary else 'ascii'} 1.0\nelement vertex {len(xyz)}\n"
            "property float x\nproperty float y\nproperty float z\nend_header\n").encode()
    with Path(path).open("wb") as f:
        f.write(head)
        if binary:
            f.write(xyz.astype("<f4").tobytes())
        else:
            np.savetxt(f, xyz, fmt="%.4f")


def write_xyz(path: Path, xyz: np.ndarray, sep: str = " ", header: str | None = None) -> None:
    with Path(path).open("w", encoding="ascii") as f:
        if header:
            f.write(header + "\n")
        np.savetxt(f, xyz, fmt="%.4f", delimiter=sep)


def write_e57(path: Path, scans: list[dict], page: int = 1024, packet_records: int = 2000) -> None:
    """A small E57 writer: each scan dict has 'xyz' (n, 3) and optionally 'pose' (quaternion wxyz, translation),
    'kind' ('double' | 'single' | 'scaled', scaled integers with a 0.1 mm step), 'state' (cartesianInvalidState)."""
    logical = bytearray(b"\0" * 48)             # the header goes first; filled in at the end
    sections = []
    for scan in scans:
        xyz = np.asarray(scan["xyz"], dtype=np.float64)
        kind = scan.get("kind", "double")
        state = scan.get("state")
        while len(logical) % 4:
            logical += b"\0"
        section_at = len(logical)
        logical += b"\0" * 32
        data_at = len(logical)
        fields = []
        if kind == "scaled":
            step = 0.0001
            lo = np.floor(xyz.min(axis=0) / step).astype(np.int64)
            hi = np.ceil(xyz.max(axis=0) / step).astype(np.int64)
            for i, name in enumerate(("cartesianX", "cartesianY", "cartesianZ")):
                raw = np.round(xyz[:, i] / step).astype(np.int64)
                bits = math.ceil(math.log2(int(hi[i] - lo[i]) + 1))
                fields.append((name, "int", raw - lo[i], bits,
                               f'<{name} type="ScaledInteger" minimum="{lo[i]}" maximum="{hi[i]}" scale="{step}" offset="0"/>'))
        else:
            size = 4 if kind == "single" else 8
            for i, name in enumerate(("cartesianX", "cartesianY", "cartesianZ")):
                prec = ' precision="single"' if size == 4 else ""
                fields.append((name, "float", xyz[:, i], size, f'<{name} type="Float"{prec}/>'))
        if state is not None:
            fields.append(("cartesianInvalidState", "int", np.asarray(state, dtype=np.int64), 2,
                           '<cartesianInvalidState type="Integer" minimum="0" maximum="2"/>'))
        # whole-field byte streams, then cut into packets record by record
        streams = []
        for name, ftype, values, extra, _ in fields:
            if ftype == "float":
                streams.append((ftype, extra, values.astype("<f4" if extra == 4 else "<f8").tobytes()))
            else:
                bits = extra
                arr = np.asarray(values, dtype=np.uint64)
                bitmat = ((arr[:, None] >> np.arange(bits, dtype=np.uint64)) & np.uint64(1)).astype(np.uint8)
                streams.append((ftype, bits, np.packbits(bitmat.reshape(-1), bitorder="little").tobytes()))
        n = len(xyz)
        for start in range(0, n, packet_records):
            stop = min(n, start + packet_records)
            buffers = []
            for ftype, size, data in streams:
                if ftype == "float":
                    buffers.append(data[start * size:stop * size])
                else:
                    # whole bytes per packet: a value may straddle two packets (the reader carries the bits over)
                    buffers.append(data[_cut(start, size):len(data) if stop == n else _cut(stop, size)])
            body = struct.pack("<BBHH", 1, 0, 0, len(buffers)) + struct.pack(f"<{len(buffers)}H", *map(len, buffers))
            body += b"".join(buffers)
            while len(body) % 4:
                body += b"\0"
            body = body[:2] + struct.pack("<H", len(body) - 1) + body[4:]
            logical += body
        sections.append((section_at, data_at, len(logical) - section_at, scan, fields))
    # XML
    vectors = []
    for section_at, data_at, length, scan, fields in sections:
        proto = "".join(f[4] for f in fields)
        pose = ""
        if scan.get("pose"):
            (w, x, y, z), (tx, ty, tz) = scan["pose"]
            pose = (f'<pose type="Structure"><rotation type="Structure"><w type="Float">{w}</w><x type="Float">{x}</x>'
                    f'<y type="Float">{y}</y><z type="Float">{z}</z></rotation><translation type="Structure">'
                    f'<x type="Float">{tx}</x><y type="Float">{ty}</y><z type="Float">{tz}</z></translation></pose>')
        vectors.append(f'<vectorChild type="Structure">{pose}<points type="CompressedVector" '
                       f'fileOffset="@{section_at}@" recordCount="{len(scan["xyz"])}"><prototype type="Structure">'
                       f'{proto}</prototype><codecs type="Vector" allowHeterogeneousChildren="1"/></points></vectorChild>')
    xml_template = ('<?xml version="1.0" encoding="UTF-8"?><e57Root type="Structure" '
                    'xmlns="http://www.astm.org/COMMITTEE/E57/2010-e57-v1.0"><formatName type="String">ASTM E57 3D '
                    'Imaging Data File</formatName><data3D type="Vector" allowHeterogeneousChildren="1">'
                    + "".join(vectors) + "</data3D></e57Root>")
    per = page - 4
    to_physical = lambda lg: (lg // per) * page + lg % per  # noqa: E731
    for section_at, data_at, length, scan, fields in sections:
        logical[section_at:section_at + 32] = (bytes([1]) + b"\0" * 7
                                               + struct.pack("<QQQ", length, to_physical(data_at), 0))
        xml_template = xml_template.replace(f"@{section_at}@", str(to_physical(section_at)))
    xml_at = len(logical)
    xml_bytes = xml_template.encode()
    logical += xml_bytes
    while len(logical) % per:
        logical += b"\0"
    total_physical = (len(logical) // per) * page
    logical[0:48] = (b"ASTM-E57" + struct.pack("<IIQQQQ", 1, 0, total_physical, to_physical(xml_at), len(xml_bytes), page))
    with Path(path).open("wb") as f:
        for k in range(0, len(logical), per):
            chunk = bytes(logical[k:k + per])
            f.write(chunk + struct.pack("<I", _crc32c(chunk)))


def _cut(record: int, bits: int) -> int:
    """Byte where the packet boundary falls for ``record`` (values may straddle it)."""
    return (record * bits) // 8


_CRC_TABLE = None


def _crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli), as E57 pages carry; only the writer needs it (the reader does not check pages)."""
    global _CRC_TABLE
    if _CRC_TABLE is None:
        table = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
            table.append(c)
        _CRC_TABLE = table
    crc = 0xFFFFFFFF
    for byte in data:
        crc = _CRC_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF
