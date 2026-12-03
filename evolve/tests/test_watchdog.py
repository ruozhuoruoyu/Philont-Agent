import json
import os
import tempfile
import unittest
from unittest import mock

from evolve.evolver import watchdog as wd


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.sealed = os.path.join(self.home, "sealed")
        os.makedirs(os.path.join(self.home, "runs", "x"))
        os.makedirs(os.path.join(self.sealed, "runs"))
        self.p = [mock.patch.object(wd, "HOME", self.home), mock.patch.object(wd, "SEALED", self.sealed),
                  mock.patch.object(wd, "NOTIFY_ENV", os.path.join(self.home, "none.env"))]
        for p in self.p:
            p.start()
        self.rows = os.path.join(self.home, "runs", "x", "rows.jsonl")
        open(self.rows, "w").close()

    def tearDown(self):
        for p in self.p:
            p.stop()
        self.tmp.cleanup()

    def add(self, *rows):
        with open(self.rows, "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_crash_rows_are_infra_failures(self):
        self.assertTrue(wd.is_infra_failure({"outcome": None, "sec": 5.7, "steps": 0}))
        self.assertTrue(wd.is_infra_failure({"error": "agent did not start"}))
        self.assertFalse(wd.is_infra_failure({"outcome": "response", "sec": 300, "steps": 20}))
        self.assertFalse(wd.is_infra_failure({"outcome": "response", "sec": 190, "steps": 0}))

    def test_only_new_rows_count(self):
        self.add(*[{"outcome": None, "sec": 5, "steps": 0}] * 9)  # old crashes, before the watchdog started
        st = {}
        wd.new_task_rows(st)
        self.assertEqual(st["recent_rows"], [])
        self.add({"outcome": "response", "sec": 300, "steps": 20})
        self.assertEqual(len(wd.new_task_rows(st)), 1)

    def test_corrupt_scores_stop_the_run(self):
        st = {}
        with mock.patch.object(wd, "active_units", return_value=["rsi-steps3.service"]), \
                mock.patch.object(wd, "host_problem", return_value=""), \
                mock.patch.object(wd, "stop_run") as stop:
            wd.tick(st)
            self.add(*[{"outcome": None, "sec": 5, "steps": 0}] * 5, *[{"outcome": "response", "sec": 300, "steps": 9}] * 5)
            wd.tick(st)
        stop.assert_called_once()
        with open(os.path.join(self.home, "alerts.log")) as f:
            self.assertIn("STOPPED the run", f.read())

    def test_step_results_are_reported_once(self):
        log = os.path.join(self.home, "steps.log")
        open(log, "w").close()
        st = {}
        with mock.patch.object(wd, "active_units", return_value=[]):
            wd.tick(st)
            with open(log, "a") as f:
                f.write('[2026-12-04 09:00:00] step 1: {"result": "rejected", "gate": "screen"}\n')
            wd.tick(st)
            wd.tick(st)
        with open(os.path.join(self.home, "alerts.log")) as f:
            self.assertEqual(f.read().count("step 1: rejected at screen"), 1)


if __name__ == "__main__":
    unittest.main()
