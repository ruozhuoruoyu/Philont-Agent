import json
import os
import tempfile
import unittest

from evolve.evolver import supervisor as sv


def h(result, gate=None, files=(), flipped=None, screen=False):
    return {"result": result, "gate": gate, "files": list(files), "verify_flipped": flipped, "reached_screen": screen}


PEL = "server/src/plan_execute_loop.ts"
TEST = "server/tests/plan_loop_rules.test.ts"


class Rules(unittest.TestCase):
    def test_no_output_streak_stops(self):
        hist = [h("rejected", "review", [PEL], True), h("no-proposal"), h("rejected", "surface"), h("no-proposal")]
        self.assertEqual([f["rule"] for f in sv.assess(hist)], ["no_output"])

    def test_red_build_streak_stops(self):
        hist = [h("rejected", "code", [PEL])] * 3
        self.assertIn("red_build", [f["rule"] for f in sv.assess(hist)])

    def test_stuck_direction_blocks_source_files_only(self):
        hist = [h("rejected", "review", [PEL, TEST], False), h("no-proposal"),
                h("rejected", "review", [PEL], False), h("rejected", "verify", [PEL, TEST], False)]
        self.assertNotIn("stuck_direction", [x["rule"] for x in sv.assess(hist + [h("no-proposal")])])
        f = [x for x in sv.assess(hist) if x["rule"] == "stuck_direction"]
        self.assertEqual(f[0]["files"], [PEL])
        self.assertEqual(f[0]["action"], "block")

    def test_a_flip_breaks_the_stuck_streak(self):
        hist = [h("rejected", "review", [PEL], False), h("rejected", "code", [PEL], True), h("rejected", "review", [PEL], False)]
        self.assertNotIn("stuck_direction", [x["rule"] for x in sv.assess(hist)])

    def test_host_problem_stops(self):
        self.assertEqual(sv.assess([], "/dev/null broken")[0]["action"], "stop")

    def test_idle_stops_after_long_streak(self):
        hist = [h("rejected", "review", [f"server/src/f{i}.ts"], False) for i in range(sv.IDLE_STOP)]
        self.assertIn("idle", [x["rule"] for x in sv.assess(hist)])


class AfterStep(unittest.TestCase):
    def test_block_applied_counted_down_and_stop_written(self):
        with tempfile.TemporaryDirectory() as home:
            state = {}
            saved = []
            row = {"candidate": {"diff": f"diff --git a/{PEL} b/{PEL}\n"}, "gates": [{"gate": "verify", "passed": False}]}
            for _ in range(sv.STUCK_PATCHES):
                stop = sv.after_step(home, state, saved.append, {"result": "rejected", "gate": "review", "id": "c"}, 0, row)
            self.assertIsNone(stop)
            self.assertEqual(state["supervisor_blocks"], {PEL: sv.BLOCK_STEPS})
            self.assertIn("blocked by the supervisor", sv.blocked_reason(state, [PEL]))
            self.assertEqual(sv.blocked_reason(state, ["server/src/other.ts"]), "")
            sv.after_step(home, state, saved.append, {"result": "no-proposal"}, 0, None)
            self.assertEqual(state["supervisor_blocks"][PEL], sv.BLOCK_STEPS - 1)
            stop = sv.after_step(home, state, saved.append, {"result": "no-proposal"}, 0, None, host_problem="x")
            self.assertEqual(stop["rule"], "host")
            self.assertTrue(os.path.exists(os.path.join(home, "SUPERVISOR_ALERT")))


class Versioning(unittest.TestCase):
    def test_only_steps_under_the_current_evolver_count(self):
        old = [dict(h("no-proposal"), evolver="a")] * 5
        self.assertEqual([x["rule"] for x in sv.assess(old)], ["no_output"])
        self.assertEqual(sv.assess(old + [dict(h("no-proposal"), evolver="b")]), [])


class Harm(unittest.TestCase):
    def test_two_measured_losses_on_one_file_block_it(self):
        hist = [h("rejected", "sealed", [PEL], True, True), h("rejected", "code", [PEL]), h("no-proposal"),
                h("rejected", "screen", [PEL, TEST], True, True)]
        f = [x for x in sv.assess(hist) if x["rule"] == "harmful_direction"]
        self.assertEqual(f[0]["files"], [PEL])

    def test_one_loss_or_different_files_do_not(self):
        self.assertFalse([x for x in sv.assess([h("rejected", "screen", [PEL], True, True)]) if x["rule"] == "harmful_direction"])
        hist = [h("rejected", "sealed", ["server/src/a.ts"], True, True), h("rejected", "screen", [PEL], True, True)]
        self.assertFalse([x for x in sv.assess(hist) if x["rule"] == "harmful_direction"])
