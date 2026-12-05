"""Run philont (headless) on a list of AppWorld tasks: one slice of one evaluation run.

Each task: load it in a private aw_server, run one philont headless session with the shell tool reaching
AppWorld through `aw`, then score it with the unit-test checker (token-gated; never visible to the agent).
Memory: `fresh` (a new store per task, the leaderboard protocol), `shared` (one store for the slice, learning
online across tasks), or `frozen:<path>` (that store copied over before every task: evolve-then-freeze).
Resumes from rows.jsonl. Ported from philosophers exp 116 run_aw.py. Each slice grades under its own AppWorld
experiment name (expname.py), and AppWorld's execution log is copied to tasks/<id>/appworld/logs.

Env: APPWORLD_ROOT (AppWorld data dir), APPWORLD_PY (python with appworld installed).
"""
import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..")))
from evolve.evolver import sandbox  # noqa: E402
sys.path.insert(0, HERE)
from expname import experiment_name, lock_experiment  # noqa: E402
APPWORLD_ROOT = os.environ["APPWORLD_ROOT"]
APPWORLD_PY = os.environ["APPWORLD_PY"]

ap = argparse.ArgumentParser()
ap.add_argument("--ids-file", required=True, help="JSON list of task ids, in run order")
ap.add_argument("--out", required=True, help="slice directory (rows.jsonl, per-task logs)")
ap.add_argument("--philont-dir", required=True, help="candidate checkout (server/ under it, node_modules installed)")
ap.add_argument("--env-file", required=True, help="merged env file for this candidate")
ap.add_argument("--memory", default="fresh", help="fresh | shared | frozen:<sqlite path>")
ap.add_argument("--timeout", type=int, default=1200)
A = ap.parse_args()

with open(A.ids_file) as f:
    IDS = json.load(f)
os.makedirs(A.out, exist_ok=True)
SANDBOX = os.path.join(A.out, "home")
os.makedirs(SANDBOX, exist_ok=True)
ROWS = os.path.join(A.out, "rows.jsonl")
# The socket lives in a private directory under /tmp: the sandbox hides /tmp and mounts back only this one, so
# an agent cannot reach another task's AppWorld server.
SOCK_DIR = os.path.join("/tmp", f"awe_{secrets.token_hex(6)}")
os.makedirs(SOCK_DIR, mode=0o755, exist_ok=True)
SOCK = os.path.join(SOCK_DIR, "s.sock")
SANDBOXED = sandbox.available()
if sandbox.host_problem():  # a run on a broken host scores the host, not the candidate
    sys.exit(f"run.py: host not fit: {sandbox.host_problem()}")
TOKEN = secrets.token_hex(16)
# One experiment name per slice directory, held under a lock (expname.py: concurrent runs used to share "sliceN"
# and the grader read whichever run had saved last).
EXP = experiment_name(A.out)
EXP_OUTPUTS = os.path.join(APPWORLD_ROOT, "experiments", "outputs")
try:
    EXP_LOCK = lock_experiment(EXP_OUTPUTS, EXP)
except RuntimeError as e:
    sys.exit(f"run.py: {e}")
PHILONT_SERVER = os.path.join(A.philont_dir, "server")

