"""
The building model as an OpenUSD scene (.usda, text): one Mesh prim per element, grouped by BIM category, in the
model's colours, millimetres, Z up, in the model's own coordinates (for NVIDIA Omniverse, Isaac Sim, Blender,
Unreal, Unity). Each prim carries the element's mark, category, name and how much of it the scan measured as custom
attributes, so a simulation or a viewer can pick objects one by one.
"""
from __future__ import annotations

import re
from typing import Any


def _name(text: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_]", "_", text or "item").strip("_") or "item"
    if base[0].isdigit():
        base = "_" + base
    base = base[:60]
    name, n = base, 1
    while name in used:
        n += 1
        name = f"{base}_{n}"
    used.add(name)
    return name


def _rgb(hex_colour: str | None) -> tuple[float, float, float]:
    h = (hex_colour or "#b8b2a7").lstrip("#")
    try:
        return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (0.72, 0.70, 0.65)


def _esc(text: Any) -> str:
    return str(text if text is not None else "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def export_usda(model: dict[str, Any], *, project_name: str = "Model") -> str:
    """The model as USDA text (see the module docstring)."""
    out = ['#usda 1.0', '(', f'    defaultPrim = "{_name(project_name, set())}"', '    metersPerUnit = 0.001',
           '    upAxis = "Z"', f'    doc = "{_esc(project_name)}: building model as OpenUSD (Innoclique)"', ')', '']
    root = _name(project_name, set())
    out.append(f'def Xform "{root}" (kind = "assembly")')
    out.append('{')
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in model.get("elements") or []:
        if (e.get("mesh") or {}).get("vertices") and (e.get("mesh") or {}).get("faces"):
            groups.setdefault(e.get("category") or (e.get("element_type") or "Generic").title(), []).append(e)
    used_groups: set[str] = set()
    for cat in sorted(groups):
        out.append(f'    def Xform "{_name(cat, used_groups)}"')
        out.append('    {')
        used: set[str] = set()
        for e in groups[cat]:
            verts = e["mesh"]["vertices"]
            parts = e.get("mesh_parts") or [{"color": e.get("color"), "faces": e["mesh"]["faces"]}]
            faces = [f for part in parts for f in part.get("faces") or []]
            if not faces:
                continue
            colours = [_rgb(part.get("color") or e.get("color")) for part in parts for _ in part.get("faces") or []]
            pts = ", ".join(f"({v[0]:.1f}, {-v[1]:.1f}, {v[2]:.1f})" for v in verts)
            idx = ", ".join(f"{a}, {b}, {c}" for a, b, c in faces)
            cols = ", ".join(f"({r:.3f}, {g:.3f}, {b:.3f})" for r, g, b in colours)
            name = _name(e.get("mark") or e.get("name") or e.get("element_id"), used)
            out += [f'        def Mesh "{name}"',
                    '        {',
                    f'            int[] faceVertexCounts = [{", ".join("3" for _ in faces)}]',
                    f'            int[] faceVertexIndices = [{idx}]',
                    f'            point3f[] points = [{pts}]',
                    f'            color3f[] primvars:displayColor = [{cols}] (interpolation = "uniform")',
                    '            uniform token subdivisionScheme = "none"',
                    '            bool doubleSided = 1',
                    f'            custom string innoclique:mark = "{_esc(e.get("mark"))}"',
                    f'            custom string innoclique:category = "{_esc(e.get("category"))}"',
                    f'            custom string innoclique:name = "{_esc(e.get("name"))}"',
                    f'            custom string innoclique:elementId = "{_esc(e.get("element_id"))}"',
                    f'            custom string innoclique:scanSupport = "{_esc((e.get("scan_support") or {}).get("status"))}"',
                    '        }']
        out.append('    }')
    out.append('}')
    return "\n".join(out) + "\n"


def quantity_rows(model: dict[str, Any]) -> list[dict[str, Any]]:
    """Quantity take-off: per BIM category and component, the count, total length (m), area seen in plan (m2) and
    pipe length by size."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for e in model.get("elements") or []:
        cat = e.get("category") or (e.get("element_type") or "").title()
        comp = e.get("component") or e.get("element_type") or ""
        if e.get("element_type") == "pipe" and e.get("pipe"):
            comp = f"pipe {e['pipe'].get('nominal')}"
        key = (cat, comp)
        r = rows.setdefault(key, {"category": cat, "component": comp, "count": 0, "length_m": 0.0, "height_m": 0.0})
        r["count"] += 1
        dims = e.get("dimensions_mm") or {}
        if e.get("element_type") == "pipe" and e.get("pipe"):
            r["length_m"] += float(e["pipe"].get("length_mm") or 0) / 1000
        else:
            r["length_m"] += float(dims.get("length") or 0) / 1000
        r["height_m"] = max(r["height_m"], float(dims.get("height") or 0) / 1000)
    out = sorted(rows.values(), key=lambda r: (r["category"], r["component"]))
    for r in out:
        r["length_m"] = round(r["length_m"], 2)
        r["height_m"] = round(r["height_m"], 2)
    return out
