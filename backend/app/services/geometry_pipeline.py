
"""Incremental, disk-backed Stage 5.0 geometry pipeline.

Preserves the project-level report schema (drawings[] / failed[]) while
reading existing drawing records one at a time and streaming the report to disk.
Only one drawing record is materialized at a time; primitive arrays are streamed
by the standalone extractor and the JSON writer.
"""

from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
import hashlib
import json
import logging
import multiprocessing
import os
import re
import shutil
import threading
import time
import uuid
from multiprocessing.connection import wait as _wait_for_workers
from typing import Any, Iterator

from .streaming_geometry_extractor import _index_value, metadata_path_for, stream_pdf_geometry_to_json
from .geometry_stream_writer import write_json_atomic


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def _iter_array_items(path: Path, prefix: str) -> Iterator[dict]:
    """Yield objects from a top-level JSON array without loading the report."""
    if not path.is_file():
        return

    try:
        import ijson
    except ImportError as exc:
        raise RuntimeError(
            "Incremental Stage 5.0 report reading requires ijson. "
            "Install it with: pip install ijson"
        ) from exc

    with path.open("rb") as stream:
        yield from ijson.items(stream, prefix)


def _iter_drawing_metadata(path: Path) -> Iterator[dict]:
    """Yield drawing IDs, source hashes and summaries without building geometry."""
    if not path.is_file():
        return

    try:
        import ijson
        from ijson.common import ObjectBuilder
    except ImportError as exc:
        raise RuntimeError(
            "Incremental report reading requires ijson. "
            "Install it with: pip install ijson"
        ) from exc

    with path.open("rb") as stream:
        current = None
        summary_builder = None

        for prefix, event, value in ijson.parse(stream):

            if prefix == "drawings.item" and event == "start_map":
                current = {}
                summary_builder = None
                continue

            if current is None:
                continue

            if summary_builder is not None:
                summary_builder.event(event, value)

                if (
                    prefix == "drawings.item.summary"
                    and event == "end_map"
                ):
                    current["summary"] = summary_builder.value
                    summary_builder = None

                continue

            if prefix == "drawings.item.drawing_id":
                if event in ("string", "number"):
                    current["drawing_id"] = str(value)

            elif prefix == "drawings.item.source_sha256":
                if event == "string":
                    current["source_sha256"] = value
                    current["legacy_record"] = False

            elif prefix == "drawings.item.source.sha256":
                if (
                    event == "string"
                    and not current.get("source_sha256")
                ):
                    current["source_sha256"] = value
                    # Only an older extractor wrote the hash here (and capped each page at 50,000 primitives).
                    current["legacy_record"] = True

            elif (
                prefix == "drawings.item.summary"
                and event == "start_map"
            ):
                summary_builder = ObjectBuilder()
                summary_builder.event(event, value)

            elif (
                prefix == "drawings.item"
                and event == "end_map"
            ):
                yield current
                current = None


LEGACY_PRIMITIVE_CAP = 50000        # the older extractor stopped each page here


def is_legacy_record(item: dict) -> bool:
    """A geometry record written by an older extractor, to be extracted again (it may be truncated)."""
    summary = item.get("summary") or {}
    return bool(item.get("legacy_record")) or int(summary.get("vector_primitive_count") or 0) == LEGACY_PRIMITIVE_CAP


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
        return value if value > 0 else default
    except ValueError:
        return default


# PDFs extracted at the same time (each in its own process). Override with INNOCLIQUE_EXTRACTION_WORKERS
# (use 1-2 on a computer with little memory: a heavy plant drawing can need several GB on its own).
MAX_EXTRACTION_WORKERS = int(_env_number("INNOCLIQUE_EXTRACTION_WORKERS", 6))
# A single PDF that takes longer than this is stopped and reported as failed so the run moves on instead of
# waiting forever. Override with INNOCLIQUE_PDF_TIMEOUT_SECONDS.
EXTRACTION_TIMEOUT_SECONDS = _env_number("INNOCLIQUE_PDF_TIMEOUT_SECONDS", 30 * 60)
STALE_TEMP_SECONDS = 2 * 3600      # a per-PDF temp file this old was left by an interrupted run

log = logging.getLogger("innoclique.geometry")

# Progress events for whoever started the extraction on this thread (the automatic pipeline shows them on the
# page). Events: {"phase": "start"|"pdf"|"merge", ...}. A listener must never be able to break an extraction.
_listener = threading.local()


def set_progress_listener(callback) -> None:
    """Receive progress events from extractions started on THIS thread (None to stop)."""
    _listener.callback = callback


def set_run_token(token: str | None) -> None:
    """Mark the extractions started on THIS thread as one run (one click of Generate).

    A PDF that crashed or timed out is not a property of the file (memory, timeout), so it is skipped for the rest
    of the run that failed it but tried again on the next run. Without a token it is tried again on every call.
    """
    _listener.run_token = token