# From philosophers/experiments/116-appworld/run_aw.py (exp 137), with one correction (owner 2026-12-04, headroom
# audit): the old text said "'friends/family' means my phone contacts", and 6 of 22 persistent evolve-pool failures
# (3d9a636_*, 32616b5_*) were the agent taking ALL contacts where the checker wants only those labelled friend.
# Runs before this change are not comparable with runs after it.
TASK_TMPL = ("I am your supervisor, and you are an AI Assistant whose job is to complete my day-to-day tasks fully autonomously inside AppWorld, a simulated phone/computer whose apps (spotify, venmo, gmail, phone, file_system, amazon, splitwise, simple_note, todoist) are exposed as Python APIs.\n"
             "The ONLY way to act is the `shell` tool running the `aw` command, which executes Python in a stateful REPL (variables persist between calls):\n"
             "  aw exec <<'EOF'\n  <python code>\n  EOF\n"
             "  aw task            re-print this task and my personal info\n"
             "Inside the code: apis.api_docs.show_app_descriptions(); apis.api_docs.show_api_descriptions(app_name='spotify'); apis.api_docs.show_api_doc(app_name='spotify', api_name='login') show the available apps/APIs/specs; always print() what you want to see. "
             "Example: passwords = apis.supervisor.show_account_passwords(); token = apis.spotify.login(username='<my email>', password=<spotify password>)['access_token']; then call that app's APIs with access_token=token. Paginated APIs: loop page_index until an empty page.\n"
             "Key instructions: act fully on your own, never ask me anything; never invent or guess values (look them up via APIs); when I omit details choose any valid value; avoid collateral damage (only do what I ask). "
             "My personal info (credentials, addresses, cards) is in the supervisor app; people I name by relationship ('friends', 'family', 'coworkers', 'roommates', ...) are those of my phone contacts whose relationship is that one; get the current date/time from datetime.now() or the phone app, never from your own clock; use complete day ranges for 'yesterday' etc.; 'file system' means the file_system app. "
             "Always read an API's spec (show_api_doc) before calling it; write small chunks of code, one chunk per call; do not use readFile/writeFile or any other tool (they act on an unrelated machine).\n"
             "You MUST finish by running apis.supervisor.complete_task(answer=...) if the task asks a question (answer = only the entity/number/value, not a sentence; numbers numeric) or apis.supervisor.complete_task() if it does not. Do not call it before the work is fully done. Then reply with a two-line report.\n\n"
             "My name is: {first} {last}. My personal email is {email} and phone number is {phone}.\nTask: {instr}")

PREFIX_RE = re.compile(r"\[memory-prefix\] size=(\d+)")
STATE_VERIFY_RE = re.compile(r"\[state-verify\] session=\S+ holding the reply")


def call(req, retries=30, timeout=900):
    for _ in range(retries):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(SOCK)
            s.sendall((json.dumps(req) + "\n").encode())
            d = b""
            while not d.endswith(b"\n"):
                c = s.recv(1 << 20)
                if not c:
                    break
                d += c
            s.close()
            return json.loads(d.decode() or "{}")
        except Exception:
            time.sleep(2)
    raise RuntimeError("aw server unreachable")


def privileged(op, **kw):
    return call({"op": op, "token": TOKEN, **kw})


done = set()
if os.path.exists(ROWS):
    with open(ROWS) as f:
        for line in f:
            r = json.loads(line)
            if not r.get("error"):
                done.add(r["task_id"])

server = subprocess.Popen([APPWORLD_PY, os.path.join(HERE, "aw_server.py"), SOCK], cwd=APPWORLD_ROOT,
                          env={**os.environ, "AW_SERVER_TOKEN": TOKEN},
                          stdout=open(os.path.join(A.out, "server.log"), "a"), stderr=subprocess.STDOUT)
