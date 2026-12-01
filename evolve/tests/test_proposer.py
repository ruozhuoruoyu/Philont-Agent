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
        self.assertIn("TWO different failed tasks", t)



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


if __name__ == "__main__":
    unittest.main()
