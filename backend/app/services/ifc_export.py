"""
IFC export of the building model (Phase 11: BIM export and delivery).

Writes the model the viewer shows, at a chosen LOD, as an IFC file (STEP physical file) that BIM software opens:
Revit (File > Open > IFC, or Insert > Link IFC), Archicad, Tekla, Navisworks, Solibri, BIMcollab and any IFC viewer.

* IFC4 (Reference View) by default; IFC2X3 (Coordination View 2.0) for older software. The same entities are
  written in both, with each schema's own attributes.
* Spatial structure: project > site > building > one storey per level (with its elevation), rooms as spaces.
* Every element in its IFC class (IfcWall, IfcColumn, IfcSlab, IfcDoor, IfcWindow, IfcStairFlight, IfcRailing,
  IfcFurniture, IfcPump, IfcElectricDistributionBoard ...), placed on its storey. Prisms (walls, columns, slabs,
  rooms: one outline raised to a height) are written as extrusions, which Revit turns into real solids; other
  shapes (stairs, furniture) as faceted solids.
* GlobalIds are made from the project and element ids, so a re-export keeps every element's identity (a model
  linked in Revit or a BCF issue still finds its element after the model is exported again).
* Property sets: the IFC common sets (IsExternal, Reference, FireRating ...), base quantities (length, width,
  height, area, volume) and "Innoclique_Source": the drawing, CAD layer, entity and handle each element was read
  from, how its height was found and its LOD. Doors and windows carry their schedule rows ("Innoclique_Schedule").

Coordinates: the model is in millimetres with X east, Y plan-down (= -north), Z up; IFC is right-handed (Y north),
so Y changes sign here, and the length unit of the file is the millimetre.
"""

from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

import numpy as np

SCHEMAS = ("IFC4", "IFC2X3")
LODS = (100, 200, 300, 400, 500)
WALL_LIKE = {"wall", "door", "window", "opening"}
DEFAULT_SLAB_MM = 200.0          # a slab's thickness when the drawings do not give it (the viewer draws a plate)
DEFAULT_STOREY_MM = 3000.0
APP_NAME = "Innoclique"
APP_VERSION = "11.0"
NAMESPACE = uuid.UUID("6f1c2d0e-7a4b-4f7e-9a51-2b8e0c4d9f11")

# ---------------------------------------------------------------------------------------------------------------
# STEP values
# ---------------------------------------------------------------------------------------------------------------

_GUID64 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_$"


def ifc_guid(value: uuid.UUID) -> str:
    """The 22-character IFC GlobalId of a UUID (128 bits in IFC's own base 64)."""
    n = value.int
    digits = []
    for _ in range(22):
        digits.append(_GUID64[n % 64])
        n //= 64
    return "".join(reversed(digits))


def stable_guid(*parts: str) -> str:
    return ifc_guid(uuid.uuid5(NAMESPACE, "|".join(str(p) for p in parts)))


def _s(text: Any, limit: int | None = None) -> str:
    """A STEP string: quotes doubled, backslashes doubled, anything outside printable ASCII as \\X2\\hhhh\\X0\\."""
    if text is None:
        return "$"
    text = str(text)
    if limit is not None and len(text) > limit:
        text = text[:limit - 1] + "…"
    out = []
    for ch in text:
        code = ord(ch)
        if ch == "'":
            out.append("''")
        elif ch == "\\":
            out.append("\\\\")
        elif 32 <= code < 127:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append("\\X2\\%04X\\X0\\" % code)
        else:
            out.append("\\X4\\%08X\\X0\\" % code)
    return "'" + "".join(out) + "'"


def _r(value: float, digits: int = 3) -> str:
    """A STEP real (always with a decimal point)."""
    value = float(value)
    if not math.isfinite(value):
        value = 0.0
    value = round(value, digits)
    if value == 0:
        return "0."
    text = repr(value)
    if "e" in text or "E" in text:
        mantissa, exponent = text.lower().split("e")
        if "." not in mantissa:
            mantissa += "."
        return f"{mantissa}E{exponent}"
    return text if "." in text else text + "."


def _refs(items: Iterable[str]) -> str:
    return "(" + ",".join(items) + ")"


def _enum(name: str | None) -> str:
    return f".{name}." if name else "$"


def _bool(value: bool | None) -> str:
    return "$" if value is None else (".T." if value else ".F.")


