"""Regression tests: one bad PDF must never stall or sink the 'Extract vector geometry' step.

Run from the backend folder:   python old_tests/test_extraction_isolation.py      (or: python -m pytest old_tests/test_extraction_isolation.py)

No PyMuPDF is needed: the workers here are stand-ins that behave like a normal PDF, a PDF that crashes its
process (out of memory) and a PDF that never finishes.
"""

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "stage_scripts"))  # the stage scripts
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))  # the backend folder (the app package)

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.services import geometry_pipeline as gp


# Workers must be importable top-level functions: the extraction processes are started with "spawn".
def fake_worker(job, connection):
    source, sidecar, drawing_id, filename = job
    Path(sidecar).write_text("partial")                      # what a half-written extraction leaves behind
    Path(sidecar + ".streaming.tmp").write_text("partial")
    if filename.startswith("crash"):
        os._exit(3)                                          # like the operating system killing the process
    if filename.startswith("hang"):
        time.sleep(600)
    Path(sidecar + ".streaming.tmp").unlink()
    connection.send({"ok": True, "source_sha256": "x"})
    connection.close()


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def jobs(self, names):
        return [(f"{n}.pdf", str(Path(self.tmp.name) / f"{n}.json"), n, n) for n in names]

    def test_crash_and_hang_are_reported_and_the_rest_finish(self):
        jobs = self.jobs(["ok1", "crash1", "hang1", "ok2"])
        events = []
        started = time.monotonic()
        outcomes = gp._run_isolated(jobs, [0, 1, 2, 3], workers=4, timeout=3.0,
                                    finished=lambda i, o, s: events.append((i, o)), target=fake_worker)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 30, "a hanging PDF must not hold the run up beyond its timeout")
        self.assertTrue(outcomes[0]["ok"] and outcomes[3]["ok"])
        self.assertTrue(outcomes[1].get("crashed"))
        self.assertIn("exit code 3", outcomes[1]["reason"])
        self.assertTrue(outcomes[2].get("timed_out"))
        self.assertEqual(len(events), 4, "every PDF ends as exactly one result")

    def test_failed_pdfs_leave_no_partial_files(self):
        jobs = self.jobs(["crash1", "hang1"])
        gp._run_isolated(jobs, [0, 1], workers=2, timeout=2.0, finished=lambda *a: None, target=fake_worker)
        left = sorted(p.name for p in Path(self.tmp.name).iterdir())
        self.assertEqual(left, [], f"partial output was left behind: {left}")

    def test_fewer_workers_than_jobs_still_finishes_all(self):
        jobs = self.jobs([f"ok{i}" for i in range(6)])
        outcomes = gp._run_isolated(jobs, list(range(6)), workers=2, timeout=20.0,
                                    finished=lambda *a: None, target=fake_worker)
        self.assertTrue(all(o["ok"] for o in outcomes.values()))
        self.assertEqual(len(outcomes), 6)

    def test_crashed_pdf_is_retried_once_on_its_own(self):
        calls = []
        real = gp._run_isolated

        def fake_run(jobs, indexes, workers, timeout, finished, target=None):
            calls.append((list(indexes), workers))
            if len(calls) == 1:
                outcomes = {0: {"ok": True}, 1: {"ok": False, "crashed": True, "reason": "memory"}, 2: {"ok": True}}
            else:
                outcomes = {1: {"ok": True}}
            for i, o in outcomes.items():
                finished(i, o, 0.1)
            return outcomes

        gp._run_isolated = fake_run
        events = []
        gp.set_progress_listener(events.append)
        try:
            with mock.patch("os.cpu_count", return_value=8):          # several workers, so a retry alone makes sense
                results = gp._extract_all(self.jobs(["a", "b", "c"]))
        finally:
            gp._run_isolated = real
            gp.set_progress_listener(None)

        self.assertEqual(calls, [([0, 1, 2], min(3, gp.MAX_EXTRACTION_WORKERS, 6)), ([1], 1)])
        self.assertTrue(all(r["ok"] for r in results), "the retry's good result replaces the crash")
        self.assertEqual(events[0]["phase"], "start")
        self.assertEqual(events[-1]["done"], 3, "progress ends at 3 of 3, not 4 of 3")

    def test_no_retry_when_it_already_ran_alone(self):
        calls = []
        real = gp._run_isolated

        def fake_run(jobs, indexes, workers, timeout, finished, target=None):
            calls.append(list(indexes))
            finished(0, {"ok": False, "crashed": True, "reason": "memory"}, 0.1)
            return {0: {"ok": False, "crashed": True, "reason": "memory"}}

        gp._run_isolated = fake_run
        try:
            with mock.patch("os.cpu_count", return_value=2):          # one worker: it already ran alone
                results = gp._extract_all(self.jobs(["a"]))
        finally:
            gp._run_isolated = real
        self.assertEqual(calls, [[0]])
        self.assertFalse(results[0]["ok"])

    def test_a_broken_listener_cannot_break_extraction(self):
        def bad(_event):
            raise RuntimeError("boom")

        gp.set_progress_listener(bad)
        try:
            gp._emit({"phase": "start", "total": 1, "workers": 1})        # must not raise
        finally:
            gp.set_progress_listener(None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
