"""One RSI iteration, end to end (docs/design/rsi_harness_evolution.md §3).

  loop.py init     --base-dir D --base-env E --evolve-pool P --screen-pool P --sealed-pool P [--slices 4]
  loop.py baseline                 run the parent on evolve (1 seed), screen (1 seed), sealed (2 seeds: the noise band)
  loop.py step [--dry-run]         propose one candidate and take it through every gate
  loop.py approve <candidate id>   the owner's yes: the accepted candidate becomes the parent

Gates, in order; the first failure rejects (non-compensatory):
  proposal   the proposer wrote a parseable candidate; kind "none" is recorded as a FINDING (the dominant failure
             is not controlled by anything on the surface, and what would control it)
  surface    the change is one unit of evolve/surface.json, in range, not on the never list
  support    ≥2 distinct tasks the parent really failed are cited
  review     a separate model call, blind to scores, finds that ≥2 cited tasks' logs show the mechanism the unit controls
  screen     open screen pool: the child loses at most 2 more tasks than it wins against the parent
  code       param: the env it sets is read by the parent's checkout (else a no-op). diff: the patched child checkout
             applies, type-checks and passes its package's test suites (run after review: it costs a build)
  protocol   a unit marked learn-freeze in surface.json acts only through memory: the child learns online over the
             evolve pool and its frozen memory is used on the sealed pool, against the parent's learn-freeze
             baseline; the screen gate then reads the screen tasks from the learn phase itself
  sealed     sealed pool, 2 seeds, decided by the evaluator (gain above the band, 2:1, no regressed group,
             cost and false-completion gates); this program only ever sees the decision and its aggregate reasons
Accepted candidates stop at `accepted-pending-owner`: nothing changes the parent without `approve`.
State lives in $PHILONT_EVOLVE_HOME (default ~/.philont-evolve): state.json, archive.jsonl, proposer workspaces, reports.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, REPO)
from evolve.evolver import supervisor, proposer, review, sandbox, stats, trybench  # noqa: E402
from evolve.evolver.archive import Archive  # noqa: E402
from evolve.evolver.surface import changed_files, check_candidate, env_overrides, load_surface, packages_of  # noqa: E402

EVALUATE = os.path.join(REPO, "evolve", "evaluators", "appworld", "evaluate.py")
HOME = os.environ.get("PHILONT_EVOLVE_HOME", os.path.expanduser("~/.philont-evolve"))
STATE = os.path.join(HOME, "state.json")
TIMEOUT = 1200


def load_state() -> dict:
    with open(STATE) as f:
        return json.load(f)


def save_state(s: dict) -> None:
    os.makedirs(HOME, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, STATE)


def evaluate_run(s: dict, name: str, pool_key: str, seeds: int, overrides: dict[str, str], candidate_dir: str,
                 protocol: str = "fresh", phase: str = "all", limit: int = 0, slices: int = 0) -> dict:
    cmd = [sys.executable, EVALUATE, "run", "--name", name, "--candidate-dir", candidate_dir, "--base-env", s["base_env"],
           "--pool", s["pools"][pool_key], "--seeds", str(seeds), "--slices", str(slices or s.get("slices", 4)),
           "--timeout", str(TIMEOUT)]
    if protocol == "learn-freeze":
        cmd += ["--memory", "learn-freeze", "--learn-pool", s["pools"]["evolve"], "--phase", phase]
    for k, v in overrides.items():
        cmd += ["--override", f"{k}={v}"]
    if limit:
        cmd += ["--limit", str(limit)]
    p = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


def unit_of(surface: dict, candidate: dict) -> dict:
    if candidate.get("kind") == "patch":
        files = changed_files(candidate.get("diff", ""))
        return {"id": "patch", "path": ", ".join(files), "files": files, "packages": packages_of(files),
                "protocol": candidate.get("protocol") if candidate.get("protocol") in ("fresh", "learn-freeze") else "fresh",
                "note": "a whole-repository patch (phase 3); the files it touches are listed above"}
    uid = candidate.get("unit")
    if candidate.get("kind") == "diff":
        return next((u for u in surface.get("modules", {}).get("units", []) if u["id"] == uid), {"id": uid})
    return next((p for p in surface.get("params", []) if p["id"] == uid), {"id": uid})


def _run(cmd: list[str], cwd: str, timeout: int, jail: str | None = None) -> tuple[bool, str]:
    """Run a build/test step; with `jail` (a child checkout) the step runs in the sandbox with only that
    directory mounted, because a candidate's tests are code the proposer wrote."""
    try:
        if jail and sandbox.available():
            home = os.path.join(jail, ".build-home")
            os.makedirs(home, exist_ok=True)
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home,
                   "npm_config_cache": os.path.join(home, ".npm"), "npm_config_update_notifier": "false"}
            run = lambda: subprocess.run(sandbox.wrap(cmd, env, rw=[jail], ro=[], cwd=cwd),  # noqa: E731
                                         capture_output=True, text=True, timeout=timeout)
        else:
            run = lambda: subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,  # noqa: E731
                                         env={**os.environ, "npm_config_update_notifier": "false"})
        p = run()
        if p.returncode != 0 and not _meaningful(p.stdout + p.stderr):
            # 12-04: tsc "failed" twice with nothing but npm's update notice as output, and the repair rounds went
            # to the proposer with no error to fix. A failure with no diagnostic is retried once as a fault.
            p = run()
            if p.returncode != 0 and not _meaningful(p.stdout + p.stderr):
                return False, f"{' '.join(cmd)}: exited {p.returncode} with no diagnostic output, twice (infrastructure?)"
    except subprocess.TimeoutExpired:
        return False, f"{' '.join(cmd)}: timed out after {timeout}s"
    out = (p.stdout + "\n" + p.stderr).strip()
    tail = "\n".join(out.splitlines()[-25:])
    if p.returncode != 0:
        # The tail of a node:test run is only the summary; name the failing tests (and their location) so the
        # rejection tells the proposer which pinned behaviour its patch broke.
        failed = failing_tests(out)
        if failed:
            tail = "failing tests: " + "; ".join(failed) + "\n" + tail
    return p.returncode == 0, tail


def _meaningful(out: str) -> bool:
    return any(l.strip() and not l.startswith("npm notice") for l in out.splitlines())


def _headline(tail: str) -> str:
    lines = tail.splitlines()
    if not lines:
        return ""
    return lines[0] if lines[0].startswith("failing tests: ") else lines[-1]