def _emit(event: dict) -> None:
    callback = getattr(_listener, "callback", None)
    if callback is None:
        return
    try:
        callback(event)
    except Exception:
        log.exception("progress listener failed")


def _remove_stale_temp_files(artifacts_dir: Path) -> int:
    """Delete per-PDF extraction files left behind by an interrupted run (they can add up to gigabytes)."""
    import time

    removed = 0
    cutoff = time.time() - STALE_TEMP_SECONDS
    for path in artifacts_dir.glob(".stage5_stream_*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:                           # in use or already gone: leave it
            continue
    return removed


class _WorkerFailure(Exception):
    """An extraction that failed in a worker; its message is already "ErrorType: detail"."""


def _extract_one(job: tuple[str, str, str | None, str | None]) -> dict:
    """Extract one PDF to its own JSON file; returns only what the caller checks (picklable for a worker)."""
    source, sidecar, drawing_id, filename = job
    try:
        extraction = stream_pdf_geometry_to_json(Path(source), Path(sidecar), drawing_id=drawing_id, filename=filename)
        return {"ok": True, "source_sha256": extraction.get("source_sha256")}
    except Exception as exc:                      # reported per drawing, like a sequential failure
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def _worker_main(job, connection) -> None:
    """Entry point of one worker process: extract one PDF and send the small result back."""
    try:
        outcome = _extract_one(job)
    except BaseException as exc:                  # even a MemoryError must come back as a reported failure
        outcome = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        connection.send(outcome)
    finally:
        connection.close()


def _discard_partial_output(sidecar: str) -> None:
    """Remove what a stopped worker left behind (the sidecar and the writer's temporary file)."""
    for name in (sidecar, sidecar + ".streaming.tmp", str(metadata_path_for(sidecar)),
                 str(metadata_path_for(sidecar)) + ".tmp"):
        try:
            Path(name).unlink(missing_ok=True)
        except OSError:
            pass


def _run_isolated(jobs: list, indexes: list[int], workers: int, timeout: float, finished,
                  target=None) -> dict[int, dict]:
    """Run jobs[i] for i in indexes, each in its OWN process, at most `workers` at once.

    Unlike a shared process pool, one PDF that crashes (out of memory, a PyMuPDF fault) or hangs only loses
    that PDF: its process is killed after `timeout` seconds and the others carry on. Returns {index: outcome};
    an outcome is {"ok": True, ...} or {"ok": False, "reason": ..., "crashed"/"timed_out": True}.
    """
    target = target or _worker_main
    context = multiprocessing.get_context("spawn")      # same on every OS; no inherited locks or threads
    waiting = list(indexes)
    running: dict[int, tuple[Any, Any, float]] = {}
    outcomes: dict[int, dict] = {}

    def settle(index: int, outcome: dict) -> None:
        process, connection, started = running.pop(index)
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join(5)
        try:
            connection.close()
        except OSError:
            pass
        if not outcome.get("ok"):
            _discard_partial_output(jobs[index][1])
        outcomes[index] = outcome
        finished(index, outcome, time.monotonic() - started)

    while waiting or running:
        while waiting and len(running) < workers:
            index = waiting.pop(0)
            receiver, sender = context.Pipe(duplex=False)
            process = context.Process(target=target, args=(jobs[index], sender), daemon=True,
                                      name=f"pdf-extract-{index}")
            try:
                process.start()
            except OSError as exc:                    # cannot start a process here: do this PDF in this process
                receiver.close()
                sender.close()
                log.warning("could not start a worker (%s); extracting %s in-process", exc, jobs[index][3])
                started = time.monotonic()
                outcomes[index] = _extract_one(jobs[index])
                finished(index, outcomes[index], time.monotonic() - started)
                continue
            sender.close()                            # the child holds its end; ours must close so EOF is seen
            running[index] = (process, receiver, time.monotonic())

        if not running:
            continue
        _wait_for_workers([connection for _, connection, _ in running.values()], timeout=1.0)

        for index in list(running):
            process, connection, started = running[index]
            outcome = None
            try:
                if connection.poll():
                    outcome = connection.recv()
            except (EOFError, OSError):
                outcome = None
            if outcome is None and not process.is_alive():
                try:                                  # the result may have arrived just as the process exited
                    if connection.poll():
                        outcome = connection.recv()
                except (EOFError, OSError):
                    outcome = None
                if outcome is None:
                    outcome = {"ok": False, "crashed": True,
                               "reason": f"the extraction process stopped unexpectedly (exit code {process.exitcode}; "
                                         "possibly out of memory on a very large drawing)"}
            elif outcome is None and time.monotonic() - started > timeout:
                process.kill()
                outcome = {"ok": False, "timed_out": True,
                           "reason": f"stopped after {(f'{timeout / 60:.0f} minutes' if timeout >= 120 else f'{timeout:.0f} seconds')} without finishing "
                                     "(a very large or damaged drawing)"}
            if outcome is not None:
                settle(index, outcome)
    return outcomes


def _extract_all(jobs: list[tuple[str, str, str | None, str | None]]) -> list[dict]:
    """Extract PDFs in parallel, each in its own process (results in job order).

    Every PDF ends as a result: extracted, or failed with the reason. Nothing here can wait forever, and a PDF
    that crashed its process is retried once on its own (it may only have run out of memory next to the others).
    """
    if not jobs:
        return []
    workers = min(len(jobs), MAX_EXTRACTION_WORKERS, max(1, (os.cpu_count() or 2) - 2))
    total, done = len(jobs), 0
    _emit({"phase": "start", "total": total, "workers": workers})

    def finished(index: int, outcome: dict, seconds: float) -> None:
        nonlocal done
        done += 1
        log.info("geometry %d/%d %s: %s in %.0fs", done, total, jobs[index][3],
                 "ok" if outcome.get("ok") else f"FAILED ({outcome.get('reason')})", seconds)
        _emit({"phase": "pdf", "done": done, "total": total, "filename": jobs[index][3],
               "ok": bool(outcome.get("ok")), "seconds": seconds, "reason": outcome.get("reason")})

    outcomes = _run_isolated(jobs, list(range(total)), workers, EXTRACTION_TIMEOUT_SECONDS, finished)

    crashed = [i for i, outcome in outcomes.items() if outcome.get("crashed")]
    if crashed and workers > 1:
        log.warning("retrying %d PDF(s) one at a time after their process stopped unexpectedly", len(crashed))
        done -= len(crashed)                          # they are counted again when the retry settles
        outcomes.update(_run_isolated(jobs, crashed, 1, EXTRACTION_TIMEOUT_SECONDS, finished))
    return [outcomes[i] for i in range(total)]


METADATA_INDEX_NAME = "drawing_geometry_stage5_metadata_index.json"    # written by scale_calibration
FAILURES_INDEX_NAME = "drawing_geometry_stage5_failures.json"


def _current_companion(target: Path, name: str) -> dict | None:
    """A small file kept next to the geometry artifact, if it was made from the artifact as it is now."""
    try:
        stat = target.stat()
        cached = json.loads((target.parent / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(cached, dict) and cached.get("source_size_bytes") == stat.st_size
            and cached.get("source_mtime_ns") == stat.st_mtime_ns):
        return cached
    return None


def _drawing_metadata(target: Path) -> Iterator[dict]:
    """
    Each drawing's id, hash and summary. The artifact can be gigabytes (minutes to read through), so the small
    metadata index is used while it matches the artifact.
    """
    index = _current_companion(target, METADATA_INDEX_NAME)
    if index is None or not isinstance(index.get("drawings"), list):
        yield from _iter_drawing_metadata(target)
        return
    for item in index["drawings"]:
        source = item.get("source")
        nested = source.get("sha256") if isinstance(source, dict) else None
        yield {
            "drawing_id": item.get("drawing_id"),
            "source_sha256": item.get("source_sha256") or nested,
            # Only an older extractor wrote the hash inside "source" alone.
            "legacy_record": not item.get("source_sha256") and bool(nested),
            "summary": item.get("summary") or {},
        }


OFFSETS_INDEX_NAME = "drawing_geometry_stage5_offsets.json"
_COPY_CHUNK = 8 * 1024 * 1024
_DRAWING_START = b'{"schema_version":"'
_DRAWING_HEAD = re.compile(rb'\{"schema_version":"[^"\\]*","stage":"5\.0","drawing_id":(null|"(?:[^"\\]|\\.)*")')


def _scan_drawing_ranges(target: Path) -> list[dict]:
    """Find where each drawing record starts and ends in an artifact written without an offsets file.

    Every drawing record is written as {"schema_version":"...","stage":"5.0","drawing_id":...; inside JSON
    strings a quote is always escaped, so that byte pattern only occurs where a record starts. The pattern
    search runs in C (bytes.find), so a multi-gigabyte artifact is scanned in seconds, without parsing it.
    Raises ValueError when the layout is not what this expects; the caller then uses the slow merge.
    """
    size = target.stat().st_size
    with target.open("rb") as stream:
        head = stream.read(4 * 1024 * 1024)
        marker = head.find(b'"drawings":[')
        if marker < 0:
            raise ValueError("drawings array not found near the start of the artifact")
        array_start = marker + len(b'"drawings":[')
        tail_size = min(size, 64 * 1024 * 1024)
        stream.seek(size - tail_size)
        tail = stream.read(tail_size)
        tail_marker = tail.rfind(b'],"failed":')
        if tail_marker < 0:
            raise ValueError("end of the drawings array not found")
        array_end = size - tail_size + tail_marker

        if array_end == array_start:
            return []

        starts: list[tuple[int, str | None]] = []
        overlap = 4096
        position = array_start
        while position < array_end:
            stream.seek(position)
            block = stream.read(min(_COPY_CHUNK * 4, array_end - position) + overlap)
            limit = min(len(block), array_end - position)
            found = block.find(_DRAWING_START)
            while 0 <= found < limit:
                match = _DRAWING_HEAD.match(block, found)
                if match:
                    starts.append((position + found, json.loads(match.group(1).decode("utf-8"))))
                found = block.find(_DRAWING_START, found + 1)
            position += limit

        if not starts or starts[0][0] != array_start:
            raise ValueError("the first drawing record is not where the drawings array starts")

        ranges = []
        for number, (start, drawing_id) in enumerate(starts):
            end = starts[number + 1][0] - 1 if number + 1 < len(starts) else array_end
            stream.seek(end - 1)
            closing = stream.read(2)
            if closing[:1] != b"}" or (number + 1 < len(starts) and closing[1:2] != b","):
                raise ValueError(f"drawing record {number + 1} does not end where the next one starts")
            ranges.append({"drawing_id": drawing_id, "start": start, "end": end})
    return ranges


def _old_drawing_ranges(target: Path) -> list[dict] | None:
    """Byte range of every drawing in the current artifact, or None when they cannot be found safely."""
    if not target.is_file():
        return []
    saved = _current_companion(target, OFFSETS_INDEX_NAME)
    if saved is not None and isinstance(saved.get("drawings"), list):
        return saved["drawings"]
    try:
        started = time.monotonic()
        ranges = _scan_drawing_ranges(target)
        index = _current_companion(target, METADATA_INDEX_NAME)
        if index is not None and isinstance(index.get("drawings"), list):
            expected = [str(item.get("drawing_id") or "") for item in index["drawings"]]
            if expected != [str(item.get("drawing_id") or "") for item in ranges]:
                raise ValueError("the drawing records found do not match the metadata index")
        log.info("found %d drawing record(s) in the geometry artifact in %.1fs", len(ranges),
                 time.monotonic() - started)
        return ranges
    except (OSError, ValueError) as exc:
        log.warning("geometry artifact layout not recognised (%s); using the slow merge", exc)
        return None


def _copy_range(source, out, length: int) -> None:
    while length > 0:
        chunk = source.read(min(_COPY_CHUNK, length))
        if not chunk:
            raise ValueError("the geometry artifact ended early while copying a drawing")
        out.write(chunk)
        length -= len(chunk)


def _copy_sidecar_record(sidecar: Path, out, source_hash: str | None) -> None:
    """Copy one extracted drawing's JSON object as it is, adding "source_sha256" as its last key.

    This is the same record the slow merge produced by loading the whole file and writing it out again.
    """
    size = sidecar.stat().st_size
    with sidecar.open("rb") as stream:
        first = stream.read(1)
        stream.seek(max(0, size - 64))
        ending = stream.read()
        closing = len(ending.rstrip())
        if first != b"{" or not closing or ending[closing - 1:closing] != b"}":
            raise ValueError(f"extracted drawing file is not a JSON object: {sidecar.name}")
        body_length = size - len(ending) + closing - 1          # everything before the closing brace
        stream.seek(0)
        _copy_range(stream, out, body_length)
    if source_hash is not None:
        out.write(b"," if body_length > 1 else b"")
        out.write(b'"source_sha256":' + json.dumps(source_hash).encode("utf-8"))
    out.write(b"}")


def _plain_number(value: Any):
    from decimal import Decimal
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _write_companion(target: Path, name: str, data: dict) -> None:
    """A small file next to the artifact, tagged with the artifact's size and time so stale copies are ignored."""
    try:
        stat = target.stat()
        path = target.parent / name
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(
            {"source_size_bytes": stat.st_size, "source_mtime_ns": stat.st_mtime_ns, **data},
            ensure_ascii=False, default=_plain_number), encoding="utf-8")
        os.replace(temporary, path)
    except (OSError, TypeError, ValueError):
        log.warning("could not write %s next to the geometry artifact", name, exc_info=True)


def _merge_report_fast(target: Path, report: dict, old_ranges: list[dict], replaced_ids: set[str],
                       sidecars: list[tuple[str, Path]], source_hashes: dict[str, str]) -> list[dict]:
    """Write the project report by copying each drawing's bytes instead of parsing and re-encoding them.

    Kept drawings are copied from the current artifact and new ones from their extraction files, so a merge
    costs about one disk copy (seconds per gigabyte) instead of a full JSON re-serialization (many minutes).
    Returns the new byte range of every drawing.
    """
    temporary = target.with_name(target.name + ".streaming.tmp")
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=_plain_number)
    ranges: list[dict] = []
    try:
        with temporary.open("wb") as out:
            out.write(b"{")
            for number, (key, value) in enumerate(report.items()):
                if number:
                    out.write(b",")
                out.write(encoder.encode(key).encode("utf-8") + b":")
                if key != "drawings":
                    out.write(encoder.encode(value).encode("utf-8"))
                    continue
                out.write(b"[")
                if old_ranges:
                    with target.open("rb") as old:
                        for item in old_ranges:
                            if str(item.get("drawing_id") or "") in replaced_ids:
                                continue
                            if ranges:
                                out.write(b",")
                            start = out.tell()
                            old.seek(int(item["start"]))
                            _copy_range(old, out, int(item["end"]) - int(item["start"]))
                            ranges.append({"drawing_id": item.get("drawing_id"), "start": start, "end": out.tell()})
                for drawing_id, sidecar in sidecars:
                    if ranges:
                        out.write(b",")
                    start = out.tell()
                    _copy_sidecar_record(sidecar, out, source_hashes.get(drawing_id))
                    ranges.append({"drawing_id": drawing_id or None, "start": start, "end": out.tell()})
                out.write(b"]")
            out.write(b"}")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return ranges


