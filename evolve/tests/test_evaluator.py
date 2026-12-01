"""Evaluator pieces that do not need a model: env merging, sealed compare output, the oracle gate."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
AW_DIR = os.path.join(REPO, "evolve", "evaluators", "appworld")
sys.path.insert(0, AW_DIR)
import evaluate  # noqa: E402


class MergeEnv(unittest.TestCase):
    def test_overrides_replace_in_place_and_append_new_keys(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "base.env")
            with open(base, "w") as f:
                f.write("# comment\nANTHROPIC_MODEL=m\nPHILONT_TOOL_LOOP_MAX=20\nKEEP=1")
            out = os.path.join(d, "c.env")
            evaluate.merge_env(base, {"PHILONT_TOOL_LOOP_MAX": "30", "PHILONT_LLM_MAX_TOKENS": "32000"}, out)
            with open(out) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines, ["# comment", "ANTHROPIC_MODEL=m", "PHILONT_TOOL_LOOP_MAX=30", "KEEP=1", "PHILONT_LLM_MAX_TOKENS=32000"])
            self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)  # holds the API key


def write_run(root, name, seed, rows):
    d = os.path.join(root, "runs", name, f"seed{seed}", "slice0")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "rows.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class SealedCompare(unittest.TestCase):
    def test_compare_prints_a_decision_and_no_task_ids(self):
        with tempfile.TemporaryDirectory() as sealed:
            ids = [f"scen{i // 2}_{i % 2 + 1}" for i in range(60)]
            pool = os.path.join(sealed, "pool.json")
            with open(pool, "w") as f:
                json.dump({"name": "sealed-test", "split": "test_challenge", "sealed": True, "task_ids": ids}, f)
            base = lambda ok_from: [{"task_id": t, "success": i >= ok_from, "difficulty": 2, "completed": True, "sec": 100} for i, t in enumerate(ids)]  # noqa: E731
            write_run(sealed, "parent", 0, base(30))
            write_run(sealed, "parent", 1, base(31))
            write_run(sealed, "child", 0, base(18))
            env = {**os.environ, "PHILONT_EVOLVE_SEALED": sealed}
            p = subprocess.run([sys.executable, os.path.join(AW_DIR, "evaluate.py"), "compare", "--pool", pool,
                                "--parent", "parent", "--child", "child", "--band-from", "parent"],
                               capture_output=True, text=True, env=env, check=True)
            out = json.loads(p.stdout)
            self.assertTrue(out["accept"])  # +20 pts, 12:0, band 1.7
            self.assertNotIn("scen", p.stdout)  # aggregates only

    def test_a_sealed_pool_without_a_sealed_dir_refuses_to_run(self):
        with tempfile.TemporaryDirectory() as d:
            pool = os.path.join(d, "pool.json")
            with open(pool, "w") as f:
                json.dump({"name": "s", "split": "x", "sealed": True, "task_ids": []}, f)
            env = {k: v for k, v in os.environ.items() if k != "PHILONT_EVOLVE_SEALED"}
            p = subprocess.run([sys.executable, os.path.join(AW_DIR, "evaluate.py"), "compare", "--pool", pool,
                                "--parent", "a", "--child", "b", "--band", "1"], capture_output=True, text=True, env=env)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("PHILONT_EVOLVE_SEALED", p.stderr)


class OracleGate(unittest.TestCase):
    def test_the_agent_cli_has_no_route_to_the_checker(self):
        with open(os.path.join(AW_DIR, "aw")) as f:
            src = f.read()
        self.assertNotIn("evaluate", src)
        self.assertNotIn("--accept", src)
        self.assertNotIn("token", src)

    @unittest.skipUnless(os.environ.get("APPWORLD_PY") and os.path.exists(os.environ.get("APPWORLD_PY", "")),
                         "needs APPWORLD_PY (python with appworld installed)")
    def test_the_server_refuses_evaluate_without_the_runner_token(self):
        with tempfile.TemporaryDirectory() as d:
            sock = os.path.join(d, "s.sock")
            srv = subprocess.Popen([os.environ["APPWORLD_PY"], os.path.join(AW_DIR, "aw_server.py"), sock, "secret"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(300):
                    if os.path.exists(sock):
                        break
                    time.sleep(0.1)

                def ask(req):
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(sock)
                    s.sendall((json.dumps(req) + "\n").encode())
                    data = b""
                    while not data.endswith(b"\n"):
                        c = s.recv(1 << 16)
                        if not c:
                            break
                        data += c
                    s.close()
                    return json.loads(data)

                self.assertIn("not available", ask({"op": "evaluate"})["error"])
                self.assertIn("not available", ask({"op": "evaluate", "token": "guess"})["error"])
                self.assertEqual(ask({"op": "evaluate", "token": "secret"})["error"], "no task loaded")
                ask({"op": "quit", "token": "secret"})
            finally:
                srv.kill()
                srv.wait()


class Import(unittest.TestCase):
    def test_import_keeps_pool_tasks_only_and_copies_logs(self):
        import import_runs  # noqa: E402
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            os.makedirs(os.path.join(src, "tasks", "aa_1"))
            with open(os.path.join(src, "tasks.jsonl"), "w") as f:
                f.write(json.dumps({"task_id": "aa_1", "success": True, "sec": 10, "acceptance": None, "method": "pfresh"}) + "\n")
                f.write(json.dumps({"task_id": "bb_1", "success": False, "sec": 20}) + "\n")
                f.write(json.dumps({"task_id": "cc_1", "success": False, "error": "boom"}) + "\n")
            with open(os.path.join(src, "tasks", "aa_1", "stdout.log"), "w") as f:
                f.write("[memory-prefix] size=900\n[memory-prefix] size=1200\n")
            dest = os.path.join(d, "dest")
            n = import_runs.convert(src, dest, {"aa_1", "cc_1"})
            self.assertEqual(n, 1)  # bb_1 is outside the pool, cc_1 errored
            with open(os.path.join(dest, "rows.jsonl")) as f:
                row = json.loads(f.readline())
            self.assertEqual(row["prefix_chars"], 1200)
            self.assertNotIn("acceptance", row)  # only evaluator fields travel
            self.assertTrue(os.path.exists(os.path.join(dest, "tasks", "aa_1", "stdout.log")))


class LearnFreezePartition(unittest.TestCase):
    def test_learn_chunks_match_exp137_arm_b(self):
        ids = [f"t{i}" for i in range(168)]
        c = evaluate.chunks(ids, 4)
        self.assertEqual([len(x) for x in c], [42, 42, 42, 42])
        self.assertEqual(c[1][0], "t42")  # B_learn_b started at offset 42

    def test_sealed_tasks_use_the_memory_of_their_split_quarter(self):
        split = [f"s{i}" for i in range(417)]  # ceil(417 / 4) = 105, as B_chal used
        pool = {"name": "p", "task_ids": ["s0", "s104", "s105", "s300", "s416"], "split_ids": split}
        g = evaluate.memory_groups(pool, 4)
        self.assertEqual(g, {0: ["s0", "s104"], 1: ["s105"], 2: ["s300"], 3: ["s416"]})

    def test_a_pool_without_split_order_is_refused(self):
        with self.assertRaises(SystemExit):
            evaluate.memory_groups({"name": "p", "task_ids": ["a"]}, 4)

    def test_freeze_copies_a_wal_database_into_one_file(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "m.sqlite")
            con = sqlite3.connect(src)
            con.execute("pragma journal_mode=wal")
            con.execute("create table t(x)")
            con.execute("insert into t values (1)")
            con.commit()  # left open: the row may live only in the WAL
            dest = os.path.join(d, "frozen.sqlite")
            evaluate.freeze(src, dest)
            con.close()
            self.assertEqual(sqlite3.connect(dest).execute("select count(*) from t").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