def failing_tests(out: str, cap: int = 8) -> list[str]:
    """Names of failed node:test cases (`not ok N - name`) with their file:line, at most `cap`."""
    names, lines = [], out.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"\s*not ok \d+ - (.*)", line)
        if not m:
            continue
        loc = next((f.group(1) for l in lines[i + 1:i + 12] if "location:" in l
                    for f in [re.search(r"((?:server|agent-memory)/tests/[^:']+)", l)] if f), "")
        err = next((e.group(1).strip().strip("'\"") for l in lines[i + 1:i + 30]
                    for e in [re.match(r"\s*error: (.+)", l)] if e and e.group(1).strip() not in ("|-", "|", ">-")), "")
        names.append(m.group(1) + (f" ({loc})" if loc else "") + (f" [{err[:160]}]" if err else ""))
    return names[:cap]


def build_gate(cid: str, unit: dict, diff: str, parent_dir: str) -> tuple[bool, str, str]:
    """A patch candidate becomes a child checkout: a copy of the parent with the patch applied. It must type-check
    and pass its package's whole test suite (and the server's, which consumes agent-memory) before any task is
    spent on it. Returns (ok, why, child_dir); a failed child is deleted, its build log kept."""
    child = os.path.join(HOME, "children", cid)
    log = os.path.join(HOME, "children", f"{cid}.build.log")
    os.makedirs(os.path.dirname(child), exist_ok=True)
    shutil.rmtree(child, ignore_errors=True)  # a repaired candidate is rebuilt from scratch
    subprocess.run(["cp", "-a", parent_dir, child], check=True)
    patch = os.path.join(HOME, "children", f"{cid}.diff")
    with open(patch, "w") as f:
        f.write(diff)
    steps = [(["git", "apply", "--whitespace=nowarn", patch], child, 60, False)]
    pkgs = unit.get("packages") or (["agent-memory", "server"] if unit.get("package") == "agent-memory" else ["server"])
    for pkg in pkgs:
        if pkg == "server":
            continue
        # tsc rebuilds the package's dist (the server consumes it), then its own suite.
        steps.append((["npm", "run", "build"], os.path.join(child, pkg), 900, True))
        steps.append((["npm", "test"], os.path.join(child, pkg), 1800, True))
    steps += [(["npx", "tsc", "--noEmit", "-p", "."], os.path.join(child, "server"), 600, True),
              (["npm", "test"], os.path.join(child, "server"), 2400, True)]
    if sandbox.available():
        sandbox.chown_tree(child)
    with open(log, "a") as lf:  # every build attempt of a candidate (repair rounds) stays in the log
        lf.write(f"===== build at {time.strftime('%F %T')}\n")
        for cmd, cwd, t, jailed in steps:
            ok, tail = _run(cmd, cwd, t, jail=child if jailed else None)
            lf.write(f"$ {' '.join(cmd)}  (in {os.path.relpath(cwd, child) or '.'})\n{tail}\n\n")
            if not ok:
                shutil.rmtree(child, ignore_errors=True)
                return False, f"`{' '.join(cmd)}` failed: {_headline(tail)} (log {log})", ""
    return True, "patch applies, type-checks and passes the test suites", child


def code_gate(unit: dict, parent_dir: str) -> tuple[bool, str]:
    """The env the candidate sets must be read by the parent's code, or the candidate is a no-op that would be
    scored as 'no effect' (e.g. a flag that exists on main but not in the parent snapshot)."""
    src = os.path.join(parent_dir, unit.get("source", ""))
    if not unit.get("env") or not os.path.isfile(src):
        return False, f"{unit.get('source')} does not exist in the parent's checkout"
    with open(src, errors="replace") as f:
        if unit["env"] not in f.read():
            return False, f"{unit['env']} is not read by {unit['source']} in the parent's checkout"
    return True, f"{unit['env']} read by {unit['source']}"


def evaluate_compare(s: dict, parent_names: list[str], child_name: str, sequential: bool = False, final: bool = False,
                     band_from: list[str] | None = None) -> dict:
    cmd = [sys.executable, EVALUATE, "compare", "--pool", s["pools"]["sealed"], "--parent", ",".join(parent_names),
           "--child", child_name, "--band-from", ",".join(band_from or parent_names)]
    cmd += ["--sequential"] if sequential else []
    cmd += ["--final"] if final else []
    p = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


SEQ_BATCH = 20  # sealed tasks per sequential batch (× SEALED_SEEDS seeds, each arm)
# Seeds per arm in the sealed sequential test. 2 -> 4 on 2026-12-04 (owner): an A/A run (parent vs parent, run
# together) went 2:5 with 13 ties on 20 tasks, and a simulation calibrated to the parent's per-task pass rates
# gave 2 seeds a 14% / 46% chance to accept a true +4.7 / +9.4 pt gain; 4 seeds give 22% / 70% for about twice
# the task runs, at the same ~2% false-accept rate. Loosening the alternative (P1 0.6) bought nothing.
SEALED_SEEDS = 4


