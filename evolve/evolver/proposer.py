"""The proposer: philont itself, run headless on the evidence of its own failures, writes ONE candidate.

The proposer is the same system under the same model as the agent being improved. That is the point: a
patch written by an outside, stronger model would measure that model, not philont's capacity to improve
itself. (Meta-Harness uses a strong external proposer; the Darwin Gödel Machine line uses the agent itself.)

Evidence bundle written into the proposer's workspace:
  surface.json   the evolvable surface, with each param's value in the parent
  evidence.md    the parent's evolve-pool aggregates and a digest of every failed task
                 (checker requirements that failed, and the tail of the run's key log lines)
  archive.md     earlier candidates, what they changed, and why each was accepted or rejected
  priors.md      what earlier controlled experiments measured (evolve/priors.md)
Output expected: proposal.json  {"kind","unit","value"|"diff","hypothesis","predicted","support_tasks":[...]}
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import subprocess

from evolve.evolver import sandbox

PRIORS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "priors.md")

KEY_LINE = re.compile(
    r"\[(tool|turn|state-verify|honesty|plan-loop|force-continue|force-start|viability|empty|announced_tool|"
    r"output-format|format-recovery|in-turn|max-iter|artifact-readback|llm-adapter)\b|\b429\b|timed? ?out|max_tokens"
)


def _passing_logs(run_dirs: list[str]) -> dict[str, str]:
    """task_id -> stdout.log path of a run in which that task passed (first found)."""
    out: dict[str, str] = {}
    for d in run_dirs:
        for root, _dirs, files in os.walk(d):
            if "rows.jsonl" not in files:
                continue
            with open(os.path.join(root, "rows.jsonl")) as f:
                for line in f:
                    r = json.loads(line)
                    log = os.path.join(root, "tasks", r["task_id"], "stdout.log")
                    if r.get("success") and r["task_id"] not in out and os.path.exists(log):
                        out[r["task_id"]] = log
    return out


def _key_lines(path: str) -> list[str]:
    with open(path, errors="replace") as f:
        return [l.rstrip()[:220] for l in f if KEY_LINE.search(l)]


def failure_digest(run_dir: str, max_tasks: int = 40, tail: int = 30, contrast_dirs: list[str] | None = None) -> list[dict]:
    """Failed tasks of one open-pool run, with the checker's failed requirements and the log tail; when the same
    task passed in one of `contrast_dirs`, that run's key lines ride along (ModularRSI's success/failure pairing)."""
    passing = _passing_logs(contrast_dirs or [])
    rows = []
    for root, _dirs, files in os.walk(run_dir):
        if "rows.jsonl" in files:
            with open(os.path.join(root, "rows.jsonl")) as f:
                for line in f:
                    r = json.loads(line)
                    if not r.get("success"):
                        r["_slice"] = root
                        rows.append(r)
    rows.sort(key=lambda r: r["task_id"])
    out = []
    for r in rows[:max_tasks]:
        log_path = os.path.join(r["_slice"], "tasks", r["task_id"], "stdout.log")
        lines = _key_lines(log_path) if os.path.exists(log_path) else []
        contrast = _key_lines(passing[r["task_id"]])[-tail:] if r["task_id"] in passing else []
        out.append({
            "contrast_log_tail": contrast,
            "task_id": r["task_id"], "difficulty": r.get("difficulty"), "steps": r.get("steps"), "sec": r.get("sec"),
            "completed": r.get("completed"), "outcome": r.get("outcome"), "error": r.get("error"),
            "failed_requirements": r.get("fail_requirements", []), "log_tail": lines[-tail:],
        })
    return out


def failure_classes(digest: list[dict], timeout: int) -> list[str]:
    """A tally that names the dominant failure class before the per-task detail, so the proposer sees which
    pattern most failures share instead of only the one its surface happens to have a knob for."""
    n = len(digest)
    wall = [d for d in digest if (d.get("sec") or 0) >= timeout - 200]
    false_done = [d for d in digest if d.get("completed") and d not in wall]
    errored = [d for d in digest if d.get("error")]
    other = n - len(wall) - len(false_done)
    return [
        f"- {len(false_done)} of {n}: the agent called complete_task and the checker failed it. This says only that "
        "the run ended normally, NOT that a write was skipped: read each task's failed_requirements for what was "
        "wrong (a missing change, an extra or wrong change, a wrong value, a wrong answer)",
        f"- {len(wall)} of {n}: ended within 200 s of the {timeout} s wall (ran out of time)",
        f"- {other} of {n}: other (gave up, crashed or never marked complete)" + (f"; {len(errored)} with a runner error" if errored else ""),
    ]


def render_evidence(summary: dict, digest: list[dict], timeout: int) -> str:
    lines = [
        "# Evidence: the parent configuration on the evolve pool",
        "",
        f"Aggregates: {json.dumps(summary)}",
        f"Per-task wall-clock limit: {timeout}s (a task near it ran out of time rather than failing on its own).",
        "",
        "## What the failures are",
        *failure_classes(digest, timeout),
        "",
        f"## Failed tasks ({len(digest)} shown)",
    ]
    for d in digest:
        lines.append("")
        lines.append(f"### {d['task_id']}  difficulty={d['difficulty']} steps={d['steps']} sec={d['sec']} "
                     f"marked_complete={d['completed']} outcome={d['outcome']}" + (f" error={d['error']}" if d.get("error") else ""))
        for req in d["failed_requirements"]:
            lines.append(f"- failed check: {req}")
        if d["log_tail"]:
            lines.append("```")
            lines.extend(d["log_tail"])
            lines.append("```")
        if d.get("contrast_log_tail"):
            lines.append("The SAME task passed in another run (with learned memory). Its key lines:")
            lines.append("```")
            lines.extend(d["contrast_log_tail"])
            lines.append("```")
    return "\n".join(lines) + "\n"


def gate_detail(g: dict) -> str:
    """What the proposer and the review may see of a gate. The sealed gate shows only its coarse outcome: the
    numbers (tasks run, wins:losses, gain) would tell the evolver about the sealed tasks a little at a time."""
    d = str(g.get("detail", ""))
    if g.get("gate") != "sealed":
        return d
    if g.get("passed"):
        return "accepted on the sealed pool"
    if d.startswith("not run"):
        return "not run (sealed pool spent)"
    if "against the child" in d:
        return "rejected: the sealed evidence is against it"
    if any(w in d for w in ("regressed group", "over the allowance", "false-completion")):
        return "rejected: a side check failed on the sealed pool (a regressed task group, cost or false completion)"
    return "rejected: no gain shown on the sealed pool"


def closed_units(rows: list[dict], parent: str) -> dict[str, str]:
    """Units and files already rejected for this parent, with the last rejection reason. A rejected patch closes
    every file it touched (and a module unit its id): re-proposing there needs evidence of a kind that rejection
    did not consider (named in `new_evidence`)."""
    from evolve.evolver.surface import changed_files
    out: dict[str, str] = {}
    for r in rows:
        c = r.get("candidate") or {}
        if r.get("parent") != parent or not str(r.get("status", "")).startswith("rejected"):
            continue
        failed = [g for g in r.get("gates", []) if not g["passed"] and g.get("gate") not in ("try", "try-self", "verify", "readback")]
        why = gate_detail(failed[-1]) if failed else r["status"]
        keys = ([c["unit"]] if c.get("unit") else []) + changed_files(c.get("diff", ""))
        for k in keys:
            out[k] = why
    return out


def render_archive(rows: list[dict], parent: str = "root") -> str:
    if not rows:
        return "# Earlier candidates\n\n(none yet)\n"
    lines = ["# Earlier candidates", ""]
    closed = closed_units(rows, parent)
    if closed:
        lines.append("## Units and files already rejected for the current parent")
        lines.append("A rejection closes the UNIT (and every file it patched), not just the argument made for it. Change these again only")
        lines.append("with a kind of evidence the rejection below did not consider, named in `new_evidence`.")
        for u, why in closed.items():
            lines.append(f"- {u}: {why}")
        lines.append("")
    findings = [r for r in rows if r.get("status") == "finding"]
    if findings:
        lines.append("## Findings (no surface unit addressed the failures)")
        for r in findings:
            lines.append(f"- {r['id']}: {r.get('hypothesis', '')}  needs: {r.get('needs', '')}")
        lines.append("")
    lines.append("## All candidates")
    for r in rows:
        gates = "; ".join(f"{g['gate']}={'pass' if g['passed'] else 'FAIL'} ({gate_detail(g)})" for g in r.get("gates", []))
        c = dict(r.get("candidate") or {})
        if c.get("diff"):
            from evolve.evolver.surface import changed_files
            c["diff"] = f"<{len(c['diff'])} chars touching {changed_files(c['diff'])}>"
        lines.append(f"- {r['id']} parent={r.get('parent')} change={json.dumps(c)} status={r.get('status')}")
        lines.append(f"  hypothesis: {r.get('hypothesis', '')}")
        if gates:
            lines.append(f"  gates: {gates}")
    return "\n".join(lines) + "\n"


def surface_with_current(surface: dict, parent_overrides: dict[str, str]) -> dict:
    s = json.loads(json.dumps(surface))
    for p in s.get("params", []):
        p["current"] = parent_overrides.get(p["env"], p["default"])
    return s


PROPOSER_TASK = """You are philont, improving your own harness. Your workspace holds:
  priors.md     what earlier controlled experiments already measured — read it first
  evidence.md   how the current configuration did on the evolve pool: what kinds of failure dominate, then a digest
                of every failed task, and, where the same task passed in another run, that run's key lines
  surface.json  what you may change (phase {phase}). `params`: env settings with a range and current value.
                `modules`: source files you may edit, ONE per candidate; each says what it governs and its
                `protocol` (`learn-freeze` units act only through learned memory and are judged that way)
  modules/      a copy of every module file as it is in the current configuration (read these before editing)
  archive.md    candidates already tried, units already rejected, and findings

