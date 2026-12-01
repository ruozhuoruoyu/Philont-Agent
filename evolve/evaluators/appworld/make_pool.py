"""Build a task pool file: at most one task per AppWorld scenario (variants of one scenario are highly
correlated), sampled with a fixed seed.

  make_pool.py --name screen   --split test_normal    --n 40  --seed 1
  make_pool.py --name sealed   --split test_challenge --n 100 --seed 1 --sealed

A sealed pool is written to $PHILONT_EVOLVE_SEALED/pools/<name>.json; an open one to evolve/pools/<name>.json.
Env: APPWORLD_ROOT, APPWORLD_PY.
"""
import argparse
import json
import os
import random
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--split", required=True)
ap.add_argument("--n", type=int, required=True)
ap.add_argument("--seed", type=int, default=1)
ap.add_argument("--sealed", action="store_true")
ap.add_argument("--all", action="store_true", help="every task of the split (no per-scenario sampling)")
a = ap.parse_args()

out = subprocess.run([os.environ["APPWORLD_PY"], "-c",
                      f"import json; from appworld import load_task_ids; print(json.dumps(load_task_ids('{a.split}')))"],
                     cwd=os.environ["APPWORLD_ROOT"], capture_output=True, text=True, check=True).stdout
ids = json.loads(out.strip().splitlines()[-1])
if a.all:
    chosen = ids
else:
    by: dict[str, list[str]] = {}
    for t in ids:
        by.setdefault(t.split("_")[0], []).append(t)
    rng = random.Random(a.seed)
    scenarios = sorted(by)
    rng.shuffle(scenarios)
    chosen = [rng.choice(sorted(by[s])) for s in scenarios[: a.n]]
# split_ids: the whole split in its canonical order. The learn-freeze protocol maps each task to a frozen memory by
# its position here (the same partition exp 137 arm B used), so the order must travel with the pool.
pool = {"name": a.name, "split": a.split, "sealed": a.sealed, "seed": a.seed, "task_ids": chosen, "split_ids": ids}
if a.sealed:
    d = os.path.join(os.environ["PHILONT_EVOLVE_SEALED"], "pools")
else:
    d = os.path.join(REPO, "evolve", "pools")
os.makedirs(d, exist_ok=True)
path = os.path.join(d, f"{a.name}.json")
with open(path, "w") as f:
    json.dump(pool, f, indent=1)
print(f"{path}: {len(chosen)} tasks from {a.split}" + (" (sealed)" if a.sealed else ""))