def sealed_slices(s: dict) -> int:
    """Slices per arm in the sealed test. Every slice of every seed is one AppWorld server (~420 MB) plus an agent,
    all at once; 2026-12-05 the 2 -> 4 seed change doubled that to 32 servers (13.5 GB) on a 15 GB host and the OOM
    killer ended the run. Held at the 2-seed load: slices x seeds per arm stays 2 x the configured slices."""
    return max(1, s.get("slices", 4) * 2 // SEALED_SEEDS)


def sealed_sequential(s: dict, child_name: str, overrides: dict[str, str], child_dir: str) -> dict:
    """Run the sealed pool in batches and stop as soon as the sequential test decides (stats.decide_sequential).

    Contemporaneous control (2026-12-03): the parent is re-run on the same tasks, batch by batch, alongside the
    child, and the child is compared with THAT run, never with a baseline from days earlier: the gateway, the
    model service and the host drift (a sandbox change forced a rebaseline the same day; a broken /dev/null went
    unnoticed for ten minutes), and a difference between runs at different times measures the drift too. The
    noise band is the spread between the control's own two seeds. The controller never learns the pool size from
    the pool file: the evaluator reports it with each decision."""
    from concurrent.futures import ThreadPoolExecutor
    ctl = f"{child_name}-ctl"
    limit = 0
    while True:
        limit += SEQ_BATCH
        with ThreadPoolExecutor(2) as ex:
            jobs = [ex.submit(evaluate_run, s, child_name, "sealed", SEALED_SEEDS, overrides, child_dir, limit=limit,
                              slices=sealed_slices(s)),
                    ex.submit(evaluate_run, s, ctl, "sealed", SEALED_SEEDS, s["parent"]["overrides"], s["base_dir"], limit=limit,
                              slices=sealed_slices(s))]
            for j in jobs:
                j.result()
        d = evaluate_compare(s, [ctl], child_name, sequential=True, band_from=[ctl])
        if d["state"] != "continue":
            d["control"] = ctl
            return d


SEALED_DECISIONS_PER_DRAW = 12


def sealed_budget_check(s: dict) -> str:
    """Each sealed decision tells the evolver something about the sealed tasks (accept/reject and a coarse reason),
    and a long loop that keeps choosing among candidates by those decisions ends up fitted to the pool. So a draw
    of the pool serves at most SEALED_DECISIONS_PER_DRAW decisions; then the evaluator redraws it from tasks never
    used (fresh scenarios first). '' when a decision may run; otherwise why not (the reserve is spent)."""
    b = s.setdefault("sealed_budget", {"draw": 1, "used": 0, "max": SEALED_DECISIONS_PER_DRAW})
    if b["used"] < b["max"]:
        return ""
    p = subprocess.run([sys.executable, EVALUATE, "redraw", "--pool", s["pools"]["sealed"]], capture_output=True, text=True)
    if p.returncode != 0:
        return f"sealed pool spent ({b['used']} decisions on draw {b['draw']}) and cannot be redrawn: {p.stderr.strip()[-300:]}"
    info = json.loads(p.stdout.strip().splitlines()[-1])
    b.update(draw=info["version"], used=0)
    s.setdefault("sealed_draws", []).append({"version": info["version"], "size": info["size"],
                                             "fresh_scenarios": info.get("fresh_scenarios"), "at": time.strftime("%F %T")})
    save_state(s)
    return ""


def sealed_budget_spend(s: dict) -> None:
    s.setdefault("sealed_budget", {"draw": 1, "used": 0, "max": SEALED_DECISIONS_PER_DRAW})["used"] += 1
    save_state(s)


def open_rows(name: str) -> dict[str, dict]:
    """Per-task rows of an OPEN-pool run (the evolve or screen pool); sealed runs are never read here."""
    sys.path.insert(0, os.path.dirname(EVALUATE))
    import evaluate  # noqa: E402
    return evaluate.load_rows(os.path.join(HOME, "runs", name))


def cmd_init(a) -> None:
    pools = {"evolve": a.evolve_pool, "screen": a.screen_pool, "sealed": a.sealed_pool}
    for k, p in pools.items():
        with open(p) as f:
            sealed = bool(json.load(f).get("sealed"))
        if sealed != (k == "sealed"):
            sys.exit(f"pool {k} ({p}) has sealed={sealed}; only the sealed pool may be sealed, and it must be")
    save_state({"base_dir": os.path.abspath(a.base_dir), "base_env": os.path.abspath(a.base_env), "pools": pools,
                "slices": a.slices, "parent": {"id": "root", "overrides": {}}, "parent_runs": {}})
    print(f"initialised {STATE}")


def cmd_baseline(_a) -> None:
    s = load_state()
    pid, ov = s["parent"]["id"], s["parent"]["overrides"]
    runs = s.setdefault("parent_runs", {})
    if "evolve" not in runs:
        evaluate_run(s, f"{pid}-evolve", "evolve", 1, ov, s["base_dir"])
        runs["evolve"] = f"{pid}-evolve"
        save_state(s)
    if "screen" not in runs:
        evaluate_run(s, f"{pid}-screen", "screen", 1, ov, s["base_dir"])
        runs["screen"] = f"{pid}-screen"
        save_state(s)
    if "sealed" not in runs:
        out = evaluate_run(s, f"{pid}-sealed", "sealed", 2, ov, s["base_dir"])
        runs["sealed"] = [f"{pid}-sealed"]
        save_state(s)
        print(json.dumps(out))
    if "sealed_learned" not in runs:
        out = evaluate_run(s, f"{pid}-sealed-learned", "sealed", 2, ov, s["base_dir"], "learn-freeze")
        runs["sealed_learned"] = [f"{pid}-sealed-learned"]
        runs["learn"] = f"{pid}-sealed-learned-learn"
        save_state(s)
        print(json.dumps(out))
    print(json.dumps({"parent": pid, "runs": runs}))


REPAIR_MAX = 2  # repair rounds per step (surface / support / build / verification failures of a patch)


def _pre_review(s, cid, candidate, prop, surface, failed, ws, parent_env, try_root):
    """The cheap gates before the review, in order, for the candidate as it is now. Returns (failed gate or None,
    why, child_dir, built, verified text, verify result). A verification with no task flipped is returned as gate
    'verify' so it can be repaired; it never rejects on its own."""
    arch = Archive(os.path.join(HOME, "archive.jsonl"))
    if candidate.get("kind") in ("diff", "patch") and not candidate.get("diff"):
        return "surface", "a patch candidate with no edit in its working copy", s["base_dir"], False, "", None
    v = check_candidate(candidate, surface)
    if not v.ok:
        return "surface", v.reason, s["base_dir"], False, "", None
    blocked = supervisor.blocked_reason(s, changed_files(candidate.get("diff", "")))
    if blocked:
        return "surface", blocked, s["base_dir"], False, "", None
    arch.record_gate(cid, "surface", True, v.reason)
    ok, why = proposer.support_check(prop, failed)
    if not ok:
        return "support", why, s["base_dir"], False, "", None
    arch.record_gate(cid, "support", True, why)
    if candidate.get("kind") != "patch":
        return None, "", s["base_dir"], False, "", None
    # Built and tested before the controller spends ~20 min running it on tasks.
    ok, why, child_dir = build_gate(cid, unit_of(surface, candidate), candidate["diff"], s["base_dir"])
    if not ok:
        return "code", why, s["base_dir"], False, "", None
    arch.record_gate(cid, "code", True, why)
    if not (parent_env and os.path.isdir(os.path.join(ws, "repo"))):
        return None, "", child_dir, True, "", None
    # The controller runs the patch on the cited failed tasks itself; the review weighs that, not the proposer's
    # account of its own try runs (12-03: it reported runs it never made).
    vr = trybench.verify_support(ws, prop.get("support_tasks") or [], failed, parent_env,
                                 os.path.join(try_root, f"verify-{time.strftime('%H%M%S')}"), TIMEOUT)
    arch.record_gate(cid, "verify", vr["flipped"] > 0, vr["text"], info=True)
    verified = trybench.render_verify(vr)
    if vr["flipped"] == 0 and vr.get("ids"):
        return "verify", vr["text"], child_dir, True, verified, vr
    return None, "", child_dir, True, verified, vr


def gates_with_repair(check, repair, fixable, max_rounds: int):
    """Run `check` (-> tuple whose [0] is the failed gate or None); while the failure is fixable and rounds are
    left, call `repair(result, round)` and check again. Returns (last result, rounds used)."""
    rounds = 0
    while True:
        r = check()
        if r[0] is None or not fixable(r[0]) or rounds >= max_rounds:
            return r, rounds
        rounds += 1
        repair(r, rounds)


def _repair_brief(gate: str, why: str, cid: str, vr: dict | None) -> list[str]:
    if gate == "code":
        log = os.path.join(HOME, "children", f"{cid}.build.log")
        tail = open(log, errors="replace").read()[-3500:] if os.path.exists(log) else ""
        return [f"the build gate (= ./test_all.sh) failed: {why.split(' (log ')[0]}",
                "end of the build log:\n" + tail]
    if gate == "verify":
        return ["the controller ran your patch on the cited failed tasks and NONE of them passed. Its runs:\n"
                + trybench.render_verify(vr),
                "Find in those key log lines whether your changed code ran at all. If it did not, your diagnosis of "
                "where the failure happens is wrong: re-read the logs and move the change, or write kind 'none'. If it "
                "ran and changed nothing, the mechanism is not the cause."]
    return [f"the {gate} gate rejected the proposal: {why}"]


def _repair_turn(s, surface, ws, evolve_rows, parent_env, try_root, pov, gaps: list[str]) -> str:
    with trybench.TryService(ws, set(evolve_rows), parent_env, try_root, TIMEOUT, surface=surface,
                                 blocked=lambda files: supervisor.blocked_reason(s, files)):
        return proposer.run_proposer(s["base_dir"], s["base_env"], ws, os.path.dirname(ws), int(surface.get("phase", 1)),
                                     task=proposer.followup_task(ws, gaps, proposer.open_task(), repair=True),
                                     timeout=proposer.PROPOSER_TURN_SEC_OPEN)


def cmd_step(a) -> None:
    broken = sandbox.host_problem()
    if broken:
        sys.exit(f"host not fit to run a step: {broken}")
    s = load_state()
    surface = load_surface()
    arch = Archive(os.path.join(HOME, "archive.jsonl"))
    pid, pov = s["parent"]["id"], s["parent"]["overrides"]
    runs = s.get("parent_runs", {})
    needed = ("evolve",) if a.dry_run else ("evolve", "screen", "sealed")  # a dry run stops before screen/sealed
    if not all(k in runs for k in needed):
        sys.exit(f"parent lacks run(s) {[k for k in needed if k not in runs]}: run `loop.py baseline` first")

    evolve_dir = os.path.join(HOME, "runs", runs["evolve"])
    evolve_rows = open_rows(runs["evolve"])
    failed = {t for t, r in evolve_rows.items() if not r.get("success")}
    summary = {"tasks": len(evolve_rows), "tgc": round(stats.tgc(evolve_rows), 1), "sgc": round(stats.sgc(evolve_rows), 1),
               "false_completion": round(stats.false_completion_rate(evolve_rows), 1)}
    stamp = time.strftime("%m%d-%H%M%S")
    ws = os.path.join(HOME, "proposer", stamp, "ws")
    contrast = [os.path.join(HOME, "runs", runs["learn"])] if runs.get("learn") else []
    proposer.write_bundle(ws, surface, pov, summary, proposer.failure_digest(evolve_dir, contrast_dirs=contrast), arch.all(), TIMEOUT,
                          parent_dir=s["base_dir"], parent_id=pid)
    if s.get("supervisor_blocks"):
        with open(os.path.join(ws, "archive.md"), "a") as f:
            f.write("\n## Blocked by the supervisor (any patch touching these is rejected)\n")
            for path, left in sorted(s["supervisor_blocks"].items()):
                why = next((n["why"] for n in reversed(s.get("supervisor_notes", [])) if path in n.get("files", [])), "")
                f.write(f"- {path} ({left} more step(s)): {why}\n")
        # Enforced, not only written down: the files are locked in the working copy and named first in the task.
        if os.path.isdir(os.path.join(ws, "repo")):
            sandbox.lock_files([os.path.join(ws, "repo", p) for p in s["supervisor_blocks"]])
    open_phase = proposer.open_phase(surface)
    parent_env = try_root = None
    if open_phase:
        # The proposer's inner loop: it may run a few evolve-pool tasks on its working copy (trybench).
        try_root = os.path.join(HOME, "try", stamp)
        os.makedirs(try_root, exist_ok=True)
        parent_env = os.path.join(try_root, "parent.env")
        sys.path.insert(0, os.path.dirname(EVALUATE))
        import evaluate  # noqa: E402
        evaluate.merge_env(s["base_env"], pov, parent_env)
        followups = []
        with trybench.TryService(ws, set(evolve_rows), parent_env, try_root, TIMEOUT, surface=surface,
                                 blocked=lambda files: supervisor.blocked_reason(s, files)) as svc:
            task = proposer.blocked_preamble(s.get("supervisor_blocks", {}), s.get("supervisor_notes", [])) + proposer.open_task()
            text = proposer.run_proposer(s["base_dir"], s["base_env"], ws, os.path.dirname(ws), int(surface.get("phase", 1)),
                                         task=task, timeout=proposer.PROPOSER_TURN_SEC_OPEN)
            # Read the workspace back and send the gap into one more turn (at most FOLLOWUP_MAX): the proposer's
            # own report of what it did is not trusted.
            for _ in range(proposer.FOLLOWUP_MAX):
                gaps = proposer.readback_gaps(ws, text)
                if not gaps:
                    break
                followups.append(gaps)
                text = proposer.run_proposer(s["base_dir"], s["base_env"], ws, os.path.dirname(ws), int(surface.get("phase", 1)),
                                             task=proposer.followup_task(ws, gaps, task), timeout=proposer.PROPOSER_TURN_SEC_OPEN)
        try_summary = svc.summary()
        try_summary["followups"] = followups
    else:
        text = proposer.run_proposer(s["base_dir"], s["base_env"], ws, os.path.dirname(ws), int(surface.get("phase", 1)))
        try_summary = None
    prop = proposer.parse_proposal(text)
    if prop is None:
        sandbox.unlock_tree(os.path.join(ws, "repo"))
        shutil.rmtree(os.path.join(ws, "repo"), ignore_errors=True)
        print(json.dumps({"result": "no-proposal", "workspace": ws,
                          "followups": len(try_summary.get("followups", [])) if try_summary else 0}))
        return
    candidate = {k: prop[k] for k in ("kind", "unit", "value") if k in prop}
    if candidate.get("kind") == "patch":
        # The diff is the working copy against the parent baseline, never text from the proposer's JSON.
        candidate.update({"diff": proposer.repo_diff(ws), "protocol": prop.get("protocol", "fresh"),
                          "test_changes": prop.get("test_changes", "")})
        prop["diff"] = candidate["diff"]
        # ws/repo (0.5 GB) stays until the controller's verification run has used it; dropped right after.
    elif candidate.get("kind") == "diff":
        # The diff is computed from the files, never taken from the proposer's JSON.
        candidate["diff"] = proposer.candidate_diff(ws, unit_of(surface, candidate).get("path", ""))
        prop["diff"] = candidate["diff"]
    cid = arch.add(candidate, pid, prop.get("hypothesis", ""), prop.get("predicted", ""))
    if try_summary is not None:
        # Proposer health, not a gate: did its own try runs flip any task the parent fails? A long run of zeros
        # says the proposer, not the gates, is what limits the loop.
        arch.record_gate(cid, "try-self", try_summary["flipped"] > 0, try_summary["text"], info=True)
        if try_summary.get("followups"):
            arch.record_gate(cid, "readback", True, f"{len(try_summary['followups'])} follow-up turn(s) after the workspace "
                             f"showed: {try_summary['followups']}", info=True)
    drop_repo = lambda: (sandbox.unlock_tree(os.path.join(ws, "repo")),  # noqa: E731
                         shutil.rmtree(os.path.join(ws, "repo"), ignore_errors=True))
    if prop.get("kind") == "none":
        # A finding: the dominant failure is not controlled by anything on the surface. Recorded for the owner
        # and shown to later proposers; it is what tells us which unit the surface should gain.
        arch.set_status(cid, "finding", needs=prop.get("needs", ""), support_tasks=prop.get("support_tasks", []))
        drop_repo()
        print(json.dumps({"result": "finding", "id": cid, "why": prop.get("hypothesis", ""), "needs": prop.get("needs", "")}))
        return
    if candidate.get("kind") in ("diff", "patch") and not candidate["diff"]:
        arch.record_gate(cid, "surface", False, "a patch candidate with no edit in its working copy")
        drop_repo()
        print(json.dumps({"result": "rejected", "id": cid, "gate": "surface", "why": "no edit"}))
        return

    unit = unit_of(surface, candidate)
    child_dir, built, verified = s["base_dir"], False, ""
    def check():
        return _pre_review(s, cid, candidate, prop, surface, failed, ws, parent_env, try_root)

    def repair(r, n):
        gate, why, vr = r[0], r[1], r[5]
        arch.record_gate(cid, "repair", True, f"round {n}: sent back after {gate}: {why[:400]}", info=True)
        text = _repair_turn(s, surface, ws, evolve_rows, parent_env, try_root, pov, _repair_brief(gate, why, cid, vr))
        newprop = proposer.parse_proposal(text) or {}
        prop.update({k: v for k, v in newprop.items() if k != "diff"})
        candidate.update({"diff": proposer.repo_diff(ws), "protocol": prop.get("protocol", "fresh"),
                          "test_changes": prop.get("test_changes", "")})
        if sandbox.available():  # repo_diff ran git as root; the next repair turn runs as the sandbox user
            sandbox.chown_tree(os.path.join(ws, "repo", ".git"))
        prop["diff"] = candidate["diff"]
        arch.update(cid, candidate=candidate, hypothesis=prop.get("hypothesis", ""), predicted=prop.get("predicted", ""))

    # A fixable failure goes back to the proposer in the same workspace, with what the gate saw, instead of
    # costing the whole step (owner 2026-12-03: correct problems as they happen, do not waste the run).
    can_repair = candidate.get("kind") == "patch" and open_phase
    (gate, why, child_dir, built, verified, vr), repairs = gates_with_repair(
        check, repair, lambda g: can_repair and g in ("surface", "support", "code", "verify"), REPAIR_MAX)
    unit = unit_of(surface, candidate)
    if gate is not None and gate != "verify":
        arch.record_gate(cid, gate, False, why)
        drop_repo()
        print(json.dumps({"result": "rejected", "id": cid, "gate": gate, "why": why, "repairs": repairs}))
        return
    drop_repo()
    closed = proposer.closed_units([r for r in arch.all() if r["id"] != cid], pid)
    keys = unit.get("files") or [unit["id"], unit.get("path", "")]
    prior = "\n".join(dict.fromkeys(f"- {k}: {closed[k]}" for k in keys if k in closed))
    rv = review.review(prop, unit, proposer.failure_digest(evolve_dir, max_tasks=10**6), s["base_env"], prior_rejection=prior, verified=verified)
    arch.record_gate(cid, "review", rv["verdict"] == "supported", f"{rv['verdict']} ({rv['tasks_supporting']} tasks): {rv.get('reason', '')}")
    if rv["verdict"] != "supported":
        print(json.dumps({"result": "rejected", "id": cid, "gate": "review", "why": rv.get("reason", "")}))
        return
    # Patches were built above, before verification; a module diff or param is checked here, after the review.
    if built:
        ok = True
    elif candidate["kind"] == "diff":
        ok, why, child_dir = build_gate(cid, unit, candidate["diff"], s["base_dir"])
    else:
        ok, why = code_gate(unit, s["base_dir"])
    if not built:
        arch.record_gate(cid, "code", ok, why)
    if not ok:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "code", "why": why}))
        return
    if a.dry_run:
        arch.set_status(cid, "dry-run-stopped")
        print(json.dumps({"result": "dry-run", "id": cid, "candidate": candidate, "hypothesis": prop.get("hypothesis")}))
        return

    child_ov = {**pov, **env_overrides(candidate, surface)}
    protocol = unit.get("protocol", "fresh")
    if protocol == "learn-freeze":
        if not all(k in runs for k in ("learn", "sealed_learned")):
            sys.exit("parent lacks learn-freeze baselines (learn, sealed_learned): run `loop.py baseline`")
        # Screen on the learn phase itself: the screen tasks are part of the learning stream, so the child's
        # learn run already holds them — no extra runs before deciding whether the sealed phase is worth it.
        evaluate_run(s, f"{cid}-sealed", "sealed", 2, child_ov, child_dir, protocol, phase="learn")
        with open(s["pools"]["screen"]) as f:
            screen_ids = set(json.load(f)["task_ids"])
        parent_learn = {t: r for t, r in open_rows(runs["learn"]).items() if t in screen_ids}
        child_learn = {t: r for t, r in open_rows(f"{cid}-sealed-learn").items() if t in screen_ids}
        pr = stats.paired(parent_learn, child_learn)
        parent_sealed, child_name = runs["sealed_learned"], f"{cid}-sealed"
    else:
        evaluate_run(s, f"{cid}-screen", "screen", 1, child_ov, child_dir)
        pr = stats.paired(open_rows(runs["screen"]), open_rows(f"{cid}-screen"))
        parent_sealed, child_name = runs["sealed"], f"{cid}-sealed"
    screen_ok = pr.losses - pr.wins <= 2
    arch.record_gate(cid, "screen", screen_ok, f"{pr.wins}:{pr.losses} on {pr.n} tasks ({pr.delta_pts:+.1f} pts, {protocol})")
    if not screen_ok:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "screen"}))
        return
    spent = sealed_budget_check(s)
    if spent:
        arch.record_gate(cid, "sealed", False, f"not run: {spent}")
        print(json.dumps({"result": "stopped", "id": cid, "gate": "sealed", "why": spent}))
        sys.exit(3)  # run_steps.sh stops on this: the owner adds a sealed source
    if protocol == "learn-freeze":
        # The learn phase already ran in full; the test phase runs whole and is judged once by the same rule.
        # Not yet contemporaneous: re-running the parent's learn phase per candidate doubles a 4-hour run.
        evaluate_run(s, child_name, "sealed", 2, child_ov, child_dir, protocol, phase="test")
        d = evaluate_compare(s, parent_sealed, child_name, sequential=True, final=True)
    else:
        d = sealed_sequential(s, child_name, child_ov, child_dir)
    sealed_budget_spend(s)
    arch.record_gate(cid, "sealed", d["accept"], f"{protocol}: " + "; ".join(d["reasons"]))
    if not d["accept"]:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "sealed", "why": d["reasons"]}))
        return
    child_runs = ({"learn": f"{cid}-sealed-learn", "sealed_learned": [f"{cid}-sealed"]} if protocol == "learn-freeze"
                  else {"screen": f"{cid}-screen", "sealed": [f"{cid}-sealed"]})
    arch.set_status(cid, "accepted-pending-owner", overrides=child_ov, protocol=protocol, runs=child_runs, base_dir=child_dir)
    report = os.path.join(HOME, "reports", f"{cid}.md")
    os.makedirs(os.path.dirname(report), exist_ok=True)
    row = arch.get(cid)
    with open(report, "w") as f:
        f.write(f"# Candidate {cid} — accepted, waiting for the owner\n\nparent: {pid}\nchange: {json.dumps(candidate)}\n\n"
                f"hypothesis: {row.get('hypothesis')}\n\npredicted: {row.get('predicted')}\n\n## Gates\n")
        for g in row.get("gates", []):
            f.write(f"- {g['gate']}: {'pass' if g['passed'] else 'FAIL'} — {g['detail']}\n")
        f.write(f"\nApprove with: loop.py approve {cid}\n")
    print(json.dumps({"result": "accepted-pending-owner", "id": cid, "report": report}))


