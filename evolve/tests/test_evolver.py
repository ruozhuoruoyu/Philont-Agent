"""Run: python3 -m unittest discover -s evolve/tests -t .   (from the repository root)"""
import json
import os
import tempfile
import unittest

from evolve.evolver import stats
from evolve.evolver.archive import Archive
from evolve.evolver.surface import (
    changed_files,
    check_candidate,
    env_overrides,
    load_surface,
    matches_never,
)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def diff_for(*paths: str) -> str:
    return "\n".join(f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-x\n+y" for p in paths)


class SurfaceManifest(unittest.TestCase):
    def setUp(self):
        self.s = load_surface()

    def test_every_param_env_exists_in_its_source_file(self):
        # A renamed flag would silently make a candidate a no-op; the manifest must track the code.
        for p in self.s["params"]:
            with open(os.path.join(REPO, p["source"])) as f:
                src = f.read()
            self.assertIn(p["env"], src, f"{p['env']} not found in {p['source']}")

    def test_every_module_path_exists_and_none_is_never_evolvable(self):
        for u in self.s["modules"]["units"]:
            self.assertTrue(os.path.exists(os.path.join(REPO, u["path"])), u["path"])
            self.assertFalse(matches_never(u["path"], self.s["never"]), u["path"])

    def test_param_defaults_are_inside_their_ranges(self):
        for p in self.s["params"]:
            if p["type"] == "int":
                self.assertTrue(p["min"] <= p["default"] <= p["max"], p["id"])
            else:
                self.assertIn(p["default"], p["values"], p["id"])


class SurfaceGate(unittest.TestCase):
    def setUp(self):
        self.s = load_surface()

    def test_param_candidates_are_type_and_range_checked(self):
        self.assertTrue(check_candidate({"kind": "param", "unit": "tool_loop_max", "value": 30}, self.s).ok)
        self.assertFalse(check_candidate({"kind": "param", "unit": "tool_loop_max", "value": 500}, self.s).ok)
        self.assertFalse(check_candidate({"kind": "param", "unit": "tool_loop_max", "value": "30"}, self.s).ok)
        self.assertFalse(check_candidate({"kind": "param", "unit": "tool_loop_max", "value": True}, self.s).ok)
        self.assertTrue(check_candidate({"kind": "param", "unit": "case_replay", "value": "success"}, self.s).ok)
        self.assertFalse(check_candidate({"kind": "param", "unit": "case_replay", "value": "maybe"}, self.s).ok)
        self.assertFalse(check_candidate({"kind": "param", "unit": "nope", "value": 1}, self.s).ok)

    def test_module_units_stay_closed_until_their_phase(self):
        c = {"kind": "diff", "unit": "format_recovery", "diff": diff_for("server/src/format_recovery.ts")}
        self.assertFalse(check_candidate(c, {**self.s, "phase": 1}).ok)  # modules open at phase 2
        self.assertTrue(check_candidate(c, {**self.s, "phase": 2}).ok)
        self.assertEqual(self.s["phase"], 3)  # modules 2026-12-02 (owner: "停，改"); open patches 2026-12-03 (owner: "开始")

    def test_a_diff_may_touch_only_its_own_unit_and_never_the_never_list(self):
        s2 = {**self.s, "phase": 2}
        two = {"kind": "diff", "unit": "format_recovery", "diff": diff_for("server/src/format_recovery.ts", "server/src/viability_gate.ts")}
        self.assertFalse(check_candidate(two, s2).ok)
        sneaky = {"kind": "diff", "unit": "format_recovery", "diff": diff_for("server/src/format_recovery.ts", "evolve/evolver/stats.py")}
        v = check_candidate(sneaky, s2)
        self.assertFalse(v.ok)
        self.assertIn("never", v.reason)
        test_edit = {"kind": "diff", "unit": "format_recovery", "diff": diff_for("server/tests/format_recovery.test.ts")}
        self.assertFalse(check_candidate(test_edit, s2).ok)

    def test_open_patch_rules(self):
        from evolve.evolver.surface import check_open_patch, packages_of
        s3 = self.s
        multi = diff_for("server/src/format_recovery.ts", "agent-memory/src/reflection.ts")
        v = check_candidate({"kind": "patch", "diff": multi}, s3)
        self.assertTrue(v.ok, v.reason)
        self.assertFalse(check_candidate({"kind": "patch", "diff": multi}, {**s3, "phase": 2}).ok)
        self.assertIn("never", check_candidate({"kind": "patch", "diff": diff_for("server/src/x.ts", "evolve/evolver/stats.py")}, s3).reason)
        self.assertIn("outside the open roots", check_candidate({"kind": "patch", "diff": diff_for("web-ui/src/a.ts")}, s3).reason)
        big = "diff --git a/server/src/a.ts b/server/src/a.ts\n--- a/server/src/a.ts\n+++ b/server/src/a.ts\n" + "+x\n" * 401
        self.assertIn("cap", check_candidate({"kind": "patch", "diff": big}, s3).reason)
        perm = "diff --git a/agent-tools/src/runtime/shell.ts b/agent-tools/src/runtime/shell.ts\n--- a/agent-tools/src/runtime/shell.ts\n+++ b/agent-tools/src/runtime/shell.ts\n-  capability: 'execute',\n+  capability: 'read',\n"
        self.assertIn("permission", check_candidate({"kind": "patch", "diff": perm}, s3).reason)
        newtest = "diff --git a/server/tests/n.test.ts b/server/tests/n.test.ts\nnew file mode 100644\n--- /dev/null\n+++ b/server/tests/n.test.ts\n+test('x', () => {});\n"
        v = check_candidate({"kind": "patch", "diff": newtest}, s3)
        self.assertTrue(v.ok, v.reason)
        self.assertIn("adds tests", v.reason)
        edit = "diff --git a/server/tests/o.test.ts b/server/tests/o.test.ts\n--- a/server/tests/o.test.ts\n+++ b/server/tests/o.test.ts\n-  assert.equal(skipped, true);\n+  assert.equal(skipped, false);\n"
        self.assertFalse(check_candidate({"kind": "patch", "diff": edit}, s3).ok)
        v = check_candidate({"kind": "patch", "diff": edit, "test_changes": "o.test.ts pinned the old skip"}, s3)
        self.assertTrue(v.ok)
        self.assertIn("EDITS EXISTING TESTS", v.reason)
        gone = "diff --git a/server/tests/o.test.ts b/server/tests/o.test.ts\ndeleted file mode 100644\n--- a/server/tests/o.test.ts\n+++ /dev/null\n-x\n"
        self.assertIn("deletes", check_candidate({"kind": "patch", "diff": gone, "test_changes": "x"}, s3).reason)
        self.assertEqual(packages_of(["server/src/a.ts", "agent-tools/src/b.ts", "agent-memory/src/c.ts"]),
                         ["agent-memory", "agent-tools", "server"])

    def test_renames_count_both_paths(self):
        d = "diff --git a/server/src/format_recovery.ts b/server/src/other.ts\n"
        self.assertEqual(changed_files(d), ["server/src/format_recovery.ts", "server/src/other.ts"])

    def test_never_globs_match_at_root_and_nested(self):
        never = self.s["never"]
        self.assertTrue(matches_never("package.json", never))
        self.assertTrue(matches_never("server/package.json", never))
        self.assertFalse(matches_never("server/src/x.test.ts", never))  # tests: the open patch's integrity rule
        self.assertTrue(matches_never("server/src/x.test.ts", self.s["open"]["test_paths"]))
        self.assertTrue(matches_never("evolve/surface.json", never))
        self.assertFalse(matches_never("server/src/format_recovery.ts", never))

    def test_env_overrides_only_for_param_candidates(self):
        self.assertEqual(env_overrides({"kind": "param", "unit": "llm_max_tokens", "value": 32000}, self.s), {"PHILONT_LLM_MAX_TOKENS": "32000"})
        self.assertEqual(env_overrides({"kind": "diff", "unit": "format_recovery", "diff": ""}, self.s), {})


def rows(passes: dict[str, bool], difficulty: int = 2, completed: bool = True) -> dict[str, dict]:
    return {t: {"success": ok, "difficulty": difficulty, "completed": completed} for t, ok in passes.items()}


class Stats(unittest.TestCase):
    def test_tgc_sgc_and_false_completion(self):
        r = rows({"aa_1": True, "aa_2": True, "bb_1": True, "bb_2": False})
        self.assertEqual(stats.tgc(r), 75.0)
        self.assertEqual(stats.sgc(r), 50.0)  # scenario aa all pass, bb not
        self.assertEqual(stats.false_completion_rate(r), 25.0)

    def test_paired_counts_only_shared_tasks(self):
        parent = rows({"a_1": True, "a_2": False, "a_3": True, "x_9": True})
        child = rows({"a_1": True, "a_2": True, "a_3": False})
        p = stats.paired(parent, child)
        self.assertEqual((p.n, p.wins, p.losses), (3, 1, 1))
        self.assertEqual(p.delta_pts, 0.0)

    def test_sign_test(self):
        self.assertAlmostEqual(stats.binom_two_sided(0, 0), 1.0)
        self.assertAlmostEqual(stats.binom_two_sided(5, 10), 1.0)
        self.assertLess(stats.binom_two_sided(10, 10), 0.01)

    def test_noise_band_requires_two_runs(self):
        self.assertTrue(stats.noise_band([rows({"a_1": True})]) == float("inf"))
        band = stats.noise_band([rows({"a_1": True, "a_2": True}), rows({"a_1": True, "a_2": False})])
        self.assertEqual(band, 50.0)

    def _pair(self, wins, losses, n=100, group="2"):
        parent = {f"t{i}_1": {"success": i < 50, "difficulty": group} for i in range(n)}
        child = dict((k, dict(v)) for k, v in parent.items())
        flipped_w = [f"t{i}_1" for i in range(50, 50 + wins)]
        flipped_l = [f"t{i}_1" for i in range(0, losses)]
        for t in flipped_w:
            child[t]["success"] = True
        for t in flipped_l:
            child[t]["success"] = False
        return stats.paired(parent, child)

    def test_decide_accepts_a_clear_gain_and_rejects_inside_the_band(self):
        good = self._pair(wins=10, losses=2)
        self.assertTrue(stats.decide([good, good], band_pts=4.0).accept)
        self.assertFalse(stats.decide([good, good], band_pts=9.0).accept)  # +8 pts is inside a 9-pt band

    def test_decide_is_non_compensatory(self):
        p = self._pair(wins=10, losses=2)
        self.assertFalse(stats.decide([p], band_pts=float("inf")).accept)  # unmeasured band never accepts
        self.assertFalse(stats.decide([p], 4.0, parent_cost=100, child_cost=200).accept)  # too costly
        self.assertFalse(stats.decide([p], 4.0, parent_false_completion=10, child_false_completion=20).accept)
        ratio = self._pair(wins=12, losses=7)
        self.assertFalse(stats.decide([ratio], 4.0).accept)  # 12:7 is below 2:1 even though +5 pts

    def test_decide_rejects_a_regressed_difficulty_group(self):
        a = self._pair(wins=12, losses=0, group="1")
        b = self._pair(wins=0, losses=4, group="3")
        d = stats.decide([a, b], band_pts=1.0)
        self.assertFalse(d.accept)
        self.assertTrue(any("regressed" in r for r in d.reasons))


class ArchiveLineage(unittest.TestCase):
    def test_status_history_and_metaproductivity(self):
        with tempfile.TemporaryDirectory() as d:
            a = Archive(os.path.join(d, "archive.jsonl"))
            root = a.add({"kind": "param", "unit": "tool_loop_max", "value": 30}, None, "more room")
            c1 = a.add({"kind": "param", "unit": "tool_loop_max", "value": 40}, root, "even more")
            c2 = a.add({"kind": "param", "unit": "llm_max_tokens", "value": 32000}, root, "thinking room")
            a.record_gate(c1, "surface", True, "ok")
            a.record_gate(c1, "sealed", False, "inside band")
            a.set_status(c2, "accepted")
            self.assertEqual(a.get(c1)["status"], "rejected:sealed")
            self.assertEqual(len(a.get(c1)["gates"]), 2)
            self.assertEqual(a.metaproductivity(root), 0.5)  # 1 of 2 descendants accepted
            self.assertEqual(a.metaproductivity(c2), 0.5)    # no descendants yet
            with open(os.path.join(d, "archive.jsonl")) as f:
                self.assertTrue(all(json.loads(l)["id"] for l in f))  # append-only history


class Protocols(unittest.TestCase):
    def test_every_param_declares_a_known_protocol_and_memory_units_learn_first(self):
        s = load_surface()
        for p in s["params"]:
            self.assertIn(p.get("protocol"), ("fresh", "learn-freeze"), p["id"])
        lf = {p["id"] for p in s["params"] if p["protocol"] == "learn-freeze"}
        self.assertTrue({"case_replay", "case_recall", "skill_recall_no_fill", "learning_admission"} <= lf)

    def test_code_gate_rejects_a_flag_the_parent_does_not_read(self):
        from evolve.evolver.loop import code_gate
        unit = next(p for p in load_surface()["params"] if p["id"] == "learning_admission")
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(code_gate(unit, d)[0])  # snapshot without the file (as 1e3c646)
            os.makedirs(os.path.join(d, "server", "src"))
            with open(os.path.join(d, unit["source"]), "w") as f:
                f.write("export const x = 1;")
            self.assertFalse(code_gate(unit, d)[0])  # file present, flag not read
            with open(os.path.join(d, unit["source"]), "w") as f:
                f.write("process.env.PHILONT_LEARNING_ADMISSION")
            self.assertTrue(code_gate(unit, d)[0])


class Sequential(unittest.TestCase):
    def _runs(self, outcomes):  # outcomes: list of (parent_pass, child_pass) per task, same for both seeds
        ids = [f"t{i}_1" for i in range(len(outcomes))]
        P = [{t: {"success": a, "difficulty": 2, "completed": True, "sec": 100} for t, (a, _) in zip(ids, outcomes)} for _ in range(2)]
        C = [{t: {"success": b, "difficulty": 2, "completed": True, "sec": 100} for t, (_, b) in zip(ids, outcomes)} for _ in range(2)]
        return P, C, ids

    def test_one_sign_per_task_not_per_seed_pairing(self):
        P, C, ids = self._runs([(False, True), (True, False), (True, True)])
        self.assertEqual(stats.task_signs(P, C, ids), [1, -1, 0])

    def test_early_reject_when_the_evidence_is_against(self):
        P, C, ids = self._runs([(True, False)] * 4 + [(True, True)] * 16)
        d = stats.decide_sequential(P, C, ids, 2.0, final=False)
        self.assertEqual(d.state, "reject")

    def test_continue_while_undecided_and_never_accept_below_the_minimum(self):
        P, C, ids = self._runs([(False, True)] * 8 + [(True, True)] * 12)
        self.assertEqual(stats.decide_sequential(P, C, ids, 2.0, final=False).state, "continue")  # 20 < SPRT_MIN_ACCEPT

    def test_accept_needs_the_side_checks_too(self):
        P, C, ids = self._runs([(False, True)] * 12 + [(True, True)] * 50)
        d = stats.decide_sequential(P, C, ids, 2.0, final=False)
        self.assertEqual(d.state, "accept", d.reasons)
        slow = [{t: {**r, "sec": 400} for t, r in c.items()} for c in C]
        d = stats.decide_sequential(P, slow, ids, 2.0, final=False)
        self.assertEqual(d.state, "reject")
        self.assertTrue(any("cost" in r for r in d.reasons))

    def test_end_of_pool_undecided_is_rejected_as_inconclusive(self):
        P, C, ids = self._runs([(False, True)] * 19 + [(True, False)] * 11 + [(True, True)] * 70)
        d = stats.decide_sequential(P, C, ids, 2.0, final=True)
        self.assertEqual(d.state, "reject")
        self.assertTrue(any("inconclusive" in r and "leaning positive" in r for r in d.reasons))


if __name__ == "__main__":
    unittest.main()


class SealedDraws(unittest.TestCase):
    def test_redraw_retires_and_prefers_fresh_scenarios(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ev", os.path.join(os.path.dirname(__file__), "..", "evaluators", "appworld", "evaluate.py"))
        ev = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ev)
        split = [f"s{i:02d}_{v}" for i in range(10) for v in (1, 2, 3)]
        pool = {"sealed": True, "seed": 1, "split_ids": split, "task_ids": [f"s{i:02d}_1" for i in range(4)]}
        new, fresh = ev.redraw_pool(pool)
        self.assertEqual(len(new["task_ids"]), 4)
        self.assertEqual(fresh, 4)  # six scenarios were never used
        self.assertFalse(set(new["task_ids"]) & set(pool["task_ids"]))
        self.assertEqual(len({t.split("_")[0] for t in new["task_ids"]}), 4)
        self.assertEqual(new["version"], 2)
        self.assertEqual(ev.redraw_pool(pool)[0]["task_ids"], new["task_ids"])  # reproducible
        third, fresh3 = ev.redraw_pool(new)
        self.assertEqual(fresh3, 2)  # two fresh scenarios left, two reused
        self.assertFalse(set(third["task_ids"]) & set(new["retired_ids"]) )
        with self.assertRaises(SystemExit):
            ev.redraw_pool(dict(pool, task_ids=split[:28]))
        # Scenarios handed to the open pools are never drawn for sealed use, fresh or reused.
        opened = dict(pool, open_scenarios=["s04", "s05", "s06", "s07"])
        drawn, fresh_o = ev.redraw_pool(opened)
        self.assertFalse({t.split("_")[0] for t in drawn["task_ids"]} & set(opened["open_scenarios"]))
        self.assertEqual(fresh_o, 2)  # only s08, s09 are fresh now


class SealedFeedback(unittest.TestCase):
    def test_proposer_sees_only_the_coarse_sealed_outcome(self):
        from evolve.evolver import proposer
        g = {"gate": "sealed", "passed": False, "detail": "fresh: 40 tasks, per-task wins:losses 9:16, LLR -1.71; sequential test: the evidence is against the child"}
        self.assertEqual(proposer.gate_detail(g), "rejected: the sealed evidence is against it")
        g2 = dict(g, detail="fresh: 100 tasks, 19:11; mean gain +4.0 pts not above the noise band 6.0")
        self.assertNotIn("19", proposer.gate_detail(g2))
        rows = [{"id": "c1", "parent": "root", "status": "rejected:sealed", "candidate": {"kind": "patch", "diff": ""}, "gates": [g]}]
        text = proposer.render_archive(rows)
        self.assertNotIn("9:16", text)
        self.assertNotIn("LLR", text)
        self.assertEqual(proposer.gate_detail({"gate": "review", "passed": False, "detail": "x 9:16"}), "x 9:16")


class ContemporaneousControl(unittest.TestCase):
    def test_parent_runs_alongside_the_child_and_is_the_comparison(self):
        from evolve.evolver import loop
        calls, compares, seeds_seen, slices_seen = [], [], set(), set()
        orig = (loop.evaluate_run, loop.evaluate_compare, loop.save_state)
        try:
            loop.evaluate_run = lambda s, name, pool, seeds, ov, d, limit=0, **k: (
                seeds_seen.add(seeds) or slices_seen.add(k.get("slices")) or calls.append((name, ov, d, limit)) or {})
            def cmp(s, parents, child, sequential=False, final=False, band_from=None):
                compares.append((parents, child, band_from))
                return {"state": "continue" if len(compares) < 3 else "reject", "accept": False, "reasons": []}
            loop.evaluate_compare = cmp
            loop.save_state = lambda s: None
            s = {"parent": {"id": "root", "overrides": {"P": "1"}}, "base_dir": "/parent", "slices": 4}
            d = loop.sealed_sequential(s, "c1-sealed", {"P": "2"}, "/child")
            self.assertEqual(d["control"], "c1-sealed-ctl")
            self.assertEqual(sorted((n, l) for n, _, _, l in calls),
                             sorted([("c1-sealed", 20), ("c1-sealed-ctl", 20), ("c1-sealed", 40), ("c1-sealed-ctl", 40),
                                     ("c1-sealed", 60), ("c1-sealed-ctl", 60)]))
            self.assertIn(("c1-sealed-ctl", {"P": "1"}, "/parent", 20), calls)
            self.assertEqual(seeds_seen, {4}, "both arms run 4 seeds (A/A calibration, 2026-12-04)")
            self.assertEqual(slices_seen, {2}, "4 seeds x 2 slices per arm: the 2-seed load, not 32 servers (OOM 12-05)")
            self.assertTrue(all(p == ["c1-sealed-ctl"] and b == ["c1-sealed-ctl"] for p, _, b in compares))
            st = {}
            self.assertEqual(loop.sealed_budget_check(st), "")
            for _ in range(loop.SEALED_DECISIONS_PER_DRAW):
                loop.sealed_budget_spend(st)
            self.assertEqual(st["sealed_budget"]["used"], loop.SEALED_DECISIONS_PER_DRAW)
        finally:
            loop.evaluate_run, loop.evaluate_compare, loop.save_state = orig


class ResumeSealed(unittest.TestCase):
    """A step killed after its screen passed resumes at the sealed test, under a new run name, once."""

    def _run(self, gates, status="proposed", parent="root", retest=False):
        from types import SimpleNamespace
        from evolve.evolver import loop
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "children", "c1"))
        arch = Archive(os.path.join(home, "archive.jsonl"))
        arch._append({"id": "c1", "parent": parent, "candidate": {"kind": "patch", "diff": diff_for("server/src/x.ts"),
                      "protocol": "fresh"}, "status": status, "gates": gates, "created": 1})
        seen = {}
        orig = (loop.HOME, loop.load_state, loop.load_surface, loop.sealed_sequential, loop.save_state, loop.sandbox.host_problem)
        state = {"parent": {"id": "root", "overrides": {"P": "1"}}, "base_dir": "/parent", "sealed_budget": {"draw": 1, "used": 0, "max": 12}}
        try:
            loop.HOME, loop.load_state, loop.load_surface = home, lambda: state, lambda: {"units": []}
            loop.save_state = lambda s: None
            loop.sandbox.host_problem = lambda: ""
            loop.sealed_sequential = lambda s, name, ov, d: seen.update(name=name, ov=ov, dir=d) or {"accept": False, "reasons": ["r"]}
            loop.cmd_resume_sealed(SimpleNamespace(cid="c1", retest=retest))
        finally:
            (loop.HOME, loop.load_state, loop.load_surface, loop.sealed_sequential, loop.save_state,
             loop.sandbox.host_problem) = orig
        return seen, state, Archive(os.path.join(home, "archive.jsonl")).get("c1"), home

    def test_resumes_after_a_passed_screen_under_a_new_name(self):
        seen, state, row, home = self._run([{"gate": "review", "passed": True}, {"gate": "screen", "passed": True}])
        self.assertTrue(seen["name"].startswith("c1-sealed-r"), "never the killed run's name: no mixing of partial rows")
        self.assertEqual(seen["dir"], os.path.join(home, "children", "c1"))
        self.assertEqual(state["sealed_budget"]["used"], 1)
        self.assertEqual(row["status"], "rejected:sealed")

    def test_refuses_without_a_passed_screen_or_with_a_decision(self):
        for gates, status in (([{"gate": "review", "passed": True}], "proposed"),
                              ([{"gate": "screen", "passed": False}], "rejected:screen"),
                              ([{"gate": "screen", "passed": True}, {"gate": "sealed", "passed": False}], "rejected:sealed")):
            with self.assertRaises(SystemExit):
                self._run(gates, status)
        with self.assertRaises(SystemExit):
            self._run([{"gate": "screen", "passed": True}], parent="c-other")

    def test_retest_voids_only_a_sealed_rejection(self):
        seen, state, row, _ = self._run([{"gate": "screen", "passed": True}, {"gate": "sealed", "passed": False}],
                                        "rejected:sealed", retest=True)
        self.assertTrue(seen["name"].startswith("c1-sealed-r"))
        self.assertTrue(any(g["gate"] == "resume" and "retest" in g["detail"] for g in row["gates"]))
        with self.assertRaises(SystemExit):
            self._run([{"gate": "screen", "passed": False}], "rejected:screen", retest=True)


