"""A small STEP (IFC) reader for the tests: parses the DATA section and checks what an IFC reader relies on --
every reference defined, the right number of attributes for each entity in the file's schema, unique GlobalIds."""

from __future__ import annotations

import re
from typing import Any

# Attribute counts of the entities the exporter writes: (IFC4, IFC2X3); None = not in that schema
ATTRS: dict[str, tuple[int | None, int | None]] = {
    "IFCCARTESIANPOINT": (1, 1), "IFCDIRECTION": (1, 1), "IFCPERSON": (8, 8), "IFCORGANIZATION": (5, 5),
    "IFCPERSONANDORGANIZATION": (3, 3), "IFCAPPLICATION": (4, 4), "IFCOWNERHISTORY": (8, 8),
    "IFCAXIS2PLACEMENT3D": (3, 3), "IFCAXIS2PLACEMENT2D": (2, 2), "IFCLOCALPLACEMENT": (2, 2),
    "IFCGEOMETRICREPRESENTATIONCONTEXT": (6, 6), "IFCGEOMETRICREPRESENTATIONSUBCONTEXT": (10, 10),
    "IFCSIUNIT": (4, 4), "IFCUNITASSIGNMENT": (1, 1), "IFCPROJECT": (9, 9), "IFCSITE": (14, 14),
    "IFCBUILDING": (12, 12), "IFCBUILDINGSTOREY": (10, 10), "IFCRELAGGREGATES": (6, 6),
    "IFCRELCONTAINEDINSPATIALSTRUCTURE": (6, 6), "IFCCOLOURRGB": (4, 4), "IFCSURFACESTYLERENDERING": (9, 9),
    "IFCSURFACESTYLE": (3, 3), "IFCSTYLEDITEM": (3, 3), "IFCPRESENTATIONSTYLEASSIGNMENT": (None, 1),
    "IFCMATERIAL": (3, 1), "IFCRELASSOCIATESMATERIAL": (6, 6), "IFCPOLYLINE": (1, 1),
    "IFCARBITRARYCLOSEDPROFILEDEF": (3, 3), "IFCRECTANGLEPROFILEDEF": (5, 5), "IFCEXTRUDEDAREASOLID": (4, 4),
    "IFCPOLYLOOP": (1, 1), "IFCFACEOUTERBOUND": (2, 2), "IFCFACE": (1, 1), "IFCCLOSEDSHELL": (1, 1),
    "IFCFACETEDBREP": (1, 1), "IFCSHAPEREPRESENTATION": (4, 4), "IFCPRODUCTDEFINITIONSHAPE": (3, 3),
    "IFCPROPERTYSINGLEVALUE": (4, 4), "IFCPROPERTYSET": (5, 5), "IFCRELDEFINESBYPROPERTIES": (6, 6),
    "IFCQUANTITYLENGTH": (5, 4), "IFCQUANTITYAREA": (5, 4), "IFCQUANTITYVOLUME": (5, 4),
    "IFCELEMENTQUANTITY": (6, 6), "IFCWALL": (9, 8), "IFCCOLUMN": (9, 8), "IFCBEAM": (9, 8), "IFCSLAB": (9, 9),
    "IFCDOOR": (13, 10), "IFCWINDOW": (13, 10), "IFCSTAIRFLIGHT": (13, 12), "IFCRAILING": (9, 9),
    "IFCCOVERING": (9, 9), "IFCCURTAINWALL": (9, 8), "IFCFOOTING": (9, 9), "IFCPILE": (10, 10),
    "IFCTRANSPORTELEMENT": (9, 11), "IFCBUILDINGELEMENTPROXY": (9, 9), "IFCFURNITURE": (9, None),
    "IFCFURNISHINGELEMENT": (None, 8), "IFCFLOWTERMINAL": (None, 8), "IFCSPACE": (11, 11),
    "IFCELECTRICDISTRIBUTIONBOARD": (9, None), "IFCPUMP": (9, None), "IFCCHILLER": (9, None),
    "IFCCOOLINGTOWER": (9, None), "IFCTRANSFORMER": (9, None), "IFCUNITARYEQUIPMENT": (9, None),
    "IFCTANK": (9, None), "IFCFIRESUPPRESSIONTERMINAL": (9, None), "IFCSANITARYTERMINAL": (9, None),
    "IFCAUDIOVISUALAPPLIANCE": (9, None), "IFCELECTRICGENERATOR": (9, None),
    "IFCELECTRICFLOWSTORAGEDEVICE": (9, None), "IFCFAN": (9, None), "IFCBOILER": (9, None),
    "IFCCIRCLEPROFILEDEF": (4, 4), "IFCPIPESEGMENT": (9, None), "IFCPIPEFITTING": (9, None),
    "IFCFLOWSEGMENT": (None, 8), "IFCFLOWFITTING": (None, 8),
}
PRODUCTS = {k for k, v in ATTRS.items() if (v[0] or 0) >= 8 and k not in (
    "IFCPERSON", "IFCOWNERHISTORY", "IFCPROJECT", "IFCSURFACESTYLERENDERING", "IFCGEOMETRICREPRESENTATIONSUBCONTEXT")}


def split_args(text: str) -> list[str]:
    """Top-level attributes of an entity's argument list."""
    out, depth, current, in_string, i = [], 0, [], False, 0
    while i < len(text):
        ch = text[i]
        if in_string:
            current.append(ch)
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    current.append("'")
                    i += 1
                else:
                    in_string = False
        elif ch == "'":
            in_string = True
            current.append(ch)
        elif ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    out.append("".join(current))
    if in_string or depth != 0:
        raise ValueError(f"unbalanced arguments: {text[:120]}")
    return out


def parse(text: str) -> dict[str, Any]:
    assert text.startswith("ISO-10303-21;"), "not a STEP file"
    schema = re.search(r"FILE_SCHEMA\(\('([A-Z0-9]+)'\)\);", text).group(1)
    data = text.split("DATA;", 1)[1].rsplit("ENDSEC;", 1)[0]
    entities: dict[int, tuple[str, list[str]]] = {}
    for line in data.strip().splitlines():
        m = re.match(r"^#(\d+)=([A-Z0-9]+)\((.*)\);$", line)
        assert m, f"bad line: {line[:120]}"
        entities[int(m.group(1))] = (m.group(2), split_args(m.group(3)))
    return {"schema": schema, "entities": entities}


def check(text: str) -> dict[str, Any]:
    """Raises AssertionError on a problem; returns counts by entity."""
    parsed = parse(text)
    schema, entities = parsed["schema"], parsed["entities"]
    col = 0 if schema == "IFC4" else 1
    counts: dict[str, int] = {}
    guids = set()
    for number, (name, args) in entities.items():
        counts[name] = counts.get(name, 0) + 1
        assert name in ATTRS, f"#{number}: {name} not expected"
        expected = ATTRS[name][col]
        assert expected is not None, f"#{number}: {name} is not an {schema} entity"
        assert len(args) == expected, f"#{number}: {name} has {len(args)} attributes, {schema} has {expected}"
        for ref in re.findall(r"#(\d+)", ",".join(a for a in args if not a.startswith("'"))):
            assert int(ref) in entities, f"#{number}: #{ref} is not defined"
        if args and re.match(r"^'[0-9A-Za-z_$]{22}'$", args[0]) and name not in ("IFCPERSON",):
            assert args[0] not in guids, f"#{number}: GlobalId {args[0]} used twice"
            guids.add(args[0])
    return {"schema": schema, "counts": counts, "guids": len(guids), "entities": entities}