def cmd_approve(a) -> None:
    s = load_state()
    arch = Archive(os.path.join(HOME, "archive.jsonl"))
    row = arch.get(a.cid)
    if not row or row.get("status") != "accepted-pending-owner":
        sys.exit(f"{a.cid} is not waiting for approval (status={row and row.get('status')})")
    s["parent"] = {"id": a.cid, "overrides": row["overrides"]}
    s["base_dir"] = row.get("base_dir") or s["base_dir"]  # a patch candidate's child checkout becomes the parent
    # Only the runs made under the accepted candidate's own protocol carry over; the other protocol's baselines
    # describe the old parent and are rebuilt by the next `baseline`.
    s["parent_runs"] = dict(row["runs"])
    save_state(s)
    arch.set_status(a.cid, "accepted")
    print(f"parent is now {a.cid}; run `loop.py baseline` to record its evolve-pool run")


class _Tee(io.TextIOBase):
    def __init__(self, *streams):
        self.streams = streams

    def write(self, x):
        for st in self.streams:
            st.write(x)
        return len(x)

    def flush(self):
        for st in self.streams:
            st.flush()


def supervised_step(a) -> None:
    """One step, then the supervisor's look at the recent steps (supervisor.py). A stop finding prints the stop
    result last, so run_steps.sh ends the run with the supervisor's reason."""
    started = time.time()
    buf = io.StringIO()
    with contextlib.redirect_stdout(_Tee(sys.stdout, buf)):
        try:
            cmd_step(a)
        except proposer.GatewayDown as e:
            print(json.dumps({"result": "stopped", "by": "controller", "rule": "gateway", "why": str(e)}))
            with open(os.path.join(HOME, "SUPERVISOR_ALERT"), "w") as f:
                f.write(json.dumps({"rule": "gateway", "why": str(e)}) + "\n")
            return
    lines = [l for l in buf.getvalue().splitlines() if l.strip().startswith("{")]
    try:
        result = json.loads(lines[-1]) if lines else {"result": "unknown"}
    except json.JSONDecodeError:
        result = {"result": "unknown"}
    if a.dry_run:
        return
    s = load_state()
    row = Archive(os.path.join(HOME, "archive.jsonl")).get(result.get("id")) if result.get("id") else None
    stop = supervisor.after_step(HOME, s, save_state, result, started, row, sandbox.host_problem())
    if stop:
        print(json.dumps(stop, ensure_ascii=False))


