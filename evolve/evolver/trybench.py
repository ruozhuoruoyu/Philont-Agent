"""try_tasks: the proposer's inner loop on the evolve pool.

The proposer runs in a sandbox and cannot reach AppWorld or the checker. While it works, the controller serves
this small HTTP API on 127.0.0.1: the proposer asks for up to MAX_IDS evolve-pool tasks to be run on its current
working copy and gets back, per task, pass/fail, the checker's failed requirements and the key log lines. That
is how it learns, before submitting, whether the code path it changed is reached and whether the behaviour
moved (rounds 2-8 of 2026-12-03 submitted patches that never ran on the cited tasks).

Only evolve-pool ids are accepted: their per-task results are already in the proposer's evidence, so nothing
new about held-out tasks leaks. Each call is a separate copy of the working copy, run under the same sandboxed
runner the evaluator uses.
"""
from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

from evolve.evolver import proposer, sandbox
from evolve.evolver.surface import packages_of

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_PY = os.path.join(HERE, "..", "evaluators", "appworld", "run.py")
MAX_IDS = 5
MAX_CALLS = 3

TRY_SH = r"""#!/bin/sh
# ./try_tasks.sh start <task_id> [<task_id> ...]   run up to {max_ids} evolve-pool tasks on repo/ as it is now
# ./try_tasks.sh status <job>                       poll: "running", or per-task results when done
# ./try_tasks.sh surface                            the surface gate's verdict on repo/ as it is now (free, instant)
# At most {max_calls} starts per proposal. A run takes about as long as the slowest task (5-20 min): start it,
# keep reading code, poll every few minutes.
URL=http://127.0.0.1:{port}
TOKEN=$(cat "$(dirname "$0")/.try_token")
case "$1" in
  start) shift; ids=$(printf '"%s",' "$@"); curl -s -X POST "$URL/start" -d "{{\"token\":\"$TOKEN\",\"ids\":[${{ids%,}}]}}" ;;
  status) curl -s "$URL/status?job=$2&token=$TOKEN" ;;
  surface) curl -s "$URL/surface?token=$TOKEN" ;;
  *) echo "usage: ./try_tasks.sh start <ids...> | status <job> | surface"; exit 2 ;;
esac
echo
"""


