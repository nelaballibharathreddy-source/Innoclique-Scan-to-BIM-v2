"""
Checks that the server can run on this computer: every package it uses loads, and the server app itself loads.
setup_innoclique.ps1 runs it at the end of the setup:

    .venv\\Scripts\\python.exe check_install.py

Exit code 0: the server can start (an optional feature may still be unavailable; the message says which).
Exit code 1: a package the server needs did not load. Exit code 2: one did not load because of a missing Microsoft
Visual C++ runtime (setup then installs it and checks again). Exit code 3: Windows Smart App Control blocked one.
"""

from __future__ import annotations

import importlib
import os
import sys
import traceback

# (module, what it is for, needed to start the server)
PACKAGES = [
    ("fastapi", "the web server", True),
    ("uvicorn", "the web server", True),
    ("multipart", "file uploads", True),
    ("pydantic", "the web server", True),
    ("numpy", "geometry, the scan check", True),
    ("ijson", "large drawing files", True),
    ("ezdxf", "DXF and DWG drawings", True),
    ("PIL", "images", True),
    ("pymupdf", "PDF drawings", False),
    ("ifcopenshell", "IFC (Revit) models", False),
    ("cv2", "room from photos", False),
    ("pillow_heif", "iPhone (HEIC) photos", False),
    ("laspy", "LAS / LAZ scans", False),
    ("pye57", "E57 scans (faster reader; a built-in reader is used without it)", False),
    ("shapely", "geometry", False),
]


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    print(f"Python {sys.version.split()[0]} at {sys.executable}")
    blocked = runtime = needed_failed = False
    for name, purpose, needed in PACKAGES:
        try:
            importlib.import_module(name)
            print(f"  OK       {name:<13} {purpose}")
        except Exception as exc:  # noqa: BLE001 - any failure to load is reported
            text = f"{type(exc).__name__}: {exc}"
            mark = "MISSING " if needed else "missing "
            print(f"  {mark} {name:<13} {purpose}  ->  {text}")
            if "Application Control" in text or "Device Guard" in text:
                blocked = True
            elif "DLL load failed" in text:
                runtime = True
            if needed:
                needed_failed = True
    # The server app itself (all its routes) must load.
    try:
        importlib.import_module("app.main")
        print("  OK       app.main      the Innoclique server")
    except Exception:  # noqa: BLE001
        print("  FAILED   app.main      the Innoclique server could not load:")
        traceback.print_exc()
        needed_failed = True
    if blocked:
        print("Windows Smart App Control blocked a library (\"An Application Control policy has blocked this file\").")
        print("Turn it off in Windows Security > App & browser control > Smart App Control, then run the setup again.")
    if runtime:
        return 2
    if needed_failed:
        return 1
    return 3 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