def seed_precheck(candidate: dict, prop: dict, surface: dict, failed: set[str]) -> dict:
    """The seconds-long gates of a seed (surface, support), run when it is queued instead of hours later when its
    turn comes. 2026-12-05: a seed waited ~8 h behind a step, then died at the surface gate on one test line."""
    if not candidate.get("diff"):
        return {"result": "precheck-failed", "gate": "surface", "why": "no edit in the working copy"}
    v = check_candidate(candidate, surface)
    if not v.ok:
        return {"result": "precheck-failed", "gate": "surface", "why": v.reason}
    ok, why = proposer.support_check(prop, failed)
    if not ok:
        return {"result": "precheck-failed", "gate": "support", "why": why}
    return {"result": "precheck-ok", "why": f"{v.reason}; {why}"}


def cmd_seed(a) -> None:
    """A hand-written candidate through the proposer's gates (owner 2026-12-04, ceiling check: HSI arXiv 2608.08466
    found zero evolution gain past the backbone's ceiling with our backbone). Same surface, support, build,
    controller verification, screen and sealed sequential test as a step; differences, all recorded: supervisor
    blocks do not apply (the seed targets the blocked mechanism on purpose), the review is recorded but advisory,
    and with --through the sealed test runs even after a failed screen, because the question is what the sealed
    pool says. Acceptance still waits for `loop.py approve`."""
    broken = sandbox.host_problem()
    if broken:
        sys.exit(f"host not fit to run a seed: {broken}")
    s = load_state()
    surface = load_surface()
    arch = Archive(os.path.join(HOME, "archive.jsonl"))
    pid, pov, runs = s["parent"]["id"], s["parent"]["overrides"], s["parent_runs"]
    evolve_dir = os.path.join(HOME, "runs", runs["evolve"])
    evolve_rows = open_rows(runs["evolve"])
    failed = {t for t, r in evolve_rows.items() if not r.get("success")}
    ws = os.path.abspath(a.ws)
    prop = {"kind": "patch", "hypothesis": a.hypothesis, "predicted": a.predicted, "support_tasks": a.support,
            "test_changes": a.test_changes, "protocol": "fresh"}
    candidate = {"kind": "patch", "diff": proposer.repo_diff(ws), "protocol": "fresh", "test_changes": a.test_changes}
    prop["diff"] = candidate["diff"]
    if a.check_only:
        print(json.dumps(seed_precheck(candidate, prop, surface, failed)))
        return
    cid = arch.add(candidate, pid, a.hypothesis, a.predicted)
    arch.update(cid, seeded_by="owner-approved hand-written candidate (ceiling check)")
    stamp = time.strftime("%m%d-%H%M%S")
    try_root = os.path.join(HOME, "try", f"seed-{stamp}")
    os.makedirs(try_root, exist_ok=True)
    parent_env = os.path.join(try_root, "parent.env")
    sys.path.insert(0, os.path.dirname(EVALUATE))
    import evaluate  # noqa: E402
    evaluate.merge_env(s["base_env"], pov, parent_env)
    if sandbox.available():
        sandbox.chown_tree(ws)
    unblocked = {**s, "supervisor_blocks": {}}
    gate, why, child_dir, built, verified, vr = _pre_review(unblocked, cid, candidate, prop, surface, failed, ws, parent_env, try_root)
    if gate is not None and gate != "verify":
        arch.record_gate(cid, gate, False, why)
        print(json.dumps({"result": "rejected", "id": cid, "gate": gate, "why": why, "seed": True}))
        return
    unit = unit_of(surface, candidate)
    rv = review.review(prop, unit, proposer.failure_digest(evolve_dir, max_tasks=10**6), s["base_env"], verified=verified)
    arch.record_gate(cid, "review", rv["verdict"] == "supported",
                     f"advisory for a seed: {rv['verdict']} ({rv['tasks_supporting']} tasks): {rv.get('reason', '')}", info=True)
    child_ov = {**pov, **env_overrides(candidate, surface)}
    evaluate_run(s, f"{cid}-screen", "screen", 1, child_ov, child_dir)
    pr = stats.paired(open_rows(runs["screen"]), open_rows(f"{cid}-screen"))
    screen_ok = pr.losses - pr.wins <= 2
    arch.record_gate(cid, "screen", screen_ok, f"{pr.wins}:{pr.losses} on {pr.n} tasks ({pr.delta_pts:+.1f} pts, fresh)")
    if not screen_ok and not a.through:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "screen", "seed": True}))
        return
    spent = sealed_budget_check(s)
    if spent:
        print(json.dumps({"result": "stopped", "id": cid, "gate": "sealed", "why": spent, "seed": True}))
        sys.exit(3)
    d = sealed_sequential(s, f"{cid}-sealed", child_ov, child_dir)
    sealed_budget_spend(s)
    arch.record_gate(cid, "sealed", d["accept"], "fresh: " + "; ".join(d["reasons"]))
    if d["accept"] and screen_ok:
        arch.set_status(cid, "accepted-pending-owner", overrides=child_ov, protocol="fresh",
                        runs={"screen": f"{cid}-screen", "sealed": [f"{cid}-sealed"]}, base_dir=child_dir)
    print(json.dumps({"result": "accepted-pending-owner" if d["accept"] and screen_ok else "rejected", "id": cid,
                      "gate": "sealed", "why": d["reasons"], "screen": f"{pr.wins}:{pr.losses}", "seed": True}))