class RepairLoop(unittest.TestCase):
    def test_fixable_failures_are_repaired_up_to_the_cap(self):
        from evolve.evolver import loop
        results = iter([("code", "t1 fails"), ("verify", "0 passed"), (None, "")])
        repaired = []
        r, n = loop.gates_with_repair(lambda: next(results), lambda r, k: repaired.append((r[0], k)),
                                      lambda g: g in ("code", "verify"), 2)
        self.assertEqual((r[0], n), (None, 2))
        self.assertEqual(repaired, [("code", 1), ("verify", 2)])

    def test_cap_and_unfixable_stop_the_loop(self):
        from evolve.evolver import loop
        r, n = loop.gates_with_repair(lambda: ("code", "x"), lambda r, k: None, lambda g: True, 2)
        self.assertEqual((r[0], n), ("code", 2))
        r, n = loop.gates_with_repair(lambda: ("support", "x"), lambda r, k: None, lambda g: g == "code", 2)
        self.assertEqual((r[0], n), ("support", 0))


class Preflight(unittest.TestCase):
    def test_controls_are_stable_across_runs(self):
        from evolve.evolver import loop
        P = lambda sec: {"success": True, "sec": sec}  # noqa: E731
        F = lambda sec, steps=10: {"success": False, "sec": sec, "steps": steps}  # noqa: E731
        h = {"a": [P(300)] * 4, "b": [P(100)] * 4, "flaky": [F(50), P(60), F(50), F(50)], "few": [F(10)] * 2,
             "d": [F(200)] * 4, "e": [F(90)] * 4, "crash": [F(5, 0)] * 4, "f": [P(150)] * 4}
        self.assertEqual(loop.pick_controls(h), (["b", "f", "a"], ["e", "d"]))

    def test_judgement(self):
        from evolve.evolver import loop
        good = lambda t, ok: {"task_id": t, "success": ok, "steps": 15, "sec": 200, "outcome": "response"}  # noqa: E731
        pos, neg = ["a", "b", "c"], ["d", "e"]
        self.assertTrue(loop.judge_preflight([good("a", 1), good("b", 1), good("c", 0), good("d", 0), good("e", 1)], pos, neg)[0])
        crash = {"task_id": "c", "success": False, "steps": 0, "sec": 5.7, "outcome": None}
        ok, why = loop.judge_preflight([good("a", 1), good("b", 1), crash, good("d", 0), good("e", 0)], pos, neg)
        self.assertFalse(ok)
        self.assertIn("infrastructure", why)
        self.assertFalse(loop.judge_preflight([good("a", 1), good("b", 0), good("c", 0), good("d", 0), good("e", 0)], pos, neg)[0])
        ok, why = loop.judge_preflight([good("a", 1), good("b", 1), good("c", 1), good("d", 1), good("e", 1)], pos, neg)
        self.assertIn("lenient", why)


