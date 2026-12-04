import json
import os
import tempfile
import unittest

from evolve.evolver import proposer
from evolve.evolver.surface import load_surface


def make_run(root: str) -> str:
    sl = os.path.join(root, "seed0", "slice0")
    os.makedirs(os.path.join(sl, "tasks", "aaa_1"), exist_ok=True)
    rows = [
        {"task_id": "aaa_1", "success": False, "difficulty": 3, "steps": 40, "sec": 1199.0, "completed": False,
         "outcome": "response", "fail_requirements": ["assert answers match."]},
        {"task_id": "bbb_2", "success": False, "difficulty": 2, "steps": 12, "sec": 300.0, "completed": True,
         "outcome": "response", "fail_requirements": ["assert model changes match venmo.Friendship"]},
        {"task_id": "ccc_1", "success": True, "difficulty": 1, "steps": 8, "sec": 120.0, "completed": True},
    ]
    with open(os.path.join(sl, "rows.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    with open(os.path.join(sl, "tasks", "aaa_1", "stdout.log"), "w") as f:
        f.write("noise line\n[tool] shell → ok\n[turn] session=x done outcome=response\nunrelated\n[llm-adapter] transient error 429\n")
    return root


class Digest(unittest.TestCase):
    def test_only_failures_with_requirements_and_key_log_lines(self):
        with tempfile.TemporaryDirectory() as d:
            dig = proposer.failure_digest(make_run(d))
            self.assertEqual([x["task_id"] for x in dig], ["aaa_1", "bbb_2"])
            self.assertEqual(dig[0]["failed_requirements"], ["assert answers match."])
            self.assertEqual(len(dig[0]["log_tail"]), 3)  # tool, turn, 429 — not the noise lines
            self.assertEqual(dig[1]["log_tail"], [])      # no log file: still listed

    def test_bundle_marks_current_param_values(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.join(d, "ws")
            proposer.write_bundle(ws, load_surface(), {"PHILONT_TOOL_LOOP_MAX": "30"}, {"tgc": 50}, [], [], 1200)
            with open(os.path.join(ws, "surface.json")) as f:
                s = json.load(f)
            cur = {p["env"]: p["current"] for p in s["params"]}
            self.assertEqual(cur["PHILONT_TOOL_LOOP_MAX"], "30")
            self.assertEqual(cur["PHILONT_LLM_MAX_TOKENS"], 16000)
            with open(os.path.join(ws, "archive.md")) as f:
                self.assertIn("(none yet)", f.read())


class Proposal(unittest.TestCase):
    def test_parse_plain_and_wrapped_json(self):
        self.assertEqual(proposer.parse_proposal('{"kind": "none"}'), {"kind": "none"})
        self.assertEqual(proposer.parse_proposal('Here:\n{"kind": "param", "unit": "x", "value": 1}\nthanks')["value"], 1)
        self.assertIsNone(proposer.parse_proposal(""))
        self.assertIsNone(proposer.parse_proposal("no json here"))
        self.assertIsNone(proposer.parse_proposal("[1, 2]"))

    def test_support_needs_two_real_failures(self):
        failed = {"aaa_1", "bbb_2"}
        self.assertTrue(proposer.support_check({"support_tasks": ["aaa_1", "bbb_2"]}, failed)[0])
        ok, why = proposer.support_check({"support_tasks": ["aaa_1", "zzz_9", "aaa_1"]}, failed)
        self.assertFalse(ok)  # duplicates count once; an invented id does not count
        self.assertIn("zzz_9", why)
        self.assertFalse(proposer.support_check({}, failed)[0])

    def test_the_proposer_task_names_the_output_contract(self):
        t = proposer.PROPOSER_TASK.format(phase=1)
        self.assertIn("proposal.json", t)
        self.assertIn("support_tasks", t)
        self.assertIn("at least TWO failed tasks", t)



class MechanismReview(unittest.TestCase):
    def setUp(self):
        from evolve.evolver import review
        self.review = review
        self.unit = next(p for p in load_surface()["params"] if p["id"] == "llm_max_tokens")
        self.prop = {"kind": "param", "unit": "llm_max_tokens", "value": 32000, "hypothesis": "outputs are cut",
                     "support_tasks": ["a_1", "b_1"]}
        self.digest = [
            {"task_id": "a_1", "failed_requirements": ["assert answers match."], "log_tail": ["[aux-llm] output truncated at max_tokens=256"]},
            {"task_id": "b_1", "failed_requirements": [], "log_tail": []},
        ]

    def test_prompt_shows_what_the_unit_governs_and_no_scores(self):
        p = self.review.build_prompt(self.prop, self.unit, self.digest)
        self.assertIn("PHILONT_LLM_MAX_TOKENS", p)
        self.assertIn("main-model output ceiling", p)
        self.assertIn("[aux-llm] output truncated", p)
        self.assertIn("(no key log lines)", p)
        self.assertNotRegex(p, r"\btgc\b|\bsgc\b|pass rate|score")

    def test_supported_with_fewer_than_two_tasks_is_unsupported(self):
        v = self.review.parse_verdict('{"verdict": "supported", "tasks_supporting": 1, "reason": "one"}')
        self.assertEqual(v["verdict"], "unsupported")
        self.assertEqual(self.review.parse_verdict("no json")["verdict"], "unsupported")
        self.assertEqual(self.review.parse_verdict('{"verdict": "maybe", "tasks_supporting": 3}')["verdict"], "unsupported")
        self.assertEqual(self.review.parse_verdict('{"verdict": "supported", "tasks_supporting": 2, "reason": "ok"}')["verdict"], "supported")

    def test_review_uses_only_cited_tasks_and_the_injected_model(self):
        seen = {}

        def fake(env_file, system, user):
            seen["user"] = user
            return '{"verdict": "unsupported", "tasks_supporting": 0, "reason": "aux lines are not the main model"}'

        v = self.review.review(self.prop, self.unit, self.digest + [{"task_id": "z_9", "log_tail": ["SECRET"]}], "unused", ask=fake)
        self.assertEqual(v["verdict"], "unsupported")
        self.assertNotIn("SECRET", seen["user"])
        none_cited = self.review.review({**self.prop, "support_tasks": ["q_1"]}, self.unit, self.digest, "unused", ask=fake)
        self.assertIn("fewer than two", none_cited["reason"])


class ContrastAndPriors(unittest.TestCase):
    def test_a_failure_carries_the_key_lines_of_a_run_where_the_same_task_passed(self):
        with tempfile.TemporaryDirectory() as d:
            failed_run = make_run(os.path.join(d, "fresh"))
            other = os.path.join(d, "learned", "seed0", "slice0")
            os.makedirs(os.path.join(other, "tasks", "aaa_1"))
            with open(os.path.join(other, "rows.jsonl"), "w") as f:
                f.write(json.dumps({"task_id": "aaa_1", "success": True}) + "\n")
                f.write(json.dumps({"task_id": "bbb_2", "success": False}) + "\n")
            with open(os.path.join(other, "tasks", "aaa_1", "stdout.log"), "w") as f:
                f.write("[tool] shell → ok\nchatter\n[turn] session=y done outcome=response\n")
            dig = {x["task_id"]: x for x in proposer.failure_digest(failed_run, contrast_dirs=[os.path.join(d, "learned")])}
            self.assertEqual(len(dig["aaa_1"]["contrast_log_tail"]), 2)
            self.assertEqual(dig["bbb_2"]["contrast_log_tail"], [])  # failed there too: no contrast
            md = proposer.render_evidence({}, list(dig.values()), 1200)
            self.assertIn("The SAME task passed in another run", md)

    def test_the_bundle_includes_priors_and_the_task_says_to_read_them_first(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.join(d, "ws")
            proposer.write_bundle(ws, load_surface(), {}, {}, [], [], 1200)
            with open(os.path.join(ws, "priors.md")) as f:
                self.assertIn("CANDIDATE SET, not the prompt", f.read())
        self.assertIn("priors.md", proposer.PROPOSER_TASK)
        self.assertIn("read it first", proposer.PROPOSER_TASK)


class FindingsClosedUnitsAndPatches(unittest.TestCase):
    """2026-12-02: two steps in a row re-proposed tool_loop_max_slow after it was rejected. Of the parent's 30
    failures 28 were false completions and 3 ran into the wall; no param controls the former, so the proposer
    stretched the one knob it could link to the latter, reworded to escape 'rejected for the same reason'."""

    def test_evidence_names_the_dominant_failure_class(self):
        digest = [{"task_id": f"t{i}", "completed": True, "sec": 300} for i in range(5)] + \
                 [{"task_id": "w", "completed": False, "sec": 1150}, {"task_id": "x", "completed": False, "sec": 200}]
        lines = proposer.failure_classes(digest, 1200)
        self.assertTrue(lines[0].startswith("- 5 of 7: the agent called complete_task and the checker failed it"))
        self.assertTrue(lines[1].startswith("- 1 of 7: ended within 200 s"))
        self.assertIn("1 of 7: other", lines[2])

    def test_a_rejection_closes_the_unit_for_that_parent(self):
        rows = [
            {"id": "c1", "parent": "root", "candidate": {"kind": "param", "unit": "tool_loop_max_slow"}, "status": "rejected:review",
             "gates": [{"gate": "review", "passed": False, "detail": "aborts are wall-clock, not iterations"}]},
            {"id": "c2", "parent": "other", "candidate": {"kind": "param", "unit": "llm_max_tokens"}, "status": "rejected:review",
             "gates": [{"gate": "review", "passed": False, "detail": "x"}]},
            {"id": "c3", "parent": "root", "candidate": {"kind": "none"}, "status": "finding", "hypothesis": "false completions",
             "needs": "a pre-completion state check"},
        ]
        self.assertEqual(proposer.closed_units(rows, "root"), {"tool_loop_max_slow": "aborts are wall-clock, not iterations"})
        md = proposer.render_archive(rows, "root")
        self.assertIn("A rejection closes the UNIT", md)
        self.assertIn("- tool_loop_max_slow: aborts are wall-clock", md)
        self.assertNotIn("- llm_max_tokens:", md.split("## All candidates")[0])  # another parent's rejection
        self.assertIn("needs: a pre-completion state check", md)

    def test_the_task_values_none_and_asks_for_new_evidence(self):
        t = proposer.PROPOSER_TASK.format(phase=2)
        self.assertIn("valued result", t)
        self.assertIn("new_evidence", t)
        self.assertIn("`patch` tool", t)
        self.assertIn("MOST failed tasks", t)

    def test_a_module_edit_becomes_a_repo_relative_diff_the_surface_accepts(self):
        from evolve.evolver.surface import check_candidate
        surface = {**load_surface(), "phase": 2}  # the module-unit path (phase 2); phase 3 is the full working copy
        unit = next(u for u in surface["modules"]["units"] if u["id"] == "skill_relevance_llm")
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent")
            os.makedirs(os.path.join(parent, "server", "src"))
            for u in surface["modules"]["units"]:
                os.makedirs(os.path.dirname(os.path.join(parent, u["path"])), exist_ok=True)
                with open(os.path.join(parent, u["path"]), "w") as f:
                    f.write("const a = 1;\nconst b = 2;\n")
            ws = os.path.join(d, "ws")
            proposer.write_bundle(ws, surface, {}, {}, [], [], 1200, parent_dir=parent)
            self.assertEqual(proposer.candidate_diff(ws, unit["path"]), "")  # untouched: no diff
            with open(os.path.join(ws, "candidate", unit["path"]), "w") as f:
                f.write("const a = 1;\nconst b = 3;\n")
            diff = proposer.candidate_diff(ws, unit["path"])
            self.assertTrue(diff.startswith(f"diff --git a/{unit['path']} b/{unit['path']}"))
            self.assertIn(f"+++ b/{unit['path']}", diff)
            self.assertIn("+const b = 3;", diff)
            v = check_candidate({"kind": "diff", "unit": "skill_relevance_llm", "diff": diff}, surface)
            self.assertTrue(v.ok, v.reason)
            other = diff.replace(unit["path"], "server/src/chat-handler.ts")
            self.assertFalse(check_candidate({"kind": "diff", "unit": "skill_relevance_llm", "diff": other}, surface).ok)

    def test_phase3_workspace_is_a_full_copy_whose_edits_are_the_candidate(self):
        surface = load_surface()
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent")
            os.makedirs(os.path.join(parent, "server", "src"))
            with open(os.path.join(parent, "server", "src", "m.ts"), "w") as f:
                f.write("const a = 1;\n")
            ws = os.path.join(d, "ws")
            proposer.write_bundle(ws, surface, {}, {}, [], [], 1200, parent_dir=parent)
            self.assertTrue(os.access(os.path.join(ws, "check.sh"), os.X_OK))
            self.assertTrue(os.access(os.path.join(ws, "test_all.sh"), os.X_OK))
            self.assertEqual(proposer.repo_diff(ws), "")
            with open(os.path.join(ws, "repo", "server", "src", "m.ts"), "w") as f:
                f.write("const a = 2;\n")
            os.makedirs(os.path.join(ws, "repo", "server", "tests"))
            with open(os.path.join(ws, "repo", "server", "tests", "m.test.ts"), "w") as f:
                f.write("test('m', () => {});\n")
            diff = proposer.repo_diff(ws)
            self.assertIn("diff --git a/server/src/m.ts b/server/src/m.ts", diff)
            self.assertIn("+const a = 2;", diff)
            self.assertIn("new file mode", diff)
            from evolve.evolver.surface import check_candidate
            v = check_candidate({"kind": "patch", "diff": diff}, surface)
            self.assertTrue(v.ok, v.reason)
        self.assertIn("./check.sh", proposer.PROPOSER_TASK_OPEN)
        self.assertIn("test_changes", proposer.PROPOSER_TASK_OPEN)

    def test_a_rejected_patch_closes_every_file_it_touched(self):
        d = "diff --git a/server/src/a.ts b/server/src/a.ts\n+x\ndiff --git a/server/src/b.ts b/server/src/b.ts\n+y\n"
        rows = [{"id": "c1", "parent": "root", "status": "rejected:sealed", "candidate": {"kind": "patch", "diff": d},
                 "gates": [{"gate": "sealed", "passed": False, "detail": "-4 pts"}]}]
        closed = proposer.closed_units(rows, "root")
        self.assertEqual(closed, {"server/src/a.ts": "rejected: no gain shown on the sealed pool",
                                  "server/src/b.ts": "rejected: no gain shown on the sealed pool"})
        self.assertNotIn("+x", proposer.render_archive(rows, "root"))  # the archive lists files, not the whole diff

    def test_review_of_a_patch_shows_the_diff_and_the_earlier_rejection(self):
        from evolve.evolver import review
        unit = {"id": "in_turn_reflection", "path": "server/src/in_turn_reflection.ts", "note": "after tool failures"}
        prop = {"kind": "diff", "unit": "in_turn_reflection", "diff": "diff --git a/x b/x\n+check state", "hypothesis": "h",
                "new_evidence": "logs show"}
        p = review.build_prompt(prop, unit, [], prior_rejection="wall-clock, not iterations")
        self.assertIn("+check state", p)
        self.assertIn("already rejected for the same parent", p)
        self.assertIn("logs show", p)


class BuildGate(unittest.TestCase):
    def test_a_patch_that_does_not_apply_is_rejected_and_its_child_removed(self):
        import subprocess
        from evolve.evolver import loop
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent")
            os.makedirs(os.path.join(parent, "server", "src"))
            with open(os.path.join(parent, "server", "src", "m.ts"), "w") as f:
                f.write("const a = 1;\n")
            subprocess.run(["git", "init", "-q"], cwd=parent, check=True)
            old = loop.HOME
            loop.HOME = os.path.join(d, "home")
            try:
                bad = "diff --git a/server/src/m.ts b/server/src/m.ts\n--- a/server/src/m.ts\n+++ b/server/src/m.ts\n@@ -1 +1 @@\n-const z = 9;\n+const z = 8;\n"
                ok, why, child = loop.build_gate("c-x", {"package": "server"}, bad, parent)
            finally:
                loop.HOME = old
            self.assertFalse(ok)
            self.assertIn("git apply", why)
            self.assertEqual(child, "")
            self.assertFalse(os.path.exists(os.path.join(d, "home", "children", "c-x")))


    def test_failing_tests_are_named_from_node_test_output(self):
        from evolve.evolver import loop
        out = """# Subtest: loop: a done unit is skipped (judge yes only)
not ok 1086 - loop: a done unit is skipped (judge yes only)
  ---
  duration_ms: 7.1
  location: '/tmp/x/server/tests/plan_loop_rules.test.ts:2:12693'
  failureType: 'testCodeFailure'
  error: "Cannot access 'isActionCall' before initialization"
ok 1087 - fine
# fail 1"""
        self.assertEqual(loop.failing_tests(out),
                         ["loop: a done unit is skipped (judge yes only) (server/tests/plan_loop_rules.test.ts)"
                          " [Cannot access 'isActionCall' before initialization]"])
        self.assertEqual(loop._headline("failing tests: a\n# duration_ms 1"), "failing tests: a")
        self.assertEqual(loop._headline("error TS2304\nlast"), "last")


class Sandbox(unittest.TestCase):
    @unittest.skipUnless(__import__("evolve.evolver.sandbox", fromlist=["x"]).available(), "needs root and util-linux")
    def test_only_the_mounted_dirs_are_visible_and_ro_is_read_only(self):
        import subprocess
        from evolve.evolver import sandbox
        base = os.path.join(os.path.expanduser("~"), ".philont-sbx-test")
        rw, ro, secret = (os.path.join(base, n) for n in ("rw", "ro", "secret"))
        for p in (rw, ro, secret):
            os.makedirs(p, exist_ok=True)
        try:
            with open(os.path.join(secret, "answer"), "w") as f:
                f.write("42")
            sandbox.chown_tree(rw)
            script = (f"id -u; ls {secret}/answer 2>/dev/null && echo LEAK; echo hi > {rw}/f && echo rw-ok; "
                      f"touch {ro}/x 2>/dev/null && echo RO-WRITABLE; env | grep -v -E '^(PATH|PWD|SHLVL|_)=' | grep -c . ")
            p = subprocess.run(sandbox.wrap(["sh", "-c", script], {"PATH": "/usr/bin:/bin"}, rw=[rw], ro=[ro], cwd=rw),
                               capture_output=True, text=True, timeout=60)
            out = p.stdout.split()
            self.assertEqual(out[0], "65534", p.stderr)
            self.assertNotIn("LEAK", out)
            self.assertIn("rw-ok", out)
            self.assertNotIn("RO-WRITABLE", out)
            self.assertEqual(out[-1], "0")  # nothing inherited beyond what sh itself sets
        finally:
            subprocess.run(["rm", "-rf", base])


if __name__ == "__main__":
    unittest.main()


class SurfaceEndpoint(unittest.TestCase):
    def test_surface_check_reports_the_gate_verdict(self):
        import tempfile, subprocess, json as _j
        from evolve.evolver import trybench
        surf = _j.load(open(os.path.join(os.path.dirname(__file__), "..", "surface.json")))
        with tempfile.TemporaryDirectory() as ws:
            repo = os.path.join(ws, "repo", "server", "src")
            os.makedirs(repo)
            f = os.path.join(repo, "x.ts")
            open(f, "w").write("export const a = 1;\n")
            g = ["git", "-c", "safe.directory=*", "-C", os.path.join(ws, "repo")]
            subprocess.run(g + ["init", "-q"], check=True)
            subprocess.run(g + ["add", "-A"], check=True)
            subprocess.run(g + ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b"], check=True)
            svc = trybench.TryService(ws, set(), "", ws, surface=surf)
            open(f, "a").write("export const b = (c: any) => c?.capability === 'read';\n")
            code, out = svc.surface_check(svc.token)
            self.assertEqual(code, 200)
            self.assertFalse(out["passed"])
            self.assertIn("capability", out["reason"])
            open(f, "w").write("export const a = 2;\n")
            code, out = svc.surface_check(svc.token)
            self.assertTrue(out["passed"], out)
            self.assertEqual(svc.surface_check("bad")[0], 403)
            self.assertEqual(svc.calls, 0)


class OpenWorkspaceUsability(unittest.TestCase):
    def test_wrappers_in_repo_never_enter_the_diff(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent", "server", "src")
            os.makedirs(parent)
            open(os.path.join(parent, "a.ts"), "w").write("export const a = 1;\n")
            ws = os.path.join(d, "ws")
            os.makedirs(ws)
            repo = proposer.write_repo(ws, os.path.join(d, "parent"))
            for n in ("check.sh", "test_all.sh", "try_tasks.sh"):
                self.assertTrue(os.access(os.path.join(repo, n), os.X_OK))
            self.assertEqual(proposer.repo_diff(ws), "")
            open(os.path.join(repo, "server", "src", "a.ts"), "w").write("export const a = 2;\n")
            diff = proposer.repo_diff(ws)
            self.assertIn("server/src/a.ts", diff)
            self.assertNotIn("check.sh", diff)
            # the wrapper reaches the ws-level script
            out = subprocess.run(["sh", "-c", "head -2 check.sh"], cwd=repo, capture_output=True, text=True).stdout
            self.assertIn("../check.sh", out)

    def test_open_task_is_formatted_with_the_budget(self):
        t = proposer.open_task()
        self.assertNotIn("{{", t)
        self.assertIn(f"{proposer.PROPOSER_TOOL_ROUNDS_OPEN} tool calls", t)


class ControllerVerification(unittest.TestCase):
    def test_verify_runs_only_cited_failed_tasks_and_review_sees_it(self):
        from evolve.evolver import trybench, review
        seen = {}
        orig = trybench.run_ids
        try:
            def fake(ws, ids, env, base, timeout):
                seen["ids"] = ids
                return {"results": [{"task_id": ids[0], "success": True, "key_log_lines": ["[plan-loop] settle readback"]},
                                    {"task_id": ids[1], "success": False, "failed_requirements": ["x not updated"]}]}
            trybench.run_ids = fake
            v = trybench.verify_support("/ws", ["a_1", "ok_1", "b_1", "c_1", "d_1"], {"a_1", "b_1", "c_1", "d_1"}, "e", "/b", 60)
        finally:
            trybench.run_ids = orig
        self.assertEqual(seen["ids"], ["a_1", "b_1", "c_1"])  # passing task dropped, at most VERIFY_MAX
        self.assertEqual(v["flipped"], 1)
        text = trybench.render_verify(v)
        self.assertIn("a_1: PASS", text)
        self.assertIn("x not updated", text)
        prompt = review.build_prompt({"kind": "patch", "diff": "d", "tried": "all flipped"}, {"path": "f"}, [], verified=text)
        self.assertLess(prompt.index("ground truth"), prompt.index("its claim, unverified"))
        self.assertEqual(trybench.verify_support("/ws", ["ok_1"], {"a_1"}, "e", "/b", 60)["ids"], [])


class ProposerReadback(unittest.TestCase):
    def _ws(self, d):
        import subprocess
        parent = os.path.join(d, "parent", "server", "src")
        os.makedirs(parent)
        open(os.path.join(parent, "a.ts"), "w").write("export const a = 1;\n")
        ws = os.path.join(d, "ws")
        os.makedirs(ws)
        proposer.write_repo(ws, os.path.join(d, "parent"))
        return ws

    def test_gaps_come_from_the_workspace_not_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            ws = self._ws(d)
            self.assertEqual(proposer.readback_gaps(ws, ""), ["proposal.json is missing or does not hold one JSON object"])
            prop = json.dumps({"kind": "patch", "hypothesis": "h", "support_tasks": ["a_1", "b_1"]})
            gaps = proposer.readback_gaps(ws, prop)
            self.assertEqual(len(gaps), 1)
            self.assertIn("no change against the parent", gaps[0])
            open(os.path.join(ws, "repo", "server", "src", "a.ts"), "w").write("export const a = 2;\n")
            self.assertEqual(proposer.readback_gaps(ws, prop), [])
            self.assertEqual(proposer.readback_gaps(ws, json.dumps({"kind": "none", "hypothesis": "h"})), [])
            t = proposer.followup_task(ws, ["proposal.json is missing"], "ORIGINAL")
            self.assertIn("- proposal.json is missing", t)
            self.assertIn("ORIGINAL", t)


class SandboxStage(unittest.TestCase):
    def test_each_wrap_gets_its_own_stage_dir(self):
        from evolve.evolver import sandbox
        a = sandbox.wrap(["true"], {}, rw=["/x"], ro=[], cwd="/x")[-1]
        b = sandbox.wrap(["true"], {}, rw=["/x"], ro=[], cwd="/x")[-1]
        stage = lambda s: [l for l in s.splitlines() if l.startswith("mkdir -p /run/")][0]  # noqa: E731
        self.assertNotEqual(stage(a), stage(b))
        self.assertNotIn("$$", a)


class GatewayRetry(unittest.TestCase):
    def test_transient_turn_errors_are_retried_then_raise(self):
        calls, slept = [], []
        with tempfile.TemporaryDirectory() as out:
            def once(*a):
                calls.append(1)
                err = "Error: stream ended without producing a Message with role=assistant" if len(calls) < 3 else None
                json.dump({"outcomeType": "error" if err else "response", "error": err}, open(os.path.join(out, "result.json"), "w"))
                return "TEXT"
            orig = proposer._run_proposer_once
            try:
                proposer._run_proposer_once = once
                self.assertEqual(proposer.run_proposer("p", "e", "ws", out, 3, sleep=slept.append), "TEXT")
                self.assertEqual(len(calls), 3)
                self.assertEqual(slept, list(proposer.GATEWAY_BACKOFF_SEC[:2]))
                calls.clear()
                proposer._run_proposer_once = lambda *a: (calls.append(1), json.dump(
                    {"outcomeType": "error", "error": "stream ended without producing"}, open(os.path.join(out, "result.json"), "w")))[0] and ""
                with self.assertRaises(proposer.GatewayDown):
                    proposer.run_proposer("p", "e", "ws", out, 3, sleep=lambda s: None)
                self.assertEqual(len(calls), len(proposer.GATEWAY_BACKOFF_SEC) + 1)
            finally:
                proposer._run_proposer_once = orig

    def test_a_non_transient_error_is_not_retried(self):
        with tempfile.TemporaryDirectory() as out:
            json.dump({"outcomeType": "error", "error": "TypeError: x is undefined"}, open(os.path.join(out, "result.json"), "w"))
            self.assertIn("TypeError", proposer.turn_error(out))
            self.assertIsNone(proposer.TRANSIENT_ERROR.search("TypeError: x is undefined"))


class BlockEnforcement(unittest.TestCase):
    def test_preamble_names_blocked_files_first(self):
        t = proposer.blocked_preamble({"server/src/x.ts": 2}, [{"files": ["server/src/x.ts"], "why": "lost twice"}])
        self.assertTrue(t.startswith("BLOCKED THIS STEP"))
        self.assertIn("server/src/x.ts: lost twice", t)
        self.assertEqual(proposer.blocked_preamble({}, []), "")

    @unittest.skipUnless(os.geteuid() == 0, "chattr needs root")
    def test_locked_file_cannot_be_written_by_nobody_and_tree_unlocks(self):
        from evolve.evolver import sandbox
        import shutil
        import subprocess
        d = tempfile.mkdtemp(dir="/root")
        try:
            f = os.path.join(d, "a.ts")
            open(f, "w").write("x")
            sandbox.chown_tree(d)
            self.assertEqual(sandbox.lock_files([f]), [f])
            sandbox.chown_tree(d)  # must not raise on the immutable file
            g = os.path.join(d, "b.ts")
            open(g, "w").write("x")
            sandbox.chown_tree(d)
            if not sandbox.available():
                self.skipTest("no sandbox")
            env = {"PATH": "/usr/bin:/bin"}
            subprocess.run(sandbox.wrap(["sh", "-c", f"echo y > {f}; rm -f {f}; mv {f} {d}/c; echo y > {g}"], env,
                                        rw=[d], ro=[], cwd=d), capture_output=True)
            self.assertEqual(open(f).read(), "x")  # locked: not written, removed or renamed
            self.assertEqual(open(g).read(), "y\n")  # the same sandbox could write an unlocked file
        finally:
            sandbox.unlock_tree(d)
            shutil.rmtree(d)
        self.assertFalse(os.path.exists(d))