def cmd_resume_sealed(a) -> None:
    """Run the sealed test of a candidate whose step died after its screen passed (2026-12-05: the OOM killer ended
    step 1 of the rebaselined run as its sealed test started). Every earlier gate stands as recorded; the sealed
    test itself starts over (both arms, from batch 1), so a half-run batch is never mixed with a new one."""
    broken = sandbox.host_problem()
    if broken:
        sys.exit(f"host not fit to run a step: {broken}")
    s = load_state()
    surface = load_surface()
    arch = Archive(os.path.join(HOME, "archive.jsonl"))
    row = arch.get(a.cid)
    if row is None:
        sys.exit(f"no candidate {a.cid}")
    gates = [g for g in row.get("gates", []) if not g.get("info")]
    if row.get("parent") != s["parent"]["id"]:
        sys.exit(f"{a.cid} was proposed on parent {row.get('parent')}, the parent is now {s['parent']['id']}")
    if getattr(a, "retest", False):
        # A sealed decision made under a broken evaluator (ef44d42: concurrent runs graded on each other's state)
        # is void; the candidate is tested again. Only a rejection at the sealed gate can be retested.
        if row.get("status") != "rejected:sealed" or not gates or gates[-1]["gate"] != "sealed":
            sys.exit(f"{a.cid}: --retest needs a candidate rejected at the sealed gate (status {row.get('status')})")
        gates = gates[:-1]
    elif any(g["gate"] == "sealed" for g in gates) or str(row.get("status", "")).startswith(("rejected", "accepted")):
        sys.exit(f"{a.cid} already has a decision ({row.get('status')})")
    if not gates or gates[-1]["gate"] != "screen" or not gates[-1]["passed"]:
        sys.exit(f"{a.cid}: the last gate is not a passed screen, nothing to resume")
    candidate = row["candidate"]
    if (candidate.get("protocol") or unit_of(surface, candidate).get("protocol", "fresh")) != "fresh":
        sys.exit("only the fresh protocol resumes here")
    child_dir = os.path.join(HOME, "children", a.cid) if candidate.get("kind") in ("diff", "patch") else s["base_dir"]
    if not os.path.isdir(child_dir):
        sys.exit(f"the child checkout {child_dir} is gone")
    spent = sealed_budget_check(s)
    if spent:
        print(json.dumps({"result": "stopped", "id": a.cid, "gate": "sealed", "why": spent}))
        sys.exit(3)
    # A new run name: the killed run's partial rows (under the sealed home, which this controller never reads) are
    # never mixed into the new test, whatever slicing they were run with.
    name = f"{a.cid}-sealed-r{time.strftime('%d%H%M')}"
    child_ov = {**s["parent"]["overrides"], **env_overrides(candidate, surface)}
    arch.record_gate(a.cid, "resume", True, f"sealed test restarted as {name} " + (
        "(retest: the earlier sealed decision was made under the experiment-name collision, void)"
        if getattr(a, "retest", False) else "after the step was interrupted"), info=True)
    d = sealed_sequential(s, name, child_ov, child_dir)
    sealed_budget_spend(s)
    arch.record_gate(a.cid, "sealed", d["accept"], "fresh: " + "; ".join(d["reasons"]))
    if not d["accept"]:
        print(json.dumps({"result": "rejected", "id": a.cid, "gate": "sealed", "why": d["reasons"]}))
        return
    arch.set_status(a.cid, "accepted-pending-owner", overrides=child_ov, protocol="fresh",
                    runs={"screen": f"{a.cid}-screen", "sealed": [name]}, base_dir=child_dir)
    print(json.dumps({"result": "accepted-pending-owner", "id": a.cid}))


