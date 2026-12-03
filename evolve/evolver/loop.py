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
from evolve.evolver import proposer, review, sandbox, stats, trybench  # noqa: E402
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
                 protocol: str = "fresh", phase: str = "all", limit: int = 0) -> dict:
    cmd = [sys.executable, EVALUATE, "run", "--name", name, "--candidate-dir", candidate_dir, "--base-env", s["base_env"],
           "--pool", s["pools"][pool_key], "--seeds", str(seeds), "--slices", str(s.get("slices", 4)), "--timeout", str(TIMEOUT)]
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
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home, "npm_config_cache": os.path.join(home, ".npm")}
            p = subprocess.run(sandbox.wrap(cmd, env, rw=[jail], ro=[], cwd=cwd), capture_output=True, text=True, timeout=timeout)
        else:
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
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
    with open(log, "w") as lf:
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


SEQ_BATCH = 20  # sealed tasks per sequential batch (× 2 seeds)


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
            jobs = [ex.submit(evaluate_run, s, child_name, "sealed", 2, overrides, child_dir, limit=limit),
                    ex.submit(evaluate_run, s, ctl, "sealed", 2, s["parent"]["overrides"], s["base_dir"], limit=limit)]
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
    if proposer.open_phase(surface):
        # The proposer's inner loop: it may run a few evolve-pool tasks on its working copy (trybench).
        try_root = os.path.join(HOME, "try", stamp)
        os.makedirs(try_root, exist_ok=True)
        parent_env = os.path.join(try_root, "parent.env")
        sys.path.insert(0, os.path.dirname(EVALUATE))
        import evaluate  # noqa: E402
        evaluate.merge_env(s["base_env"], pov, parent_env)
        followups = []
        with trybench.TryService(ws, set(evolve_rows), parent_env, try_root, TIMEOUT, surface=surface) as svc:
            task = proposer.open_task()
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
        arch.record_gate(cid, "try-self", try_summary["flipped"] > 0, try_summary["text"])
        if try_summary.get("followups"):
            arch.record_gate(cid, "readback", True, f"{len(try_summary['followups'])} follow-up turn(s) after the workspace "
                             f"showed: {try_summary['followups']}")
    drop_repo = lambda: shutil.rmtree(os.path.join(ws, "repo"), ignore_errors=True)  # noqa: E731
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

    v = check_candidate(candidate, surface)
    arch.record_gate(cid, "surface", v.ok, v.reason)
    if not v.ok:
        drop_repo()
        print(json.dumps({"result": "rejected", "id": cid, "gate": "surface", "why": v.reason}))
        return
    ok, why = proposer.support_check(prop, failed)
    arch.record_gate(cid, "support", ok, why)
    if not ok:
        drop_repo()
        print(json.dumps({"result": "rejected", "id": cid, "gate": "support", "why": why}))
        return
    unit = unit_of(surface, candidate)
    child_dir, built = s["base_dir"], False
    if candidate.get("kind") == "patch":
        # A patch is built and tested before the controller spends ~20 min running it on tasks (12-03 run 2 step 1
        # passed review and then failed its own new test at the build gate).
        ok, why, child_dir = build_gate(cid, unit, candidate["diff"], s["base_dir"])
        arch.record_gate(cid, "code", ok, why)
        if not ok:
            drop_repo()
            print(json.dumps({"result": "rejected", "id": cid, "gate": "code", "why": why}))
            return
        built = True
    verified = ""
    if candidate.get("kind") == "patch" and os.path.isdir(os.path.join(ws, "repo")):
        # The controller runs the patch on the cited failed tasks itself; the review weighs that, not the
        # proposer's account of its own try runs (12-03: it reported runs it never made). Non-blocking here.
        vr = trybench.verify_support(ws, prop.get("support_tasks") or [], failed, parent_env,
                                     os.path.join(try_root, "verify"), TIMEOUT)
        arch.record_gate(cid, "verify", vr["flipped"] > 0, vr["text"])
        verified = trybench.render_verify(vr)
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
    st = sub.add_parser("step")
    st.add_argument("--dry-run", action="store_true")
    ap_ = sub.add_parser("approve")
    ap_.add_argument("cid")
    a = ap.parse_args()
    {"init": cmd_init, "baseline": cmd_baseline, "step": cmd_step, "approve": cmd_approve}[a.cmd](a)


if __name__ == "__main__":
    main()
