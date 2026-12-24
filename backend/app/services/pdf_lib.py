"""
PyMuPDF (the PDF library), loaded the first time a PDF is read.

The modules that read PDFs import it from here instead of at the top of the module, so the server starts, and
everything that does not read a PDF (DXF/DWG/IFC models, the scan check, the BIM export, room from photos) works,
even when PyMuPDF is missing or Windows will not load its DLL: on a fresh copy of the project Windows Smart App Control
(Windows Security > App & browser control) can block it with "An Application Control policy has blocked this file".
Reading a PDF then fails with a message that says so, instead of the whole server failing to start.

    from .pdf_lib import pymupdf          # or: from .pdf_lib import pymupdf as fitz
    doc = pymupdf.open(path)              # PyMuPDF is imported here, on first use
"""

from __future__ import annotations

_module = None
_error: Exception | None = None

HELP = ("PDF drawings cannot be read on this computer because the PDF library (PyMuPDF) did not load. "
        "If Windows says 'An Application Control policy has blocked this file', Smart App Control blocked it: turn it "
        "off in Windows Security > App & browser control > Smart App Control, or run setup_innoclique.ps1 again. "
        "DXF, DWG and IFC files, the scan check and the BIM export still work.")


def load():
    """The pymupdf module; RuntimeError with HELP when it cannot be loaded."""
    global _module, _error
    if _module is not None:
        return _module
    if _error is None:
        try:
            import pymupdf as module
        except Exception as exc:  # ImportError, or OSError when Windows blocks the DLL
            _error = exc
        else:
            _module = module
            return module
    raise RuntimeError(f"{HELP} ({type(_error).__name__}: {_error})") from _error


def available() -> bool:
    try:
        load()
        return True
    except RuntimeError:
        return False


class _LazyModule:
    """Stands in for the pymupdf module: the first attribute used (pymupdf.open, pymupdf.Rect...) imports it."""

    def __getattr__(self, name):
        return getattr(load(), name)

    def __repr__(self):
        return "<PyMuPDF, loaded on first use>"


pymupdf = _LazyModule()
