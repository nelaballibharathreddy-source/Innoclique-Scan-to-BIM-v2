"""
Pipes from MEP drawings (DXF): piping layouts, plumbing and drainage plans, chilled water and fire protection plans.

A services drawing is read as the pipes of one floor (it is not a floor plan of its own). Pipes are the lines and
polylines on pipe layers (M-PIPE-CHWS, P-DRAIN, FP-SPRINKLER-MAIN ...); what each one is comes from the labels
written beside it, the way piping layouts are annotated:

    DN150 CHWS CL +3000                size (DN, NB, Ø or inches), service, centre-line level above the floor
    DN100 DRAIN CL +600 FALL 1:100     laid to a fall from the end the line was drawn from
    BOP +2850 / TOP +3150 / IL +400    bottom or top of pipe, invert: turned into the centre line
    DROP TO CL +1250                   on a circle at the end of a run: the pipe turns down to that level
    DN250 CWS RISER FROM CL +200 TO CL +3900

Levels are above the floor of the sheet (its SSL / FFL text) unless written as EL / RL (absolute). A line drawn in
3D (a 3D polyline, or a line with heights) keeps its own heights, also read as above the floor. A pipe with no size
or level written takes its neighbour's, else a typical value, and is marked as assumed.

Output is in the building frame used by the viewer (X east, Y plan-down = -north, Z up, mm).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

# A layer that carries pipes, and one that carries only their annotation.
PIPE_LAYER = re.compile(
    r"PIP(?:E|ING)|PLUMB|CHW|CHILL|CONDENS|CDW|\bCW[SR]?\b|(?:^|[-_ ])(?:CW|HW|DCW|DHW|LTHW|MTHW|CHW|CDW)[SR]?(?:$|[-_ ])|"
    r"HWS|HWR|DRAIN|SOIL|WASTE|SANIT|SEWER|STORM|RAIN ?WATER|SPRINK|FIRE[ _-]?(?:MAIN|WATER|PROT|FIGHT|PIPE)|HYDRANT|"
    r"STEAM|CONDENSATE|\bGAS\b|REFRIG|-WTR-|WATER[ _-]?SUPPLY",
    re.IGNORECASE)
NOT_PIPE_LAYER = re.compile(r"TEXT|ANNO|NOTE|\bTAG|DIM|SYMB|LEGEND|HATCH|TITLE|TTLB|EQUIP|IDEN|LABEL|GRID|DEFPOINT|"
                            r"VIEWPORT|SLEEVE|INSUL|HANGER|SUPPORT|VALVE|FIXTURE|DEVICE|REVISION", re.IGNORECASE)
# The sheet is a services drawing (by its title).
SERVICES_TITLE = re.compile(
    r"\b(?:MEP|PLUMBING|PIPING|PIPE ?WORK|PIPE|HVAC|MECHANICAL|CHILLED WATER|CONDENSER WATER|FIRE ?(?:FIGHTING|PROTECTION|"
    r"SPRINKLER)|SPRINKLER|DRAINAGE|WATER SUPPLY|SERVICES|HYDRAULIC)\b", re.IGNORECASE)

# Outside diameters (mm) of steel pipe by nominal size (ISO 65 / ASME B36.10, the sizes plant rooms use).
OD_MM = {15: 21.3, 20: 26.9, 25: 33.7, 32: 42.4, 40: 48.3, 50: 60.3, 65: 76.1, 80: 88.9, 100: 114.3, 125: 139.7,
         150: 168.3, 200: 219.1, 250: 273.0, 300: 323.9, 350: 355.6, 400: 406.4, 450: 457.0, 500: 508.0,
         600: 610.0, 700: 711.0, 800: 813.0}
INCH_DN = {0.5: 15, 0.75: 20, 1: 25, 1.25: 32, 1.5: 40, 2: 50, 2.5: 65, 3: 80, 4: 100, 5: 125, 6: 150, 8: 200,
           10: 250, 12: 300, 14: 350, 16: 400, 18: 450, 20: 500, 24: 600}
DEFAULT_DN = 50
DEFAULT_CL_MM = 2700.0
LABEL_REACH_MM = 1500.0
JOIN_MM = 60.0

# Service codes: name and display colour.
SERVICES = [
    (r"CHWS|CHW ?S\b|CHILLED WATER SUPPLY|CHILLED WATER FLOW", "CHWS", "chilled water supply", "#2563eb"),
    (r"CHWR|CHW ?R\b|CHILLED WATER RETURN", "CHWR", "chilled water return", "#38bdf8"),
    (r"\bCHW\b|CHILLED WATER", "CHW", "chilled water", "#2563eb"),
    (r"CDWS|CWS ?CDW|CONDENSER WATER SUPPLY|CONDENSER WATER FLOW", "CDWS", "condenser water supply", "#16a34a"),
    (r"CDWR|CONDENSER WATER RETURN", "CDWR", "condenser water return", "#4ade80"),
    (r"\bCDW\b|CONDENSER", "CDW", "condenser water", "#16a34a"),
    (r"LTHW|MTHW|HWS|HWR|\bDHW\b|HOT WATER", "HW", "hot water", "#dc2626"),
    (r"\bDCW\b|\bCWS\b|\bCWR\b|\bCW\b|COLD WATER|DOMESTIC WATER|POTABLE|WATER SUPPLY", "CW", "cold water", "#0891b2"),
    (r"SPRINK|\bSPR\b|FIRE|HYDRANT|\bFH\b|\bFP\b", "FIRE", "fire protection", "#b91c1c"),
    (r"DRAIN|\bDR\b|SOIL|WASTE|SANIT|SEWER|STORM|RAIN ?WATER|\bRWP?\b|\bSW\b|\bWW\b", "DRAIN", "drainage", "#78716c"),
    (r"STEAM|CONDENSATE", "STEAM", "steam", "#a855f7"),
    (r"\bGAS\b|\bLPG\b|\bPNG\b", "GAS", "gas", "#eab308"),
    (r"REFRIG", "REF", "refrigerant", "#14b8a6"),
]
SERVICES_RE = [(re.compile(p, re.IGNORECASE), code, name, colour) for p, code, name, colour in SERVICES]

SIZE_RE = re.compile(r"\bDN\s*(\d{2,4})\b|\b(\d{2,4})\s*(?:NB|MM\s*NB|MM\s*DIA)\b|(?:[Ø⌀∅]|%%[cC])\s*(\d{2,4})\b|"
                     r"(\d+(?:\.\d+)?|\d+\s*\d/\d|\d/\d)\s*(?:\"|INCH|IN\b)", re.IGNORECASE)
LEVEL_RE = re.compile(r"\b(C\.?\s?L\.?|C/L|BOP|B\.O\.P\.?|TOP|T\.O\.P\.?|I\.?L\.?|INV(?:ERT)?)\s*(?:LEVEL|LVL)?\s*[:=@]?\s*"
                      r"(EL\.?|RL\.?|AFL|FFL)?\s*([+-]?\s*\d+(?:\.\d+)?)\s*(MM|M)?\b", re.IGNORECASE)
AT_LEVEL_RE = re.compile(r"@\s*([+-]?\s*\d+(?:\.\d+)?)\s*(MM|M)?\b", re.IGNORECASE)
FALL_RE = re.compile(r"\b(?:FALL|GRADIENT|SLOPE|GRADE)\s*(?:OF|AT|@)?\s*(?:1\s*[:/]\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*%)",
                     re.IGNORECASE)
VERTICAL_RE = re.compile(r"\b(RISER|RISE|RISES|DROP|DROPS|UP|DOWN|DN\s+TO|VERTICAL|STACK)\b", re.IGNORECASE)
FROM_TO_RE = re.compile(r"\bFROM\s*(?:C\.?L\.?|EL\.?|RL\.?)?\s*([+-]?\s*\d+(?:\.\d+)?)\s*(MM|M)?\b.*?\bTO\s*"
                        r"(?:C\.?L\.?|EL\.?|RL\.?)?\s*([+-]?\s*\d+(?:\.\d+)?)\s*(MM|M)?\b", re.IGNORECASE)
TO_RE = re.compile(r"\bTO\s*(?:C\.?L\.?|EL\.?|RL\.?|LEVEL)?\s*([+-]?\s*\d+(?:\.\d+)?)\s*(MM|M)?\b", re.IGNORECASE)
ABSOLUTE_RE = re.compile(r"\b(?:EL|RL)\b\.?", re.IGNORECASE)


def nominal_od(dn: int) -> float:
    return OD_MM.get(dn) or OD_MM[min(OD_MM, key=lambda k: abs(k - dn))]


def is_services_title(title: str | None) -> bool:
    return bool(SERVICES_TITLE.search(re.sub(r"[_\-.]+", " ", title or "")))


def is_pipe_layer(layer: str) -> bool:
    return bool(PIPE_LAYER.search(layer)) and not NOT_PIPE_LAYER.search(layer)


def _mm(value: str, unit: str | None) -> float:
    v = float(value.replace(" ", ""))
    if (unit or "").upper() == "M" or (not unit and "." in value and abs(v) < 50):
        return v * 1000.0
    return v


def _inches(raw: str) -> float | None:
    """1 1/2 -> 1.5"""
    total = 0.0
    try:
        for part in raw.replace("-", " ").split():
            if "/" in part:
                a, b = part.split("/", 1)
                total += float(a) / float(b)
            else:
                total += float(part)
    except (ValueError, ZeroDivisionError):
        return None
    return total


def parse_label(text: str) -> dict[str, Any]:
    """What a label says about a pipe: size, service, level, fall, and (on a riser or drop) its levels."""
    t = " ".join(text.split())
    out: dict[str, Any] = {"text": t}
    m = SIZE_RE.search(t)
    if m:
        if m.group(4):
            dn = INCH_DN.get(_inches(m.group(4)))
        else:
            dn = int(next(g for g in m.groups()[:3] if g))
        if dn and 10 <= dn <= 1200:
            out["dn"] = dn
    for pattern, code, name, colour in SERVICES_RE:
        if pattern.search(t):
            out["service"], out["service_name"], out["colour"] = code, name, colour
            break
    vertical = VERTICAL_RE.search(t)
    if vertical:
        out["vertical"] = vertical.group(1).upper()
        ft = FROM_TO_RE.search(t)
        if ft:
            out["from_mm"] = _mm(ft.group(1), ft.group(2))
            out["to_mm"] = _mm(ft.group(3), ft.group(4))
        else:
            to = TO_RE.search(t)
            if to:
                out["to_mm"] = _mm(to.group(1), to.group(2))
        out["absolute"] = bool(ABSOLUTE_RE.search(t))
    m = LEVEL_RE.search(t)
    if m and not (vertical and ("to_mm" in out)):
        kind = re.sub(r"[^A-Z]", "", m.group(1).upper())
        out["level_mm"] = _mm(m.group(3), m.group(4))
        out["level_kind"] = "CL" if kind in ("CL",) else "BOP" if kind in ("BOP", "IL", "INV", "INVERT") else "TOP"
        out["absolute"] = bool(m.group(2) and m.group(2).upper().startswith(("EL", "RL")))
    elif not vertical:
        m = AT_LEVEL_RE.search(t)
        if m:
            out["level_mm"], out["level_kind"], out["absolute"] = _mm(m.group(1), m.group(2)), "CL", False
    m = FALL_RE.search(t)
    if m:
        out["fall"] = 1.0 / float(m.group(1)) if m.group(1) else float(m.group(2)) / 100.0
    return out


def _service_of_layer(layer: str) -> dict[str, Any]:
    text = re.sub(r"[-_]+", " ", layer)
    for pattern, code, name, colour in SERVICES_RE:
        if pattern.search(text):
            return {"service": code, "service_name": name, "colour": colour}
    return {}


def _dn_of_layer(layer: str) -> int | None:
    m = re.search(r"DN\s*(\d{2,4})|(\d{2,4})\s*NB", layer, re.IGNORECASE)
    return int(m.group(1) or m.group(2)) if m else None


# ---------------------------------------------------------------------------------------------------------------
# Reading the drawing
# ---------------------------------------------------------------------------------------------------------------

def _labels(msp, f: float) -> list[dict[str, Any]]:
    """Every TEXT / MTEXT (also one block level down): its text and the middle of its line, in mm."""
    out = []

    def add(e):
        kind = e.dxftype()
        text = e.plain_text() if kind == "MTEXT" else e.dxf.text
        text = " ".join(str(text or "").split())
        if not text or not re.search(r"\d|DROP|RISER|FALL", text, re.IGNORECASE):
            return
        height = float(getattr(e.dxf, "char_height", None) or getattr(e.dxf, "height", 0) or 100.0)
        insert = e.dxf.insert
        angle = math.radians(float(e.dxf.get("rotation", 0) or 0))
        if kind == "MTEXT":
            direction = e.dxf.get("text_direction", None)
            if direction is not None and (direction.x or direction.y):
                angle = math.atan2(direction.y, direction.x)
        width = 0.6 * height * len(text)
        # the start, middle and end of the line of text (half a letter up from its base line)
        along = [(insert.x + math.cos(angle) * w - math.sin(angle) * height / 2,
                  insert.y + math.sin(angle) * w + math.cos(angle) * height / 2) for w in (0.0, width / 2, width)]
        out.append({"text": text, "x": along[1][0] * f, "y": along[1][1] * f,
                    "points": [(x * f, y * f) for x, y in along], "layer": e.dxf.layer, "handle": e.dxf.get("handle")})

    for e in msp:
        kind = e.dxftype()
        if kind in ("TEXT", "MTEXT"):
            add(e)
        elif kind == "INSERT":
            for a in e.attribs:
                add(a)
            try:
                for sub in e.virtual_entities():
                    if sub.dxftype() in ("TEXT", "MTEXT"):
                        add(sub)
            except Exception:                        # a block that cannot be exploded keeps its attributes
                pass
    return out


def _chains(msp, f: float, layers) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter]:
    """Pipe lines (as chains of points, heights where drawn in 3D) and riser / drop circles on pipe layers."""
    from app.services.cad_import import _cad_info, _own

    chains, circles = [], []
    used: Counter = Counter()

    def entities():
        for e in msp:
            yield e, _own(e.dxf.layer)
            if e.dxftype() == "INSERT" and is_pipe_layer(_own(e.dxf.layer)):
                try:
                    for sub in e.virtual_entities():
                        own = _own(sub.dxf.layer)
                        yield sub, (_own(e.dxf.layer) if own == "0" else own)
                except Exception:
                    continue

    for e, layer in entities():
        if not is_pipe_layer(layer):
            continue
        kind = e.dxftype()
        pts: list[tuple[float, float, float]] = []
        try:
            if kind == "LINE":
                s, t = e.dxf.start, e.dxf.end
                pts = [(s.x, s.y, s.z), (t.x, t.y, t.z)]
            elif kind == "LWPOLYLINE":
                z = float(e.dxf.get("elevation", 0) or 0)
                pts = [(p[0], p[1], z) for p in e.get_points("xy")]
                if e.closed and len(pts) > 2:
                    pts.append(pts[0])
            elif kind == "POLYLINE":
                pts = [(v.dxf.location.x, v.dxf.location.y, v.dxf.location.z) for v in e.vertices]
                if e.is_closed and len(pts) > 2:
                    pts.append(pts[0])
            elif kind == "CIRCLE":
                c = e.dxf.center
                circles.append({"x": c.x * f, "y": c.y * f, "r": float(e.dxf.radius) * f, "layer": layer,
                                "cad": _cad_info(e, layer, layers)})
                used[layer] += 1
                continue
            else:
                continue
        except Exception:                            # a damaged entity is skipped, not fatal
            continue
        pts = [(x * f, y * f, z * f) for x, y, z in pts]
        clean = [pts[0]] if pts else []
        for p in pts[1:]:
            if math.dist(p, clean[-1]) > 1.0:
                clean.append(p)
        if len(clean) < 2:
            continue
        chains.append({"points": clean, "has_z": any(abs(p[2]) > 1e-6 for p in clean), "layer": layer,
                       "cad": _cad_info(e, layer, layers), "labels": []})
        used[layer] += 1
    return chains, circles, used


def _seg_distance(px: float, py: float, a, b) -> tuple[float, float]:
    """Plan distance from a point to segment ab, and where along it (0..1)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 < 1e-9 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / length2))
    return math.hypot(px - (a[0] + t * dx), py - (a[1] + t * dy)), t