PREFLIGHT_PASS, PREFLIGHT_FAIL = 3, 2


def pick_controls(history: dict[str, list[dict]], n_pass: int = PREFLIGHT_PASS, n_fail: int = PREFLIGHT_FAIL,
                  min_runs: int = 4) -> tuple[list[str], list[str]]:
    """Controls stable across every recorded screen run (the parent's and its children's): positives passed every
    time (quickest first), negatives failed every time with the agent really running. 12-04: picking from one run
    gave negatives that passed on the rerun (flaky) and a false "lenient grader" alarm."""
    stable = {t: v for t, v in history.items() if len(v) >= min_runs}
    ok = sorted((sum(r.get("sec") or 0 for r in v) / len(v), t) for t, v in stable.items() if all(r.get("success") for r in v))
    bad = sorted((sum(r.get("sec") or 0 for r in v) / len(v), t) for t, v in stable.items()
                 if all(not r.get("success") and (r.get("steps") or 0) > 0 for r in v))
    return [t for _, t in ok[:n_pass]], [t for _, t in bad[:n_fail]]


def screen_history() -> dict[str, list[dict]]:
    import glob
    by: dict[str, list[dict]] = {}
    for f in glob.glob(os.path.join(HOME, "runs", "*screen*", "**", "rows.jsonl"), recursive=True):
        with open(f) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not r.get("error"):
                    by.setdefault(r["task_id"], []).append(r)
    return by