def _record_without_primitives(raw: bytes) -> dict | None:
    """One drawing record without its pages' primitive arrays, read from its bytes.

    Each page is written as ...,"primitives":[...],"text_spans":... ; cutting those arrays out leaves a small
    JSON object that the C json parser reads at once (values as json.load gives them). None when the record
    is not laid out that way.
    """
    parts, position = [], 0
    while True:
        cut = raw.find(b',"primitives":[', position)
        if cut < 0:
            break
        resume = raw.find(b'],"text_spans":', cut)
        if resume < 0:
            return None
        parts.append(raw[position:cut])
        position = resume + 1
    parts.append(raw[position:])
    try:
        value = json.loads(b"".join(parts))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _record_metadata(raw: bytes) -> dict | None:
    """One drawing record's metadata, as the metadata index stores it (whole numbers as ints)."""
    value = _record_without_primitives(raw)
    return _index_value(value) if value is not None else None


def iter_drawings_without_primitives(target: str | Path) -> Iterator[dict] | None:
    """Every drawing record of the artifact, in order, without its pages' primitive arrays.

    For steps that need only page sizes, text spans and candidates: a few seconds instead of parsing the whole
    multi-gigabyte artifact. Values are those json.load gives (the same as ijson with use_float=True). None when
    the drawing records cannot be located; the caller then streams the artifact as before.
    """
    target = Path(target)
    ranges = _old_drawing_ranges(target)
    if ranges is None:
        return None

    def records() -> Iterator[dict]:
        with target.open("rb") as stream:
            for item in ranges:
                stream.seek(int(item["start"]))
                raw = stream.read(int(item["end"]) - int(item["start"]))
                record = _record_without_primitives(raw)
                if record is None:                        # unusual layout: parse this one record whole
                    record = json.loads(raw)
                    for page in record.get("pages") or []:
                        if isinstance(page, dict):
                            page.pop("primitives", None)
                yield record

    return records()


