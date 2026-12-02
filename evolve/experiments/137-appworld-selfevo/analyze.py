"""Exp 137 analysis: arm A (fresh memory) vs arm B (learn on test_normal, frozen onto test_challenge).

Read-only over the run directories; no model calls. Usage: python3 analyze.py [DATA_DIR] > analysis.json
"""
import collections
import glob
import json
import os
import re
import sys

DATA = sys.argv[1] if len(sys.argv) > 1 else "/root/yexz/dev/philosophers/data/philont_live/appworld"
PREFIX = re.compile(r"\[memory-prefix\] size=(\d+)")
ROUTING = re.compile(r"\[routing-inject\].*injected (\d+) routing rules")
FUNNEL = re.compile(r"\[skill-funnel\] offered (\d+) skill\(s\).*?: (.*)$")
RATE = re.compile(r"\b429\b.*(rate|limit|transient|retry)|(rate|transient).*\b429\b", re.I)
ORACLE = re.compile(r"aw\s+--accept|aw\s+--help")


def load(arm_glob):
    rows = {}
    for d in sorted(glob.glob(os.path.join(DATA, arm_glob))):
        for line in open(os.path.join(d, "tasks.jsonl")):
            r = json.loads(line)
            r["_dir"] = d
            rows[r["task_id"]] = r
    return rows


def log_stats(r):
    p = os.path.join(r["_dir"], "tasks", r["task_id"], "stdout.log")
    s = {"prefix": 0, "routing": 0, "offered": 0, "offered_names": [], "rate429": 0, "oracle": 0}
    if not os.path.exists(p):
        return s
    for line in open(p, errors="replace"):
        m = PREFIX.search(line)
        if m:
            s["prefix"] = max(s["prefix"], int(m.group(1)))
        m = ROUTING.search(line)
        if m:
            s["routing"] += int(m.group(1))
        m = FUNNEL.search(line)
        if m:
            s["offered"] += int(m.group(1))
            s["offered_names"] += [x.split("(")[0].strip() for x in m.group(2).split(",")]
        if RATE.search(line):
            s["rate429"] += 1
        if ORACLE.search(line):
            s["oracle"] += 1
    return s


def scen(t):
    return t.rsplit("_", 1)[0]


def main():
    A, B = load("A_chal_?"), load("B_chal_?")
    ids = sorted(set(A) & set(B))
    out = {"n_tasks": len(ids)}
    stats = {"A": {t: log_stats(A[t]) for t in ids}, "B": {t: log_stats(B[t]) for t in ids}}

    def tgc(d):
        return round(100 * sum(bool(d[t].get("success")) for t in ids) / len(ids), 1)

    def sgc(d):
        g = collections.defaultdict(list)
        for t in ids:
            g[scen(t)].append(bool(d[t].get("success")))
        return round(100 * sum(all(v) for v in g.values()) / len(g), 1), len(g)

    win = [t for t in ids if B[t].get("success") and not A[t].get("success")]
    loss = [t for t in ids if A[t].get("success") and not B[t].get("success")]
    out["main"] = {"A": {"tgc": tgc(A), "sgc": sgc(A)}, "B": {"tgc": tgc(B), "sgc": sgc(B)},
                   "B_wins": len(win), "B_losses": len(loss)}
    by = {}
    for dlev in sorted({A[t].get("difficulty") for t in ids}):
        sub = [t for t in ids if A[t].get("difficulty") == dlev]
        by[str(dlev)] = {"n": len(sub),
                         "A": round(100 * sum(bool(A[t].get("success")) for t in sub) / len(sub), 1),
                         "B": round(100 * sum(bool(B[t].get("success")) for t in sub) / len(sub), 1),
                         "wins": sum(t in win for t in sub), "losses": sum(t in loss for t in sub)}
    out["by_difficulty"] = by

    def mean(xs):
        xs = list(xs)
        return round(sum(xs) / len(xs), 1) if xs else 0

    cov = {}
    for arm, d in (("A", A), ("B", B)):
        st = stats[arm]
        cov[arm] = {"mean_sec": mean(d[t].get("sec", 0) for t in ids),
                    "wall_hits_ge_1150s": sum(d[t].get("sec", 0) >= 1150 for t in ids),
                    "not_completed": sum(not d[t].get("completed") for t in ids),
                    "false_completion": sum(bool(d[t].get("completed")) and not d[t].get("success") for t in ids),
                    "mean_prefix_chars": mean(st[t]["prefix"] for t in ids),
                    "tasks_with_routing_inject": sum(st[t]["routing"] > 0 for t in ids),
                    "mean_skills_offered": mean(st[t]["offered"] for t in ids),
                    "rate429_lines": sum(st[t]["rate429"] for t in ids),
                    "oracle_calls": sum(st[t]["oracle"] for t in ids)}
    out["covariates"] = cov

    # Which learned skills were offered in B, and their win/loss association.
    names = collections.Counter()
    in_loss, in_win = collections.Counter(), collections.Counter()
    for t in ids:
        ns = set(stats["B"][t]["offered_names"])
        names.update(ns)
        if t in loss:
            in_loss.update(ns)
        if t in win:
            in_win.update(ns)
    out["B_offered_skills"] = [{"name": n, "tasks": c, "in_losses": in_loss[n], "in_wins": in_win[n]}
                               for n, c in names.most_common(25)]

    # Scenarios A solved fully and B broke (the SGC drop), and the reverse.
    ga, gb = collections.defaultdict(list), collections.defaultdict(list)
    for t in ids:
        ga[scen(t)].append(bool(A[t].get("success")))
        gb[scen(t)].append(bool(B[t].get("success")))
    out["sgc_A_only"] = sorted(s for s in ga if all(ga[s]) and not all(gb[s]))
    out["sgc_B_only"] = sorted(s for s in ga if all(gb[s]) and not all(ga[s]))
    out["losses"] = [{"task_id": t, "difficulty": A[t].get("difficulty"), "instruction": A[t].get("instruction", "")[:120],
                      "B_fail": B[t].get("fail_requirements", [])[:2], "B_prefix": stats["B"][t]["prefix"],
                      "B_offered": stats["B"][t]["offered_names"][:8]} for t in loss]
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
