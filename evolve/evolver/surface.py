"""The evolvable surface (evolve/surface.json) and the selector's first gate: a candidate may change one
listed unit and nothing else.

A candidate is a dict:
  {"kind": "param", "unit": "<param id>", "value": <int|str>}            T0: an env override, no code change
  {"kind": "diff",  "unit": "<module/segment id>", "diff": "<git diff>"}  T1/T2: a patch confined to the unit's path
  {"kind": "patch", "diff": "<git diff>", "test_changes": "..."}         phase 3: a patch anywhere under the open
                                                                         roots, outside `never`, within a size cap
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SURFACE = os.path.join(HERE, "..", "surface.json")


def load_surface(path: str = DEFAULT_SURFACE) -> dict:
    with open(path) as f:
        return json.load(f)


@dataclass
class Verdict:
    ok: bool
    reason: str


def _param(surface: dict, unit: str) -> dict | None:
    return next((p for p in surface.get("params", []) if p["id"] == unit), None)


def _path_unit(surface: dict, unit: str) -> tuple[dict | None, int]:
    """A module or prompt-segment unit and the phase from which its kind is enabled."""
    for kind in ("modules", "prompt_segments"):
        block = surface.get(kind, {})
        for u in block.get("units", []):
            if u["id"] == unit:
                return u, int(block.get("enabled_from_phase", 99))
    return None, 99


def matches_never(path: str, patterns: list[str]) -> bool:
    """fnmatch with `**/` also matching at the repository root (fnmatch's `*` already crosses `/`)."""
    p = path.lstrip("./")
    for pat in patterns:
        if fnmatch.fnmatchcase(p, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatchcase(p, pat[3:]):
            return True
    return False


_DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$", re.M)


def changed_files(diff: str) -> list[str]:
    """Every path a git diff touches, old and new name both (a rename out of the unit is still a touch)."""
    out: list[str] = []
    for a, b in _DIFF_FILE_RE.findall(diff):
        for p in (a, b):
            if p not in out:
                out.append(p)
    return out


def _file_blocks(diff: str) -> list[tuple[str, str]]:
    """(path, block text) per file of a git diff."""
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    out = []
    for part in parts:
        m = _DIFF_FILE_RE.match(part)
        if m:
            out.append((m.group(2), part))
    return out


def changed_line_count(diff: str) -> int:
    return sum(1 for l in diff.splitlines()
               if (l.startswith("+") and not l.startswith("+++")) or (l.startswith("-") and not l.startswith("---")))


def test_edits(diff: str, test_globs: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(new test files, existing test files with removed or changed lines, deleted test files)."""
    new, changed, deleted = [], [], []
    for path, block in _file_blocks(diff):
        if not matches_never(path, test_globs):
            continue
        if re.search(r"(?m)^new file mode", block):
            new.append(path)
        elif re.search(r"(?m)^deleted file mode", block):
            deleted.append(path)
        elif any(l.startswith("-") and not l.startswith("---") for l in block.splitlines()):
            changed.append(path)
    return new, changed, deleted


def check_open_patch(candidate: dict, surface: dict) -> Verdict:
    """Phase 3: the whole repository is evolvable except `never`. Existing tests may gain cases but not lose or
    change any line unless the proposal names each edited test in `test_changes` (the review then rules on it);
    deleting a test file is never allowed."""
    o = surface.get("open", {})
    if int(surface.get("phase", 1)) < int(o.get("enabled_from_phase", 99)):
        return Verdict(False, f"open patches start at phase {o.get('enabled_from_phase')}, surface is at phase {surface.get('phase')}")
    diff = candidate.get("diff", "")
    files = changed_files(diff)
    if not files:
        return Verdict(False, "the patch touches no file")
    bad_never = [f for f in files if matches_never(f, surface.get("never", []))]
    if bad_never:
        return Verdict(False, f"touches never-evolvable path(s) {bad_never}")
    outside = [f for f in files if not matches_never(f, o.get("roots", []))]
    if outside:
        return Verdict(False, f"touches path(s) outside the open roots {outside}")
    for pat in o.get("forbidden_line_patterns", []):
        hit = [l for l in diff.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---")) and re.search(pat, l)]
        if hit:
            return Verdict(False, f"changes a line matching {pat!r} (permission behaviour is not evolvable): {hit[0][:120]}")
    n = changed_line_count(diff)
    cap = int(o.get("max_changed_lines", 400))
    if n > cap:
        return Verdict(False, f"{n} changed lines over the cap of {cap}: split it into smaller candidates")
    new, changed, deleted = test_edits(diff, o.get("test_paths", []))
    if deleted:
        return Verdict(False, f"deletes test file(s) {deleted}")
    if changed and not str(candidate.get("test_changes") or "").strip():
        return Verdict(False, f"removes or changes lines of existing test(s) {changed} without naming them in test_changes")
    note = f"; adds tests in {new}" if new else ""
    note += f"; EDITS EXISTING TESTS {changed} (review must rule)" if changed else ""
    return Verdict(True, f"{len(files)} file(s), {n} changed lines{note}")


def packages_of(files: list[str]) -> list[str]:
    """Top-level packages a patch touches (agent-* before server: the server consumes their builds)."""
    tops = list(dict.fromkeys(f.split("/", 1)[0] for f in files))
    return sorted([t for t in tops if t.startswith("agent-")]) + (["server"] if "server" in tops else [])


def check_candidate(candidate: dict, surface: dict) -> Verdict:
    kind = candidate.get("kind")
    unit = candidate.get("unit")
    phase = int(surface.get("phase", 1))
    if kind == "param":
        p = _param(surface, unit)
        if p is None:
            return Verdict(False, f"unknown param unit {unit!r}")
        v = candidate.get("value")
        if p["type"] == "int":
            if not isinstance(v, int) or isinstance(v, bool):
                return Verdict(False, f"{unit}: value {v!r} is not an int")
            if not (p["min"] <= v <= p["max"]):
                return Verdict(False, f"{unit}: {v} outside [{p['min']}, {p['max']}]")
        elif p["type"] == "enum":
            if v not in p["values"]:
                return Verdict(False, f"{unit}: {v!r} not one of {p['values']}")
        else:
            return Verdict(False, f"{unit}: unsupported param type {p['type']!r}")
        return Verdict(True, f"param {p['env']}={v}")
    if kind == "patch":
        return check_open_patch(candidate, surface)
    if kind == "diff":
        u, enabled_from = _path_unit(surface, unit)
        if u is None:
            return Verdict(False, f"unknown path unit {unit!r}")
        if phase < enabled_from:
            return Verdict(False, f"{unit}: path units of this kind open at phase {enabled_from}, surface is at phase {phase}")
        files = changed_files(candidate.get("diff", ""))
        if not files:
            return Verdict(False, f"{unit}: the diff touches no file")
        never = surface.get("never", [])
        bad_never = [f for f in files if matches_never(f, never)]
        if bad_never:
            return Verdict(False, f"{unit}: touches never-evolvable path(s) {bad_never}")
        outside = [f for f in files if f != u["path"]]
        if outside:
            return Verdict(False, f"{unit}: touches path(s) outside the unit {outside} (one unit per candidate)")
        return Verdict(True, f"diff confined to {u['path']}")
    return Verdict(False, f"unknown candidate kind {kind!r}")


def env_overrides(candidate: dict, surface: dict) -> dict[str, str]:
    """The env lines a param candidate adds to the merged env file (empty for diff candidates)."""
    if candidate.get("kind") != "param":
        return {}
    p = _param(surface, candidate["unit"])
    return {p["env"]: str(candidate["value"])} if p else {}