def _ensure_metadata_index(target: Path) -> None:
    """Write the drawing metadata index for an artifact that has none (one quick pass, no JSON parsing of
    primitives), so later steps do not have to parse the whole multi-gigabyte artifact for it."""
    if not target.is_file() or _current_companion(target, METADATA_INDEX_NAME) is not None:
        return
    ranges = _old_drawing_ranges(target)
    if not ranges:
        return
    started = time.monotonic()
    records = []
    if max(int(item["end"]) - int(item["start"]) for item in ranges) > 1024 * 1024 * 1024:
        return                                       # a drawing over 1 GB: leave the index to scale_calibration
    with target.open("rb") as stream:
        for item in ranges:
            stream.seek(int(item["start"]))
            record = _record_metadata(stream.read(int(item["end"]) - int(item["start"])))
            if record is None:
                log.info("drawing metadata index left to be rebuilt later (unrecognised record layout)")
                return
            records.append(record)
    _write_companion(target, METADATA_INDEX_NAME, {
        "schema_version": "1.0.0",
        "source_artifact": target.name,
        "generated_at": _utc_now(),
        "drawings": records,
    })
    log.info("drawing metadata index written for %d drawing(s) in %.1fs", len(records), time.monotonic() - started)


def _metadata_records(old_index: dict | None, ranges: list[dict], sidecars: list[tuple[str, Path]]) -> list | None:
    """Every drawing's metadata in artifact order, from the previous index and the new metadata files.

    None when anything is missing; the index is then rebuilt from the artifact the first time it is needed.
    """
    new_ids = {drawing_id for drawing_id, _ in sidecars}
    old_by_id: dict[str, dict] = {}
    if old_index is not None:
        for item in old_index.get("drawings") or []:
            key = str(item.get("drawing_id") or "")
            if key in old_by_id:
                return None
            old_by_id[key] = item
    sidecar_by_id = {drawing_id: sidecar for drawing_id, sidecar in sidecars}
    records = []
    for item in ranges:
        key = str(item.get("drawing_id") or "")
        if key in new_ids:
            try:
                records.append(json.loads(metadata_path_for(sidecar_by_id[key]).read_text(encoding="utf-8")))
            except (OSError, ValueError):
                return None
        elif key in old_by_id:
            records.append(old_by_id[key])
        else:
            return None
    return records


