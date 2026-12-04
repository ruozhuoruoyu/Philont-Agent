"""Evaluator entry point (docs/design/rsi_harness_evolution.md §3.3).

  evaluate.py run     --name N --candidate-dir D --base-env E [--override K=V ...] --pool P.json
                      [--seeds K] [--slices S] [--memory fresh|shared|frozen:<db>|learn-freeze] [--timeout 1200]
                      [--learn-pool OPEN.json] [--phase all|learn|test]       (learn-freeze only)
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


def chunks(ids: list[str], slices: int) -> list[list[str]]:
    """Contiguous chunks of ceil(n / slices), the partition exp 137 arm B used (offsets 0, 42, 84, 126 of 168)."""
    per = -(-len(ids) // slices)
    return [ids[i * per:(i + 1) * per] for i in range(slices) if ids[i * per:(i + 1) * per]]


def memory_groups(pool: dict, slices: int) -> dict[int, list[str]]:
    """Sealed-side partition for learn-freeze: a task uses frozen memory i where i is its position in the whole
    split // ceil(len(split) / slices) — the same quarter-of-the-split mapping as exp 137 arm B."""
    split = pool.get("split_ids")
    if not split:
        sys.exit(f"pool {pool['name']} has no split_ids; rebuild it with make_pool.py")
    per = -(-len(split) // slices)
    pos = {t: i for i, t in enumerate(split)}
    groups: dict[int, list[str]] = {}
    for t in sorted(pool["task_ids"], key=lambda t: pos[t]):
        groups.setdefault(pos[t] // per, []).append(t)
    return groups


def freeze(src_db: str, dest_db: str) -> None:
    """Checkpoint a learned store (WAL included) into one standalone file every test task starts from."""
    import sqlite3
    s, d = sqlite3.connect(src_db), sqlite3.connect(dest_db)
    s.backup(d)
    d.close()
    s.close()


def launch(ids: list[str], sdir: str, a, env_path: str, memory: str) -> subprocess.Popen:
    os.makedirs(sdir, exist_ok=True)
    ids_file = os.path.join(sdir, "ids.json")
    with open(ids_file, "w") as f:
        json.dump(ids, f)
    log = open(os.path.join(sdir, "runner.log"), "a")
    return subprocess.Popen(
        [sys.executable, os.path.join(HERE, "run.py"), "--ids-file", ids_file, "--out", sdir,
         "--philont-dir", a.candidate_dir, "--env-file", env_path, "--memory", memory, "--timeout", str(a.timeout)],
        stdout=log, stderr=subprocess.STDOUT)


def run_learn_freeze(a, pool: dict, base: str, env_path: str) -> list[dict]:
    """Learn online over the (open) learn pool in S slices, freeze each slice's memory, then run the pool's tasks
    with the frozen memory of their split quarter. The learn phase lives in the OPEN runs root as `<name>-learn`
    (the proposer and the screen gate may read it); the test phase lives with the pool (sealed if the pool is)."""
    with open(a.learn_pool) as f:
        learn_pool = json.load(f)
    if learn_pool.get("sealed"):
        sys.exit("the learn pool must be open: its runs are what the evolver learns from")
    learn_base = os.path.join(runs_root(learn_pool), f"{a.name}-learn")
    os.makedirs(learn_base, exist_ok=True)
    groups = memory_groups(pool, a.slices)
    learn_chunks = chunks(list(learn_pool["task_ids"]), a.slices)
    summaries = []
    for seed in range(a.seeds):
        if a.phase in ("all", "learn"):
            procs = [launch(c, os.path.join(learn_base, f"seed{seed}", f"slice{i}"), a, env_path, "shared")
                     for i, c in enumerate(learn_chunks)]
            for p in procs:
                p.wait()
            for i in range(len(learn_chunks)):
                mem = os.path.join(learn_base, f"seed{seed}", f"slice{i}", "memory", "memory.sqlite")
                if os.path.exists(mem):
                    freeze(mem, os.path.join(learn_base, f"seed{seed}", f"frozen{i}.sqlite"))
        if a.phase in ("all", "test"):
            procs = []
            for i, ids in groups.items():
                frozen = os.path.join(learn_base, f"seed{seed}", f"frozen{i}.sqlite")
                if not os.path.exists(frozen):
                    sys.exit(f"missing {frozen}: run the learn phase first")
                procs.append(launch(ids, os.path.join(base, f"seed{seed}", f"slice{i}"), a, env_path, f"frozen:{frozen}"))
            for p in procs:
                p.wait()
        learn_rows = load_rows(os.path.join(learn_base, f"seed{seed}"))
        test_rows = load_rows(os.path.join(base, f"seed{seed}"))
        s = {"learn": summarize(learn_rows, len(learn_pool["task_ids"])), "test": summarize(test_rows, len(pool["task_ids"]))}
        if test_rows:
            with open(os.path.join(base, f"seed{seed}", "summary.json"), "w") as f:
                json.dump(s["test"], f)
        summaries.append(s)
    return summaries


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
                   "seeds": a.seeds, "slices": a.slices, "memory": a.memory, "phase": a.phase, "started": time.time()}, f)
    if a.memory == "learn-freeze":
        if not a.learn_pool:
            sys.exit("--memory learn-freeze needs --learn-pool (the open pool to learn on)")
        out = run_learn_freeze(a, pool, base, env_path)
        print(json.dumps({"name": a.name, "pool": pool["name"], "sealed": bool(pool.get("sealed")), "protocol": "learn-freeze", "seeds": out}, ensure_ascii=False))
        return
    procs = []
    for seed in range(a.seeds):
        if a.limit:
            # Sequential evaluation: the first `limit` tasks in pool order, task i always in slice i % slices, so a
            # later, larger limit resumes each slice instead of re-running tasks that moved to another slice.
            head = list(pool["task_ids"])[: a.limit]
            slices_ids = [[t for i, t in enumerate(head) if i % a.slices == s] for s in range(a.slices)]
        else:
            ids = list(pool["task_ids"])
            random.Random(1000 + seed).shuffle(ids)  # spread load; with fresh memory the order does not change outcomes
            per = -(-len(ids) // a.slices)
            slices_ids = [ids[s * per:(s + 1) * per] for s in range(a.slices)]
        for s in range(a.slices):
            chunk = slices_ids[s]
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
        s = summarize(rows, min(a.limit or len(pool["task_ids"]), len(pool["task_ids"])))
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
    if a.sequential:
        done = min(len(c) for c in children) if children else 0
        final = a.final or done >= len(pool["task_ids"])
        sd = stats.decide_sequential(parents, children, list(pool["task_ids"]), band, final=final)
        # Aggregates only: counts and rates, never task ids.
        print(json.dumps({"state": sd.state, "accept": sd.state == "accept", "reasons": sd.reasons, "band_pts": band,
                          "tasks_done": done, "pool_size": len(pool["task_ids"])}, ensure_ascii=False))
        return
    d = stats.decide(pairs, band, parent_cost=p_cost, child_cost=c_cost,
                     parent_false_completion=p_fc, child_false_completion=c_fc)
    # Aggregates only: the reasons are counts and rates, never task ids.
    print(json.dumps({"accept": d.accept, "reasons": d.reasons, "band_pts": band, "pairs": len(pairs)}, ensure_ascii=False))


def redraw_pool(pool: dict, size: int | None = None) -> tuple[dict, int]:
    """A fresh draw of a sealed pool: the current task ids are retired, and the new draw takes one task per
    scenario (AppWorld ids are <scenario>_<variant>), scenarios never used first, then unused variants of used
    ones (correlated with what was seen; the count of fresh scenarios is reported). Seeded by the version, so
    the draw is reproducible. Returns (new pool, fresh scenario count)."""
    import random
    size = size or len(pool["task_ids"])
    retired = list(dict.fromkeys(pool.get("retired_ids", []) + pool["task_ids"]))
    used_scen = {t.split("_")[0] for t in retired}
    # open_scenarios: scenarios of this split given to the open pools (evolve/screen) — never drawn for sealed use.
    opened = set(pool.get("open_scenarios", []))
    left = [t for t in pool["split_ids"] if t not in set(retired) and t.split("_")[0] not in opened]
    by_scen: dict[str, list[str]] = {}
    for t in left:
        by_scen.setdefault(t.split("_")[0], []).append(t)
    version = int(pool.get("version", 1)) + 1
    rng = random.Random(f"{pool.get('seed', 1)}-{version}")
    fresh = sorted(k for k in by_scen if k not in used_scen)
    reused = sorted(k for k in by_scen if k in used_scen)
    rng.shuffle(fresh)
    rng.shuffle(reused)
    scen = (fresh + reused)[:size]
    if len(scen) < size:
        raise SystemExit(f"only {len(scen)} scenarios have an unused task; a draw needs {size}")
    ids = [rng.choice(sorted(by_scen[k])) for k in scen]
    rng.shuffle(ids)
    new = dict(pool, task_ids=ids, retired_ids=retired, version=version)
    return new, sum(1 for k in scen if k not in used_scen)


def cmd_redraw(a) -> None:
    with open(a.pool) as f:
        pool = json.load(f)
    if not pool.get("sealed"):
        sys.exit("redraw is for the sealed pool")
    new, fresh = redraw_pool(pool)
    old = f"{a.pool[:-5] if a.pool.endswith('.json') else a.pool}.v{pool.get('version', 1)}.json"
    with open(old, "w") as f:
        json.dump(pool, f)
    with open(a.pool + ".tmp", "w") as f:
        json.dump(new, f)
    os.replace(a.pool + ".tmp", a.pool)
    print(json.dumps({"version": new["version"], "size": len(new["task_ids"]), "fresh_scenarios": fresh}))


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
    r.add_argument("--memory", default="fresh", help="fresh | shared | frozen:<db> | learn-freeze")
    r.add_argument("--learn-pool", help="learn-freeze: the open pool to learn on (the evolve pool)")
    r.add_argument("--phase", default="all", choices=["all", "learn", "test"], help="learn-freeze: run one phase only")
    r.add_argument("--timeout", type=int, default=1200)
    r.add_argument("--limit", type=int, default=0, help="run only the first N pool tasks (sequential evaluation; resumable)")
    c = sub.add_parser("compare")
    c.add_argument("--pool", required=True)
    c.add_argument("--parent", required=True)
    c.add_argument("--child", required=True)
    c.add_argument("--sequential", action="store_true", help="per-task SPRT with the non-compensatory checks (stats.decide_sequential)")
    c.add_argument("--final", action="store_true", help="sequential: no more tasks will be run")
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--band", type=float)
    g.add_argument("--band-from")
    d = sub.add_parser("redraw", help="retire the sealed pool's tasks and draw new ones (sealed budget spent)")
    d.add_argument("--pool", required=True)
    a = ap.parse_args()
    {"run": cmd_run, "compare": cmd_compare, "redraw": cmd_redraw}[a.cmd](a)


if __name__ == "__main__":
    main()