Read priors.md, evidence.md, surface.json and archive.md with readFile. Start from the failure class that covers
the MOST failed tasks and ask what mechanism produces it, reading the logs. Then decide:

A. A param in surface.json controls that mechanism, and at least TWO failed tasks' logs show it -> write
   {{"kind": "param", "unit": "<param id>", "value": <in range>, ...common fields}}
B. A module controls it -> copy nothing; edit the file under candidate/ (it is pre-copied from modules/) with the
   `patch` tool, keeping the change small and confined to that one file, then write
   {{"kind": "diff", "unit": "<module id>", ...common fields}}
C. Nothing on the surface controls it -> write {{"kind": "none", "hypothesis": "<the dominant failure class and the
   mechanism behind it>", "needs": "<what would have to change, and where in the code if you can tell>",
   "support_tasks": [...]}}. This is a valued result, not a failure: it tells the owner what the surface lacks.
   Never stretch a unit whose mechanism the logs do not show — a change that cannot plausibly affect the cited
   failures is worse than none.

Common fields for A and B:
  "hypothesis": "<the failure pattern and the mechanism, 2-4 sentences>",
  "predicted": "<which kind of task should flip from fail to pass, and what could get worse>",
  "support_tasks": ["<task_id>", "<task_id>", ...]   (at least two failed tasks whose logs show the mechanism)
  "new_evidence": "<only when re-proposing a unit listed as already rejected: what this evidence shows that the
                   rejection did not consider>"