def _save_failures(target: Path, failed: list[dict]) -> None:
    """The artifact's failure list in a small file, so the next run need not read the whole artifact for it."""
    try:
        stat = target.stat()
        (target.parent / FAILURES_INDEX_NAME).write_text(json.dumps(
            {"source_size_bytes": stat.st_size, "source_mtime_ns": stat.st_mtime_ns, "failed": failed},
            default=str), encoding="utf-8")
    except OSError:
        pass


def _previous_failures(target: Path) -> list[dict]:
    saved = _current_companion(target, FAILURES_INDEX_NAME)
    if saved is not None and isinstance(saved.get("failed"), list):
        return saved["failed"]
    failed = list(_iter_array_items(target, "failed.item"))
    _save_failures(target, failed)
    return failed


def _previous_indexes(
    target: Path,
) -> tuple[dict[str, str], dict[str, dict]]:
    """Read drawing hashes and cached failure records."""
    drawing_hashes: dict[str, str] = {}
    failures: dict[str, dict] = {}

    if not target.is_file():
        return drawing_hashes, failures

    for item in _drawing_metadata(target):
        drawing_id = str(item.get("drawing_id") or "")

        if drawing_id:
            # A record from the older extractor is re-extracted: its geometry may be truncated.
            drawing_hashes[drawing_id] = "" if is_legacy_record(item) else str(
                item.get("source_sha256") or ""
            )

    for item in _previous_failures(target):
        drawing_id = str(
            item.get("drawing_id") or item.get("filename") or ""
        )

        if drawing_id:
            failures[drawing_id] = item

    return drawing_hashes, failures


