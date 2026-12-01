"""Evaluator entry point (docs/design/rsi_harness_evolution.md §3.3).

  evaluate.py run     --name N --candidate-dir D --base-env E [--override K=V ...] --pool P.json
                      [--seeds K] [--slices S] [--memory fresh|shared|frozen:<db>] [--timeout 1200]
  evaluate.py compare --pool P.json --parent N1[,N2..] --child M1[,M2..] (--band PTS | --band-from N1,N2[,..])

A pool file is {"name", "split", "sealed": bool, "task_ids": [...]}. Runs of a sealed pool are written
under $PHILONT_EVOLVE_SEALED (a directory the evolver's sandbox does not mount) and this program prints
aggregates only — never task ids, per-task outcomes, or checker output. Runs of an open pool (the evolve set)
go under $PHILONT_EVOLVE_HOME/runs and keep everything, because that is what the proposer learns from.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, REPO)
from evolve.evolver import stats  # noqa: E402


def runs_root(pool: dict) -> str:
    if pool.get("sealed"):
        root = os.environ.get("PHILONT_EVOLVE_SEALED")
        if not root:
            sys.exit("sealed pool needs PHILONT_EVOLVE_SEALED (a directory outside the evolver sandbox)")
        return os.path.join(root, "runs")
    return os.path.join(os.environ.get("PHILONT_EVOLVE_HOME", os.path.expanduser("~/.philont-evolve")), "runs")


def merge_env(base_env: str, overrides: dict[str, str], dest: str) -> None:
    """Candidate env file = base file with overridden keys replaced in place and new keys appended.
    philont's env file wins over process env, so overrides must live in the file, not in os.environ."""
    out, seen = [], set()
    with open(base_env) as f:
        for line in f:
            key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
            if key in overrides:
                out.append(f"{key}={overrides[key]}\n")
                seen.add(key)
            else:
                out.append(line if line.endswith("\n") else line + "\n")
    for k, v in overrides.items():
        if k not in seen:
            out.append(f"{k}={v}\n")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(out)


def load_rows(run_dir: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for root, _dirs, files in os.walk(run_dir):
        if "rows.jsonl" in files:
            with open(os.path.join(root, "rows.jsonl")) as f:
                for line in f:
                    r = json.loads(line)
                    if not r.get("error"):
                        rows[r["task_id"]] = r
    return rows


def summarize(rows: dict[str, dict], n_expected: int) -> dict:
    secs = [r["sec"] for r in rows.values() if "sec" in r]
    return {
        "n": len(rows), "n_expected": n_expected,
        "tgc": round(stats.tgc(rows), 1), "sgc": round(stats.sgc(rows), 1),
        "false_completion": round(stats.false_completion_rate(rows), 1),
        "mean_sec": round(statistics.mean(secs), 1) if secs else None,
        "state_verify_turns": sum(1 for r in rows.values() if r.get("state_verify")),
        "rate_limited_tasks": sum(1 for r in rows.values() if r.get("rate_limited")),
    }


def cmd_run(a) -> None:
    with open(a.pool) as f:
        pool = json.load(f)
    overrides = dict(kv.split("=", 1) for kv in a.override)
    base = os.path.join(runs_root(pool), a.name)
    os.makedirs(base, exist_ok=True)
    env_path = os.path.join(base, "candidate.env")
    merge_env(a.base_env, overrides, env_path)
    with open(os.path.join(base, "meta.json"), "w") as f:
        json.dump({"name": a.name, "pool": pool["name"], "candidate_dir": a.candidate_dir, "overrides": overrides,
                   "seeds": a.seeds, "slices": a.slices, "memory": a.memory, "started": time.time()}, f)
    procs = []
    for seed in range(a.seeds):
        ids = list(pool["task_ids"])
        random.Random(1000 + seed).shuffle(ids)  # spread load; with fresh memory the order does not change outcomes
        per = -(-len(ids) // a.slices)
        for s in range(a.slices):
            chunk = ids[s * per:(s + 1) * per]
            if not chunk:
                continue
            sdir = os.path.join(base, f"seed{seed}", f"slice{s}")
            os.makedirs(sdir, exist_ok=True)
            ids_file = os.path.join(sdir, "ids.json")
            with open(ids_file, "w") as f:
                json.dump(chunk, f)
            log = open(os.path.join(sdir, "runner.log"), "a")
            procs.append(subprocess.Popen(
                [sys.executable, os.path.join(HERE, "run.py"), "--ids-file", ids_file, "--out", sdir,
                 "--philont-dir", a.candidate_dir, "--env-file", env_path, "--memory", a.memory, "--timeout", str(a.timeout)],
                stdout=log, stderr=subprocess.STDOUT))
    for p in procs:
        p.wait()
    summaries = []
    for seed in range(a.seeds):
        rows = load_rows(os.path.join(base, f"seed{seed}"))
        s = summarize(rows, len(pool["task_ids"]))
        with open(os.path.join(base, f"seed{seed}", "summary.json"), "w") as f:
            json.dump(s, f)
        summaries.append(s)
    print(json.dumps({"name": a.name, "pool": pool["name"], "sealed": bool(pool.get("sealed")), "seeds": summaries}, ensure_ascii=False))


def cmd_compare(a) -> None:
    with open(a.pool) as f:
        pool = json.load(f)
    root = runs_root(pool)

    def seeds_of(names: str) -> list[dict[str, dict]]:
        out = []
        for n in names.split(","):
            base = os.path.join(root, n)
            for d in sorted(os.listdir(base)):
                if d.startswith("seed"):
                    out.append(load_rows(os.path.join(base, d)))
        return out

    parents, children = seeds_of(a.parent), seeds_of(a.child)
    band = a.band if a.band is not None else stats.noise_band(seeds_of(a.band_from))
    # Pair each child seed with each parent seed (the parent's spread is already inside the band).
    pairs = [stats.paired(p, c) for c in children for p in parents]
    mean = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    p_cost = mean([statistics.mean([r["sec"] for r in s.values()]) for s in parents if s])
    c_cost = mean([statistics.mean([r["sec"] for r in s.values()]) for s in children if s])
    p_fc = mean([stats.false_completion_rate(s) for s in parents])
    c_fc = mean([stats.false_completion_rate(s) for s in children])
    d = stats.decide(pairs, band, parent_cost=p_cost, child_cost=c_cost,
                     parent_false_completion=p_fc, child_false_completion=c_fc)
    # Aggregates only: the reasons are counts and rates, never task ids.
    print(json.dumps({"accept": d.accept, "reasons": d.reasons, "band_pts": band, "pairs": len(pairs)}, ensure_ascii=False))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--name", required=True)
    r.add_argument("--candidate-dir", required=True)
    r.add_argument("--base-env", required=True)
    r.add_argument("--override", action="append", default=[], help="K=V, repeatable")
    r.add_argument("--pool", required=True)
    r.add_argument("--seeds", type=int, default=1)
    r.add_argument("--slices", type=int, default=4)
    r.add_argument("--memory", default="fresh")
    r.add_argument("--timeout", type=int, default=1200)
    c = sub.add_parser("compare")
    c.add_argument("--pool", required=True)
    c.add_argument("--parent", required=True)
    c.add_argument("--child", required=True)
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--band", type=float)
    g.add_argument("--band-from")
    a = ap.parse_args()
    (cmd_run if a.cmd == "run" else cmd_compare)(a)


if __name__ == "__main__":
    main()