Write proposal.json EARLY — as soon as you have a hypothesis and the support tasks — and overwrite it as the work
firms up: a turn that runs out of time with a finished patch and no proposal.json is lost. The `patch` tool takes
{{"path", "mode": "replace", "oldText", "newText"}}; oldText must be unique in the file.
Write the object with writeFile to proposal.json and nothing else in that file. Then reply with one line."""


PROPOSER_TASK_OPEN = """You are philont, improving your own code. Your workspace holds:
  priors.md     what earlier controlled experiments already measured — read it first
  evidence.md   how the current version did on the evolve pool: which kinds of failure dominate, then a digest of
                every failed task (failed checks, key log lines, and where the same task passed elsewhere, that run)
  archive.md    candidates already tried and why each was rejected, and findings
  surface.json  the rules: `open.roots` is what you may change, `never` what you may not, `max_changed_lines` the
                size cap; existing tests may gain cases, but changing or removing their lines needs `test_changes`
  repo/         a full working copy of the current version (git-tracked; your edits there ARE the candidate)
  check.sh      `./check.sh [server test files]`: rebuilds the packages you touched, type-checks the server, runs
                the given tests (e.g. ./check.sh tests/plan_loop_rules.test.ts) and prints failing tests
  test_all.sh   every test suite your change can affect; the build gate runs exactly this
  try_tasks.sh  `./try_tasks.sh start <task_id> ...` runs up to 5 evolve-pool tasks on repo/ as it is now (at most 3
                runs per proposal; poll with `./try_tasks.sh status <job>`); returns pass/fail, failed checks and
                key log lines per task. `./try_tasks.sh surface` (free, instant, any number of times) runs the
                surface gate on repo/ exactly as on submission: forbidden files, size cap, test edits, and lines
                that mention a tool's `capability` (permission behaviour is not evolvable, so do not key on it)

