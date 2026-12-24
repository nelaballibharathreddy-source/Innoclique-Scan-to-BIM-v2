"""
One server for the merged Innoclique site.

Besides the 3D model generator's API (/api/projects/...), this server serves the CAD vs Revit page from
frontend/website/ (its files exactly as they are, including the generator's page built into
frontend/website/3d/) and the four routes that page uses. Those routes call
frontend/website/innoclique_site.py's own functions, so the page and its
tools behave as they do under that file's own server.
"""

from __future__ import annotations

import importlib.util
import json
import mimetypes
import tempfile
import threading
import urllib.parse
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

SITE_DIR = Path(__file__).resolve().parents[2] / "frontend" / "website"
NO_STORE = {"Cache-Control": "no-store"}


class _SiteFiles(StaticFiles):
    """The site's files. Pages and other unversioned files are checked with the server on every load
    (no-cache: an unchanged file costs a 304), so a rebuilt page shows at once instead of a copy the browser
    kept. Built files under assets/ carry a content hash in their name and are cached as usual."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if "assets/" not in path.replace("\\", "/"):
            response.headers["Cache-Control"] = "no-cache"
        return response


def _load_checker():
    """frontend/website/innoclique_site.py as a module (its server only starts when run as a script)."""
    spec = importlib.util.spec_from_file_location("innoclique_site", SITE_DIR / "innoclique_site.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _convert_dwg(site, src: Path, dst: Path, dwg_path: Path) -> bytes:
    """The checker's server-side DWG to DXF conversion: LibreDWG's dwg2dxf, else the ODA File Converter."""
    errors, converted = [], None
    tool = site.find_dwg2dxf()
    if tool:
        try:
            converted = site.convert_with_dwg2dxf(tool, dwg_path, dst)
        except Exception as exc:
            errors.append(str(exc))
    if converted is None:
        oda = site.find_oda_converter()
        if oda:
            try:
                converted = site.convert_with_oda(oda, src, dst, dwg_path)
            except Exception as exc:
                errors.append(str(exc))
    if converted is None:
        errors.append(
            "No server-side DWG converter is installed (optional: LibreDWG 'dwg2dxf' or ODA File Converter, "
            + site.ODA_DOWNLOAD_URL + "). The built-in browser reader needs no install; if it failed, export the drawing as DXF.")
        raise RuntimeError(" ".join(errors))
    return converted.read_bytes()


def attach(app: FastAPI) -> None:
    """Add the CAD vs Revit page and its routes to the generator's app (call after every API route)."""
    if not (SITE_DIR / "index.html").is_file():
        return                                    # the generator also runs on its own, without the site
    site = _load_checker()
    mimetypes.add_type("application/wasm", ".wasm")
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/javascript", ".mjs")

    @app.get("/api/dwg-engine", include_in_schema=False)
    async def dwg_engine():
        try:
            return JSONResponse(await run_in_threadpool(site.ensure_dwg_engine), headers=NO_STORE)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=503, headers=NO_STORE)

    @app.get("/api/ai/status", include_in_schema=False)
    def ai_status():
        return JSONResponse({"available": bool(site.get_ai_key()), "model": site.AI_MODEL}, headers=NO_STORE)

    @app.post("/api/ai/classify-layers", include_in_schema=False)
    async def ai_classify_layers(request: Request):
        try:
            body = await request.body()
            if not body or len(body) > 400 * 1024:
                raise ValueError("Request is empty or too large.")
            result = await run_in_threadpool(site.ai_classify_layers, json.loads(body.decode("utf-8")))
            return JSONResponse(result, headers=NO_STORE)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE)

    @app.post("/api/convert-dwg", include_in_schema=False)
    async def convert_dwg(request: Request):
        try:
            length = int(request.headers.get("content-length", "0"))
            if length <= 0 or length > 500 * 1024 * 1024:
                raise ValueError("DWG file is empty or exceeds the 500 MB limit.")
            filename = urllib.parse.unquote(request.headers.get("x-filename", "drawing.dwg"))
            with tempfile.TemporaryDirectory(prefix="innoclique_dwg_") as td:
                src, dst = Path(td) / "input", Path(td) / "output"
                src.mkdir()
                dst.mkdir()
                safe_name = Path(filename.replace("\\", "/")).name or "drawing.dwg"
                if not safe_name.lower().endswith(".dwg"):
                    safe_name += ".dwg"
                dwg_path = src / safe_name
                received = 0
                with dwg_path.open("wb") as f:
                    async for chunk in request.stream():
                        received += len(chunk)
                        f.write(chunk)
                if received < length:
                    raise ValueError("Upload ended before the full DWG file was received.")
                data = await run_in_threadpool(_convert_dwg, site, src, dst, dwg_path)
            return Response(data, media_type="application/dxf",
                            headers={"Content-Disposition": 'attachment; filename="converted.dxf"'})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE)

    @app.on_event("startup")
    def install_example_projects():
        # The ready-made Scan to BIM example (backend/demo_projects), copied into data/projects once,
        # before the first page is served. Not while the tests run, and not with INNOCLIQUE_NO_EXAMPLES=1.
        import os
        import sys

        if "pytest" in sys.modules or os.environ.get("INNOCLIQUE_NO_EXAMPLES") == "1":
            return
        try:
            from app.services import demo_projects

            names = demo_projects.install()
            if names:
                print("[Innoclique] Ready-made example project added:", ", ".join(names))
        except Exception as exc:                  # an example must never stop the server
            print("[Innoclique] Example project not added:", exc)

    @app.on_event("startup")
    def warm_up_dwg_engine():
        def warm_up():
            try:
                info = site.ensure_dwg_engine()
                print("[Innoclique] DWG engine ready:", info.get("package"), info.get("version", ""))
            except Exception as exc:
                print("[Innoclique] DWG engine not ready yet:", exc)

        threading.Thread(target=warm_up, daemon=True).start()

    # Last: every other path is a file of the site (index.html at /, the generator's page at /3d/).
    app.mount("/", _SiteFiles(directory=SITE_DIR, html=True), name="site")
