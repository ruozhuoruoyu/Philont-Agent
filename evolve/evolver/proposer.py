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


def render_evidence(summary: dict, digest: list[dict], timeout: int) -> str:
    lines = [
        "# Evidence: the parent configuration on the evolve pool",
        "",
        f"Aggregates: {json.dumps(summary)}",
        f"Per-task wall-clock limit: {timeout}s (a task near it ran out of time rather than failing on its own).",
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


def render_archive(rows: list[dict]) -> str:
    if not rows:
        return "# Earlier candidates\n\n(none yet)\n"
    lines = ["# Earlier candidates", ""]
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


PROPOSER_TASK = """You are philont, improving your own harness. Your workspace holds four files:
  priors.md     what earlier controlled experiments already measured — read it first
  surface.json  what you are allowed to change (phase {phase}: only the `params` list; each has a range, its current
                value, and a `protocol`: `learn-freeze` units act only through learned memory and are judged that way)
  evidence.md   how the current configuration did on the evolve pool, a digest of every task it failed, and, where
                the same task passed in another run, that run's key lines for contrast
  archive.md    candidates already tried and why each was accepted or rejected

Read all four with readFile. Then find ONE change, inside surface.json, that would fix a failure pattern you can
point to in at least TWO different failed tasks. Do not propose anything already rejected in archive.md for the
same reason. Prefer the pattern behind the most failures. A change that cannot plausibly affect the cited failures
is worse than no change.

Write your proposal with writeFile to proposal.json, exactly this shape and nothing else:
{{"kind": "param", "unit": "<param id from surface.json>", "value": <new value within its range>,
  "hypothesis": "<the failure pattern and why this change addresses it, 2-4 sentences>",
  "predicted": "<which kind of task should flip from fail to pass, and what could get worse>",
  "support_tasks": ["<task_id>", "<task_id>", ...]}}
If no change in the surface can address the failures, write {{"kind": "none", "hypothesis": "<why>"}} instead.
Then reply with one line saying what you proposed."""


def write_bundle(ws: str, surface: dict, parent_overrides: dict[str, str], summary: dict, digest: list[dict],
                 archive_rows: list[dict], timeout: int) -> None:
    os.makedirs(ws, exist_ok=True)
    with open(os.path.join(ws, "surface.json"), "w") as f:
        json.dump(surface_with_current(surface, parent_overrides), f, indent=1)
    with open(os.path.join(ws, "evidence.md"), "w") as f:
        f.write(render_evidence(summary, digest, timeout))
    with open(os.path.join(ws, "archive.md"), "w") as f:
        f.write(render_archive(archive_rows))
    shutil.copyfile(PRIORS, os.path.join(ws, "priors.md"))


def run_proposer(philont_dir: str, env_file: str, ws: str, out_dir: str, phase: int, timeout: int = 1800) -> str:
    """Run philont headless in the bundle workspace; return the proposal.json text ('' when none was written)."""
    server = os.path.join(philont_dir, "server")
    home = os.path.join(out_dir, "home")
    os.makedirs(home, exist_ok=True)
    env = {**os.environ, "HOME": home, "USERPROFILE": home, "PHILONT_HOME": home, "PHILONT_ROOT": home,
           "PHILONT_AUTONOMOUS": "0", "TELEGRAM_ENABLED": "0", "WECHAT_ENABLED": "0", "PHILONT_MCP_BROWSER": "0",
           "PHILONT_ENV_FILE": os.path.abspath(env_file)}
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