Budget: about {rounds} tool calls and {minutes} minutes for this whole turn. Spend at most a third of it reading;
leave room for check.sh, test_all.sh, ./try_tasks.sh surface and at least one try run. The scripts are in ws/
(and callable from repo/ too).

Work like a developer:
1. Read priors.md, evidence.md and archive.md. Start from the failure class that covers the MOST failed tasks and find
   the mechanism in the logs and in repo/ (grep, read the code paths those log lines come from).
2. Write proposal.json EARLY (as soon as you have the hypothesis and the support tasks) and overwrite it as you go: a
   turn that ends with a finished patch and no proposal.json is lost.
3. Edit files under repo/ (the `patch` tool: {{"path", "mode": "replace", "oldText", "newText"}}, oldText unique).
   Several files are fine when the mechanism needs them. Keep it as small as the mechanism allows.
4. Run ./check.sh with the tests nearest your change while you work, and ./test_all.sh before you finish. A patch
   that fails test_all.sh is rejected without evaluation. If a test fails because it pins the very behaviour you are
   changing, decide whether that test protects correctness (then change your approach) or only the old
   implementation (then edit it and name it in test_changes with the reason). Run ./try_tasks.sh surface too: a
   patch it rejects is discarded before any review.
5. Before you finish, run ./try_tasks.sh on two or three of your support tasks: confirm in the returned key log
   lines that your changed code path actually runs on them and changes what happens. A patch whose code never
   runs on the failures it cites will be rejected by the review; one that runs but changes nothing is wasted.
   Say what the try runs showed in "tried" in proposal.json.
6. Add a test for the new behaviour when you can.

