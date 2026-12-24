"""
DWG to DXF through the free ODA File Converter.

The converter installs in a versioned folder (C:\\Program Files\\ODA\\ODAFileConverter 26.4.0\\),
which ezdxf's default path does not cover, so the newest installed copy is looked up here
and handed to ezdxf.

An uploaded DWG is kept as it is and converted only when a 3D model is built, and only if it is
a sheet the model uses (a floor or roof plan): converting a sheet takes seconds to a minute, and a
drawing set is mostly sections, elevations and details. Several sheets are converted at once.
ezdxf runs the converter with its window hidden.
"""

from __future__ import annotations

import glob
import hashlib
import os
import shutil
import subprocess
import time
import types
from pathlib import Path
from typing import Any, Callable


def find_odafc() -> str | None:
    """Path of the newest ODAFileConverter.exe on Windows (or the one on PATH elsewhere), or None."""
    import ezdxf

    candidates = []
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        candidates += glob.glob(os.path.join(root, "ODA", "*", "ODAFileConverter.exe"))
    if candidates:
        path = sorted(candidates)[-1]
        ezdxf.options.set("odafc-addon", "win_exec_path", f'"{path}"')
        return path
    from ezdxf.addons import odafc

    return "installed" if odafc.is_installed() else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _link_or_copy(source: Path, target: Path) -> None:
    """target becomes the same file as source (a hard link where the disk allows it, else a copy)."""
    partial = target.with_name(target.stem + ".part.dxf")
    partial.unlink(missing_ok=True)
    try:
        os.link(source, partial)
    except OSError:
        shutil.copyfile(source, partial)
    os.replace(partial, target)


def converted_twin(folder: Path, source: Path) -> Path | None:
    """
    The DXF of the same DWG already converted in any project (the same drawing set uploaded again): found by size,
    then confirmed byte for byte by its SHA-256. None if there is none.
    """
    try:
        size = source.stat().st_size
        own = source.resolve()
    except OSError:
        return None
    digest = None
    for other in Path(folder).parent.glob("*/models/*.dwg"):
        try:
            if other.stat().st_size != size or other.resolve() == own:
                continue
        except OSError:
            continue
        dxf = other.with_suffix(".dxf")
        if not dxf.is_file():
            continue
        digest = digest or _sha256(source)
        if _sha256(other) == digest:
            return dxf
    return None


class _FullSpeedPopen(subprocess.Popen):
    """The converter process, kept out of Windows' power-saving efficiency mode (see app.full_speed)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app import full_speed

        full_speed(getattr(self, "_handle", None))


def _converter_at_full_speed() -> None:
    """ezdxf starts the converter through its module's `subprocess.Popen`: give it the full-speed Popen."""
    from ezdxf.addons import odafc

    if getattr(odafc.subprocess, "Popen", None) is not _FullSpeedPopen:
        shim = types.ModuleType("subprocess")
        shim.__dict__.update(subprocess.__dict__)
        shim.Popen = _FullSpeedPopen
        odafc.subprocess = shim


def dwg_to_dxf(source: Path, target: Path) -> Path:
    """Convert one DWG to DXF (AutoCAD 2018 format); raises if the converter is missing or fails.
    The DXF is written next to the target first and renamed when complete, so an interrupted
    conversion never leaves a half-written DXF that would pass for a converted sheet."""
    if not find_odafc():
        raise RuntimeError("The ODA File Converter is not installed.")
    from ezdxf.addons import odafc

    _converter_at_full_speed()
    target = Path(target)
    partial = target.with_name(target.stem + ".part.dxf")
    partial.unlink(missing_ok=True)
    try:
        odafc.convert(str(source), str(partial), version="R2018", replace=True)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def waiting_dwg(folder: Path, record: dict[str, Any]) -> tuple[Path, Path] | None:
    """(DWG, DXF) of a model record whose DWG has not been converted yet, else None."""
    if record.get("model_type") != "dxf" or not record.get("converted_from"):
        return None
    models = Path(folder) / "models"
    target = models / record["stored_filename"]
    if target.is_file():
        return None
    return models / record["converted_from"], target


def convert_waiting_dwgs(folder: Path, records: list[dict[str, Any]],
                         on_progress: Callable[[int, int, str], None] | None = None) -> dict[str, str]:
    """
    Convert the DWGs of these records that are still waiting, several at once (each conversion is its own
    converter process). Returns {record id: reason} for the ones that could not be converted.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    todo = [(record, *pair) for record in records if (pair := waiting_dwg(folder, record))]
    failed: dict[str, str] = {}
    if not todo:
        return failed
    missing = [record for record, source, _ in todo if not source.is_file()]
    for record in missing:
        failed[record["id"]] = "the uploaded DWG file is missing; upload it again"
    todo = [item for item in todo if item[0]["id"] not in failed]
    # The same DWG converted before (the set uploaded again): take that DXF instead of converting it again.
    for item in list(todo):
        record, source, target = item
        twin = converted_twin(folder, source)
        if twin is not None:
            try:
                _link_or_copy(twin, target)
                todo.remove(item)
                print(f"[models] {record['filename']}: the same DWG was converted before; its DXF is reused", flush=True)
            except OSError:
                pass
    if not todo:
        return failed
    if not find_odafc():
        for record, _, _ in todo:
            failed[record["id"]] = ("the DWG could not be converted: the free ODA File Converter is not installed "
                                    "(or save the sheet as DXF in AutoCAD and upload the .dxf)")
        return failed

    def one(item):
        record, source, target = item
        started = time.monotonic()
        dwg_to_dxf(source, target)
        return time.monotonic() - started

    workers = max(1, min(len(todo), 4, (os.cpu_count() or 2) - 1))
    done = 0
    if on_progress:
        on_progress(0, len(todo), "")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, item): item[0] for item in todo}
        for future in as_completed(futures):
            record = futures[future]
            done += 1
            try:
                seconds = future.result()
                print(f"[models] converted {record['filename']} to DXF in {seconds:.0f} s", flush=True)
            except Exception as exc:  # one sheet that cannot be converted must not stop the others
                failed[record["id"]] = f"the DWG could not be converted to DXF: {exc}"
            if on_progress:
                on_progress(done, len(todo), record["filename"])
    return failed
