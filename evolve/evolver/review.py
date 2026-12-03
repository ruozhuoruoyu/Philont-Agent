"""Mechanism review: does the cited evidence show the failure mechanism that the proposed unit controls?

Reward-blind (ModularRSI): the reviewer sees the proposal, what the unit governs, and the cited tasks' failed
checks and key log lines, and never a score. It answers one question: do these logs show a failure that
changing this unit would plausibly fix?

Why before any evaluation: the first rehearsal proposal (2026-12-01) cited eight real failures for raising the
MAIN model's output ceiling, but the truncation lines in those logs came from the AUX model (`[aux-llm] ...
max_tokens=256`), and one cited task showed no truncation at all. Every cited task really failed, so the
support gate passed. An evaluation would have spent about a day of runs on a change the evidence does not
connect to the failures.
"""
from __future__ import annotations

import json
import re
import urllib.request

REVIEW_SYSTEM = (
    "You review a proposed change to an AI agent's harness (a configuration value or a patch to its source). "
    "You do not see any scores. "
    "Decide only whether the cited evidence shows a failure mechanism that this specific unit controls. "
    "A log line produced by a different component than the one the unit governs is not evidence for it "
    "(for example, an [aux-llm] line is about the auxiliary model, not the main model). A failed task whose "
    "log shows nothing related to the unit does not count. For a patch, also judge whether the code change would "
    "actually alter that mechanism on those tasks. Answer with JSON only: "
    '{"verdict": "supported" | "unsupported", "tasks_supporting": <int>, "reason": "<2-3 sentences>"}'
)


MAX_DIFF_CHARS = 12000
MAX_PATCH_CHARS = 24000


def build_prompt(proposal: dict, unit: dict, cited: list[dict], prior_rejection: str = "", verified: str = "") -> str:
    if proposal.get("kind") == "patch":
        diff = proposal.get("diff", "")
        change = ["## Proposed change: a patch to the agent's source", f"files: {unit.get('path')}",
                  f"evaluation protocol declared: {unit.get('protocol', 'fresh')}",
                  "```diff", diff[:MAX_PATCH_CHARS] + ("\n... (diff truncated)" if len(diff) > MAX_PATCH_CHARS else ""), "```"]
        if verified:
            change += ["", "## The controller ran this patch on the cited failed tasks (ground truth)", verified,
                       "Weigh this over every claim of the proposer. If the patched code never shows up in these runs' "
                       "key log lines, the patch does not act on the failures it cites: the verdict is unsupported."]
        if proposal.get("tried"):
            change += ["", "## What the proposer says its own try runs showed (its claim, unverified)", proposal["tried"]]
        if proposal.get("test_changes"):
            change += ["", "## The patch edits existing tests. The proposer's justification:", proposal["test_changes"],
                       "Rule on it: if an edited test protected correctness or safety (e.g. it prevents duplicate writes, "
                       "data loss, a permission bypass or a false success report), the verdict is unsupported, whatever the "
                       "evidence. Only a test that pinned the old implementation's incidental behaviour may change."]
        governs = f"files: {unit.get('path')}"
    elif proposal.get("kind") == "diff":
        diff = proposal.get("diff", "")
        change = ["## Proposed change: a patch to one source file", f"unit: {proposal.get('unit')}  file: {unit.get('path')}",
                  "```diff", diff[:MAX_DIFF_CHARS] + ("\n... (diff truncated)" if len(diff) > MAX_DIFF_CHARS else ""), "```"]
        governs = f"file: {unit.get('path')}"
    else:
        change = ["## Proposed change", json.dumps({k: proposal.get(k) for k in ("kind", "unit", "value")})]
        governs = f"env: {unit.get('env')}  source: {unit.get('source')}  range: {unit.get('min', unit.get('values'))}..{unit.get('max', '')}"
    lines = [
        *change,
        "",
        "## What this unit governs",
        governs,
        f"note: {unit.get('note', '')}",
        "",
        "## The proposer's hypothesis",
        proposal.get("hypothesis", ""),
    ]
    if prior_rejection:
        lines += ["", "## This unit (or files this patch touches) was already rejected for the same parent", prior_rejection,
                  "The proposer's claim of new evidence: " + (proposal.get("new_evidence") or "(none given)"),
                  "If the new evidence is the same kind the rejection already weighed, the verdict is unsupported."]
    lines += [
        "",
        "## Cited failed tasks (failed checks and key log lines)",
    ]
    for c in cited:
        lines.append(f"### {c['task_id']}")
        for r in c.get("failed_requirements", []):
            lines.append(f"- failed check: {r}")
        lines.extend(c.get("log_tail", []) or ["(no key log lines)"])
    lines.append("")
    lines.append("Count the cited tasks whose evidence shows the mechanism this unit controls. Verdict 'supported' "
                 "needs at least two such tasks.")
    return "\n".join(lines)


def parse_verdict(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {"verdict": "unsupported", "tasks_supporting": 0, "reason": "reviewer gave no JSON"}
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"verdict": "unsupported", "tasks_supporting": 0, "reason": "reviewer JSON did not parse"}
    if v.get("verdict") not in ("supported", "unsupported"):
        v["verdict"] = "unsupported"
    if not isinstance(v.get("tasks_supporting"), int) or isinstance(v.get("tasks_supporting"), bool):
        v["tasks_supporting"] = 0
    # The rule is mechanical even when the prose says otherwise: fewer than two supporting tasks is unsupported.
    if v["verdict"] == "supported" and v["tasks_supporting"] < 2:
        v["verdict"] = "unsupported"
        v["reason"] = f"{v.get('reason', '')} (fewer than two supporting tasks)".strip()
    return v


def read_env(path: str) -> dict[str, str]:
    kv = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip().strip('"').strip("'")
    return kv


def call_model(env_file: str, system: str, user: str, max_tokens: int = 1500, timeout: int = 300) -> str:
    """One call to the configured model over the Anthropic protocol (the same gateway philont uses).
    The auxiliary model is preferred: the reviewer must not share the proposer's conversation."""
    env = read_env(env_file)
    base = (env.get("AUX_LLM_BASE_URL") or env["ANTHROPIC_BASE_URL"]).rstrip("/")
    model = env.get("AUX_LLM_MODEL") or env["ANTHROPIC_MODEL"]
    key = env.get("AUX_LLM_API_KEY") or env["ANTHROPIC_API_KEY"]
    body = json.dumps({"model": model, "max_tokens": max_tokens, "system": system, "thinking": {"type": "disabled"},
                       "messages": [{"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(f"{base}/v1/messages", data=body, method="POST", headers={
        "content-type": "application/json", "anthropic-version": "2023-06-01", "x-api-key": key, "authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode())
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def review(proposal: dict, unit: dict, digest: list[dict], env_file: str, ask=call_model, prior_rejection: str = "",
           verified: str = "") -> dict:
    cited_ids = list(dict.fromkeys(proposal.get("support_tasks") or []))
    cited = [d for d in digest if d["task_id"] in cited_ids]
    if len(cited) < 2:
        return {"verdict": "unsupported", "tasks_supporting": 0, "reason": "fewer than two cited tasks are in the digest"}
    return parse_verdict(ask(env_file, REVIEW_SYSTEM, build_prompt(proposal, unit, cited, prior_rejection, verified)))