shared_mem = os.path.join(A.out, "memory", "memory.sqlite")
try:
    for pos, tid in enumerate(IDS):
        if tid in done:
            continue
        t0 = time.time()
        row = {"task_id": tid, "pos": pos}
        try:
            r = privileged("load", task_id=tid, experiment=EXP)
            sup, instr = r["supervisor"], r["instruction"]
            tdir = os.path.join(A.out, "tasks", tid)
            ws = os.path.join(SANDBOX, "ws", tid)
            os.makedirs(tdir, exist_ok=True)
            os.makedirs(ws, exist_ok=True)
            if A.memory == "shared":
                memdb = shared_mem
            else:
                memdb = os.path.join(tdir, "memory", "memory.sqlite")
            os.makedirs(os.path.dirname(memdb), exist_ok=True)
            if A.memory.startswith("frozen:"):
                shutil.copyfile(A.memory.split(":", 1)[1], memdb)
            env_copy = os.path.join(tdir, ".agent.env")
            shutil.copyfile(A.env_file, env_copy)
            os.chmod(env_copy, 0o600)
            env = {"PATH": HERE + ":/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": SANDBOX, "USERPROFILE": SANDBOX,
                   "PHILONT_HOME": SANDBOX, "PHILONT_ROOT": SANDBOX, "PHILONT_AUTONOMOUS": "0", "TELEGRAM_ENABLED": "0",
                   "WECHAT_ENABLED": "0", "PHILONT_MCP_BROWSER": "0", "PHILONT_ENV_FILE": env_copy, "AW_SOCKET": SOCK}
            cmd = ["node", os.path.join(PHILONT_SERVER, "node_modules", "tsx", "dist", "cli.mjs"), os.path.join(PHILONT_SERVER, "src", "headless.ts"),
                   "--task", TASK_TMPL.format(first=sup["first_name"], last=sup["last_name"], email=sup["email"], phone=sup["phone_number"], instr=instr),
                   "--workspace", ws, "--output", tdir, "--timeout", str(A.timeout), "--memory-db", memdb, "--preamble", "none"]
            if SANDBOXED:
                # The agent under evaluation runs candidate code: it sees only its home, its task dir, its memory,
                # its AppWorld socket, the candidate checkout and the `aw` client - never the checker, the pool
                # definitions, other tasks' results or the AppWorld ground truth.
                rw = list(dict.fromkeys([SANDBOX, tdir, os.path.dirname(memdb), SOCK_DIR]))
                for d in rw:
                    if d != SOCK_DIR:
                        sandbox.chown_tree(d)
                # An agent that never started (sandbox setup failed, node crashed on load) is an infrastructure
                # fault, not a task failure: retry once, then record it as an error (excluded from scoring and
                # retried on resume). 12-03: a stage-dir collision made 20 of 267 runs "fail" in ~6 s with 0 steps.
                for attempt in (1, 2):
                    argv = sandbox.wrap(cmd, env, rw=rw, ro=[A.philont_dir, HERE], cwd=PHILONT_SERVER)
                    p = subprocess.run(argv, capture_output=True, text=True, timeout=A.timeout + 600)
                    if os.path.exists(os.path.join(tdir, "result.json")) or "[env] .env loaded" in p.stdout:
                        break
                    if attempt == 1:
                        privileged("load", task_id=tid, experiment=EXP)
                else:
                    raise RuntimeError("agent did not start: " + (p.stderr or p.stdout)[-240:].replace("\n", " | "))
            else:
                p = subprocess.run(cmd, env=env, cwd=PHILONT_SERVER, capture_output=True, text=True, timeout=A.timeout + 600)
            try:
                os.remove(env_copy)
            except FileNotFoundError:
                pass
            log = p.stdout[-200000:] + "\n" + p.stderr[-20000:]
            with open(os.path.join(tdir, "stdout.log"), "w") as f:
                f.write(log[-40000:])
            res_path = os.path.join(tdir, "result.json")
            res = json.load(open(res_path)) if os.path.exists(res_path) else {}
            ev = privileged("evaluate")
            # AppWorld's own trace (code run, API calls) kept with this run's task directory. Not the checker's report:
            # it spells out ground-truth values, and open-pool task directories are what the proposer reads.
            for sub in ("logs",):
                src = os.path.join(EXP_OUTPUTS, EXP, "tasks", tid, sub)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(tdir, "appworld", sub), dirs_exist_ok=True)
            st = call({"op": "state"})
            prefixes = [int(x) for x in PREFIX_RE.findall(log)]
            row.update({
                "success": bool(ev.get("success")), "difficulty": ev.get("difficulty"), "num_tests": ev.get("num_tests"),
                "fail_requirements": [f["requirement"][:120] for f in ev.get("failures", [])][:5],
                "completed": ev.get("completed"), "steps": st.get("execs"), "outcome": res.get("outcomeType"),
                "prefix_chars": max(prefixes) if prefixes else None,
                "state_verify": len(STATE_VERIFY_RE.findall(log)),
                "rate_limited": log.count(" 429 "),
                "experiment": EXP,
            })
        except Exception as e:
            row.update({"success": False, "error": str(e)[:300]})
        row["sec"] = round(time.time() - t0, 1)
        with open(ROWS, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"[{os.path.basename(A.out)}] {tid} {'PASS' if row.get('success') else 'FAIL'} steps={row.get('steps')} {row['sec']}s {row.get('error', '')[:80]}", flush=True)
finally:
    try:
        privileged("quit")
    except Exception:
        pass
    try:
        server.kill()
    except Exception:
        pass
    shutil.rmtree(SOCK_DIR, ignore_errors=True)
