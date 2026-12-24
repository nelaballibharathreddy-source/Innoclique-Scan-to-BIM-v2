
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
import threading
import time
import uuid
from multiprocessing.connection import wait as _wait_for_workers
from typing import Any, Iterator

from .streaming_geometry_extractor import stream_pdf_geometry_to_json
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
    for name in (sidecar, sidecar + ".streaming.tmp"):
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
        values = list(ijson.items(stream, "summary"))

    return values[0] if values else {}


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
            write_json_atomic(target, report)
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