def _chain_distance(px: float, py: float, chain) -> float:
    pts = chain["points"]
    return min(_seg_distance(px, py, pts[i], pts[i + 1])[0] for i in range(len(pts) - 1))


def read_services_dxf(path: Path) -> dict[str, Any]:
    """The pipes on a services drawing, in the drawing's own plan coordinates (mm) and heights above its floor."""
    import ezdxf

    from app.services.cad_import import UNIT_MM, _levels, _texts

    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()
    units = int(doc.header.get("$INSUNITS", 0) or 0)
    f = UNIT_MM.get(units, 1.0)
    notes = [] if units in UNIT_MM else ["The file has no length unit; millimetres assumed."]
    base_mm, _, level_note = _levels(_texts(msp, f))
    chains, circles, used = _chains(msp, f, doc.layers)
    labels = [dict(parse_label(lb["text"]), **lb) for lb in _labels(msp, f)]
    labels = [lb for lb in labels if any(k in lb for k in ("dn", "service", "level_mm", "fall", "vertical"))]

    # each label to the pipe it is written beside: risers and drops to a circle, the others to a line
    def to_circle(lb, c):
        return min(math.hypot(x - c["x"], y - c["y"]) for x, y in lb["points"]) - c["r"]

    def to_chain(lb, c):
        """From the middle of the label; a label written along a pipe goes with it before one it crosses."""
        (x0, y0), (x, y), (x1, y1) = lb["points"]
        lx, ly = x1 - x0, y1 - y0
        ln = math.hypot(lx, ly) or 1.0
        best = math.inf
        pts = c["points"]
        for i in range(len(pts) - 1):
            d, _ = _seg_distance(x, y, pts[i], pts[i + 1])
            sx, sy = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
            sn = math.hypot(sx, sy)
            if sn > 1:
                d += 0 if abs(lx * sx + ly * sy) / (ln * sn) > 0.7 else 400.0
            best = min(best, d)
        return best

    for lb in labels:
        if lb.get("vertical") and circles:
            best = min(circles, key=lambda c: to_circle(lb, c))
            if to_circle(lb, best) <= LABEL_REACH_MM:
                best.setdefault("labels", []).append(lb)
                continue
        if not chains:
            continue
        best = min(chains, key=lambda c: to_chain(lb, c))
        if to_chain(lb, best) <= LABEL_REACH_MM:
            best["labels"].append(lb)

    def facts(items: list[dict[str, Any]], layer: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for lb in items:
            for key in ("dn", "service", "service_name", "colour", "level_mm", "level_kind", "absolute", "fall",
                        "vertical", "from_mm", "to_mm"):
                if key in lb and key not in out:
                    out[key] = lb[key]
        if "service" not in out:
            out.update(_service_of_layer(layer))
        if "dn" not in out and _dn_of_layer(layer):
            out["dn"], out["dn_source"] = _dn_of_layer(layer), "layer"
        out["label"] = " · ".join(lb["text"] for lb in items) or None
        return out

    for c in chains:
        c["facts"] = facts(c["labels"], c["layer"])
    for c in circles:
        c["facts"] = facts(c.get("labels", []), c["layer"])

    # a line drawn without a label takes the size, service and level of a labelled line it joins
    for _ in range(3):
        for c in chains:
            if c["labels"] and "dn" in c["facts"] and "level_mm" in c["facts"]:
                continue
            for other in chains:
                if other is c or not other["labels"]:
                    continue
                ends = (c["points"][0], c["points"][-1])
                if any(_chain_distance(p[0], p[1], other) <= JOIN_MM for p in ends):
                    for key in ("dn", "service", "service_name", "colour", "level_mm", "level_kind", "absolute"):
                        if key not in c["facts"] and key in other["facts"]:
                            c["facts"][key] = other["facts"][key]
                            c["facts"].setdefault("inherited", []).append(key)
                    break

    pipes: list[dict[str, Any]] = []

    def cl_of(fx: dict[str, Any], od: float) -> tuple[float, str]:
        if "level_mm" not in fx:
            return DEFAULT_CL_MM, "assumed"
        level = float(fx["level_mm"])
        if fx.get("absolute") and base_mm is not None:
            level -= base_mm
        if fx.get("level_kind") == "BOP":
            level += od / 2
        elif fx.get("level_kind") == "TOP":
            level -= od / 2
        return level, "inherited" if "level_mm" in fx.get("inherited", []) else "label"

    for c in chains:
        fx = c["facts"]
        dn = int(fx.get("dn") or DEFAULT_DN)
        od = nominal_od(dn)
        size_source = fx.get("dn_source") or ("inherited" if "dn" in fx.get("inherited", []) else
                                              "label" if "dn" in fx else "assumed")
        pts = c["points"]
        if c["has_z"]:
            heights, level_source = [p[2] for p in pts], "geometry"
        else:
            cl, level_source = cl_of(fx, od)
            fall = float(fx.get("fall") or 0.0)
            heights, run = [], 0.0
            for i, p in enumerate(pts):
                if i:
                    run += math.hypot(p[0] - pts[i - 1][0], p[1] - pts[i - 1][1])
                heights.append(cl - fall * run)
        for i in range(len(pts) - 1):
            a = (pts[i][0], pts[i][1], heights[i])
            b = (pts[i + 1][0], pts[i + 1][1], heights[i + 1])
            if math.dist(a, b) < 10:
                continue
            pipes.append({"start": a, "end": b, "dn": dn, "od_mm": od, "size_source": size_source,
                          "level_source": level_source, "fall": fx.get("fall"),
                          "service": fx.get("service"), "service_name": fx.get("service_name"),
                          "colour": fx.get("colour"), "label": fx.get("label"), "layer": c["layer"], "cad": c["cad"]})

    # risers and drops: from the level of the line they sit on (or FROM) to the level written (TO)
    for c in circles:
        fx = c["facts"]
        if not fx.get("vertical") and "to_mm" not in fx:
            continue
        touching = [p for p in pipes if min(math.hypot(p[k][0] - c["x"], p[k][1] - c["y"]) for k in ("start", "end"))
                    <= c["r"] + JOIN_MM or _seg_distance(c["x"], c["y"], p["start"], p["end"])[0] <= c["r"] + JOIN_MM]
        dn = fx.get("dn") or (touching[0]["dn"] if touching else DEFAULT_DN)
        od = nominal_od(int(dn))
        z0 = fx.get("from_mm")
        if z0 is None and touching:
            q = touching[0]
            d, t = _seg_distance(c["x"], c["y"], q["start"], q["end"])
            z0 = q["start"][2] + t * (q["end"][2] - q["start"][2])
        z1 = fx.get("to_mm")
        if z0 is None or z1 is None:
            continue
        if fx.get("absolute") and base_mm is not None:            # EL / RL: absolute levels
            z1 -= base_mm
            if fx.get("from_mm") is not None:
                z0 -= base_mm
        service = fx if fx.get("service") else (touching[0] if touching else {})
        pipes.append({"start": (c["x"], c["y"], float(z0)), "end": (c["x"], c["y"], float(z1)), "dn": int(dn),
                      "od_mm": od, "size_source": "label" if fx.get("dn") else "inherited" if touching else "assumed",
                      "level_source": "label", "fall": None, "service": service.get("service"),
                      "service_name": service.get("service_name"), "colour": service.get("colour"),
                      "label": fx.get("label"), "layer": c["layer"], "cad": c["cad"], "vertical": fx.get("vertical")})

    if not pipes:
        notes.append("No pipes found: no lines on pipe layers (layer names with PIPE, CHW, DRAIN, SPRINKLER ...).")
    assumed = sum(1 for p in pipes if p["size_source"] == "assumed" or p["level_source"] == "assumed")
    if assumed:
        notes.append(f"{assumed} pipe run(s) have no size or level written beside them: DN{DEFAULT_DN} at CL "
                     f"+{DEFAULT_CL_MM / 1000:.3f} assumed (marked assumed).")
    return {"base_mm": base_mm, "level_note": level_note, "units_mm": f, "pipes": pipes, "notes": notes,
            "layers": dict(used), "labels": len(labels)}


# ---------------------------------------------------------------------------------------------------------------
# Model elements
# ---------------------------------------------------------------------------------------------------------------

def _frame(axis):
    ax = [v / (math.sqrt(sum(c * c for c in axis)) or 1.0) for v in axis]
    ref = (0.0, 0.0, 1.0) if abs(ax[2]) < 0.9 else (1.0, 0.0, 0.0)
    dot = sum(r * a for r, a in zip(ref, ax))
    u = [r - dot * a for r, a in zip(ref, ax)]
    n = math.sqrt(sum(c * c for c in u))
    u = [c / n for c in u]
    v = [ax[1] * u[2] - ax[2] * u[1], ax[2] * u[0] - ax[0] * u[2], ax[0] * u[1] - ax[1] * u[0]]
    return ax, u, v


def cylinder_mesh(a, b, radius: float, sides: int = 16) -> dict[str, Any]:
    axis = [b[i] - a[i] for i in range(3)]
    _, u, v = _frame(axis)
    verts = []
    for p in (a, b):
        for k in range(sides):
            t = 2 * math.pi * k / sides
            verts.append([round(p[i] + radius * (math.cos(t) * u[i] + math.sin(t) * v[i]), 1) for i in range(3)])
    faces = []
    for k in range(sides):
        j = (k + 1) % sides
        faces += [[k, j, sides + j], [k, sides + j, sides + k]]
    for k in range(1, sides - 1):                       # end caps
        faces += [[0, k + 1, k], [sides, sides + k, sides + k + 1]]
    return {"vertices": verts, "faces": faces}


def ball_mesh(c, radius: float, n: int = 8) -> dict[str, Any]:
    verts, faces = [], []
    for i in range(n + 1):
        phi = math.pi * i / n
        for j in range(2 * n):
            th = math.pi * j / n
            verts.append([round(c[0] + radius * math.sin(phi) * math.cos(th), 1),
                          round(c[1] + radius * math.sin(phi) * math.sin(th), 1), round(c[2] + radius * math.cos(phi), 1)])
    for i in range(n):
        for j in range(2 * n):
            a, b = i * 2 * n + j, i * 2 * n + (j + 1) % (2 * n)
            c2, d = a + 2 * n, b + 2 * n
            faces += [[a, c2, b], [b, c2, d]]
    return {"vertices": verts, "faces": faces}


def _fittings(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Elbows and tees where runs meet (end to end at an angle, or an end on another run's side)."""
    out, seen = [], set()
    for i, p in enumerate(runs):
        for end in ("start", "end"):
            point = p[end]
            meeting = []
            for j, q in enumerate(runs):
                if j == i:
                    continue
                d_end = min(math.dist(point, q["start"]), math.dist(point, q["end"]))
                if d_end <= JOIN_MM:
                    meeting.append((j, "end"))
                    continue
                d, t = _seg_distance(point[0], point[1], q["start"], q["end"])
                z = q["start"][2] + t * (q["end"][2] - q["start"][2])
                if d <= JOIN_MM and 0.02 < t < 0.98 and abs(z - point[2]) <= max(q["od_mm"], p["od_mm"]):
                    meeting.append((j, "side"))
            if not meeting:
                continue
            key = tuple(sorted({i, *[j for j, _ in meeting]})) + (round(point[0] / 50), round(point[1] / 50))
            if key in seen:
                continue
            seen.add(key)
            ids = sorted({i, *[j for j, _ in meeting]})
            if any(kind == "side" for _, kind in meeting) or len(ids) >= 3:
                kind = "tee"
            else:
                q = runs[meeting[0][0]]
                u = [p["end"][k] - p["start"][k] for k in range(3)]
                w = [q["end"][k] - q["start"][k] for k in range(3)]
                cos = abs(sum(a * b for a, b in zip(u, w))) / ((math.sqrt(sum(a * a for a in u)) * math.sqrt(sum(b * b for b in w))) or 1)
                if cos > 0.97:
                    continue                                   # a straight join: no fitting
                kind = "elbow"
            out.append({"kind": kind, "point": point, "runs": ids,
                        "od_mm": max(runs[k]["od_mm"] for k in ids)})
    return out


def pipe_elements(sheet: dict[str, Any], storey: dict[str, Any], *, model_id: str, title: str) -> list[dict[str, Any]]:
    """The sheet's pipes (and the elbows and tees where they meet) as building model elements on the storey."""
    base = float(storey.get("base_elevation_mm") or 0.0)
    runs = sheet.get("pipes") or []
    elements = []
    ids = []
    for k, p in enumerate(runs):
        a = [p["start"][0], -p["start"][1], p["start"][2] + base]
        b = [p["end"][0], -p["end"][1], p["end"][2] + base]
        length = math.dist(a, b)
        horizontal = math.hypot(b[0] - a[0], b[1] - a[1])
        rise = b[2] - a[2]
        orientation = "vertical" if horizontal < 0.2 * length else "falling" if abs(rise) > 0.002 * horizontal else "horizontal"
        name = p.get("service_name") or "pipe"
        nominal = f"DN{p['dn']}"
        eid = f"{model_id}:pipe:{k}"
        ids.append(eid)
        assumed = p["size_source"] == "assumed" or p["level_source"] == "assumed"
        basis = (f"centre line {p['start'][2] / 1000:+.3f} to {p['end'][2] / 1000:+.3f} m above the floor "
                 f"({'drawn in 3D' if p['level_source'] == 'geometry' else 'from the label' if p['level_source'] == 'label' else p['level_source']})")
        elements.append({
            "element_id": eid,
            "element_type": "pipe",
            "component": f"{name} pipe {nominal}" if name != "pipe" else f"pipe {nominal}",
            "name": f"{nominal} {p.get('service') or ''}".strip(),
            "storey": {k2: storey.get(k2) for k2 in ("placement_id", "base_level_key", "base_elevation_mm", "drawing_id",
                                                     "drawing_title") if k2 in storey},
            "drawing_title": title,
            "mesh": cylinder_mesh(a, b, p["od_mm"] / 2),
            "lod": {"category": "pipe", "minimum_lod": 300},
            "dimensions_mm": {"length": round(length, 1), "thickness": round(p["od_mm"], 1),
                              "height": round(abs(rise), 1) if orientation == "vertical" else round(p["od_mm"], 1),
                              "volume": 0.0},
            "color": p.get("colour") or "#64748b",
            "detected_by": "cad",
            "reviewed_by": "DXF services drawing",
            "height_status": "assumed_typical" if assumed else "drawing_derived",
            "cad": {**(p.get("cad") or {}), "material": "steel pipe (assumed)", "material_basis": "typical for the service"},
            "source_note": p.get("label"),
            "provenance": {"source": "services drawing (DXF)", "file": title, "layer": p.get("layer"), "basis": basis,
                           "size_source": p["size_source"], "level_source": p["level_source"]},
            "pipe": {"start_mm": [round(v, 1) for v in a], "end_mm": [round(v, 1) for v in b],
                     "diameter_mm": round(p["od_mm"], 1), "nominal": nominal, "service": p.get("service"),
                     "service_name": p.get("service_name"), "orientation": orientation,
                     "slope_pct": round(-rise / horizontal * 100, 2) if orientation == "falling" else None,
                     "length_mm": round(length, 1), "label": p.get("label"), "size_source": p["size_source"],
                     "level_source": p["level_source"]},
        })
    for n, fit in enumerate(_fittings(runs)):
        point = [fit["point"][0], -fit["point"][1], fit["point"][2] + base]
        elements.append({
            "element_id": f"{model_id}:pipe-fitting:{n}",
            "element_type": "pipe fitting",
            "component": fit["kind"],
            "name": f"{fit['kind'].capitalize()} DN{max(runs[k]['dn'] for k in fit['runs'])}",
            "storey": elements[fit["runs"][0]]["storey"],
            "drawing_title": title,
            "mesh": ball_mesh(point, fit["od_mm"] / 2 * 1.12),
            "lod": {"category": "pipe", "minimum_lod": 400},
            "dimensions_mm": {"length": round(fit["od_mm"] * 1.12, 1), "thickness": round(fit["od_mm"] * 1.12, 1),
                              "height": round(fit["od_mm"] * 1.12, 1), "volume": 0.0},
            "color": runs[fit["runs"][0]].get("colour") or "#64748b",
            "detected_by": "cad",
            "reviewed_by": "DXF services drawing",
            "height_status": "drawing_derived",
            "provenance": {"source": "services drawing (DXF)", "file": title,
                           "basis": "inferred where the drawn pipe runs meet"},
            "pipe": {"kind": fit["kind"], "point_mm": [round(v, 1) for v in point], "pipes": [ids[k] for k in fit["runs"]],
                     "diameter_mm": round(fit["od_mm"], 1), "inferred": True},
        })
    return elements