class Step:
    """The DATA section, one entity per line, numbered as they are added."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, entity: str, *args: str) -> str:
        self.lines.append(f"#{len(self.lines) + 1}={entity}({','.join(args)});")
        return f"#{len(self.lines)}"


# ---------------------------------------------------------------------------------------------------------------
# What each element becomes
# ---------------------------------------------------------------------------------------------------------------

# (IFC4 class, IFC4 predefined type, IFC2X3 class, IFC2X3 predefined type) for plant and fixtures, by component name
EQUIPMENT: list[tuple[str, str, str, str, str | None]] = [
    (r"switchgear|switchboard", "IfcElectricDistributionBoard", "SWITCHBOARD", "IfcBuildingElementProxy", None),
    (r"panel|distribution board|\bmcc\b", "IfcElectricDistributionBoard", "DISTRIBUTIONBOARD",
     "IfcBuildingElementProxy", None),
    (r"pump", "IfcPump", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"chiller", "IfcChiller", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"cooling tower", "IfcCoolingTower", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"transformer", "IfcTransformer", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"air handling|\bahu\b", "IfcUnitaryEquipment", "AIRHANDLER", "IfcBuildingElementProxy", None),
    (r"tank", "IfcTank", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"hose reel", "IfcFireSuppressionTerminal", "HOSEREEL", "IfcBuildingElementProxy", None),
    (r"\bwc\b|toilet", "IfcSanitaryTerminal", "WCSEAT", "IfcFlowTerminal", None),
    (r"wash ?basin|lavatory", "IfcSanitaryTerminal", "WASHHANDBASIN", "IfcFlowTerminal", None),
    (r"sink", "IfcSanitaryTerminal", "SINK", "IfcFlowTerminal", None),
    (r"display|screen|monitor", "IfcAudioVisualAppliance", "DISPLAY", "IfcBuildingElementProxy", None),
    (r"generator", "IfcElectricGenerator", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"\bups\b|battery", "IfcElectricFlowStorageDevice", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"fan coil", "IfcUnitaryEquipment", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"\bfan\b", "IfcFan", "NOTDEFINED", "IfcBuildingElementProxy", None),
    (r"boiler", "IfcBoiler", "NOTDEFINED", "IfcBuildingElementProxy", None),
]
FURNITURE: list[tuple[str, str]] = [
    (r"chair|seat|stool", "CHAIR"), (r"desk|workstation", "DESK"), (r"table", "TABLE"), (r"bed\b", "BED"),
    (r"cabinet|wardrobe|locker|drawer", "FILECABINET"), (r"shel(f|ves)|rack", "SHELF"), (r"sofa|couch", "SOFA"),
]

# Colours (sRGB 0-1) and transparency by material group
PALETTE: dict[str, tuple[tuple[float, float, float], float | None]] = {
    "wall": ((0.84, 0.83, 0.82), None), "partition": ((0.91, 0.90, 0.89), None),
    "concrete": ((0.66, 0.64, 0.62), None), "slab": ((0.80, 0.84, 0.88), None), "roof": ((0.55, 0.58, 0.62), None),
    "door": ((0.71, 0.33, 0.04), None), "glass": ((0.49, 0.83, 0.99), 0.6), "stair": ((0.84, 0.83, 0.82), None),
    "steel": ((0.28, 0.33, 0.41), None), "equipment": ((0.39, 0.45, 0.55), None), "furniture": ((0.63, 0.38, 0.03), None),
    "space": ((0.22, 0.74, 0.97), 0.85), "massing": ((0.49, 0.83, 0.99), 0.8), "other": ((0.70, 0.70, 0.70), None),
}


def level_text(key: str | None, elevation: float | None) -> str:
    """'SSL@-7600mm' -> 'SSL -7.600'."""
    m = re.match(r"^([A-Z]+)@([+-]?\d+(?:\.\d+)?)mm$", key or "")
    if m:
        value = float(m.group(2))
        return f"{m.group(1)} {'+' if value >= 0 else ''}{value / 1000:.3f}"
    if elevation is not None:
        return f"{'+' if elevation >= 0 else ''}{elevation / 1000:.3f}"
    return key or "Level"


def min_lod(element: dict[str, Any]) -> int:
    """The LOD an element first shows at, as in the viewer (walls, doors and windows show from LOD 200 as walls)."""
    own = int((element.get("lod") or {}).get("minimum_lod") or 300)
    return min(200, own) if element.get("element_type") in WALL_LIKE else own


def max_lod(element: dict[str, Any]) -> int:
    return int((element.get("lod") or {}).get("maximum_lod") or 500)


def element_name(element: dict[str, Any]) -> str:
    kind = str(element.get("element_type") or "element")
    component = str(element.get("component") or kind)
    opening = element.get("opening") or {}
    if element.get("name"):
        return str(element["name"]).split(":")[0]
    if opening.get("tag"):
        return f"{kind.capitalize()} {opening['tag']}"
    return component[:1].upper() + component[1:]


def ifc_class(element: dict[str, Any], schema: str) -> tuple[str, str | None]:
    """The IFC class and predefined type for an element."""
    kind = str(element.get("element_type") or "")
    component = str(element.get("component") or kind).lower()
    four = schema == "IFC4"
    if kind == "wall" or kind == "partition wall":
        return "IfcWall", ("PARTITIONING" if "partition" in component else "STANDARD") if four else None
    if kind == "parapet":
        return "IfcWall", "PARAPET" if four else None
    if kind == "column":
        return "IfcColumn", "COLUMN" if four else None
    if kind == "beam":
        return "IfcBeam", "BEAM" if four else None
    if kind == "door":
        return "IfcDoor", "DOOR" if four else None
    if kind == "window":
        return "IfcWindow", "WINDOW" if four else None
    if kind == "stair":
        if "landing" in component:
            return "IfcSlab", "LANDING"
        return "IfcStairFlight", "STRAIGHT" if four else None
    if kind == "railing":
        return "IfcRailing", "HANDRAIL" if "hand" in component else "GUARDRAIL"
    if kind in ("roof", "roof seam", "ridge"):
        return "IfcSlab", "ROOF"
    if kind in ("ceiling",):
        return "IfcCovering", "CEILING"
    if kind in ("curtain wall",):
        return ("IfcCurtainWall", "NOTDEFINED") if four else ("IfcCurtainWall", None)
    if kind == "footing":
        return "IfcFooting", "PAD_FOOTING"
    if kind == "pile":
        return "IfcPile", "NOTDEFINED"
    if kind == "slab":
        return "IfcSlab", "FLOOR"
    if kind in ("terrain", "vegetation"):           # the ground and the plants a scan of the site holds
        return ("IfcGeographicElement", "TERRAIN" if kind == "terrain" else "USERDEFINED") if four \
            else ("IfcBuildingElementProxy", None)
    if kind == "pipe":
        return ("IfcPipeSegment", "RIGIDSEGMENT") if four else ("IfcFlowSegment", None)
    if kind == "pipe fitting":
        return ("IfcPipeFitting", "BEND" if "elbow" in component else "JUNCTION") if four else ("IfcFlowFitting", None)
    if kind == "lift car":
        return "IfcTransportElement", "ELEVATOR"
    if kind in ("furniture", "fixture", "equipment"):
        for pattern, c4, p4, c2, p2 in EQUIPMENT:
            if re.search(pattern, component):
                return (c4, p4) if four else (c2, p2)
        if kind == "furniture" and component not in ("equipment", "furniture") or component == "furniture":
            for pattern, predefined in FURNITURE:
                if re.search(pattern, component):
                    return ("IfcFurniture", predefined) if four else ("IfcFurnishingElement", None)
            if component in ("furniture", "prayer rug", "painting", "bedside table") or kind == "furniture":
                if not re.search(r"equipment|rack|console|cabinet", component):
                    return ("IfcFurniture", "NOTDEFINED") if four else ("IfcFurnishingElement", None)
        return "IfcBuildingElementProxy", "NOTDEFINED" if four else None
    return "IfcBuildingElementProxy", "NOTDEFINED" if four else None


def material_of(element: dict[str, Any], ifc: str) -> tuple[str, str]:
    """(material name, palette group)."""
    cad = element.get("cad") or {}
    kind = str(element.get("element_type") or "")
    component = str(element.get("component") or "").lower()
    named = cad.get("material")
    if ifc == "IfcWindow":
        return named or "Glazing", "glass"
    if ifc == "IfcDoor":
        schedule = (element.get("opening") or {}).get("schedule") or {}
        return named or schedule.get("Leaf Material") or "Door", "door"
    if ifc in ("IfcRailing",):
        return named or "Steel", "steel"
    if kind == "column" or (named and "concrete" in named.lower()):
        return named or "Concrete", "concrete"
    if kind in ("wall", "parapet"):
        return named or ("Partition" if "partition" in component else "Masonry"), \
            "partition" if "partition" in component else "wall"
    if kind == "stair":
        return named or "Concrete", "stair"
    if ifc in ("IfcFurniture", "IfcFurnishingElement"):
        return named or "Furniture", "furniture"
    if kind in ("furniture", "fixture", "equipment", "lift car", "lift shaft"):
        return named or "Equipment", "equipment"
    if kind in ("roof", "roof seam", "ridge"):
        return named or "Roof", "roof"
    return named or "Generic", "other"


# ---------------------------------------------------------------------------------------------------------------
# Geometry helpers (in IFC coordinates: x east, y north, z up, millimetres)
# ---------------------------------------------------------------------------------------------------------------

def _ifc(v: list[float]) -> tuple[float, float, float]:
    return float(v[0]), -float(v[1]), float(v[2])


def _area2(points: list[tuple[float, float]]) -> float:
    return sum(points[i][0] * points[(i + 1) % len(points)][1] - points[(i + 1) % len(points)][0] * points[i][1]
               for i in range(len(points))) / 2.0


def prism_outline(vertices: list[list[float]], faces: list[list[int]]) -> tuple[list[tuple[float, float]], float, float] | None:
    """When a mesh is one outline raised straight up (a box, an L-shaped wall), that outline (model frame) and its
    bottom and top heights; otherwise None."""
    if len(vertices) < 6:
        return None
    zs = sorted({round(float(v[2]), 2) for v in vertices})
    if len(zs) != 2 or zs[1] - zs[0] < 1:
        return None
    z0, z1 = zs
    bottom = {i for i, v in enumerate(vertices) if abs(float(v[2]) - z0) < 0.01}
    top = {i for i, v in enumerate(vertices) if abs(float(v[2]) - z1) < 0.01}
    key = lambda i: (round(float(vertices[i][0]), 1), round(float(vertices[i][1]), 1))
    if len(bottom) != len(top) or sorted(key(i) for i in bottom) != sorted(key(i) for i in top):
        return None
    edges: dict[tuple[int, int], int] = {}
    for face in faces:
        if len(face) >= 3 and all(i in bottom for i in face):
            for a, b in zip(face, list(face[1:]) + [face[0]]):
                edge = (min(a, b), max(a, b))
                edges[edge] = edges.get(edge, 0) + 1
    boundary = [e for e, count in edges.items() if count == 1]
    if not boundary:
        return None
    links: dict[int, list[int]] = {}
    for a, b in boundary:
        links.setdefault(a, []).append(b)
        links.setdefault(b, []).append(a)
    if any(len(v) != 2 for v in links.values()) or len(links) != len(bottom):
        return None
    start = next(iter(links))
    loop, previous, current = [start], None, start
    while True:
        a, b = links[current]
        nxt = b if a == previous else a
        if nxt == start:
            break
        loop.append(nxt)
        previous, current = current, nxt
        if len(loop) > len(links):
            return None
    if len(loop) != len(links):
        return None
    outline = [(float(vertices[i][0]), float(vertices[i][1])) for i in loop]
    # drop points on a straight line
    cleaned = []
    for i, p in enumerate(outline):
        a, c = outline[i - 1], outline[(i + 1) % len(outline)]
        if abs((p[0] - a[0]) * (c[1] - p[1]) - (p[1] - a[1]) * (c[0] - p[0])) > 1e-3 * max(1.0, math.dist(a, c)):
            cleaned.append(p)
    if len(cleaned) < 3:
        return None
    return cleaned, z0, z1


def mesh_volume_m3(vertices: list[list[float]], faces: list[list[int]]) -> float:
    total = 0.0
    for face in faces:
        if len(face) < 3:
            continue
        a = vertices[face[0]]
        for i in range(1, len(face) - 1):
            b, c = vertices[face[i]], vertices[face[i + 1]]
            total += (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
                      + a[2] * (b[0] * c[1] - b[1] * c[0]))
    return abs(total) / 6.0 / 1e9


# ---------------------------------------------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------------------------------------------

class IfcWriter:
    def __init__(self, schema: str, project_id: str) -> None:
        if schema not in SCHEMAS:
            raise ValueError(f"Unknown IFC schema {schema!r}: use IFC4 or IFC2X3.")
        self.schema = schema
        self.four = schema == "IFC4"
        self.project_id = project_id
        self.step = Step()
        self.add = self.step.add
        self._styles: dict[str, str] = {}
        self._materials: dict[str, tuple[str, list[str]]] = {}
        self._guids: set[str] = set()
        self.counts: dict[str, int] = {}

    # -- basics ------------------------------------------------------------------------------------------------
    def guid(self, *parts: str) -> str:
        value = stable_guid(self.project_id, *parts)
        n = 0
        while value in self._guids:                 # the same id twice in a model: keep both, distinct
            n += 1
            value = stable_guid(self.project_id, *parts, str(n))
        self._guids.add(value)
        return _s(value)

    def point(self, *coords: float) -> str:
        return self.add("IFCCARTESIANPOINT", _refs(_r(c) for c in coords))

    def direction(self, *ratios: float) -> str:
        return self.add("IFCDIRECTION", _refs(_r(c, 6) for c in ratios))

    def placement3d(self, origin: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> str:
        if origin == (0.0, 0.0, 0.0):
            return self.add("IFCAXIS2PLACEMENT3D", self.origin, "$", "$")
        return self.add("IFCAXIS2PLACEMENT3D", self.point(*origin), "$", "$")

    def local_placement(self, parent: str | None, origin: tuple[float, float, float]) -> str:
        return self.add("IFCLOCALPLACEMENT", parent or "$", self.placement3d(origin))

    def header_entities(self, project_name: str, author: str, organisation: str) -> None:
        self.origin = self.add("IFCCARTESIANPOINT", "(0.,0.,0.)")
        self.origin2d = self.add("IFCCARTESIANPOINT", "(0.,0.)")
        self.z_axis = self.add("IFCDIRECTION", "(0.,0.,1.)")
        self.x_axis = self.add("IFCDIRECTION", "(1.,0.,0.)")
        person = self.add("IFCPERSON", "$", _s(author), "$", "$", "$", "$", "$", "$")
        org = self.add("IFCORGANIZATION", "$", _s(organisation), "$", "$", "$")
        user = self.add("IFCPERSONANDORGANIZATION", person, org, "$")
        app_org = self.add("IFCORGANIZATION", "$", _s(APP_NAME), "$", "$", "$")
        app = self.add("IFCAPPLICATION", app_org, _s(APP_VERSION), _s(f"{APP_NAME} BIM generator"), _s(APP_NAME))
        stamp = str(int(datetime.now(timezone.utc).timestamp()))
        self.history = self.add("IFCOWNERHISTORY", user, app, "$", ".ADDED.", stamp, user, app, stamp)
        world = self.add("IFCAXIS2PLACEMENT3D", self.origin, self.z_axis, self.x_axis)
        north = self.add("IFCDIRECTION", "(0.,1.)")
        self.context = self.add("IFCGEOMETRICREPRESENTATIONCONTEXT", "$", "'Model'", "3", "1.E-05", world, north)
        self.body = self.add("IFCGEOMETRICREPRESENTATIONSUBCONTEXT", "'Body'", "'Model'", "*", "*", "*", "*",
                             self.context, "$", ".MODEL_VIEW.", "$")
        units = [
            self.add("IFCSIUNIT", "*", ".LENGTHUNIT.", ".MILLI.", ".METRE."),
            self.add("IFCSIUNIT", "*", ".AREAUNIT.", "$", ".SQUARE_METRE."),
            self.add("IFCSIUNIT", "*", ".VOLUMEUNIT.", "$", ".CUBIC_METRE."),
            self.add("IFCSIUNIT", "*", ".PLANEANGLEUNIT.", "$", ".RADIAN."),
        ]
        unit_assignment = self.add("IFCUNITASSIGNMENT", _refs(units))
        self.project = self.add("IFCPROJECT", self.guid("project"), self.history, _s(project_name, 255), "$", "$",
                                _s(project_name, 255), "$", _refs([self.context]), unit_assignment)

    # -- styles and materials ----------------------------------------------------------------------------------
    def style(self, group: str, colour: tuple[float, float, float] | None = None,
              transparency: float | None = None) -> str:
        if colour is None:
            colour, transparency = PALETTE.get(group, PALETTE["other"])
        key = f"{group}|{colour}|{transparency}"
        if key not in self._styles:
            rgb = self.add("IFCCOLOURRGB", _s(group), *(_r(c, 4) for c in colour))
            rendering = self.add("IFCSURFACESTYLERENDERING", rgb, _r(transparency, 3) if transparency else "$",
                                 "$", "$", "$", "$", "$", "$", ".NOTDEFINED.")
            self._styles[key] = self.add("IFCSURFACESTYLE", _s(group), ".BOTH.", _refs([rendering]))
        return self._styles[key]

    def paint(self, item: str, style: str) -> None:
        if self.four:
            self.add("IFCSTYLEDITEM", item, _refs([style]), "$")
        else:
            assignment = self.add("IFCPRESENTATIONSTYLEASSIGNMENT", _refs([style]))
            self.add("IFCSTYLEDITEM", item, _refs([assignment]), "$")

    def assign_material(self, name: str, product: str) -> None:
        if name not in self._materials:
            entity = (self.add("IFCMATERIAL", _s(name, 255), "$", "$") if self.four
                      else self.add("IFCMATERIAL", _s(name, 255)))
            self._materials[name] = (entity, [])
        self._materials[name][1].append(product)

    def finish_materials(self) -> None:
        for name, (entity, products) in self._materials.items():
            for i in range(0, len(products), 2000):
                self.add("IFCRELASSOCIATESMATERIAL", self.guid("material", name, str(i)), self.history, "$", "$",
                         _refs(products[i:i + 2000]), entity)

    # -- solids ------------------------------------------------------------------------------------------------
    def extrusion(self, outline: list[tuple[float, float]], depth: float, z: float, style: str) -> str:
        """An outline (IFC x, y relative to the element origin) raised from height z by depth."""
        points = list(outline)
        if _area2(points) < 0:
            points.reverse()
        polyline = self._polyline(points)
        profile = self.add("IFCARBITRARYCLOSEDPROFILEDEF", ".AREA.", "$", polyline)
        position = self.placement3d((0.0, 0.0, z))
        solid = self.add("IFCEXTRUDEDAREASOLID", profile, position, self.z_axis, _r(max(depth, 1.0)))
        self.paint(solid, style)
        return solid

    def round_bar(self, radius: float, length: float, style: str) -> str:
        """A circle of the radius, centred on the element origin, run along the element's own z axis."""
        position = self.add("IFCAXIS2PLACEMENT2D", self.add("IFCCARTESIANPOINT", "(0.,0.)"), "$")
        profile = self.add("IFCCIRCLEPROFILEDEF", ".AREA.", "$", position, _r(max(radius, 1.0)))
        solid = self.add("IFCEXTRUDEDAREASOLID", profile, self.placement3d(), self.z_axis, _r(max(length, 1.0)))
        self.paint(solid, style)
        return solid

    def oriented_placement(self, parent: str, origin: tuple[float, float, float],
                           axis: tuple[float, float, float]) -> str:
        """A local placement at origin whose z axis runs along ``axis``."""
        ax = np.asarray(axis, float)
        ax = ax / (np.linalg.norm(ax) or 1.0)
        ref = np.array([0.0, 0.0, 1.0]) if abs(ax[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
        ref = ref - (ref @ ax) * ax
        ref /= np.linalg.norm(ref)
        placement = self.add("IFCAXIS2PLACEMENT3D", self.point(*origin), self.direction(*ax), self.direction(*ref))
        return self.add("IFCLOCALPLACEMENT", parent, placement)

    def _polyline(self, points: list[tuple[float, float]]) -> str:
        refs = [self.add("IFCCARTESIANPOINT", f"({_r(x)},{_r(y)})") for x, y in points]
        return self.add("IFCPOLYLINE", _refs(refs + [refs[0]]))

    def rectangle(self, cx: float, cy: float, dx: float, dy: float, depth: float, z: float, style: str) -> str:
        position = self.add("IFCAXIS2PLACEMENT2D", self.add("IFCCARTESIANPOINT", f"({_r(cx)},{_r(cy)})"), "$")
        profile = self.add("IFCRECTANGLEPROFILEDEF", ".AREA.", "$", position, _r(max(dx, 1.0)), _r(max(dy, 1.0)))
        solid = self.add("IFCEXTRUDEDAREASOLID", profile, self.placement3d((0.0, 0.0, z)), self.z_axis,
                         _r(max(depth, 1.0)))
        self.paint(solid, style)
        return solid

    def brep(self, vertices: list[tuple[float, float, float]], faces: list[list[int]], style: str) -> str:
        """A faceted solid. Vertices are already in IFC coordinates relative to the element origin; the model's
        Y flip mirrors the mesh, so each face's vertex order is reversed to keep it facing out."""
        used = sorted({i for face in faces for i in face if 0 <= i < len(vertices)})
        refs = {i: self.add("IFCCARTESIANPOINT", _refs(_r(c) for c in vertices[i])) for i in used}
        ifc_faces = []
        for face in faces:
            if len(face) < 3 or len(set(face)) < 3 or any(i not in refs for i in face):
                continue
            loop = self.add("IFCPOLYLOOP", _refs(refs[i] for i in reversed(face)))
            bound = self.add("IFCFACEOUTERBOUND", loop, ".T.")
            ifc_faces.append(self.add("IFCFACE", _refs([bound])))
        shell = self.add("IFCCLOSEDSHELL", _refs(ifc_faces))
        solid = self.add("IFCFACETEDBREP", shell)
        self.paint(solid, style)
        return solid

    def shape(self, items: list[str], kinds: set[str]) -> str:
        kind = kinds.pop() if len(kinds) == 1 else "SolidModel"
        representation = self.add("IFCSHAPEREPRESENTATION", self.body, "'Body'", _s(kind), _refs(items))
        return self.add("IFCPRODUCTDEFINITIONSHAPE", "$", "$", _refs([representation]))

    # -- properties --------------------------------------------------------------------------------------------
    def _value(self, value: Any) -> str | None:
        if value is None or value == "" or value == []:
            return None
        if isinstance(value, bool):
            return f"IFCBOOLEAN({_bool(value)})"
        if isinstance(value, int):
            return f"IFCINTEGER({value})"
        if isinstance(value, float):
            return f"IFCREAL({_r(value, 4)})"
        if isinstance(value, (list, tuple)):
            value = "; ".join(str(v) for v in value if v not in (None, ""))
        text = str(value)
        return f"IFCTEXT({_s(text, 2000)})" if len(text) > 255 else f"IFCLABEL({_s(text)})"

    def pset(self, owner_key: str, name: str, values: dict[str, Any], product: str) -> None:
        props = []
        for key, value in values.items():
            nominal = self._value(value)
            if nominal is None:
                continue
            props.append(self.add("IFCPROPERTYSINGLEVALUE", _s(key, 255), "$", nominal, "$"))
        if not props:
            return
        pset = self.add("IFCPROPERTYSET", self.guid(owner_key, "pset", name), self.history, _s(name), "$", _refs(props))
        self.add("IFCRELDEFINESBYPROPERTIES", self.guid(owner_key, "rel", name), self.history, "$", "$",
                 _refs([product]), pset)

    def quantities(self, owner_key: str, name: str, values: list[tuple[str, str, float]], product: str) -> None:
        """values: (kind: length|area|volume, name, value)."""
        items = []
        for kind, qname, value in values:
            if value is None or not math.isfinite(value) or value <= 0:
                continue
            entity = {"length": "IFCQUANTITYLENGTH", "area": "IFCQUANTITYAREA", "volume": "IFCQUANTITYVOLUME"}[kind]
            digits = 1 if kind == "length" else 4
            args = [_s(qname), "$", "$", _r(value, digits)] + (["$"] if self.four else [])
            items.append(self.add(entity, *args))
        if not items:
            return
        quantity = self.add("IFCELEMENTQUANTITY", self.guid(owner_key, "qto", name), self.history, _s(name), "$",
                            "$", _refs(items))
        self.add("IFCRELDEFINESBYPROPERTIES", self.guid(owner_key, "relq", name), self.history, "$", "$",
                 _refs([product]), quantity)

    # -- products ----------------------------------------------------------------------------------------------
    def product(self, cls: str, predefined: str | None, key: str, name: str, description: str | None,
                object_type: str | None, placement: str, shape: str | None, tag: str | None,
                extra: dict[str, Any] | None = None) -> str:
        """An element with its schema's attributes after Tag."""
        extra = extra or {}
        base = [self.guid(key), self.history, _s(name, 255), _s(description, 255) if description else "$",
                _s(object_type, 255) if object_type else "$", placement, shape or "$", _s(tag, 255) if tag else "$"]
        four = self.four
        if cls in ("IfcDoor", "IfcWindow"):
            base += [_r(extra.get("height")) if extra.get("height") else "$",
                     _r(extra.get("width")) if extra.get("width") else "$"]
            if four:
                base += [_enum(predefined or "NOTDEFINED"), ".NOTDEFINED.", "$"]
        elif cls == "IfcStairFlight":
            base += [str(int(extra["risers"])) if extra.get("risers") else "$",
                     str(int(extra["treads"])) if extra.get("treads") else "$",
                     _r(extra["rise"]) if extra.get("rise") else "$",
                     _r(extra["going"]) if extra.get("going") else "$"]
            if four:
                base.append(_enum(predefined or "NOTDEFINED"))
        elif cls == "IfcTransportElement":
            if four:
                base.append(_enum(predefined or "NOTDEFINED"))
            else:
                base += [_enum(predefined or "NOTDEFINED"), "$", "$"]
        elif cls == "IfcPile":
            base += [_enum(predefined or "NOTDEFINED"), "$"]
        elif cls in ("IfcSlab", "IfcRailing", "IfcCovering", "IfcFooting"):
            base.append(_enum(predefined or "NOTDEFINED"))
        elif cls == "IfcBuildingElementProxy":
            base.append(_enum(predefined) if four and predefined else "$")
        elif four and cls not in ("IfcFlowTerminal", "IfcFurnishingElement"):
            base.append(_enum(predefined or "NOTDEFINED"))
        self.counts[cls] = self.counts.get(cls, 0) + 1
        return self.add(cls.upper(), *base)

    def text(self, header: dict[str, str]) -> str:
        view = "ReferenceView_V1.2" if self.four else "CoordinationView_V2.0"
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        head = [
            "ISO-10303-21;",
            "HEADER;",
            f"FILE_DESCRIPTION(('ViewDefinition [{view}]'),'2;1');",
            f"FILE_NAME({_s(header['name'])},'{stamp}',({_s(header['author'])}),({_s(header['organisation'])}),"
            f"'{APP_NAME} IFC export {APP_VERSION}','{APP_NAME} {APP_VERSION}','');",
            f"FILE_SCHEMA(('{self.schema}'));",
            "ENDSEC;",
            "DATA;",
        ]
        return "\n".join(head + self.step.lines + ["ENDSEC;", "END-ISO-10303-21;", ""])


# ---------------------------------------------------------------------------------------------------------------
# The model to IFC
# ---------------------------------------------------------------------------------------------------------------

def _storey_list(model: dict[str, Any]) -> list[dict[str, Any]]:
    """Storeys by elevation: the model's storeys and any other level an element or slab stands on (e.g. the roof)."""
    levels: dict[str, dict[str, Any]] = {}
    for s in model.get("storeys") or []:
        key = s.get("base_level_key") or s.get("placement_id")
        levels[key] = {"key": key, "elevation": float(s.get("base_elevation_mm") or 0.0),
                       "height": float(s.get("storey_height_mm") or 0.0) or None,
                       "title": s.get("drawing_title"), "placement_id": s.get("placement_id")}
    for slab in model.get("slabs") or []:
        key = slab.get("level_key")
        if key and key not in levels:
            levels[key] = {"key": key, "elevation": float(slab.get("elevation_mm") or 0.0), "height": None,
                           "title": "Roof" if slab.get("role") == "roof" else None, "placement_id": None}
    for e in model.get("elements") or []:
        st = e.get("storey") or {}
        key = st.get("base_level_key")
        if key and key not in levels:
            levels[key] = {"key": key, "elevation": float(st.get("base_elevation_mm") or 0.0), "height": None,
                           "title": None, "placement_id": st.get("placement_id")}
    ordered = sorted(levels.values(), key=lambda s: s["elevation"])
    for i, s in enumerate(ordered):
        if not s["height"]:
            s["height"] = (ordered[i + 1]["elevation"] - s["elevation"]) if i + 1 < len(ordered) else DEFAULT_STOREY_MM
    return ordered


def _rooms_by_storey(model: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for room in model.get("rooms") or []:
        key = (room.get("storey") or {}).get("base_level_key")
        if room.get("bounds_mm") and key:
            out.setdefault(key, []).append(room)
    return out


def room_of(element: dict[str, Any], rooms: dict[str, list[dict[str, Any]]]) -> str | None:
    """The room an element stands in: the one named by its schedule or furniture record, else the room whose
    drawn bounds hold the element's centre on its storey."""
    furniture = element.get("furniture") or {}
    if furniture.get("room"):
        return str(furniture["room"])
    schedule = (element.get("opening") or {}).get("schedule") or {}
    if schedule.get("Room (schedule)"):
        return str(schedule["Room (schedule)"])
    vertices = (element.get("mesh") or {}).get("vertices") or []
    key = (element.get("storey") or {}).get("base_level_key")
    if not vertices or key not in rooms:
        return None
    xs, ys = [v[0] for v in vertices], [v[1] for v in vertices]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    best = None
    for room in rooms[key]:
        x0, y0, x1, y1 = room["bounds_mm"]
        if min(x0, x1) <= cx <= max(x0, x1) and min(y0, y1) <= cy <= max(y0, y1):
            area = abs(x1 - x0) * abs(y1 - y0)
            if best is None or area < best[0]:
                best = (area, room.get("name"))
    return best[1] if best else None


def select_elements(model: dict[str, Any], lod: int, *, furniture: bool = True) -> list[dict[str, Any]]:
    out = []
    for e in model.get("elements") or []:
        if not (min_lod(e) <= lod <= max_lod(e)):
            continue
        if not furniture and e.get("element_type") in ("furniture", "fixture", "equipment"):
            continue
        if not (e.get("mesh") or {}).get("vertices"):
            continue
        out.append(e)
    return out


def _source_props(e: dict[str, Any], lod: int) -> dict[str, Any]:
    cad = e.get("cad") or {}
    prov = e.get("provenance") or {}
    return {
        "ElementId": e.get("element_id"),
        "SourceDrawing": e.get("drawing_title") or prov.get("file"),
        "DetectedBy": e.get("detected_by"),
        "ReviewedBy": e.get("reviewed_by"),
        "CADLayer": cad.get("layer") or prov.get("layer"),
        "CADEntity": cad.get("entity"),
        "CADHandle": cad.get("handle"),
        "CADBlock": cad.get("block") or prov.get("block"),
        "MaterialBasis": cad.get("material_basis"),
        "HeightBasis": e.get("height_status"),
        "GeometryStatus": e.get("geometry_status"),
        "MinimumLOD": min_lod(e),
        "ExportedAtLOD": lod,
        "SourceNote": e.get("source_note"),
        "Limitations": e.get("limitations"),
    }


def _frame(vertices: list[list[float]]) -> tuple[tuple[float, float, float], list[tuple[float, float, float]]]:
    """The element origin (centre of its footprint at its lowest point, IFC coordinates) and the vertices
    relative to it."""
    pts = [_ifc(v) for v in vertices]
    xs, ys, zs = [p[0] for p in pts], [p[1] for p in pts], [p[2] for p in pts]
    origin = (round((min(xs) + max(xs)) / 2, 1), round((min(ys) + max(ys)) / 2, 1), round(min(zs), 1))
    return origin, [(p[0] - origin[0], p[1] - origin[1], p[2] - origin[2]) for p in pts]


def _opening_rect(vertices: list[list[float]], width: float | None):
    """The four plan corners of a door / window gap (model frame), its width direction and thickness direction."""
    bottom_z = min(v[2] for v in vertices)
    corners = []
    for v in vertices:
        if abs(v[2] - bottom_z) < 0.01 and (v[0], v[1]) not in corners:
            corners.append((v[0], v[1]))
    if len(corners) != 4:
        return None
    cx = sum(p[0] for p in corners) / 4
    cy = sum(p[1] for p in corners) / 4
    corners.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    e1 = (corners[1][0] - corners[0][0], corners[1][1] - corners[0][1])
    e2 = (corners[2][0] - corners[1][0], corners[2][1] - corners[1][1])
    l1, l2 = math.hypot(*e1), math.hypot(*e2)
    if l1 < 1 or l2 < 1:
        return None
    if width and abs(l2 - width) < abs(l1 - width) or (not width and l2 > l1):
        e1, e2, l1, l2 = e2, e1, l2, l1
    u = (e1[0] / l1, e1[1] / l1)
    v = (e2[0] / l2, e2[1] / l2)
    return (cx, cy), u, v, l1, l2


def _rect_outline(centre, u, v, length, thickness) -> list[tuple[float, float]]:
    cx, cy = centre
    hl, ht = length / 2, thickness / 2
    return [(cx + sx * hl * u[0] + sy * ht * v[0], cy + sx * hl * u[1] + sy * ht * v[1])
            for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


def export_ifc(model: dict[str, Any], *, project_name: str, project_id: str, lod: int = 400, schema: str = "IFC4",
               rooms: bool = True, furniture: bool = True, author: str = "", organisation: str = "",
               file_name: str = "model.ifc", pipes: list[dict[str, Any]] | None = None,
               fittings: list[dict[str, Any]] | None = None, pipe_source: str | None = None
               ) -> tuple[str, dict[str, Any]]:
    """The model as IFC text, and a summary (what was written, by IFC class). ``pipes`` and ``fittings``: pipe runs
    found in a scan (scan check result, drawing coordinates in mm), written as pipe segments and fittings."""
    lod = int(lod)
    if lod not in LODS:
        raise ValueError("LOD must be 100, 200, 300, 400 or 500.")
    schema = schema.upper().replace("IFC2x3", "IFC2X3")
    w = IfcWriter(schema, project_id)
    w.header_entities(project_name or "Project", author or APP_NAME, organisation or APP_NAME)

    site_lp = w.local_placement(None, (0.0, 0.0, 0.0))
    site = w.add("IFCSITE", w.guid("site"), w.history, "'Site'", "$", "$", site_lp, "$", "$", ".ELEMENT.",
                 "$", "$", "$", "$", "$")
    building_lp = w.local_placement(site_lp, (0.0, 0.0, 0.0))
    building = w.add("IFCBUILDING", w.guid("building"), w.history, _s(project_name or "Building", 255), "$", "$",
                     building_lp, "$", "$", ".ELEMENT.", "$", "$", "$")
    w.add("IFCRELAGGREGATES", w.guid("agg", "project"), w.history, "$", "$", w.project, _refs([site]))
    w.add("IFCRELAGGREGATES", w.guid("agg", "site"), w.history, "$", "$", site, _refs([building]))

    storeys = _storey_list(model)
    storey_entity: dict[str, tuple[str, str, float]] = {}
    for s in storeys:
        lp = w.local_placement(building_lp, (0.0, 0.0, s["elevation"]))
        name = level_text(s["key"], s["elevation"])
        entity = w.add("IFCBUILDINGSTOREY", w.guid("storey", s["key"]), w.history, _s(name), "$", "$", lp, "$",
                       _s(s["title"], 255) if s["title"] else "$", ".ELEMENT.", _r(s["elevation"]))
        storey_entity[s["key"]] = (entity, lp, s["elevation"])
    if storey_entity:
        w.add("IFCRELAGGREGATES", w.guid("agg", "building"), w.history, "$", "$", building,
              _refs(v[0] for v in storey_entity.values()))
    if not storeys:                                  # nothing to hold the elements: one ground storey
        lp = w.local_placement(building_lp, (0.0, 0.0, 0.0))
        entity = w.add("IFCBUILDINGSTOREY", w.guid("storey", "ground"), w.history, "'Ground'", "$", "$", lp, "$",
                       "$", ".ELEMENT.", "0.")
        storey_entity["ground"] = (entity, lp, 0.0)
        w.add("IFCRELAGGREGATES", w.guid("agg", "building"), w.history, "$", "$", building, _refs([entity]))

    def storey_for(key: str | None, z: float) -> tuple[str, str, float]:
        if key in storey_entity:
            return storey_entity[key]
        below = [v for v in storey_entity.values() if v[2] <= z + 1] or list(storey_entity.values())
        return max(below, key=lambda v: v[2])

    contained: dict[str, list[str]] = {}
    spaces: dict[str, list[str]] = {}
    room_index = _rooms_by_storey(model)
    written: list[dict[str, Any]] = []

    def place(storey: tuple[str, str, float], origin: tuple[float, float, float]) -> str:
        return w.local_placement(storey[1], (origin[0], origin[1], origin[2] - storey[2]))

    def record(entity: str, storey: tuple[str, str, float], row: dict[str, Any]) -> None:
        contained.setdefault(storey[0], []).append(entity)
        written.append(row)

    # ----- elements -----
    for e in select_elements(model, lod, furniture=furniture):
        kind = e.get("element_type")
        mesh = e.get("joined_mesh") if (lod >= 400 and e.get("joined_mesh")) else e["mesh"]
        vertices, faces = mesh["vertices"], mesh["faces"]
        key = e["element_id"]
        storey = storey_for((e.get("storey") or {}).get("base_level_key"), min(v[2] for v in vertices))
        dims = e.get("dimensions_mm") or {}
        opening = e.get("opening") or {}
        name = element_name(e)
        description = (e.get("provenance") or {}).get("source") or e.get("reviewed_by")

        # Doors, windows and plain openings: at LOD 200 the wall is solid; from LOD 300 the gap holds the door
        # or window and the wall closes above (lintel) and below (sill).
        if kind in ("door", "window", "opening") and lod >= 300 and opening:
            rect = _opening_rect(vertices, opening.get("width_mm"))
            if rect is not None:
                _write_opening(w, e, rect, vertices, storey, place, record, lod)
                continue
        if kind in ("pipe", "pipe fitting") and e.get("pipe"):
            _write_model_pipe(w, e, storey, record, lod, room_of(e, room_index))
            continue
        if kind in ("door", "window", "opening") and lod < 300:
            cls, predefined = "IfcWall", "STANDARD" if w.four else None
            name = f"Wall ({kind} not yet cut at LOD {lod})"
        else:
            cls, predefined = ifc_class(e, w.schema)
        material, group = material_of(e, cls)
        origin, local = _frame(vertices)
        items, kinds = [], set()
        style = w.style(group)
        prism = prism_outline(vertices, faces) if not e.get("mesh_parts") else None
        if prism is not None:
            outline, z0, z1 = prism
            pts = [(x - origin[0], -y - origin[1]) for x, y in outline]
            items.append(w.extrusion(pts, z1 - z0, z0 - origin[2], style))
            kinds.add("SweptSolid")
        elif e.get("mesh_parts"):
            for i, part in enumerate(e["mesh_parts"]):
                colour = _hex_rgb(part.get("color"))
                opacity = float(part.get("opacity") if part.get("opacity") is not None else 1.0)
                part_style = w.style(group if colour is None else f"{group}-{part.get('color')}", colour or
                                     PALETTE.get(group, PALETTE["other"])[0], (1 - opacity) if opacity < 1 else None)
                items.append(w.brep(local, part.get("faces") or [], part_style))
            kinds.add("Brep")
        else:
            items.append(w.brep(local, faces, style))
            kinds.add("Brep")
        shape = w.shape(items, kinds)
        extra = {}
        if cls == "IfcStairFlight":
            stair = e.get("stair") or {}
            extra = {"risers": stair.get("risers"), "treads": (stair.get("risers") or 1) - 1 or None,
                     "rise": stair.get("rise_mm"), "going": stair.get("going_mm")}
        object_type = str(e.get("component") or kind)
        tag = opening.get("tag") or (e.get("cad") or {}).get("handle")
        product = w.product(cls, predefined, key, name, description, object_type, place(storey, origin), shape, tag,
                            extra)
        w.assign_material(material, product)
        _element_properties(w, e, key, cls, product, lod, room_of(e, room_index), vertices, faces, prism)
        record(product, storey, {"element_id": key, "ifc_class": cls, "name": name})

    # ----- slabs (from LOD 200), storey massing (LOD 100) -----
    slabs = [s for s in model.get("slabs") or [] if int((s.get("lod") or {}).get("minimum_lod") or 200) <= lod]
    for slab in slabs:
        storey = storey_for(slab.get("level_key"), float(slab.get("elevation_mm") or 0))
        thickness = float(slab.get("thickness_mm") or DEFAULT_SLAB_MM)
        top = float(slab.get("elevation_mm") or 0.0)
        cells = _slab_cells(slab)
        if not cells:
            continue
        allx = [x for poly in cells for x, _ in poly]
        ally = [-y for poly in cells for _, y in poly]
        origin = (round((min(allx) + max(allx)) / 2, 1), round((min(ally) + max(ally)) / 2, 1), top - thickness)
        role = slab.get("role") or "floor"
        style = w.style("roof" if role == "roof" else "slab")
        items = [w.extrusion([(x - origin[0], -y - origin[1]) for x, y in poly], thickness, 0.0, style)
                 for poly in cells]
        shape = w.shape(items, {"SweptSolid"})
        name = f"{'Roof slab' if role == 'roof' else 'Floor slab'} {level_text(slab.get('level_key'), top)}"
        product = w.product("IfcSlab", "ROOF" if role == "roof" else "FLOOR", slab["element_id"], name,
                            slab.get("basis"), "Slab", place(storey, origin), shape, None)
        w.assign_material("Concrete (slab)", product)
        area = sum(abs(_area2(poly)) for poly in cells) / 1e6
        w.pset(slab["element_id"], "Pset_SlabCommon", {"IsExternal": role == "roof", "LoadBearing": True}, product)
        w.pset(slab["element_id"], "Innoclique_Source", {
            "ElementId": slab["element_id"], "Outline": slab.get("outline_method"), "Basis": slab.get("basis"),
            "ThicknessBasis": ("from the drawings" if slab.get("thickness_mm")
                               else f"{DEFAULT_SLAB_MM:.0f} mm assumed (the drawings do not give it)"),
            "MinimumLOD": int((slab.get("lod") or {}).get("minimum_lod") or 200), "ExportedAtLOD": lod}, product)
        w.quantities(slab["element_id"], "Qto_SlabBaseQuantities",
                     [("length", "Depth", thickness), ("area", "GrossArea", area),
                      ("volume", "GrossVolume", area * thickness / 1000)], product)
        record(product, storey, {"element_id": slab["element_id"], "ifc_class": "IfcSlab", "name": name})

    if lod == 100:
        by_key = {s.get("element_id"): s for s in model.get("slabs") or []}
        for s in model.get("storeys") or []:
            slab = by_key.get(f"slab:{s.get('placement_id')}:base")
            cells = _slab_cells(slab) if slab else []
            if not cells:
                continue
            storey = storey_for(s.get("base_level_key"), float(s.get("base_elevation_mm") or 0))
            height = float(s.get("storey_height_mm") or DEFAULT_STOREY_MM)
            allx = [x for poly in cells for x, _ in poly]
            ally = [-y for poly in cells for _, y in poly]
            origin = (round((min(allx) + max(allx)) / 2, 1), round((min(ally) + max(ally)) / 2, 1),
                      float(s.get("base_elevation_mm") or 0))
            style = w.style("massing")
            items = [w.extrusion([(x - origin[0], -y - origin[1]) for x, y in poly], height, 0.0, style)
                     for poly in cells]
            key = f"massing:{s.get('placement_id')}"
            name = f"Storey massing {level_text(s.get('base_level_key'), s.get('base_elevation_mm'))}"
            product = w.product("IfcBuildingElementProxy", "NOTDEFINED", key, name,
                                "LOD 100 concept massing: the floor outline raised to the storey height", "Massing",
                                place(storey, origin), w.shape(items, {"SweptSolid"}), None)
            w.pset(key, "Innoclique_Source", {"ElementId": key, "ExportedAtLOD": lod,
                                              "Basis": "storey floor outline x storey height"}, product)
            record(product, storey, {"element_id": key, "ifc_class": "IfcBuildingElementProxy", "name": name})

    # ----- pipes measured from a scan -----
    pipe_count = 0
    if pipes:
        pipe_count = _write_pipes(w, pipes, fittings or [], pipe_source, storey_for, record, lod)

    # ----- rooms (spaces), from LOD 300 -----
    if rooms and lod >= 300:
        heights = {s["key"]: s["height"] for s in storeys}
        for i, room in enumerate(model.get("rooms") or []):
            bounds = room.get("bounds_mm")
            st = room.get("storey") or {}
            if not bounds:
                continue
            x0, y0, x1, y1 = (float(v) for v in bounds)
            base = float(st.get("base_elevation_mm") or 0.0)
            storey = storey_for(st.get("base_level_key"), base)
            height = float(heights.get(st.get("base_level_key")) or DEFAULT_STOREY_MM)
            origin = (round((x0 + x1) / 2, 1), round(-(y0 + y1) / 2, 1), base)
            item = w.rectangle(0.0, 0.0, abs(x1 - x0), abs(y1 - y0), height, 0.0, w.style("space"))
            shape = w.shape([item], {"SweptSolid"})
            key = f"room:{i}:{room.get('name')}:{st.get('base_level_key')}"
            name = str(room.get("name") or f"Room {i + 1}")
            args = [w.guid(key), w.history, _s(name, 255), "$", "$", place(storey, origin), shape, _s(name, 255),
                    ".ELEMENT."]
            args += [".INTERNAL.", "$"] if w.four else [".INTERNAL.", "$"]
            space = w.add("IFCSPACE", *args)
            w.counts["IfcSpace"] = w.counts.get("IfcSpace", 0) + 1
            spaces.setdefault(storey[0], []).append(space)
            area = abs(x1 - x0) * abs(y1 - y0) / 1e6
            w.pset(key, "Pset_SpaceCommon", {"Reference": name, "IsExternal": False}, space)
            w.pset(key, "Innoclique_Source", {"SourceDrawing": room.get("drawing_title") or room.get("drawing_id"),
                                              "NameFrom": room.get("source"), "BoundsFrom": room.get("bounds_basis"),
                                              "ExportedAtLOD": lod}, space)
            w.quantities(key, "Qto_SpaceBaseQuantities", [("length", "Height", height),
                                                          ("area", "NetFloorArea", area),
                                                          ("volume", "GrossVolume", area * height / 1000)], space)
            written.append({"element_id": key, "ifc_class": "IfcSpace", "name": name})

    for storey, items in contained.items():
        for i in range(0, len(items), 5000):
            w.add("IFCRELCONTAINEDINSPATIALSTRUCTURE", w.guid("contains", storey, str(i)), w.history, "$", "$",
                  _refs(items[i:i + 5000]), storey)
    for storey, items in spaces.items():
        w.add("IFCRELAGGREGATES", w.guid("spaces", storey), w.history, "$", "$", storey, _refs(items))
    w.finish_materials()

    text = w.text({"name": file_name, "author": author or APP_NAME, "organisation": organisation or APP_NAME})
    summary = {"schema": w.schema, "lod": lod, "entities": len(w.step.lines), "storeys": len(storey_entity),
               "products": len(written), "by_class": dict(sorted(w.counts.items(), key=lambda kv: -kv[1])),
               "rooms": rooms and lod >= 300, "furniture": furniture, "pipes": pipe_count}
    return text, summary


def _write_model_pipe(w: IfcWriter, e: dict[str, Any], storey, record, lod: int, room: str | None) -> None:
    """A pipe of the model (from a piping drawing) as a circle swept along its run, or one of its fittings."""
    info = e["pipe"]
    kind = e["element_type"]
    cls, predefined = ifc_class(e, w.schema)
    colour = e.get("color") or "#64748b"
    style = w.style(f"pipe-{colour}", _hex_rgb(colour) or (0.4, 0.45, 0.5), None)
    radius = float(info.get("diameter_mm") or 50.0) / 2
    if kind == "pipe":
        a = np.array([info["start_mm"][0], -info["start_mm"][1], info["start_mm"][2]], float)
        b = np.array([info["end_mm"][0], -info["end_mm"][1], info["end_mm"][2]], float)
        length = float(np.linalg.norm(b - a))
        if length < 1:
            return
        axis = (b - a) / length
        start = a
    else:                                              # an elbow or tee: a short piece of the bigger pipe
        point = np.array([info["point_mm"][0], -info["point_mm"][1], info["point_mm"][2]], float)
        radius *= 1.08
        length = 2 * radius
        axis = np.array([1.0, 0.0, 0.0])
        start = point - axis * radius
    placement = w.oriented_placement(storey[1], (float(start[0]), float(start[1]), float(start[2]) - storey[2]), tuple(axis))
    shape = w.shape([w.round_bar(radius, length, style)], {"SweptSolid"})
    key = e["element_id"]
    name = element_name(e)
    product = w.product(cls, predefined, key, name, (e.get("provenance") or {}).get("source"),
                        str(e.get("component") or kind), placement, shape, (e.get("cad") or {}).get("handle"))
    w.assign_material("Steel pipe (assumed)", product)
    source = _source_props(e, lod)
    source["Room"] = room
    w.pset(key, "Innoclique_Source", source, product)
    if kind == "pipe":
        w.pset(key, "Innoclique_Pipe", {
            "NominalSize": info.get("nominal"), "OutsideDiameter_mm": float(info.get("diameter_mm") or 0),
            "Service": info.get("service_name") or info.get("service"), "Orientation": info.get("orientation"),
            "Fall_percent": info.get("slope_pct"), "Label": info.get("label"), "SizeFrom": info.get("size_source"),
            "LevelFrom": info.get("level_source")}, product)
        w.quantities(key, "Qto_PipeSegmentBaseQuantities",
                     [("length", "Length", length), ("area", "GrossCrossSectionArea", math.pi * radius * radius / 1e6),
                      ("area", "OuterSurfaceArea", 2 * math.pi * radius * length / 1e6)], product)
    else:
        w.pset(key, "Innoclique_Pipe", {"Kind": info.get("kind"), "Inferred": True,
                                        "Pipes": ", ".join(info.get("pipes") or [])}, product)
    record(product, storey, {"element_id": key, "ifc_class": cls, "name": name})


def _write_pipes(w: IfcWriter, pipes: list[dict[str, Any]], fittings: list[dict[str, Any]], source: str | None,
                 storey_for, record, lod: int) -> int:
    """Pipe runs from a scan as IfcPipeSegment (IFC2X3: IfcFlowSegment), each a circle swept along the run, and the
    joins inferred between them as IfcPipeFitting (IfcFlowFitting). Scan coordinates are drawing coordinates, which
    are the IFC ones (x east, y north, z up, mm)."""
    segment_cls = "IfcPipeSegment" if w.four else "IfcFlowSegment"
    fitting_cls = "IfcPipeFitting" if w.four else "IfcFlowFitting"
    style = w.style("pipe", (0.05, 0.55, 0.65), None)
    pipes = [q for q in pipes if not q.get("model_element")]          # the model has those already
    by_id = {q["id"]: q for q in pipes}
    count = 0
    for q in pipes:
        start, end = np.asarray(q["start_mm"], float), np.asarray(q["end_mm"], float)
        run = end - start
        length = float(np.linalg.norm(run))
        if length < 1:
            continue
        storey = storey_for(q.get("level"), float(min(start[2], end[2])))
        origin = (float(start[0]), float(start[1]), float(start[2]) - storey[2])
        placement = w.oriented_placement(storey[1], origin, tuple(run / length))
        radius = float(q["diameter_mm"]) / 2
        shape = w.shape([w.round_bar(radius, length, style)], {"SweptSolid"})
        key = f"scan-pipe:{source or ''}:{q['id']}"
        name = f"{q['nominal']} pipe ({q['id']})"
        product = w.product(segment_cls, "RIGIDSEGMENT", key, name,
                            f"Measured from the scan {source}" if source else "Measured from a scan",
                            "Pipe (from scan)", placement, shape, q["id"])
        w.assign_material("Steel (assumed)", product)
        w.pset(key, "Innoclique_ScanPipe", {
            "PipeId": q["id"], "NominalSize": q["nominal"], "OutsideDiameter_mm": float(q["diameter_mm"]),
            "StandardSize": bool(q.get("nominal_match")), "Orientation": q["orientation"],
            "Fall_percent": float(q["slope_pct"]) if q.get("slope_pct") is not None else None,
            "Length_m": round(length / 1000, 3), "SeenLength_m": round(float(q["seen_length_mm"]) / 1000, 3),
            "LengthSeen_percent": round(float(q["observed_fraction"]) * 100), "ArcSeen_deg": int(q["arc_deg"]),
            "FitRms_mm": float(q["fit_rms_mm"]), "Confidence": q["confidence"],
            "ConnectsTo": "; ".join(q.get("connects_to") or []), "Level": q.get("level"),
            "HeightAboveFloor_mm": float(q["height_above_floor_mm"]) if q.get("height_above_floor_mm") is not None else None,
            "Source": source, "ExportedAtLOD": lod}, product)
        w.quantities(key, "Qto_PipeSegmentBaseQuantities",
                     [("length", "Length", length),
                      ("area", "GrossCrossSectionArea", math.pi * radius * radius / 1e6),
                      ("area", "OuterSurfaceArea", 2 * math.pi * radius * length / 1e6)], product)
        record(product, storey, {"element_id": key, "ifc_class": segment_cls, "name": name})
        count += 1
    for i, f in enumerate(fittings):
        main = [by_id[p] for p in f.get("pipes", []) if p in by_id]
        if not main:
            continue
        point = np.asarray(f["point_mm"], float)
        q = max(main, key=lambda m: m["diameter_mm"])
        axis = np.asarray(q["end_mm"], float) - np.asarray(q["start_mm"], float)
        axis /= np.linalg.norm(axis) or 1.0
        radius = float(f.get("diameter_mm") or q["diameter_mm"]) / 2 * 1.08
        size = 2 * radius
        storey = storey_for(q.get("level"), float(point[2]))
        corner = point - axis * size / 2
        placement = w.oriented_placement(storey[1], (float(corner[0]), float(corner[1]), float(corner[2]) - storey[2]),
                                         tuple(axis))
        shape = w.shape([w.round_bar(radius, size, style)], {"SweptSolid"})
        key = f"scan-fitting:{source or ''}:{i}:{','.join(f.get('pipes', []))}"
        kind = f.get("kind") or "fitting"
        name = f"{kind.capitalize()} ({', '.join(f.get('pipes', []))})"
        product = w.product(fitting_cls, "BEND" if kind == "elbow" else "JUNCTION", key, name,
                            "Inferred where pipe runs from the scan meet", f"Pipe {kind} (inferred)", placement,
                            shape, None)
        w.assign_material("Steel (assumed)", product)
        w.pset(key, "Innoclique_ScanPipe", {"Kind": kind, "Pipes": ", ".join(f.get("pipes", [])),
                                             "Inferred": True, "Source": source, "ExportedAtLOD": lod}, product)
        record(product, storey, {"element_id": key, "ifc_class": fitting_cls, "name": name})
        count += 1
    return count


def _hex_rgb(value: str | None) -> tuple[float, float, float] | None:
    if not value or not re.match(r"^#[0-9a-fA-F]{6}$", str(value)):
        return None
    return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))   # type: ignore[return-value]


def _slab_cells(slab: dict[str, Any] | None) -> list[list[tuple[float, float]]]:
    """A slab's area as polygons (model frame): its footprint cells, else its outline."""
    if not slab:
        return []
    footprint = slab.get("footprint") or {}
    if footprint.get("polygons_mm"):
        return [[(float(x), float(y)) for x, y in poly] for poly in footprint["polygons_mm"] if len(poly) >= 3]
    if footprint.get("rects_mm"):
        return [[(x0, y0), (x1, y0), (x1, y1), (x0, y1)] for x0, y0, x1, y1 in footprint["rects_mm"]
                if abs(x1 - x0) > 1 and abs(y1 - y0) > 1]
    outline = slab.get("outline_mm") or []
    return [[(float(x), float(y)) for x, y in outline]] if len(outline) >= 3 else []


def _element_properties(w: IfcWriter, e: dict[str, Any], key: str, cls: str, product: str, lod: int,
                        room: str | None, vertices, faces, prism, quantities: bool = True) -> None:
    dims = e.get("dimensions_mm") or {}
    opening = e.get("opening") or {}
    schedule = opening.get("schedule") or {}
    common = {"IsExternal": e.get("is_external") if isinstance(e.get("is_external"), bool) else None}
    short = cls[3:]
    if cls in ("IfcWall", "IfcColumn", "IfcSlab", "IfcBeam"):
        material = ((e.get("cad") or {}).get("material") or "").lower()
        if "structural" in material or e.get("element_type") == "column":
            common["LoadBearing"] = True
    if cls in ("IfcDoor", "IfcWindow"):
        common["Reference"] = opening.get("door_type") or opening.get("tag")
        common["FireRating"] = schedule.get("Fire rating")
    if e.get("wall_type"):
        common["Reference"] = e.get("wall_type")
    pset_name = f"Pset_{short}Common" if cls not in ("IfcBuildingElementProxy",) else "Pset_BuildingElementProxyCommon"
    w.pset(key, pset_name, common, product)
    source = _source_props(e, lod)
    source["Room"] = room
    w.pset(key, "Innoclique_Source", source, product)
    if schedule:
        w.pset(key, "Innoclique_Schedule", {str(k): v for k, v in schedule.items()}, product)
    if not quantities:
        return
    volume = None
    if prism is not None:
        outline, z0, z1 = prism
        volume = abs(_area2(outline)) * (z1 - z0) / 1e9
    elif vertices and faces:
        volume = mesh_volume_m3(vertices, faces)
    length, width, height = (dims.get("length"), dims.get("thickness"), dims.get("height"))
    values = []
    for qname, value in (("Length", length), ("Width", width), ("Height", height)):
        if isinstance(value, (int, float)) and value > 0:
            values.append(("length", qname, float(value)))
    if volume:
        values.append(("volume", "GrossVolume", volume))
    w.quantities(key, f"Qto_{short}BaseQuantities", values, product)


def _write_opening(w: IfcWriter, e: dict[str, Any], rect, vertices, storey, place, record, lod: int) -> None:
    """A door or window in its wall gap (and the wall above and below it), or a plain opening's wall pieces."""
    opening = e["opening"]
    kind = e["element_type"]
    centre, u, v, length, thickness = rect
    z0 = min(vt[2] for vt in vertices)
    z1 = max(vt[2] for vt in vertices)
    sill = max(0.0, float(opening.get("sill_mm") or 0.0))
    head = float(opening.get("head_mm") or (z1 - z0))
    head = min(max(head, sill + 1), z1 - z0)
    key = e["element_id"]
    tag = opening.get("tag")
    label = f"{kind} {tag}" if tag else kind
    pieces = []
    if head < z1 - z0 - 1:
        pieces.append(("lintel", f"Wall above {label}", z0 + head, z1))
    if sill > 1:
        pieces.append(("sill", f"Wall below {label}", z0, z0 + sill))
    outline = _rect_outline(centre, u, v, length, thickness)
    for part, name, a, b in pieces:
        pts = [_ifc([x, y, a]) for x, y in outline]
        origin = (round(sum(p[0] for p in pts) / 4, 1), round(sum(p[1] for p in pts) / 4, 1), a)
        item = w.extrusion([(p[0] - origin[0], p[1] - origin[1]) for p in pts], b - a, 0.0, w.style("wall"))
        product = w.product("IfcWall", "STANDARD" if w.four else None, f"{key}:{part}", name,
                            f"closes the wall {'above' if part == 'lintel' else 'below'} the {kind}", "Wall",
                            place(storey, origin), w.shape([item], {"SweptSolid"}), None)
        w.assign_material(((e.get("cad") or {}).get("material")) or "Masonry", product)
        w.pset(f"{key}:{part}", "Innoclique_Source", {"ElementId": key, "Part": part,
                                                      "SourceDrawing": e.get("drawing_title"), "ExportedAtLOD": lod},
               product)
        record(product, storey, {"element_id": f"{key}:{part}", "ifc_class": "IfcWall", "name": name})
    if kind == "opening":
        return
    # the door leaf / window glazing: a panel in the middle of the wall thickness, from the sill to the head
    panel = float(opening.get("leaf_thickness_mm") or 0) * max(1, int(opening.get("leaves") or 1) if kind == "door" else 1)
    panel = min(thickness, max(panel, 50.0 if kind == "door" else 30.0))
    outline = _rect_outline(centre, u, v, length, panel)
    a, b = z0 + sill, z0 + head
    pts = [_ifc([x, y, a]) for x, y in outline]
    origin = (round(sum(p[0] for p in pts) / 4, 1), round(sum(p[1] for p in pts) / 4, 1), a)
    cls, predefined = ("IfcDoor", "DOOR") if kind == "door" else ("IfcWindow", "WINDOW")
    material, group = material_of(e, cls)
    item = w.extrusion([(p[0] - origin[0], p[1] - origin[1]) for p in pts], b - a, 0.0, w.style(group))
    product = w.product(cls, predefined, key, element_name(e), (e.get("provenance") or {}).get("height_source")
                        or opening.get("height_source"), opening.get("door_type") or str(e.get("component") or kind),
                        place(storey, origin), w.shape([item], {"SweptSolid"}), tag,
                        {"width": opening.get("width_mm") or length, "height": b - a})
    w.assign_material(material, product)
    _element_properties(w, e, key, cls, product, lod, None, None, None, None, quantities=False)
    w.quantities(key, f"Qto_{cls[3:]}BaseQuantities",
                 [("length", "Width", float(opening.get("width_mm") or length)), ("length", "Height", b - a),
                  ("area", "Area", float(opening.get("width_mm") or length) * (b - a) / 1e6)], product)
    record(product, storey, {"element_id": key, "ifc_class": cls, "name": element_name(e)})
