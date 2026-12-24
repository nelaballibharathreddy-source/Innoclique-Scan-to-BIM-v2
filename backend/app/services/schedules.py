"""
Door and window schedules read from their own CAD sheets (DXF), and applied to the plans' doors and windows.

A drawing set lists its doors and windows on schedule sheets ("DOOR SCHEDULE", "WINDOW SCHEDULE"); the plans
only tag them (a door number such as DTMZ12 in a door tag, a window mark such as W04 beside the glazing). This
module reads those sheets and gives every tagged door or window what the schedule states about it:

* doors   - a schedule table: one row per door number, its columns named by the header cells above the rows
            (door type, room, frame and leaf materials, configuration, leaf thickness, clear and structural
            opening, fire rating, ironmongery...); the codes are spelt out from the sheet's legends;
* windows - one cell per window mark: its "W x H mm" size, location and glazing description, and, from the
            cell's elevation, the sill height (a vertical dimension below the window's height dimension).

Nothing is guessed: a door or window whose tag the schedule does not list keeps its typical values, marked
assumed. Reading is streamed (one pass over the file), so a large schedule sheet reads in seconds.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

SCHEDULE_TITLE = re.compile(r"\b(DOOR|WINDOW|GLAZING|OPENING)S?\b[\s\-&,/]*(AND\s+\w+\s+)?SCHEDULES?", re.IGNORECASE)
DOOR_NUMBER = re.compile(r"^[A-Z]{2,6}\d{1,3}[A-Z]?$")
DOOR_TYPE = re.compile(r"^[A-Z]{1,3}-?\d{1,2}[A-Z]?$")
WINDOW_MARK = re.compile(r"^(?:W|V|GL|WN)-?\d{1,3}[A-Z]?$")
SIZE = re.compile(r"(?:W\s*)?(\d{3,5})\s*[X×x]\s*(?:H\s*)?(\d{3,5})\s*MM", re.IGNORECASE)
CONFIG_WORDS = re.compile(r"\b(SINGLE|DOUBLE|SHUTTER|SLIDING|ROLLER|FOLDING|LEAF\s+AND\s+A\s+HALF)\b", re.IGNORECASE)
FIRE = re.compile(r"^(\d{2,3})\s*MIN", re.IGNORECASE)
GENERIC_HEADERS = {"MATERIAL", "FINISH", "WIDTH", "HEIGHT", "CORE MEDIUM", "FACINGS", "CORE", "TYPE"}
HEADER_REACH = 2500.0          # header cells sit within this height above the first row (drawing units)


def schedule_kind(title: str | None) -> str | None:
    """'door', 'window' or 'opening' when a sheet title names a door / window schedule, else None."""
    match = SCHEDULE_TITLE.search(re.sub(r"[_]+", " ", title or ""))
    if not match:
        return None
    word = match.group(1).upper()
    return "door" if word == "DOOR" else "window" if word in ("WINDOW", "GLAZING") else "opening"


def _plain(text: str) -> str:
    """MTEXT / TEXT content without formatting codes, one line per paragraph joined by ' | '."""
    text = re.sub(r"\\[Pp]", "\n", text or "")
    text = re.sub(r"\\[A-Za-z][^;\\{}]*;", "", text)          # \fArial|b0;  \W0.8;  \pxt2;  \A1;
    text = re.sub(r"\\[LlOoKk]", "", text)
    text = text.replace("{", "").replace("}", "").replace("%%C", "Ø").replace("%%c", "Ø")
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return " | ".join(line for line in lines if line)


def _read(path: Path):
    """(texts, dimensions) of a DXF's model space: texts as (text, x, y, layer); dims as (x0, y0, x1, y1, value)."""
    from ezdxf.addons import iterdxf

    texts, dims = [], []
    with open(path, "rb") as stream:
        for e in iterdxf.single_pass_modelspace(stream, types=["TEXT", "MTEXT", "DIMENSION", "INSERT", "ATTRIB"]):
            kind = e.dxftype()
            try:
                if kind in ("TEXT", "ATTRIB"):
                    texts.append((_plain(e.dxf.text), e.dxf.insert.x, e.dxf.insert.y, e.dxf.layer))
                elif kind == "MTEXT":
                    texts.append((_plain(e.text), e.dxf.insert.x, e.dxf.insert.y, e.dxf.layer))
                elif kind == "DIMENSION":
                    p2, p3 = e.dxf.defpoint2, e.dxf.defpoint3
                    angle = math.radians(float(e.dxf.get("angle", 0.0) or 0.0))
                    value = abs((p3.x - p2.x) * math.cos(angle) + (p3.y - p2.y) * math.sin(angle))
                    dims.append((p2.x, p2.y, p3.x, p3.y, value, round(math.degrees(angle)) % 180))
            except Exception:                 # an entity with missing attributes is skipped
                continue
    return [t for t in texts if t[0]], dims


