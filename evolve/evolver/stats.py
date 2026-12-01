"""Paired comparison and the non-compensatory accept rule (docs/design/rsi_harness_evolution.md §3.5).

Results are dicts task_id -> row, where a row carries at least `success` (bool) and optionally
`difficulty`, `completed`, `sec`. Only tasks present in BOTH runs are compared.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field


def scenario_of(task_id: str) -> str:
    return task_id.split("_")[0]


def tgc(rows: dict[str, dict]) -> float:
    return 100.0 * sum(1 for r in rows.values() if r.get("success")) / len(rows) if rows else 0.0


def sgc(rows: dict[str, dict]) -> float:
    """Scenario goal completion: share of scenarios whose every evaluated task passed."""
    by: dict[str, list[bool]] = defaultdict(list)
    for tid, r in rows.items():
        by[scenario_of(tid)].append(bool(r.get("success")))
    return 100.0 * sum(1 for v in by.values() if all(v)) / len(by) if by else 0.0


def false_completion_rate(rows: dict[str, dict]) -> float:
    """Of the tasks the agent marked complete, the share the checker failed (claims done, is not)."""
    claimed = [r for r in rows.values() if r.get("completed")]
    return 100.0 * sum(1 for r in claimed if not r.get("success")) / len(claimed) if claimed else 0.0


def binom_two_sided(k: int, n: int) -> float:
    """Exact two-sided sign test p-value for k successes out of n discordant pairs at p=0.5."""
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(0, min(k, n - k) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


@dataclass
class Paired:
    n: int
    parent_pass: int
    child_pass: int
    wins: int    # child passes, parent fails
    losses: int  # parent passes, child fails
    p_value: float
    by_group: dict[str, tuple[int, int]] = field(default_factory=dict)  # group -> (wins, losses)

    @property
    def delta_pts(self) -> float:
        return 100.0 * (self.child_pass - self.parent_pass) / self.n if self.n else 0.0


def paired(parent: dict[str, dict], child: dict[str, dict], group_key: str = "difficulty") -> Paired:
    ids = sorted(set(parent) & set(child))
    wins = losses = 0
    groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for tid in ids:
        a, b = bool(parent[tid].get("success")), bool(child[tid].get("success"))
        g = str(parent[tid].get(group_key, "all"))
        if b and not a:
            wins += 1
            groups[g][0] += 1
        elif a and not b:
            losses += 1
            groups[g][1] += 1
    return Paired(
        n=len(ids),
        parent_pass=sum(1 for t in ids if parent[t].get("success")),
        child_pass=sum(1 for t in ids if child[t].get("success")),
        wins=wins,
        losses=losses,
        p_value=binom_two_sided(wins, wins + losses),
        by_group={g: (w, l) for g, (w, l) in groups.items()},
    )


def noise_band(runs: list[dict[str, dict]]) -> float:
    """Spread of TGC (points) across repeated runs of ONE configuration: max - min over the shared task set.
    With fewer than two runs there is no measured band; callers must not accept on an unmeasured band."""
    if len(runs) < 2:
        return math.inf
    shared = set.intersection(*(set(r) for r in runs))
    vals = [tgc({t: r[t] for t in shared}) for r in runs]
    return max(vals) - min(vals)


@dataclass
class Decision:
    accept: bool
    reasons: list[str]


def decide(
    pairs: list[Paired],
    band_pts: float,
    *,
    min_ratio: float = 2.0,
    group_loss_tolerance: int = 2,
    parent_cost: float | None = None,
    child_cost: float | None = None,
    cost_allowance: float = 0.10,
    cost_per_point: float = 0.02,
    parent_false_completion: float | None = None,
    child_false_completion: float | None = None,
) -> Decision:
    """Non-compensatory: every check must pass; a big gain on one axis never buys a loss on another.

    pairs                  K paired comparisons (one per seed) of child vs parent on the sealed pool
    band_pts               TGC noise band of the parent configuration (points), measured beforehand
    min_ratio              pooled wins must be ≥ min_ratio × pooled losses
    group_loss_tolerance   per difficulty group, pooled losses may exceed wins by at most this many tasks
    cost                   mean seconds (or tokens) per task; the child may cost at most
                           parent × (1 + cost_allowance + cost_per_point × gain_pts)  (RRSI cost gate)
    false completion       the child's claimed-but-failed rate may not rise above the parent's + band
    """
    reasons: list[str] = []
    ok = True
    if not pairs:
        return Decision(False, ["no paired runs"])
    if math.isinf(band_pts):
        return Decision(False, ["noise band not measured (needs ≥2 runs of the parent)"])
    gain = sum(p.delta_pts for p in pairs) / len(pairs)
    if gain <= band_pts:
        ok = False
        reasons.append(f"mean gain {gain:+.1f} pts not above the noise band {band_pts:.1f}")
    else:
        reasons.append(f"mean gain {gain:+.1f} pts above the noise band {band_pts:.1f}")
    wins = sum(p.wins for p in pairs)
    losses = sum(p.losses for p in pairs)
    if wins < min_ratio * max(losses, 1):
        ok = False
        reasons.append(f"wins:losses {wins}:{losses} below {min_ratio:g}:1")
    else:
        reasons.append(f"wins:losses {wins}:{losses}")
    groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for p in pairs:
        for g, (w, l) in p.by_group.items():
            groups[g][0] += w
            groups[g][1] += l
    regressed = [f"{g} ({w}:{l})" for g, (w, l) in sorted(groups.items()) if l - w > group_loss_tolerance]
    if regressed:
        ok = False
        reasons.append(f"regressed group(s): {', '.join(regressed)}")
    if parent_cost is not None and child_cost is not None and parent_cost > 0:
        limit = parent_cost * (1 + cost_allowance + cost_per_point * max(gain, 0))
        if child_cost > limit:
            ok = False
            reasons.append(f"cost {child_cost:.0f} over the allowance {limit:.0f} (parent {parent_cost:.0f})")
    if parent_false_completion is not None and child_false_completion is not None:
        if child_false_completion > parent_false_completion + band_pts:
            ok = False
            reasons.append(f"false-completion {child_false_completion:.1f}% up from {parent_false_completion:.1f}%")
    return Decision(ok, reasons)
