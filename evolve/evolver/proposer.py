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
import subprocess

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
        f"- {len(false_done)} of {n}: the agent finished and marked the task complete, and the checker failed it "
        "(a wrong answer or a wrong final state that the agent did not notice)",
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


def closed_units(rows: list[dict], parent: str) -> dict[str, str]:
    """Units already rejected for this parent, with the last rejection reason. Re-proposing one needs evidence
    of a kind that rejection did not consider (the proposer must name it in `new_evidence`)."""
    out: dict[str, str] = {}
    for r in rows:
        c = r.get("candidate") or {}
        if r.get("parent") == parent and str(r.get("status", "")).startswith("rejected") and c.get("unit"):
            failed = [g for g in r.get("gates", []) if not g["passed"]]
            out[c["unit"]] = failed[-1]["detail"] if failed else r["status"]
    return out


def render_archive(rows: list[dict], parent: str = "root") -> str:
    if not rows:
        return "# Earlier candidates\n\n(none yet)\n"
    lines = ["# Earlier candidates", ""]
    closed = closed_units(rows, parent)
    if closed:
        lines.append("## Units already rejected for the current parent")
        lines.append("A rejection closes the UNIT, not just the argument that was made for it. Propose one of these again only")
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
        gates = "; ".join(f"{g['gate']}={'pass' if g['passed'] else 'FAIL'} ({g['detail']})" for g in r.get("gates", []))
        lines.append(f"- {r['id']} parent={r.get('parent')} change={json.dumps(r.get('candidate'))} status={r.get('status')}")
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


def module_units(surface: dict) -> list[dict]:
    m = surface.get("modules", {})
    return m.get("units", []) if int(surface.get("phase", 1)) >= int(m.get("enabled_from_phase", 99)) else []


def write_bundle(ws: str, surface: dict, parent_overrides: dict[str, str], summary: dict, digest: list[dict],
                 archive_rows: list[dict], timeout: int, parent_dir: str | None = None, parent_id: str = "root") -> None:
    os.makedirs(ws, exist_ok=True)
    if parent_dir:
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


def run_proposer(philont_dir: str, env_file: str, ws: str, out_dir: str, phase: int, timeout: int = PROPOSER_TURN_SEC) -> str:
    """Run philont headless in the bundle workspace; return the proposal.json text ('' when none was written)."""
    server = os.path.join(philont_dir, "server")
    home = os.path.join(out_dir, "home")
    os.makedirs(home, exist_ok=True)
    env = {**os.environ, "HOME": home, "USERPROFILE": home, "PHILONT_HOME": home, "PHILONT_ROOT": home,
           "PHILONT_AUTONOMOUS": "0", "TELEGRAM_ENABLED": "0", "WECHAT_ENABLED": "0", "PHILONT_MCP_BROWSER": "0",
           "PHILONT_ENV_FILE": os.path.abspath(env_file), "PHILONT_TURN_HARD_DEADLINE_MS": str(timeout * 1000)}
    cmd = ["node", os.path.join(server, "node_modules", "tsx", "dist", "cli.mjs"), os.path.join(server, "src", "headless.ts"),
           "--task", PROPOSER_TASK.format(phase=phase), "--workspace", ws, "--output", out_dir,
           "--timeout", str(timeout), "--memory-db", os.path.join(out_dir, "memory.sqlite"), "--preamble", "none"]
    p = subprocess.run(cmd, env=env, cwd=server, capture_output=True, text=True, timeout=timeout + 600)
    with open(os.path.join(out_dir, "stdout.log"), "w") as f:
        f.write(p.stdout[-40000:] + "\n" + p.stderr[-10000:])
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