# --------------------------------------------------------------------------------------------------- legends

def _legends(texts) -> dict[str, dict[str, str]]:
    """'CODE = MEANING' lines (or 'CODE | MEANING' cells), grouped by the legend they stand under."""
    titles = [(t, x, y) for t, x, y, _ in texts if re.search(r"\bLEGEND\b", t, re.IGNORECASE) and len(t) < 60]
    subs = [(t.upper(), x, y) for t, x, y, _ in texts if t.upper() in ("MATERIAL", "FINISH", "CORE", "FACINGS")]
    groups: dict[str, dict[str, str]] = defaultdict(dict)
    for text, x, y, _ in texts:
        pairs = re.findall(r"(?:^|\|)\s*([A-Z][A-Z0-9*/ ]{0,9}?)\s*=\s*([^|=]+?)\s*(?=\||$)", text)
        if not pairs:
            code = re.match(r"^([A-Z]{1,5})\s*\|\s*([A-Z][A-Z /]+(?:\|\s*[A-Z][A-Z /]+)*)$", text)
            pairs = [(code.group(1), code.group(2).replace(" | ", " "))] if code else []
        if not pairs or not titles:
            continue
        title = min(titles, key=lambda t: math.hypot(t[1] - x, t[2] - y))
        group = re.sub(r"\s*LEGEND\s*", "", title[0].upper()).strip()
        sub = [s for s in subs if 0 <= s[2] - y <= 600 and abs(s[1] - x) <= 600]
        name = f"{group} {sub[0][0]}" if sub else group
        for code, meaning in pairs:
            for one in code.split("/"):
                groups[name].setdefault(one.strip(), meaning.strip().title())
    return dict(groups)


def _decode(column: str, value: str, legends: dict[str, dict[str, str]]) -> str | None:
    words = set(column.upper().split())
    best = None
    for name, codes in legends.items():
        if value not in codes:
            continue
        score = len(words & set(name.split()))
        if best is None or score > best[0]:
            best = (score, codes[value])
    return best[1] if best else None


# ------------------------------------------------------------------------------------------------ door table

