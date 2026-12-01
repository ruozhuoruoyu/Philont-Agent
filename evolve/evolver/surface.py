"""The evolvable surface (evolve/surface.json) and the selector's first gate: a candidate may change one
listed unit and nothing else.

A candidate is a dict:
  {"kind": "param", "unit": "<param id>", "value": <int|str>}            T0: an env override, no code change
  {"kind": "diff",  "unit": "<module/segment id>", "diff": "<git diff>"}  T1/T2: a patch confined to the unit's path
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