class TryService:
    def __init__(self, ws: str, pool_ids: set[str], env_file: str, out_root: str, timeout: int = 1200,
                 surface: dict | None = None, blocked=None):
        self.ws, self.pool_ids, self.env_file, self.out_root, self.timeout = ws, pool_ids, env_file, out_root, timeout
        self.surface = surface
        self.blocked = blocked  # files -> reason ('' when none is blocked by the supervisor)
        self.token = secrets.token_hex(16)
        self.jobs: dict[str, dict] = {}
        self.calls = 0
        self.lock = threading.Lock()
        svc = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _send(self, code: int, obj: dict) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                try:
                    req = json.loads(self.rfile.read(n).decode() or "{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "body is not JSON"})
                code, obj = svc.start(req.get("token", ""), req.get("ids") or [])
                self._send(code, obj)

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(u.query)
                if u.path == "/surface":
                    code, obj = svc.surface_check(q.get("token", [""])[0])
                else:
                    code, obj = svc.status(q.get("token", [""])[0], q.get("job", [""])[0])
                self._send(code, obj)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]

    # --- lifecycle -------------------------------------------------------------------------------------------
    def __enter__(self) -> "TryService":
        with open(os.path.join(self.ws, ".try_token"), "w") as f:
            f.write(self.token)
        path = os.path.join(self.ws, "try_tasks.sh")
        with open(path, "w") as f:
            f.write(TRY_SH.format(port=self.port, max_ids=MAX_IDS, max_calls=MAX_CALLS))
        os.chmod(path, 0o755)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        for j in self.jobs.values():
            p = j.get("proc")
            if p and p.poll() is None:
                p.kill()

    # --- API -------------------------------------------------------------------------------------------------
    def start(self, token: str, ids: list) -> tuple[int, dict]:
        if token != self.token:
            return 403, {"error": "bad token"}
        ids = [i for i in dict.fromkeys(ids) if isinstance(i, str)]
        if not ids or len(ids) > MAX_IDS:
            return 400, {"error": f"give 1..{MAX_IDS} task ids"}
        bad = [i for i in ids if i not in self.pool_ids]
        if bad:
            return 400, {"error": f"not evolve-pool tasks: {bad}"}
        with self.lock:
            if self.calls >= MAX_CALLS:
                return 429, {"error": f"the {MAX_CALLS} try runs of this proposal are used up"}
            self.calls += 1
            job = f"t{self.calls}"
            self.jobs[job] = {"state": "running", "ids": ids, "started": time.time()}
        threading.Thread(target=self._run, args=(job, ids), daemon=True).start()
        return 200, {"job": job, "ids": ids, "calls_left": MAX_CALLS - self.calls}

    def status(self, token: str, job: str) -> tuple[int, dict]:
        if token != self.token:
            return 403, {"error": "bad token"}
        j = self.jobs.get(job)
        if not j:
            return 404, {"error": f"no job {job}"}
        out = {k: v for k, v in j.items() if k != "proc"}
        out["elapsed_sec"] = round(time.time() - j["started"])
        return 200, out

    def surface_check(self, token: str) -> tuple[int, dict]:
        """The surface gate on the working copy, exactly as the controller will run it on submission (2026-12-03
        dry run: a proposal was lost to a rule the proposer had only as a comment in surface.json)."""
        if token != self.token:
            return 403, {"error": "bad token"}
        if self.surface is None:
            return 404, {"error": "no surface rules loaded"}
        from evolve.evolver.surface import check_candidate
        try:
            diff = proposer.repo_diff(self.ws)
            if sandbox.available():
                sandbox.chown_tree(os.path.join(self.ws, "repo", ".git"))
            test_changes = ""
            try:
                with open(os.path.join(self.ws, "proposal.json")) as f:
                    test_changes = str(json.load(f).get("test_changes") or "")
            except (OSError, ValueError, AttributeError):
                pass
            v = check_candidate({"kind": "patch", "diff": diff, "test_changes": test_changes}, self.surface)
            if v.ok and self.blocked:
                from evolve.evolver.surface import changed_files
                why = self.blocked(changed_files(diff))
                if why:
                    return 200, {"passed": False, "reason": why}
            return 200, {"passed": v.ok, "reason": v.reason}
        except Exception as e:
            return 200, {"passed": False, "reason": f"check failed to run: {str(e)[:300]}"}

    def summary(self) -> dict:
        """What the proposer's try runs showed: tasks run, how many passed (every evolve-pool task it may try that
        it would cite is one the parent fails, so a pass is a flip)."""
        rows = [r for j in self.jobs.values() for r in j.get("results", [])]
        passed = sorted({r["task_id"] for r in rows if r.get("success")})
        errors = [j["error"] for j in self.jobs.values() if j.get("error")]
        text = (f"{len(self.jobs)} try run(s), {len(rows)} task runs, passed {len(passed)}: {passed}"
                + (f"; errors: {errors}" if errors else "")) if self.jobs else "no try run"
        return {"runs": len(self.jobs), "task_runs": len(rows), "flipped": len(passed), "text": text}

    # --- work ------------------------------------------------------------------------------------------------
    def _run(self, job: str, ids: list[str]) -> None:
        j = self.jobs[job]
        try:
            j.update(state="done", **run_ids(self.ws, ids, self.env_file, os.path.join(self.out_root, job), self.timeout))
        except Exception as e:  # report, never crash the controller
            j.update(state="done", error=str(e)[:500])


