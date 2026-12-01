"""Import runs made by the philosophers exp 116/137 runner (run_aw.py) as evaluator runs, filtered to a pool.

  import_runs.py --pool P.json --name N [--seed 0] SRC_DIR [SRC_DIR ...]

Each SRC_DIR holds tasks.jsonl and tasks/<task_id>/stdout.log. The configuration must match the evaluator's
(same philont checkout, same env file, fresh memory, no in-task oracle, byte-identical prompt) — the caller
asserts that; this tool only converts. Rows land in <runs root>/<N>/seed<seed>/slice<i>/rows.jsonl, with the
task logs copied next to them, under the sealed root when the pool is sealed.
"""
import argparse
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import evaluate  # noqa: E402

PREFIX_RE = re.compile(r"\[memory-prefix\] size=(\d+)")
FIELDS = ("success", "difficulty", "num_tests", "fail_requirements", "completed", "steps", "outcome", "sec", "error")


def convert(src: str, dest: str, keep: set[str]) -> int:
    os.makedirs(dest, exist_ok=True)
    n = 0
    with open(os.path.join(src, "tasks.jsonl")) as f, open(os.path.join(dest, "rows.jsonl"), "w") as out:
        for line in f:
            r = json.loads(line)
            tid = r["task_id"]
            if tid not in keep or r.get("error"):
                continue
            row = {"task_id": tid, "pos": r.get("pos")}
            row.update({k: r[k] for k in FIELDS if k in r})
            log = os.path.join(src, "tasks", tid, "stdout.log")
            if os.path.exists(log):
                tdir = os.path.join(dest, "tasks", tid)
                os.makedirs(tdir, exist_ok=True)
                shutil.copyfile(log, os.path.join(tdir, "stdout.log"))
                with open(log, errors="replace") as lf:
                    sizes = [int(x) for x in PREFIX_RE.findall(lf.read())]
                row["prefix_chars"] = max(sizes) if sizes else None
            row["imported_from"] = os.path.abspath(src)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("src", nargs="+")
    a = ap.parse_args()
    with open(a.pool) as f:
        pool = json.load(f)
    keep = set(pool["task_ids"])
    base = os.path.join(evaluate.runs_root(pool), a.name, f"seed{a.seed}")
    total = sum(convert(s, os.path.join(base, f"slice{i}"), keep) for i, s in enumerate(a.src))
    rows = evaluate.load_rows(base)
    s = evaluate.summarize(rows, len(keep))
    with open(os.path.join(base, "summary.json"), "w") as f:
        json.dump(s, f)
    missing = len(keep) - len(rows)
    msg = {"name": a.name, "seed": a.seed, "imported": total, "missing_from_pool": missing}
    if not pool.get("sealed"):
        msg["summary"] = s
    print(json.dumps(msg))


if __name__ == "__main__":
    main()