def read_door_table(texts) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Door rows by door number, and the first row of each door type."""
    # Rows: a door number, then the texts at the same height to its right (the door's type next to it).
    import bisect

    ordered = sorted(((y, x, text, layer) for text, x, y, layer in texts), key=lambda t: t[0])
    ys = [t[0] for t in ordered]
    candidates: dict[str, tuple] = {}
    for y0, x0, text, _ in ordered:
        number = text.strip()
        if not DOOR_NUMBER.match(number):
            continue
        lo, hi = bisect.bisect_left(ys, y0 - 70), bisect.bisect_right(ys, y0 + 70)
        cells = sorted((x, y, t, layer) for y, x, t, layer in ordered[lo:hi] if x0 <= x <= x0 + 40000)
        if len(cells) < 4 or cells[1][0] - x0 > 2500 or not DOOR_TYPE.match(cells[1][2].strip()):
            continue
        score = sum(1 for c in cells if re.fullmatch(r"\d+(?:\.\d+)?", c[2].strip()))
        if number not in candidates or score > candidates[number][0]:
            candidates[number] = (score, y0, cells)
    starts = [(y, number, cells) for number, (score, y, cells) in candidates.items()]
    if not starts:
        return {}, {}
    # The header: short texts above the table's top row, by column.
    top = max(c[1] for _, _, cells in starts for c in cells) + 60
    x_min = min(c[0] for _, _, cells in starts for c in cells) - 1000
    x_max = max(c[0] for _, _, cells in starts for c in cells) + 1000
    heads = [(x, y, t.replace(" | ", " ").upper()) for t, x, y, _ in texts
             if top < y <= top + HEADER_REACH and x_min <= x <= x_max and len(t) <= 60]
    lowest = {}
    for x, y, name in heads:                  # several header rows: a column is named by its lowest cell
        lowest.setdefault(round(x / 300), []).append((y, x, name))
    columns = []
    for x, y, name in heads:
        if any(abs(x - x2) < 250 and y2 < y - 50 for x2, y2, _ in heads):
            continue                           # a group header over sub-columns
        if name in GENERIC_HEADERS or name.split()[0] in ("MATERIAL", "WIDTH", "HEIGHT", "FINISH"):
            above = [(abs(x2 - x), n2) for x2, y2, n2 in heads if y2 > y + 50 and abs(x2 - x) < 1500
                     and n2 not in GENERIC_HEADERS]
            if above:
                name = f"{min(above)[1]} {name}"
        columns.append((x, name))
    columns.sort()
    legends = _legends(texts)

    def column_of(x):
        near = min(columns, key=lambda c: abs(c[0] - x)) if columns else None
        return near[1] if near and abs(near[0] - x) <= 700 else None

    doors: dict[str, dict[str, Any]] = {}
    for _, _, cells in starts:
        number = cells[0][2].strip()
        facts: dict[str, str] = {}
        values = []
        for x, _, text, _ in cells[1:]:
            text = text.strip()
            values.append(text)
            name = column_of(x)
            if name and text not in ("-", "") and name not in facts and not name.startswith("DOOR NO"):
                facts[name] = text
        door_type = next((v for v in values[:2] if DOOR_TYPE.match(v)), None)
        config = next((v for v in values if CONFIG_WORDS.search(v)), None)
        numbers = []
        for v in values[values.index(config) + 1:] if config in values else []:
            if re.fullmatch(r"\d+(?:\.\d+)?", v):
                numbers.append(float(v))
            elif numbers:
                break
        thickness = numbers[0] if numbers and numbers[0] >= 20 else None
        sizes = [n for n in numbers[1:] if n <= 10]          # metres: clear w, h, structural w, h
        fire = next((v for v in values if FIRE.match(v)), None)
        row = {
            "number": number, "type": door_type, "location": values[1] if len(values) > 1 and values[1] != door_type else
            (values[2] if len(values) > 2 else None),
            "configuration": config.title() if config else None,
            "leaves": 2 if config and re.search(r"DOUBLE|AND A HALF", config, re.IGNORECASE) else 1,
            "leaf_thickness_mm": thickness,
            "clear_opening_mm": [round(sizes[0] * 1000), round(sizes[1] * 1000)] if len(sizes) >= 2 else None,
            "structural_opening_mm": [round(sizes[2] * 1000), round(sizes[3] * 1000)] if len(sizes) >= 4 else None,
            "fire_rating": fire,
            "ironmongery": next((v for v in values if re.fullmatch(r"HW\d{1,3}", v)), None),
            "facts": {},
        }
        for name, value in facts.items():
            meaning = _decode(name, value, legends)
            row["facts"][name.title()] = f"{value} ({meaning})" if meaning and meaning.upper() != value.upper() else value
        doors.setdefault(number, row)
    types: dict[str, dict[str, Any]] = {}
    for row in doors.values():
        if row["type"]:
            types.setdefault(_norm(row["type"]), row)
    return doors, types


def _norm(code: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


# ------------------------------------------------------------------------------------------------ window cells

def read_window_cells(texts, dims) -> dict[str, dict[str, Any]]:
    """Window marks with their size, location, description and (from the elevation) sill height."""
    marks = [(t.replace(" ", "").upper(), x, y) for t, x, y, layer in texts if WINDOW_MARK.match(t.replace(" ", "").upper())]
    if not marks:
        return {}
    # Each text belongs to the nearest mark: a schedule repeats the same cell layout for every window.
    owned: dict[int, list] = defaultdict(list)
    for t, x, y, layer in texts:
        if WINDOW_MARK.match(t.replace(" ", "").upper()):
            continue
        i = min(range(len(marks)), key=lambda k: math.hypot(marks[k][1] - x, marks[k][2] - y))
        if math.hypot(marks[i][1] - x, marks[i][2] - y) <= 12000:
            owned[i].append((t, x, y))
    vertical = [(min(y0, y1), max(y0, y1), (x0 + x1) / 2, value) for x0, y0, x1, y1, value, angle in dims
                if angle == 90 and value > 50]
    found = []
    for i, (mark, mx, my) in enumerate(marks):
        cells = owned.get(i, [])
        sizes = [(math.hypot(x - mx, y - my), SIZE.search(t)) for t, x, y in cells if SIZE.search(t)]
        if not sizes:
            continue
        size = min(sizes, key=lambda s: s[0])[1]
        width, height = float(size.group(1)), float(size.group(2))
        label = min(((math.hypot(x - mx, y - my), x, y) for t, x, y in cells if t.strip().upper() == "LOCATION"),
                    default=None)
        location = None
        if label:
            right = [(x - label[1], t) for t, x, y in cells if abs(y - label[2]) < 120 and 200 < x - label[1] < 8000]
            location = min(right)[1] if right else None
        described = [(math.hypot(x - mx, y - my), t) for t, x, y in cells
                     if re.search(r"GLASS|GLAZ|ALUMIN|FRAME|WINDOW", t, re.IGNORECASE) and len(t) > 25]
        operation = sorted({t.strip().title() for t, x, y in cells
                            if re.fullmatch(r"FIXED|SLIDING|CASEMENT|TOP HUNG|BOTTOM HUNG|PIVOT|LOUVRE[DS]?|AWNING", t.strip(), re.I)})
        found.append((i, mark, mx, my, width, height, location, described, operation))
    # The height dimension of each window's elevation: a vertical dimension equal to its height. The cells
    # repeat one layout, so the elevation sits at the same offset from every mark: take the usual offset.
    candidates = {}
    for i, mark, mx, my, width, height, *_ in found:
        candidates[i] = [d for d in vertical if abs(d[3] - height) <= 5
                         and math.hypot(d[2] - mx, (d[0] + d[1]) / 2 - my) <= 15000]
    single = [(d[2] - marks[i][1], d[0] - marks[i][2]) for i, c in candidates.items() if len(c) == 1 for d in c]
    if single:
        dxs, dys = sorted(o[0] for o in single), sorted(o[1] for o in single)
        usual = (dxs[len(dxs) // 2], dys[len(dys) // 2])
    else:
        usual = (0.0, 0.0)
    windows: dict[str, dict[str, Any]] = {}
    for i, mark, mx, my, width, height, location, described, operation in found:
        sill, sill_source = None, None
        options = candidates.get(i) or []
        if options:
            h = min(options, key=lambda d: math.hypot(d[2] - mx - usual[0], d[0] - my - usual[1]))
            if math.hypot(h[2] - mx - usual[0], h[0] - my - usual[1]) <= 3000:
                below = [d for d in vertical if abs(d[1] - h[0]) <= 5 and abs(d[2] - h[2]) <= 2500 and d[3] < 2500]
                if below:
                    sill = round(below[0][3])
                    sill_source = f"sill dimension {sill} mm in the schedule elevation"
                else:
                    sill = 0.0
                    sill_source = "the schedule elevation dimensions the window from the floor line (no sill)"
        windows.setdefault(mark, {
            "mark": mark, "width_mm": width, "height_mm": height, "sill_mm": sill, "sill_source": sill_source,
            "location": location, "description": min(described)[1] if described else None,
            "operation": ", ".join(operation) or None,
        })
    return windows


def read_schedule_sheet(path: Path, title: str) -> dict[str, Any]:
    """What one schedule sheet lists: {'doors': {...}, 'door_types': {...}, 'windows': {...}}."""
    texts, dims = _read(Path(path))
    doors, types = read_door_table(texts)
    windows = read_window_cells(texts, dims)
    return {"title": title, "doors": doors, "door_types": types, "windows": windows}


def merge(sheets: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"doors": {}, "door_types": {}, "windows": {}, "sheets": []}
    for sheet in sheets:
        out["sheets"].append(sheet["title"])
        for key in ("doors", "door_types", "windows"):
            for k, v in (sheet.get(key) or {}).items():
                out[key].setdefault(k, {**v, "sheet": sheet["title"]})
    return out


def _sheet_no(title: str) -> str:
    match = re.search(r"[A-Z]{2,4}-\d{3,5}", title or "")
    return match.group(0) if match else (title or "schedule")


def apply(elements: list[dict[str, Any]], schedule: dict[str, Any]) -> list[str]:
    """Give the plans' tagged doors and windows what the schedules state; returns notes for the model."""
    doors, types, windows = schedule.get("doors") or {}, schedule.get("door_types") or {}, schedule.get("windows") or {}
    if not (doors or windows):
        return []
    numbers = {_norm(k): v for k, v in doors.items()}
    stats = {"door": [0, 0], "window": [0, 0]}
    for e in elements:
        kind = e.get("element_type")
        o = e.get("opening")
        if kind not in ("door", "window") or not o:
            continue
        stats[kind][1] += 1
        if kind == "window":
            row = windows.get((o.get("tag") or "").replace(" ", "").upper())
            if not row:
                continue
            stats[kind][0] += 1
            sheet = _sheet_no(row.get("sheet"))
            wall_h = float(o.get("wall_height_mm") or 0) or None
            sill = row["sill_mm"] if row.get("sill_mm") is not None else o.get("sill_mm", 0.0)
            head = sill + row["height_mm"]
            if wall_h:
                head = min(head, wall_h)
            o.update(sill_mm=round(sill, 1), head_mm=round(head, 1),
                     height_source=f"window schedule {sheet}: {row['mark']} {row['width_mm']:.0f} × {row['height_mm']:.0f} mm"
                                   + (f"; sill: {row['sill_source']}" if row.get("sill_source") else "; sill as drawn"))
            o["schedule"] = {k: v for k, v in {
                "Mark": row["mark"], "Size (schedule)": f"{row['width_mm']:.0f} × {row['height_mm']:.0f} mm",
                "Location": row.get("location"), "Operation": row.get("operation"),
                "Glazing": row.get("description"), "Schedule sheet": row.get("sheet"),
                "Width check": _width_check(o.get("width_mm"), row["width_mm"]),
            }.items() if v}
        else:
            marks = o.get("door_marks") or ([o["tag"]] if o.get("tag") else [])
            row = next((numbers[_norm(m)] for m in marks if _norm(m) in numbers), None)
            by_type = row is None
            if row is None:
                row = next((types[_norm(m)] for m in marks if _norm(m) in types), None)
            if not row:
                continue
            stats[kind][0] += 1
            sheet = _sheet_no(row.get("sheet"))
            opening = row.get("structural_opening_mm")
            if opening:
                head = float(opening[1])
                wall_h = float(o.get("wall_height_mm") or 0) or None
                o.update(sill_mm=0.0, head_mm=round(min(head, wall_h) if wall_h else head, 1),
                         height_source=f"door schedule {sheet}: "
                                       + (f"type {row['type']} (door number not in the schedule)" if by_type
                                          else f"door {row['number']} ({row['type']})")
                                       + f", structural opening {opening[0]} × {opening[1]} mm")
            if not by_type:
                o["tag"] = row["number"]
            o["door_type"] = row.get("type")
            o["leaves"] = row.get("leaves") or 1
            if row.get("leaf_thickness_mm"):
                o["leaf_thickness_mm"] = row["leaf_thickness_mm"]
            facts = {"Door number": None if by_type else row["number"], "Door type": row.get("type"),
                     "Room (schedule)": row.get("location"), "Configuration": row.get("configuration"),
                     "Leaf thickness": f"{row['leaf_thickness_mm']:.0f} mm" if row.get("leaf_thickness_mm") else None,
                     "Clear opening": "{} × {} mm".format(*row["clear_opening_mm"]) if row.get("clear_opening_mm") else None,
                     "Structural opening": "{} × {} mm".format(*opening) if opening else None,
                     "Fire rating": row.get("fire_rating"), "Ironmongery set": row.get("ironmongery"),
                     "Width check": _width_check(o.get("width_mm"), opening[0] if opening else None),
                     "Schedule sheet": row.get("sheet")}
            for name, value in (row.get("facts") or {}).items():
                if not re.match(r"(Door Type|Room Name|Leaf Thickness|Fire Rating|Ironmongery|Notes|Structural|Clear)", name):
                    facts[name] = value
            o["schedule"] = {k: v for k, v in facts.items() if v}
        e["height_status"] = "drawing_derived"
        dims = e.get("dimensions_mm") or {}
        dims["height"] = round(o["head_mm"] - o["sill_mm"], 1)
    notes = []
    for kind, (matched, total) in stats.items():
        rows = doors.values() if kind == "door" else windows.values()
        sheets = sorted({_sheet_no(r.get("sheet")) for r in rows if r.get("sheet")})
        if total:
            notes.append(f"{kind.title()} schedule: {matched} of {total} {kind}s on the plans found in "
                         f"{', '.join(sheets) or 'the schedules'}"
                         + ("" if matched == total else "; the others keep typical heights (marked assumed)") + ".")
    return notes


def _width_check(drawn, scheduled) -> str | None:
    if not drawn or not scheduled:
        return None
    diff = float(drawn) - float(scheduled)
    return (f"plan {drawn:.0f} mm = schedule" if abs(diff) <= max(25.0, 0.02 * scheduled)
            else f"plan {drawn:.0f} mm vs schedule {scheduled:.0f} mm ({diff:+.0f} mm)")
