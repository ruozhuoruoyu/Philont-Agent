"""Supervisor: after every step, look at the recent steps as a whole and correct or stop.

Owner 2026-12-03: "add supervision, do not waste time, correct problems as they happen". Every problem found by
hand on 12-03 was a pattern across steps that no single gate sees: four steps in a row lost to proposer
self-reports, eight proposals in a row on the same mechanism whose patched code never ran, a host fault
(/dev/null) that silently broke runs. The developer found each one hours late. This module finds them after each
step, deterministically (no model call), and either corrects the course itself or stops the run with the reason:

  rule                 seen over the last steps                                     action
  host                 /dev/null or another host fault                               stop
  no_output            N steps in a row with no proposal / no edit (after follow-ups) stop: the proposer loop is broken
  red_build            N patches in a row rejected at the build gate (after repairs)  stop: patches cannot get green
  stuck_direction      N rejected patches in a row sharing a file, none of which      block that file for BLOCK_STEPS
                       flipped a cited task in the controller's verification          steps, tell the proposer why
  idle                 N steps in a row that never reached the screen                 stop: nothing is being evaluated

Stops end run_steps.sh (the step's last stdout line becomes {"result": "stopped", "by": "supervisor", ...}) and
write SUPERVISOR_ALERT; blocks are applied by the controller's surface check and shown in the proposer's archive.
History of every step is kept in supervisor.jsonl.
"""
from __future__ import annotations

import json
import os
import time

NO_OUTPUT_STOP = 3
RED_BUILD_STOP = 3
STUCK_PATCHES = 3
BLOCK_STEPS = 3
IDLE_STOP = 6
HARMFUL_PATCHES = 2


def evolver_rev() -> str:
    """The evolver code the step ran under. Streaks count only steps under the same code: a fix to the evolver
    starts every streak afresh (otherwise the steps that motivated the fix would stop the run that tests it)."""
    import subprocess
    p = subprocess.run(["git", "-c", "safe.directory=*", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse",
                        "--short", "HEAD"], capture_output=True, text=True)
    return p.stdout.strip() or "unknown"


def _history(home: str) -> list[dict]:
    p = os.path.join(home, "supervisor.jsonl")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(l) for l in f if l.strip()]


def record(home: str, result: dict, started: float, archive_row: dict | None) -> dict:
    """Append this step's outcome (with the archive facts the rules need) to supervisor.jsonl."""
    gates = (archive_row or {}).get("gates", [])
    verify = [g for g in gates if g["gate"] == "verify"]
    from evolve.evolver.surface import changed_files
    h = {"at": time.strftime("%F %T"), "evolver": evolver_rev(), "sec": round(time.time() - started), "result": result.get("result"),
         "gate": result.get("gate"), "id": result.get("id"),
         "files": changed_files(((archive_row or {}).get("candidate") or {}).get("diff", "")),
         "verify_flipped": any(g["passed"] for g in verify) if verify else None,
         "reached_screen": any(g["gate"] == "screen" for g in gates),
         "repairs": sum(1 for g in gates if g["gate"] == "repair")}
    with open(os.path.join(home, "supervisor.jsonl"), "a") as f:
        f.write(json.dumps(h, ensure_ascii=False) + "\n")
    return h


def _tail_run(hist: list[dict], pred) -> int:
    n = 0
    for h in reversed(hist):
        if not pred(h):
            break
        n += 1
    return n