proposal.json (write it with writeFile; nothing else in that file):
  {{"kind": "patch",
    "hypothesis": "<the failure pattern and the mechanism, 2-4 sentences>",
    "predicted": "<which kind of task should flip from fail to pass, and what could get worse>",
    "support_tasks": ["<task_id>", ...],        (at least two failed tasks whose logs show the mechanism)
    "protocol": "fresh" | "learn-freeze",        (learn-freeze only when the change acts through learned memory)
    "test_changes": "<only if you changed or removed lines of existing tests: which test and why>",
    "tried": "<what ./try_tasks.sh showed: which tasks, whether the changed path ran, pass/fail before -> after>",
    "new_evidence": "<only when your change overlaps files of a rejected candidate: what this shows that the
                     rejection did not consider>"}}
If nothing you could change in repo/ within the rules addresses the dominant failure, write
  {{"kind": "none", "hypothesis": "...", "needs": "<what would have to change and where>", "support_tasks": [...]}}
That is a valued result. Never stretch a change whose mechanism the logs do not show. Then reply with one line."""


def blocked_preamble(blocks: dict, notes: list) -> str:
    """First lines of the task when the supervisor has blocked files: they are locked in repo/ and any patch that
    touches them is rejected, so the proposer must pick a different failure class or mechanism."""
    if not blocks:
        return ""
    lines = ["BLOCKED THIS STEP (read first). These files are locked in repo/ (writes fail) and any patch touching "
             "them is rejected before review. Do not diagnose a fix that lives in them: choose a failure class whose "
             "cause is elsewhere."]
    for path in sorted(blocks):
        why = next((n["why"] for n in reversed(notes) if path in n.get("files", [])), "")
        lines.append(f"- {path}: {why}")
    return "\n".join(lines) + "\n\n"


def open_task() -> str:
    """The phase-3 task text, formatted (before 12-03 it went out raw, braces doubled)."""
    return PROPOSER_TASK_OPEN.format(rounds=PROPOSER_TOOL_ROUNDS_OPEN, minutes=PROPOSER_TURN_SEC_OPEN // 60)


CHECK_SH = r"""#!/bin/sh
# ./check.sh [server test files ...]  rebuild touched agent-* packages, type-check the server, run the given tests.
cd "$(dirname "$0")/repo" || exit 1
for p in $(git diff --name-only HEAD; git ls-files --others --exclude-standard) ; do echo "$p"; done | cut -d/ -f1 | sort -u | grep '^agent-' | while read pkg; do
  (cd "$pkg" && npm run -s build) || { echo "BUILD FAILED: $pkg"; exit 1; }
done || exit 1
cd server || exit 1
npx tsc --noEmit -p . || { echo "TYPE CHECK FAILED"; exit 1; }
echo "type check ok"
[ $# -gt 0 ] || exit 0
npx tsx --test --import ./tests/test-env.ts --test-timeout=30000 "$@" > /tmp/check.out 2>&1; rc=$?
grep -E "^not ok|^# (tests|pass|fail)" /tmp/check.out; grep -A12 "^not ok" /tmp/check.out | grep -E "error:|location:" | head -20
exit $rc
"""

TEST_ALL_SH = r"""#!/bin/sh
# ./test_all.sh  every suite the build gate runs: each touched agent-* package's tests, then the server's.
cd "$(dirname "$0")/repo" || exit 1
rc=0
for pkg in $( (git diff --name-only HEAD; git ls-files --others --exclude-standard) | cut -d/ -f1 | sort -u | grep '^agent-'); do
  echo "== $pkg"; (cd "$pkg" && npm run -s build && npm test > /tmp/t.out 2>&1); r=$?
  grep -E "^not ok|^# (tests|pass|fail)" /tmp/t.out; [ $r -eq 0 ] || rc=1
done
echo "== server"
(cd server && npx tsc --noEmit -p . && npm test > /tmp/t.out 2>&1); r=$?
grep -E "^not ok|^# (tests|pass|fail)" /tmp/t.out; grep -A12 "^not ok" /tmp/t.out | grep -E "error:|location:" | head -20
[ $r -eq 0 ] || rc=1
[ $rc -eq 0 ] && echo "ALL GREEN" || echo "FAILED"
exit $rc
"""


def open_phase(surface: dict) -> bool:
    return int(surface.get("phase", 1)) >= int(surface.get("open", {}).get("enabled_from_phase", 99))


def _git(repo: str, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-c", "safe.directory=*", "-c", "user.name=evolver", "-c", "user.email=evolver@local", "-C", repo, *args],
                       capture_output=True, text=True, check=check)
    return p.stdout


def write_repo(ws: str, parent_dir: str) -> str:
    """A full working copy of the parent with a baseline commit, so the candidate is exactly `git diff HEAD`."""
    repo = os.path.join(ws, "repo")
    subprocess.run(["cp", "-a", parent_dir, repo], check=True)
    if not os.path.isdir(os.path.join(repo, ".git")):
        _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "--no-verify", "-m", "evolver: parent baseline")
    for name, body in (("check.sh", CHECK_SH), ("test_all.sh", TEST_ALL_SH)):
        path = os.path.join(ws, name)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, 0o755)
    # The 12-03 dry run ran ./check.sh from inside repo/ and lost a turn to "No such file": the scripts work from
    # there too. The wrappers are git-excluded, so they never enter the candidate diff.
    for name in ("check.sh", "test_all.sh", "try_tasks.sh"):
        path = os.path.join(repo, name)
        with open(path, "w") as f:
            f.write(f'#!/bin/sh\nexec "$(dirname "$0")/../{name}" "$@"\n')
        os.chmod(path, 0o755)
    os.makedirs(os.path.join(repo, ".git", "info"), exist_ok=True)
    with open(os.path.join(repo, ".git", "info", "exclude"), "a") as f:
        f.write("\n/check.sh\n/test_all.sh\n/try_tasks.sh\n")
    return repo


def repo_diff(ws: str) -> str:
    """The candidate: every change under ws/repo against the parent baseline, new files included."""
    repo = os.path.join(ws, "repo")
    if not os.path.isdir(repo):
        return ""
    _git(repo, "add", "-A")
    return _git(repo, "diff", "--cached", "--binary", "--no-color", "HEAD")


def module_units(surface: dict) -> list[dict]:
    m = surface.get("modules", {})
    return m.get("units", []) if int(surface.get("phase", 1)) >= int(m.get("enabled_from_phase", 99)) else []


def write_bundle(ws: str, surface: dict, parent_overrides: dict[str, str], summary: dict, digest: list[dict],
                 archive_rows: list[dict], timeout: int, parent_dir: str | None = None, parent_id: str = "root") -> None:
    os.makedirs(ws, exist_ok=True)
    if parent_dir and open_phase(surface):
        write_repo(ws, parent_dir)
    elif parent_dir:
        for u in module_units(surface):
            src = os.path.join(parent_dir, u["path"])
            for top in ("modules", "candidate"):
                dest = os.path.join(ws, top, u["path"])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copyfile(src, dest)
    with open(os.path.join(ws, "surface.json"), "w") as f:
        json.dump(surface_with_current(surface, parent_overrides), f, indent=1)
    with open(os.path.join(ws, "evidence.md"), "w") as f:
        f.write(render_evidence(summary, digest, timeout))
    with open(os.path.join(ws, "archive.md"), "w") as f:
        f.write(render_archive(archive_rows, parent_id))
    shutil.copyfile(PRIORS, os.path.join(ws, "priors.md"))


# Phase 2 proposals read a 2,000-line module and patch it; the first two phase-2 steps (2026-12-02) ran out of
# the default 20-minute turn with a finished patch and no proposal.json. One hour, granted the same way the
# long-task benchmarks grant it.
PROPOSER_TURN_SEC = 3600
# Phase 3 is a developer loop (read, patch, check, test_all, try runs of 5-20 min each, revise). The 12-03 dry
# run hit philont's default 40 tool rounds after reading and patching, before any test or try run.
PROPOSER_TURN_SEC_OPEN = 7200
PROPOSER_TOOL_ROUNDS_OPEN = 150


TRANSIENT_ERROR = re.compile(r"stream ended without producing|overloaded|\b5\d\d\b|\b429\b|ECONNRESET|ECONNREFUSED|ETIMEDOUT|"
                             r"socket hang up|fetch failed|timed? ?out", re.I)
GATEWAY_BACKOFF_SEC = (120, 300, 600, 1200, 1800)  # ~67 min in all before the step gives up


class GatewayDown(RuntimeError):
    pass


def turn_error(out_dir: str) -> str:
    """The model-side error that ended the last turn ('' when it ended normally), from headless's result.json."""
    try:
        with open(os.path.join(out_dir, "result.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return ""
    return str(r.get("error") or "") if r.get("outcomeType") == "error" else ""


def run_proposer(philont_dir: str, env_file: str, ws: str, out_dir: str, phase: int, timeout: int = PROPOSER_TURN_SEC,
                 task: str | None = None, sleep=time.sleep) -> str:
    """One proposer turn; a turn killed by the model gateway (12-04: 'stream ended without producing a Message'
    took three steps in a row overnight) is retried with backoff, and GatewayDown is raised when it stays down."""
    for wait in (*GATEWAY_BACKOFF_SEC, None):
        try:
            os.remove(os.path.join(out_dir, "result.json"))
        except FileNotFoundError:
            pass
        text = _run_proposer_once(philont_dir, env_file, ws, out_dir, phase, timeout, task)
        err = turn_error(out_dir)
        if not err or not TRANSIENT_ERROR.search(err):
            return text
        if wait is None:
            raise GatewayDown(f"model gateway failing for {sum(GATEWAY_BACKOFF_SEC) // 60} min: {err[:200]}")
        with open(os.path.join(out_dir, "stdout.log"), "a") as f:
            f.write(f"===== gateway error, retrying the turn in {wait}s: {err[:200]}\n")
        sleep(wait)
    return text


def _run_proposer_once(philont_dir: str, env_file: str, ws: str, out_dir: str, phase: int, timeout: int,
                       task: str | None) -> str:
    """Run philont headless in the bundle workspace; return the proposal.json text ('' when none was written).
    Where possible (root, util-linux) it runs in the sandbox: it sees only out_dir (rw) and the parent checkout (ro)."""
    server = os.path.join(philont_dir, "server")
    home = os.path.join(out_dir, "home")
    os.makedirs(home, exist_ok=True)
    # A private copy of the model env file: the original may be unreadable to the sandbox user.
    env_copy = os.path.join(out_dir, ".proposer.env")
    shutil.copyfile(env_file, env_copy)
    os.chmod(env_copy, 0o600)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home, "USERPROFILE": home,
           "PHILONT_HOME": home, "PHILONT_ROOT": home, "PHILONT_AUTONOMOUS": "0", "TELEGRAM_ENABLED": "0",
           "WECHAT_ENABLED": "0", "PHILONT_MCP_BROWSER": "0", "PHILONT_ENV_FILE": env_copy,
           "PHILONT_TURN_HARD_DEADLINE_MS": str(timeout * 1000), "npm_config_cache": os.path.join(home, ".npm")}
    if task is not None and timeout >= PROPOSER_TURN_SEC_OPEN:
        env["PHILONT_TOOL_LOOP_MAX"] = env["PHILONT_TOOL_LOOP_MAX_SLOW"] = str(PROPOSER_TOOL_ROUNDS_OPEN)
    cmd = ["node", os.path.join(server, "node_modules", "tsx", "dist", "cli.mjs"), os.path.join(server, "src", "headless.ts"),
           "--task", task or PROPOSER_TASK.format(phase=phase), "--workspace", ws, "--output", out_dir,
           "--timeout", str(timeout), "--memory-db", os.path.join(out_dir, "memory.sqlite"), "--preamble", "none"]
    if sandbox.available():
        sandbox.chown_tree(out_dir)
        argv, cwd, penv = sandbox.wrap(cmd, env, rw=[out_dir], ro=[philont_dir], cwd=server), None, None
    else:
        argv, cwd, penv = cmd, server, env
    p = subprocess.run(argv, env=penv, cwd=cwd, capture_output=True, text=True, timeout=timeout + 600)
    with open(os.path.join(out_dir, "stdout.log"), "a") as f:  # follow-up turns append
        f.write(f"===== turn at {time.strftime('%F %T')}\n" + p.stdout[-40000:] + "\n" + p.stderr[-10000:])
    try:
        os.remove(env_copy)
    except FileNotFoundError:
        pass
    path = os.path.join(ws, "proposal.json")
    if not os.path.exists(path):
        return ""
    with open(path) as f:
        return f.read()


def candidate_diff(ws: str, path: str) -> str:
    """The git diff of the proposer's edit to one module file (modules/<path> -> candidate/<path>), with the
    repository-relative path on both sides so it applies to a child checkout with `git apply`."""
    a, b = os.path.join(ws, "modules", path), os.path.join(ws, "candidate", path)
    if not (os.path.isfile(a) and os.path.isfile(b)):
        return ""
    p = subprocess.run(["git", "diff", "--no-index", "--no-color", "--", a, b], capture_output=True, text=True)
    if not p.stdout:
        return ""
    out = []
    for line in p.stdout.splitlines():
        if line.startswith("diff --git "):
            line = f"diff --git a/{path} b/{path}"
        elif line.startswith("--- "):
            line = f"--- a/{path}"
        elif line.startswith("+++ "):
            line = f"+++ b/{path}"
        out.append(line)
    return "\n".join(out) + "\n"


FOLLOWUP_MAX = 2


def readback_gaps(ws: str, text: str) -> list[str]:
    """What the workspace shows is missing after a proposer turn, read by the controller, never taken from the
    proposer's report. 2026-12-03: four turns in a row ended with every deliverable ticked "done" while three
    wrote no proposal.json and one changed nothing under repo/ (the plan loop settles deliverables off the
    agent's own output, the very failure being evolved against)."""
    prop = parse_proposal(text)
    if prop is None:
        return ["proposal.json is missing or does not hold one JSON object"]
    gaps = []
    if prop.get("kind") == "patch":
        if os.path.isdir(os.path.join(ws, "repo")):
            diff = repo_diff(ws)
            if os.geteuid() == 0:
                from evolve.evolver import sandbox
                if sandbox.available():
                    sandbox.chown_tree(os.path.join(ws, "repo", ".git"))
            if not diff:
                gaps.append("repo/ has no change against the parent (git diff HEAD is empty): the patch was never made")
        for k in ("hypothesis", "support_tasks"):
            if not prop.get(k):
                gaps.append(f"proposal.json has no {k!r}")
    elif prop.get("kind") != "none":
        gaps.append(f"proposal.json has kind {prop.get('kind')!r}; it must be 'patch' or 'none'")
    return gaps


FOLLOWUP_TASK = """Your previous turn in this workspace ended with a report that the work was done, but the controller
read the workspace itself and found:
{gaps}
Your report is not evidence; the files are. Continue in the same workspace ({ws}): your earlier edits under repo/
are still there, and so are your notes and memory. Finish what is missing. Check it yourself before you end (cat
proposal.json; cd repo && git diff --stat HEAD). If you concluded that nothing you may change addresses the
failure, write the kind "none" proposal instead, which is a valued result.

The original task, for reference:

{task}"""


REPAIR_TASK = """The controller took your proposal through its gates and one failed. Fix it in the same workspace ({ws});
your edits under repo/ are still there. What the gate saw:
{gaps}
Work like a developer fixing a red build: reproduce it (./check.sh <the failing test file>, ./test_all.sh), fix the
cause in your patch (or, if a test you added was wrong, the test), and check again before you end. Update
proposal.json if the hypothesis or the support tasks changed. If the failure shows your mechanism is not the cause,
write the kind "none" proposal instead.

The original task, for reference:

{task}"""


def followup_task(ws: str, gaps: list[str], task: str, repair: bool = False) -> str:
    body = REPAIR_TASK if repair else FOLLOWUP_TASK
    return body.format(gaps="\n".join(f"- {g}" for g in gaps), ws=ws, task=task)


def parse_proposal(text: str) -> dict | None:
    """The proposal object, or None when the text holds no JSON object."""
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return obj if isinstance(obj, dict) else None


def support_check(proposal: dict, failed_ids: set[str], minimum: int = 2) -> tuple[bool, str]:
    """A finding needs ≥ `minimum` distinct failed tasks behind it (ModularRSI's cross-task vote)."""
    cited = [t for t in dict.fromkeys(proposal.get("support_tasks") or []) if isinstance(t, str)]
    real = [t for t in cited if t in failed_ids]
    if len(real) < minimum:
        bogus = [t for t in cited if t not in failed_ids]
        return False, f"{len(real)} cited task(s) are real failures (need {minimum})" + (f"; not failures: {bogus[:5]}" if bogus else "")
    return True, f"supported by {len(real)} failed tasks"
