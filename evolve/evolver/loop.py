"""One RSI iteration, end to end (docs/design/rsi_harness_evolution.md §3).

  loop.py init     --base-dir D --base-env E --evolve-pool P --screen-pool P --sealed-pool P [--slices 4]
  loop.py baseline                 run the parent on evolve (1 seed), screen (1 seed), sealed (2 seeds: the noise band)
  loop.py step [--dry-run]         propose one candidate and take it through every gate
  loop.py approve <candidate id>   the owner's yes: the accepted candidate becomes the parent

Gates, in order; the first failure rejects (non-compensatory):
  proposal   the proposer wrote a parseable candidate (kind "none" is recorded, not an error)
  surface    the change is one unit of evolve/surface.json, in range, not on the never list
  support    ≥2 distinct tasks the parent really failed are cited
  review     a separate model call, blind to scores, finds that ≥2 cited tasks' logs show the mechanism the unit controls
  screen     open screen pool: the child loses at most 2 more tasks than it wins against the parent
  sealed     sealed pool, 2 seeds, decided by the evaluator (gain above the band, 2:1, no regressed group,
             cost and false-completion gates); this program only ever sees the decision and its aggregate reasons
Accepted candidates stop at `accepted-pending-owner`: nothing changes the parent without `approve`.
State lives in $PHILONT_EVOLVE_HOME (default ~/.philont-evolve): state.json, archive.jsonl, proposer workspaces, reports.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, REPO)
from evolve.evolver import proposer, review, stats  # noqa: E402
from evolve.evolver.archive import Archive  # noqa: E402
from evolve.evolver.surface import check_candidate, env_overrides, load_surface  # noqa: E402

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


def evaluate_run(s: dict, name: str, pool_key: str, seeds: int, overrides: dict[str, str], candidate_dir: str) -> dict:
    cmd = [sys.executable, EVALUATE, "run", "--name", name, "--candidate-dir", candidate_dir, "--base-env", s["base_env"],
           "--pool", s["pools"][pool_key], "--seeds", str(seeds), "--slices", str(s.get("slices", 4)), "--timeout", str(TIMEOUT)]
    for k, v in overrides.items():
        cmd += ["--override", f"{k}={v}"]
    p = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


def evaluate_compare(s: dict, parent_names: list[str], child_name: str) -> dict:
    p = subprocess.run([sys.executable, EVALUATE, "compare", "--pool", s["pools"]["sealed"], "--parent", ",".join(parent_names),
                        "--child", child_name, "--band-from", ",".join(parent_names)], capture_output=True, text=True, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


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
    print(json.dumps({"parent": pid, "runs": runs}))


def cmd_step(a) -> None:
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
    proposer.write_bundle(ws, surface, pov, summary, proposer.failure_digest(evolve_dir), arch.all(), TIMEOUT)
    text = proposer.run_proposer(s["base_dir"], s["base_env"], ws, os.path.dirname(ws), int(surface.get("phase", 1)))
    prop = proposer.parse_proposal(text)
    if prop is None:
        print(json.dumps({"result": "no-proposal", "workspace": ws}))
        return
    candidate = {k: prop[k] for k in ("kind", "unit", "value", "diff") if k in prop}
    cid = arch.add(candidate, pid, prop.get("hypothesis", ""), prop.get("predicted", ""))
    if prop.get("kind") == "none":
        arch.set_status(cid, "none-proposed")
        print(json.dumps({"result": "none", "id": cid, "why": prop.get("hypothesis", "")}))
        return

    v = check_candidate(candidate, surface)
    arch.record_gate(cid, "surface", v.ok, v.reason)
    if not v.ok:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "surface", "why": v.reason}))
        return
    ok, why = proposer.support_check(prop, failed)
    arch.record_gate(cid, "support", ok, why)
    if not ok:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "support", "why": why}))
        return
    unit = next((p for p in surface.get("params", []) if p["id"] == candidate.get("unit")), {"id": candidate.get("unit")})
    rv = review.review(prop, unit, proposer.failure_digest(evolve_dir, max_tasks=10**6), s["base_env"])
    arch.record_gate(cid, "review", rv["verdict"] == "supported", f"{rv['verdict']} ({rv['tasks_supporting']} tasks): {rv.get('reason', '')}")
    if rv["verdict"] != "supported":
        print(json.dumps({"result": "rejected", "id": cid, "gate": "review", "why": rv.get("reason", "")}))
        return
    if a.dry_run:
        arch.set_status(cid, "dry-run-stopped")
        print(json.dumps({"result": "dry-run", "id": cid, "candidate": candidate, "hypothesis": prop.get("hypothesis")}))
        return

    child_ov = {**pov, **env_overrides(candidate, surface)}
    evaluate_run(s, f"{cid}-screen", "screen", 1, child_ov, s["base_dir"])
    pr = stats.paired(open_rows(runs["screen"]), open_rows(f"{cid}-screen"))
    screen_ok = pr.losses - pr.wins <= 2
    arch.record_gate(cid, "screen", screen_ok, f"{pr.wins}:{pr.losses} on {pr.n} tasks ({pr.delta_pts:+.1f} pts)")
    if not screen_ok:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "screen"}))
        return
    evaluate_run(s, f"{cid}-sealed", "sealed", 2, child_ov, s["base_dir"])
    d = evaluate_compare(s, runs["sealed"], f"{cid}-sealed")
    arch.record_gate(cid, "sealed", d["accept"], "; ".join(d["reasons"]))
    if not d["accept"]:
        print(json.dumps({"result": "rejected", "id": cid, "gate": "sealed", "why": d["reasons"]}))
        return
    arch.set_status(cid, "accepted-pending-owner", overrides=child_ov,
                    runs={"screen": f"{cid}-screen", "sealed": [f"{cid}-sealed"]})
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
    # The new parent's screen and sealed runs exist already; its evolve-pool run is made by the next baseline.
    s["parent_runs"] = {"screen": row["runs"]["screen"], "sealed": row["runs"]["sealed"]}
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