def assess(hist: list[dict], host_problem: str = "") -> list[dict]:
    """Findings over the step history: [{"rule", "action": "stop"|"block", "why", "files"?}]. Only the steps run
    under the newest step's evolver code count."""
    out = []
    if hist and "evolver" in hist[-1]:
        hist = [x for x in hist if x.get("evolver") == hist[-1]["evolver"]]
    if host_problem:
        out.append({"rule": "host", "action": "stop", "why": host_problem})
    no_out = _tail_run(hist, lambda h: h["result"] == "no-proposal" or (h["result"] == "rejected" and h["gate"] == "surface"
                                                                          and not h["files"]))
    if no_out >= NO_OUTPUT_STOP:
        out.append({"rule": "no_output", "action": "stop",
                    "why": f"{no_out} steps in a row produced no proposal or no edit, follow-up turns included: the "
                           "proposer loop itself is failing; fix the evolver before spending more steps"})
    red = _tail_run(hist, lambda h: h["result"] == "rejected" and h["gate"] == "code")
    if red >= RED_BUILD_STOP:
        out.append({"rule": "red_build", "action": "stop",
                    "why": f"{red} patches in a row failed the build gate after their repair rounds"})
    patches = []
    for h in reversed(hist):
        if h["result"] in ("rejected", "dry-run") and h["files"]:
            if h.get("verify_flipped") or h.get("reached_screen"):
                break
            patches.append(h)
            if len(patches) == STUCK_PATCHES:
                break
        elif h["result"] not in ("no-proposal",):
            break
    # Only when the newest step is one of those patches: an unrelated later step must not renew the block.
    if len(patches) == STUCK_PATCHES and hist and patches[0] is hist[-1]:
        common = set(patches[0]["files"]).intersection(*(set(p["files"]) for p in patches[1:]))
        src = sorted(f for f in common if "/tests/" not in f and not f.endswith(".test.ts"))
        if src:
            out.append({"rule": "stuck_direction", "action": "block", "files": src,
                        "why": f"the last {STUCK_PATCHES} patches all changed {src} and none flipped a cited task in "
                               "the controller's own runs (or reached the screen): the diagnosis that the failures "
                               f"start there is not borne out; blocked for {BLOCK_STEPS} steps"})
    # Measured harm: candidates that got through review and lost at the screen or the sealed pool, in a row, on
    # the same source file (12-04: two judge-skip patches, 9:11 sealed and 1:5 screen; the stuck rule did not
    # fire because each had flipped one task in verification).
    lost = []
    for h in reversed(hist):
        if h["result"] == "rejected" and h["gate"] in ("screen", "sealed") and h["files"]:
            lost.append(h)
            if len(lost) == HARMFUL_PATCHES:
                break
        elif h is not hist[-1] and (h["result"] == "no-proposal" or (h["result"] == "rejected" and h["gate"] not in
                                                                         ("screen", "sealed"))):
            continue  # never measured: says nothing about harm, does not break the run of losses
        else:
            break
    if len(lost) == HARMFUL_PATCHES and lost[0] is hist[-1]:
        common = set(lost[0]["files"]).intersection(*(set(x["files"]) for x in lost[1:]))
        src = sorted(f for f in common if "/tests/" not in f and not f.endswith(".test.ts"))
        if src:
            out.append({"rule": "harmful_direction", "action": "block", "files": src,
                        "why": f"the last {HARMFUL_PATCHES} candidates that were measured on {src} lost to the parent "
                               f"(screen or sealed): changing it this way costs more tasks than it fixes; blocked for "
                               f"{BLOCK_STEPS} steps"})
    idle = _tail_run(hist, lambda h: not h.get("reached_screen") and h["result"] not in ("accepted-pending-owner",))
    if idle >= IDLE_STOP:
        out.append({"rule": "idle", "action": "stop",
                    "why": f"{idle} steps in a row without a candidate reaching the screen: the loop is spending "
                           "time and not evaluating anything"})
    return out


def after_step(home: str, state: dict, save_state, result: dict, started: float, archive_row: dict | None,
               host_problem: str = "") -> dict | None:
    """Record the step, apply blocks, count block steps down; a stop finding returns the stop result."""
    blocks = state.setdefault("supervisor_blocks", {})
    for f in list(blocks):
        blocks[f] -= 1
        if blocks[f] <= 0:
            del blocks[f]
    hist = _history(home) + [record(home, result, started, archive_row)]
    findings = assess(hist, host_problem)
    log = os.path.join(home, "supervisor.log")
    stop = None
    with open(log, "a") as f:
        for x in findings:
            f.write(f"[{time.strftime('%F %T')}] {x['rule']} -> {x['action']}: {x['why']}\n")
            if x["action"] == "block":
                for path in x["files"]:
                    blocks[path] = BLOCK_STEPS
                state.setdefault("supervisor_notes", []).append({"at": time.strftime("%F %T"), **x})
            elif x["action"] == "stop" and stop is None:
                stop = {"result": "stopped", "by": "supervisor", "rule": x["rule"], "why": x["why"]}
    save_state(state)
    if stop:
        with open(os.path.join(home, "SUPERVISOR_ALERT"), "w") as f:
            f.write(json.dumps(stop, ensure_ascii=False) + "\n")
    return stop


def blocked_reason(state: dict, files: list[str]) -> str:
    hit = sorted(set(files) & set(state.get("supervisor_blocks", {})))
    if not hit:
        return ""
    why = next((n["why"] for n in reversed(state.get("supervisor_notes", [])) if set(hit) & set(n.get("files", []))), "")
    return f"touches {hit}, blocked by the supervisor: {why}"