def _sidecar_summary(path: Path) -> dict:
    """Read only a small summary object from one standalone drawing JSON file."""
    try:
        import ijson
    except ImportError as exc:
        raise RuntimeError(
            "Install ijson with: pip install ijson"
        ) from exc

    with path.open("rb") as stream:
        # The summary is written near the start of the file: stop at it instead of parsing the whole drawing
        # (tens of megabytes of primitives) looking for more matches.
        value = next(iter(ijson.items(stream, "summary")), None)

    return value if isinstance(value, dict) else {}


def _load_one_drawing(path: Path) -> dict:
    """Load one drawing at a time when the project report writer consumes it."""
    with path.open("r", encoding="utf-8") as stream:
        value = json.load(stream)

    if not isinstance(value, dict):
        raise ValueError(
            f"Streaming extractor produced an invalid drawing object: {path}"
        )

    return value


def _report_summary(
    records: list[dict],
    previous_path: Path,
    replaced_ids: set[str],
    new_sidecars: list[tuple[str, Path]],
    failed: list[dict],
    newly_processed: int,
    batch_size: int,
) -> dict:
    """Summarize retained and newly extracted drawings without double-counting failures."""
    totals = {
        "page_count": 0,
        "vector_path_count": 0,
        "vector_primitive_count": 0,
        "text_span_count": 0,
        "dimension_candidate_count": 0,
        "level_candidate_count": 0,
    }

    extracted_count = 0
    processed_ids: set[str] = set()

    # Keep previous successful geometry unless it was successfully replaced.
    for item in (_drawing_metadata(previous_path) if previous_path.is_file() else ()):
        drawing_id = str(item.get("drawing_id") or "")

        if not drawing_id or drawing_id in replaced_ids:
            continue

        if not is_legacy_record(item):
            processed_ids.add(drawing_id)
        summary = item.get("summary") or {}
        extracted_count += 1

        for key in totals:
            totals[key] += int(summary.get(key, 0) or 0)

    # Include newly extracted drawings and their summaries.
    for drawing_id, sidecar in new_sidecars:
        if drawing_id:
            processed_ids.add(str(drawing_id))

        summary = _sidecar_summary(sidecar)
        extracted_count += 1

        for key in totals:
            totals[key] += int(summary.get(key, 0) or 0)

    # Failed/missing drawings count as processed attempts, but a failed retry
    # of a drawing with retained geometry must not count that drawing twice.
    for item in failed:
        drawing_id = str(
            item.get("drawing_id") or item.get("filename") or ""
        )
        if drawing_id:
            processed_ids.add(drawing_id)

    total = len(records)
    attempted = len(processed_ids)
    remaining = max(total - attempted, 0)

    return {
        "drawing_count": total,
        "processed_count": attempted,
        "extracted_count": extracted_count,
        "newly_processed_count": newly_processed,
        "remaining_count": remaining,
        "failed_count": len(failed),
        **totals,
        "batch_size": batch_size,
    }