def judge_preflight(results: list[dict], pos: list[str], neg: list[str]) -> tuple[bool, str]:
    """The run may start only when no control crashed (the scores would be corrupt), the grader still passes most
    known passes and still fails at least one known failure (it is neither broken nor lenient)."""
    from evolve.evolver.watchdog import is_infra_failure
    by = {r["task_id"]: r for r in results}
    crashed = [t for t in pos + neg if t not in by or is_infra_failure(by[t]) or by[t].get("success") is None]
    if crashed:
        return False, f"control task(s) {crashed} did not really run (crash at start or no result): infrastructure"
    passed = [t for t in pos if by[t].get("success")]
    failed = [t for t in neg if not by[t].get("success")]
    if len(passed) < len(pos) - 1:
        return False, f"only {len(passed)}/{len(pos)} known-pass tasks passed {passed}: the agent or grader is broken"
    if neg and not failed:
        return False, f"every known-fail task passed {neg}: the grader looks lenient"
    return True, f"known passes {len(passed)}/{len(pos)}, known failures still failing {len(failed)}/{len(neg)}, no crashes"


def cmd_preflight(_a) -> None:
    """Before a run (RSI-Prime's pre-execution checks, owner go-ahead 2026-12-04): run the parent, sandboxed exactly
    as try/verify/screen runs are, on known passes and known failures. 12-03's sandbox stage collision crashed one
    task in two at start and was only found hours later in the scores; this finds such a fault in minutes."""
    broken = sandbox.host_problem()
    if broken:
        sys.exit(f"preflight: host fault: {broken}")
    s = load_state()
    pos, neg = pick_controls(screen_history())
    stamp = time.strftime("%m%d-%H%M%S")
    base = os.path.join(HOME, "preflight", stamp)
    ws = os.path.join(base, "ws")
    os.makedirs(ws)
    proposer.write_repo(ws, s["base_dir"])
    if sandbox.available():
        sandbox.chown_tree(ws)
    sys.path.insert(0, os.path.dirname(EVALUATE))
    import evaluate  # noqa: E402
    env = os.path.join(base, "parent.env")
    evaluate.merge_env(s["base_env"], s["parent"]["overrides"], env)
    out = trybench.run_ids(ws, pos + neg, env, os.path.join(base, "t"), TIMEOUT)
    sandbox.unlock_tree(os.path.join(ws, "repo"))
    shutil.rmtree(os.path.join(ws, "repo"), ignore_errors=True)
    shutil.rmtree(os.path.join(base, "t", "repo"), ignore_errors=True)
    if "error" in out:
        ok, why = False, f"control runs could not start: {out['error'][:300]}"
    else:
        ok, why = judge_preflight(out["results"], pos, neg)
    print(json.dumps({"result": "preflight-ok" if ok else "preflight-failed", "why": why, "pos": pos, "neg": neg,
                      "runs": [{k: r.get(k) for k in ("task_id", "success", "steps", "sec", "error")} for r in out.get("results", [])]}))
    if not ok:
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--base-dir", required=True)
    i.add_argument("--base-env", required=True)
    i.add_argument("--evolve-pool", required=True)
    i.add_argument("--screen-pool", required=True)
    i.add_argument("--sealed-pool", required=True)
    i.add_argument("--slices", type=int, default=4)
    sub.add_parser("baseline")
    sub.add_parser("preflight")
    sd = sub.add_parser("seed")
    sd.add_argument("--ws", required=True, help="workspace whose repo/ holds the hand-written change")
    sd.add_argument("--hypothesis", required=True)
    sd.add_argument("--predicted", default="")
    sd.add_argument("--support", nargs="+", required=True, help="cited failed evolve-pool tasks")
    sd.add_argument("--test-changes", default="")
    sd.add_argument("--through", action="store_true", help="run the sealed test even after a failed screen")
    sd.add_argument("--check-only", action="store_true", help="run only the quick gates (surface, support) and exit")
    st = sub.add_parser("step")
    st.add_argument("--dry-run", action="store_true")
    ap_ = sub.add_parser("approve")
    ap_.add_argument("cid")
    rs = sub.add_parser("resume-sealed")
    rs.add_argument("cid")
    rs.add_argument("--retest", action="store_true", help="void a sealed rejection made under a broken evaluator and test again")
    a = ap.parse_args()
    if a.cmd == "step":
        return supervised_step(a)
    {"init": cmd_init, "baseline": cmd_baseline, "step": cmd_step, "approve": cmd_approve,
     "preflight": cmd_preflight, "seed": cmd_seed, "resume-sealed": cmd_resume_sealed}[a.cmd](a)


if __name__ == "__main__":
    main()