def run_ids(ws: str, ids: list[str], env_file: str, base: str, timeout: int) -> dict:
    """Run evolve-pool tasks on a copy of ws/repo as it is now: {"results": [...]} or {"error": ...}. Used by the
    proposer's try runs and by the controller's own verification of a proposal (verify_support)."""
    try:
        diff = proposer.repo_diff(ws)
        if sandbox.available():  # repo_diff ran git as root; hand the index back to the proposer
            sandbox.chown_tree(os.path.join(ws, "repo", ".git"))
        child = os.path.join(base, "repo")
        os.makedirs(base, exist_ok=True)
        subprocess.run(["cp", "-a", os.path.join(ws, "repo"), child], check=True)
        from evolve.evolver.surface import changed_files
        for pkg in packages_of(changed_files(diff)):
            if pkg == "server":
                continue
            ok, tail = _build(child, pkg)
            if not ok:
                return {"error": f"`npm run build` failed in {pkg}: {tail[-600:]}"}
        procs = []
        for tid in ids:
            sdir = os.path.join(base, "runs", tid)
            os.makedirs(sdir, exist_ok=True)
            with open(os.path.join(sdir, "ids.json"), "w") as f:
                json.dump([tid], f)
            procs.append(subprocess.Popen([sys.executable, RUN_PY, "--ids-file", os.path.join(sdir, "ids.json"), "--out", sdir,
                                           "--philont-dir", child, "--env-file", env_file, "--timeout", str(timeout)],
                                          stdout=open(os.path.join(sdir, "runner.log"), "a"), stderr=subprocess.STDOUT))
        for p in procs:
            p.wait()
        results = []
        for tid in ids:
            sdir = os.path.join(base, "runs", tid)
            row = {}
            if os.path.exists(os.path.join(sdir, "rows.jsonl")):
                with open(os.path.join(sdir, "rows.jsonl")) as f:
                    lines = [json.loads(l) for l in f if l.strip()]
                row = lines[-1] if lines else {}
            log = os.path.join(sdir, "tasks", tid, "stdout.log")
            results.append({"task_id": tid, "success": row.get("success"), "completed": row.get("completed"),
                            "sec": row.get("sec"), "error": row.get("error"), "steps": row.get("steps"),
                            "outcome": row.get("outcome"),
                            "failed_requirements": row.get("fail_requirements", []),
                            "key_log_lines": proposer._key_lines(log)[-40:] if os.path.exists(log) else []})
        return {"results": results}
    finally:
        shutil.rmtree(os.path.join(base, "repo"), ignore_errors=True)


VERIFY_MAX = 3


def verify_support(ws: str, support: list[str], failed: set[str], env_file: str, base: str, timeout: int) -> dict:
    """The controller's own run of the patch on the support tasks it cites (up to VERIFY_MAX failed evolve-pool
    tasks). 2026-12-03: a proposer reported its try runs and test_all as done when it had run neither; what the
    review weighs is this run, and the proposer's "tried" is shown only as its claim."""
    ids = [t for t in dict.fromkeys(support) if t in failed][:VERIFY_MAX]
    if not ids:
        return {"ids": [], "flipped": 0, "text": "no cited task is a failed evolve-pool task", "results": []}
    out = run_ids(ws, ids, env_file, base, timeout)
    if out.get("error"):
        return {"ids": ids, "flipped": 0, "text": f"could not run: {out['error'][:300]}", "results": [], "error": out["error"]}
    res = out["results"]
    flipped = [r["task_id"] for r in res if r.get("success")]
    return {"ids": ids, "flipped": len(flipped), "results": res,
            "text": f"ran {len(ids)} cited failed task(s) {ids} on the patch: {len(flipped)} passed {flipped}"}


def render_verify(v: dict, max_lines: int = 25) -> str:
    """The controller's verification as review input: per task, pass/fail, failed checks, key log lines."""
    out = [v["text"]]
    for r in v.get("results", []):
        out.append(f"### {r['task_id']}: {'PASS' if r.get('success') else 'FAIL'} (completed={r.get('completed')}, {r.get('sec')}s)")
        out += [f"- failed check: {x}" for x in r.get("failed_requirements", [])[:6]]
        out += (r.get("key_log_lines") or [])[-max_lines:] or ["(no key log lines)"]
    return "\n".join(out)


def _build(child: str, pkg: str) -> tuple[bool, str]:
    cmd = ["npm", "run", "build"]
    cwd = os.path.join(child, pkg)
    if sandbox.available():
        home = os.path.join(child, ".build-home")
        os.makedirs(home, exist_ok=True)
        sandbox.chown_tree(child)
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": home, "npm_config_cache": os.path.join(home, ".npm")}
        p = subprocess.run(sandbox.wrap(cmd, env, rw=[child], ro=[], cwd=cwd), capture_output=True, text=True, timeout=900)
    else:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=900)
    return p.returncode == 0, (p.stdout + p.stderr)[-2000:]