class ExperimentNames(unittest.TestCase):
    """2026-12-05: every run graded under AppWorld experiment 'sliceN', so concurrent runs of one task (child and
    control, 4 seeds each) wrote one dbs directory and the grader read whichever had saved last."""

    def setUp(self):
        import sys
        sys.path.insert(0, os.path.join(REPO, "evolve", "evaluators", "appworld"))
        import expname
        self.x = expname

    def test_names_differ_across_runs_seeds_and_arms(self):
        names = {self.x.experiment_name(f"/h/runs/{run}/seed{k}/slice0")
                 for run in ("c1-sealed", "c1-sealed-ctl") for k in range(4)}
        self.assertEqual(len(names), 8)
        self.assertEqual(self.x.experiment_name("/h/runs/c1-sealed/seed0/slice0"),
                         self.x.experiment_name("/h/runs/c1-sealed/seed0/slice0/"), "stable for one slice directory")
        self.assertTrue(self.x.experiment_name("/h/runs/c1-sealed/seed0/slice0").startswith("c1-sealed.seed0.slice0."))

    def test_a_second_live_run_cannot_take_the_same_name(self):
        root = tempfile.mkdtemp()
        held = self.x.lock_experiment(root, "e1")
        with self.assertRaises(RuntimeError):
            self.x.lock_experiment(root, "e1")
        held.close()
        self.x.lock_experiment(root, "e1").close()  # free again once the first run is gone


class SeedPrecheck(unittest.TestCase):
    """A queued seed runs the seconds-long gates at once (12-05: one died at the surface gate after waiting ~8 h)."""

    def test_surface_and_support_run_before_queueing(self):
        from evolve.evolver import loop
        surf = load_surface()
        ok_diff = diff_for("server/src/plan_execute_loop.ts")
        bad_diff = ok_diff + "\n+    classifyCall: () => ({ capability: 'execute' }),"
        prop = {"support_tasks": ["t1", "t2"]}
        self.assertEqual(loop.seed_precheck({"kind": "patch", "diff": ok_diff}, prop, surf, {"t1", "t2"})["result"], "precheck-ok")
        r = loop.seed_precheck({"kind": "patch", "diff": bad_diff}, prop, surf, {"t1", "t2"})
        self.assertEqual((r["result"], r["gate"]), ("precheck-failed", "surface"))
        r = loop.seed_precheck({"kind": "patch", "diff": ok_diff}, prop, surf, {"t1"})
        self.assertEqual((r["result"], r["gate"]), ("precheck-failed", "support"))
        self.assertEqual(loop.seed_precheck({"kind": "patch", "diff": ""}, prop, surf, set())["gate"], "surface")