def extract_project_geometry(
    project_dir: str | Path,
    project: dict,
    *,
    batch_size: int = 1,
    filename: str | None = None,
) -> dict:
    """Process pending/changed PDFs and persist a cumulative streaming report.

    Existing drawing objects are read one at a time. New drawings are first
    extracted to temporary standalone JSON sidecars. The final project report is
    written atomically while drawing records are yielded one at a time.
    """

    if not isinstance(batch_size, int) or not 1 <= batch_size <= 25:
        raise ValueError("batch_size must be an integer between 1 and 25")

    root = Path(project_dir)
    drawings_dir = root / "drawings"
    artifacts_dir = root / "artifacts"
    target = artifacts_dir / "drawing_geometry_stage5.json"

    artifacts_dir.mkdir(parents=True, exist_ok=True)

    _remove_stale_temp_files(artifacts_dir)
    try:
        _ensure_metadata_index(target)
    except (OSError, ValueError):
        log.warning("could not index the existing geometry artifact", exc_info=True)
    drawing_hashes, cached_failures = _previous_indexes(target)
    previous_failures = dict(cached_failures)

    records = project.get("drawings", [])

    if not isinstance(records, list):
        raise ValueError("Project drawings must be a list.")

    if filename:
        exact_matches = [
            item
            for item in records
            if str(item.get("filename", "")).casefold()
            == filename.strip().casefold()
        ]

        if not exact_matches:
            raise ValueError(
                f"No project PDF exactly matches filename: {filename}"
            )

        if len(exact_matches) > 1:
            raise ValueError(
                f"More than one project PDF matches filename: {filename}"
            )

        records_to_check = exact_matches
    else:
        records_to_check = records

    missing: list[dict] = []
    pending: list[tuple[dict, Path, str]] = []

    for record in records_to_check:
        drawing_id = str(
            record.get("id")
            or record.get("drawing_id")
            or record.get("filename")
            or ""
        )

        stored = record.get("stored_filename")

        if not stored:
            missing.append({
                "drawing_id": drawing_id,
                "filename": record.get("filename"),
                "reason": "stored_filename is missing",
            })
            continue

        source = drawings_dir / Path(stored).name

        if not source.is_file():
            missing.append({
                "drawing_id": drawing_id,
                "filename": record.get("filename"),
                "reason": (
                    "PDF file is missing from project drawings folder"
                ),
            })
            continue

        source_hash = _sha256_file(source)

        if drawing_hashes.get(drawing_id) == source_hash:
            cached_failures.pop(drawing_id, None)
            continue

        cached = cached_failures.get(drawing_id, {})
        token = getattr(_listener, "run_token", None)
        retry_transient = bool(cached.get("transient")) and (token is None or cached.get("run") != token)

        if cached.get("source_sha256") == source_hash and not retry_transient:
            continue

        pending.append((record, source, source_hash))

    _emit({"phase": "pending", "pending": len(pending), "batch": min(len(pending), batch_size)})

    sidecars: list[tuple[str, Path]] = []
    newly_processed = 0

    # Only successfully extracted drawings may replace existing geometry.
    successful_replaced_ids: set[str] = set()

    new_failures: dict[str, dict] = {}

    try:
        jobs = []
        for record, source, source_hash in pending[:batch_size]:
            drawing_id = str(
                record.get("id")
                or record.get("drawing_id")
                or record.get("filename")
                or ""
            )

            cached_failures.pop(drawing_id, None)

            sidecar = artifacts_dir / (
                f".stage5_stream_{uuid.uuid4().hex}.json"
            )
            jobs.append((record, source, source_hash, drawing_id, sidecar))

        # Each PDF is extracted to its own file, so a batch runs on several CPU cores at once.
        outcomes = _extract_all(
            [(str(source), str(sidecar), drawing_id or None, record.get("filename"))
             for record, source, source_hash, drawing_id, sidecar in jobs]
        )

        for (record, source, source_hash, drawing_id, sidecar), outcome in zip(jobs, outcomes):
            try:
                if not outcome.get("ok"):
                    raise _WorkerFailure(outcome.get("reason") or "extraction failed")

                if outcome.get("source_sha256") != source_hash:
                    raise RuntimeError(
                        "PDF source changed during extraction; "
                        "the generated result was rejected."
                    )

                sidecars.append((drawing_id, sidecar))

                # Mark for replacement only after successful extraction.
                successful_replaced_ids.add(drawing_id)

            except Exception as exc:
                sidecar.unlink(missing_ok=True)
                metadata_path_for(sidecar).unlink(missing_ok=True)

                new_failures[drawing_id] = {
                    "drawing_id": drawing_id,
                    "filename": record.get("filename"),
                    "source_sha256": source_hash,
                    "reason": str(exc) if isinstance(exc, _WorkerFailure) else f"{type(exc).__name__}: {exc}",
                }
                if outcome.get("crashed") or outcome.get("timed_out"):
                    new_failures[drawing_id].update(transient=True, run=getattr(_listener, "run_token", None))

            newly_processed += 1

        # Preserve previous failures for drawings not being retried.
        # Successful retries remove their previous failure records.
        failed_by_id = dict(cached_failures)
        failed_by_id.update(new_failures)

        for item in missing:
            key = str(
                item.get("drawing_id") or item.get("filename") or ""
            )
            failed_by_id.setdefault(key, item)

        failed = list(failed_by_id.values())

        summary = _report_summary(
            records,
            target,
            successful_replaced_ids,
            sidecars,
            failed,
            newly_processed,
            batch_size,
        )

        remaining = summary["remaining_count"]

        status = (
            "completed"
            if remaining == 0
            else (
                "in_progress"
                if summary["processed_count"]
                else "pending"
            )
        )

        def drawing_stream() -> Iterator[dict]:
            # Preserve unchanged and unsuccessfully retried drawings.
            for old_drawing in _iter_array_items(
                target, "drawings.item"
            ):
                old_id = str(old_drawing.get("drawing_id") or "")

                if old_id not in successful_replaced_ids:
                    yield old_drawing

            # Read one newly extracted drawing at a time.
            for _, sidecar_path in sidecars:
                drawing = _load_one_drawing(sidecar_path)

                source_metadata = drawing.get("source")

                nested_hash = (
                    source_metadata.get("sha256")
                    if isinstance(source_metadata, dict)
                    else None
                )

                drawing["source_sha256"] = (
                    drawing.get("source_sha256") or nested_hash
                )

                yield drawing

        report = {
            "schema_version": "0.2.0",
            "stage": "5.0",
            "status": status,
            "project_id": project.get("id"),
            "project_name": project.get("name"),
            "generated_at": _utc_now(),
            "summary": summary,
            "drawings": drawing_stream(),
            "failed": failed,
            "engineering_scope": ["architecture", "structural"],
            "semantic_classification_status": (
                "candidate_geometry_only_not_yet_verified"
            ),
            "processing": {
                "mode": "incremental_cached_batches_streaming",
                "next_action": (
                    "Call POST geometry/extract again to process the next batch"
                    if remaining
                    else "All drawings have been attempted"
                ),
            },
            "limitations": [
                "This milestone extracts PDF-space geometry and positioned text; it does not yet produce a BIM model.",
                "No wall/column/beam semantics are asserted without additional recognition and cross-sheet validation.",
                "Scale remains unresolved until explicitly calibrated from a trustworthy dimension or user-confirmed scale.",
                "Scanned image geometry requires a separate raster/vector recognition stage.",
                "Failed drawings require review; successful extraction does not certify engineering correctness.",
                "PyMuPDF materializes one page's vector path collection; text spans and candidates are retained one page at a time.",
            ],
        }

        # Nothing extracted in this call and no failure changed: the artifact on disk already holds these
        # drawings, and rewriting it would copy every drawing's geometry (gigabytes, many minutes) for nothing.
        if jobs or not target.is_file() or failed_by_id != previous_failures:
            _emit({"phase": "merge", "extracted": len(sidecars), "failed": len(new_failures)})
            started_merge = time.monotonic()
            old_ranges = _old_drawing_ranges(target)
            old_index = _current_companion(target, METADATA_INDEX_NAME) if target.is_file() else None
            if old_ranges is None:
                write_json_atomic(target, report)          # layout not recognised: parse and re-encode
            else:
                source_hashes = {drawing_id: source_hash for _, _, source_hash, drawing_id, _ in jobs}
                ranges = _merge_report_fast(target, report, old_ranges, successful_replaced_ids, sidecars,
                                            source_hashes)
                _write_companion(target, OFFSETS_INDEX_NAME, {"drawings": ranges})
                records = _metadata_records(old_index, ranges, sidecars)
                if records is not None:
                    # The same index scale_calibration builds by reading the whole artifact (minutes per GB).
                    _write_companion(target, METADATA_INDEX_NAME, {
                        "schema_version": "1.0.0",
                        "source_artifact": target.name,
                        "generated_at": _utc_now(),
                        "drawings": records,
                    })
            _save_failures(target, failed)
            log.info("geometry report rewritten in %.0fs (%d new drawing(s), %d failed)",
                     time.monotonic() - started_merge, len(sidecars), len(new_failures))

        return {
            "schema_version": report["schema_version"],
            "stage": report["stage"],
            "status": status,
            "project_id": project.get("id"),
            "project_name": project.get("name"),
            "generated_at": report["generated_at"],
            "summary": summary,
            "failed": failed,
            "engineering_scope": report["engineering_scope"],
            "semantic_classification_status": (
                report["semantic_classification_status"]
            ),
            "processing": report["processing"],
            "limitations": report["limitations"],
            "report_file": str(target),
        }

    finally:
        for _, sidecar in sidecars:
            sidecar.unlink(missing_ok=True)
            metadata_path_for(sidecar).unlink(missing_ok=True)
