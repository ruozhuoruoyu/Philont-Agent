# evolve/ — philont improving its own harness, with held-out evidence

This is the offline RSI loop designed in `docs/design/rsi_harness_evolution.md`. The live agent never changes
its own code. This loop proposes changes, measures them on tasks the proposer cannot see, and hands the
survivors to the owner as a decision.

Why it exists: philont's online self-learning (routing rules, playbooks, skills written during conversations)
has shown no measurable effect (`docs/design/self_evolution_audit_1201.md`). Production has almost no ground
truth, and the learner edits content while the score comes from mechanisms. This loop gets its ground truth
from benchmark checkers kept out of the agent's reach, and it edits the mechanisms.

## Pieces

| Path | Role |
|---|---|
| `surface.json` | What may change. Phase 1: typed, ranged parameters. Phase 2: one listed module file. **Phase 3 (now): any file under `open.roots`, several at once, within `max_changed_lines`.** Existing tests may gain cases; changing their lines needs `test_changes` and a review ruling; deleting one is rejected; a line touching a tool's `capability` is rejected. The `never` list (constitution, honesty gate, safety scan, policy, auth and grant flow, owner verdicts, evaluator, this directory, package manifests) is closed for good. |
| `evolver/surface.py` | Gate 1: a candidate changes exactly one listed unit, in range, outside `never`. |
| `evolver/proposer.py` | The proposer is **philont itself** (same code, same model) reading a digest of its own failures. In phase 3 it works in a full working copy of the parent (`repo/`) with `check.sh`, `test_all.sh` and `try_tasks.sh`; the candidate is `git diff` of that copy. It must cite at least two real failed tasks. |
| `evolver/sandbox.py` | The proposer, the build gate's test runs and every evaluated agent run as `nobody` in private mount and PID namespaces that show only their own directories (and the candidate checkout read-only): no sealed pool, no checker, no AppWorld ground truth, no other task's results, no inherited env. |
| `evolver/trybench.py` | The proposer's inner loop: a localhost service that runs up to 5 evolve-pool tasks on its working copy (3 calls per proposal) and returns pass/fail, failed checks and key log lines. |
| `priors.md` | What controlled experiments already measured about memory and self-improvement, each line with its source. The proposer reads it first so it does not re-propose a falsified direction. |
| `evolver/review.py` | A model call that never sees a score. It checks that at least two cited tasks' logs show the mechanism the unit controls. |
| `evolver/stats.py` | Paired comparison and the accept rules. Since 2026-12-03 the sealed gate is **sequential**: one sign per task (child vs parent pass rate over seeds), Wald SPRT with p1=0.7, α=0.025, β=0.2 after every batch of 20 tasks; early reject, accept only on ≥60 tasks; plus the non-compensatory checks (gain above the noise band, no regressed difficulty group, cost, false completion). The earlier 2:1 rule paired every child seed with every parent seed, which counts a task up to four times. |
| `evolver/archive.py` | Append-only record of every candidate and every gate result, with lineage and a clade score (HGM). |
| `evolver/loop.py` | `init` / `baseline` / `step [--dry-run]` / `approve`. Nothing becomes the parent without `approve`. |
| `evaluators/appworld/` | The AppWorld evaluator. `aw` is the agent's only way into AppWorld and has no route to the checker. `aw_server.py` serves `evaluate` only to the runner's token. `run.py` runs one slice. `evaluate.py` runs and compares, and prints only aggregates for sealed pools. `make_pool.py` builds pools with one task per scenario. |

## Two evaluation protocols

philont's memory is a core feature, so a unit that acts only through memory cannot be judged with a fresh
store per task: it would show no effect by construction. Each param in `surface.json` declares a `protocol`.

- `fresh` uses a new memory store per task. This is the leaderboard protocol and matches exp 137 arm A.
- `learn-freeze` learns online over the evolve pool in S slices, freezes each slice's memory, and runs every
  sealed task with the frozen memory of its quarter of the split. This matches exp 137 arm B (same partition).
  The screen gate reads the screen tasks out of the learn phase, so no extra runs happen before deciding
  whether the sealed phase is worth paying for.

A further `code` gate rejects a candidate whose env is not read by the parent's checkout. One example is a
flag that exists on main but not in the parent snapshot; evaluating it would wrongly score "no effect".

## Sealing

The evolver may see, per task, how the parent did on the **evolve** pool and the **screen** pool, because
that is what it learns from. It never sees the **sealed** pool. That pool's definition and per-task runs live
under `$PHILONT_EVOLVE_SEALED`, a directory outside this repository that the proposer's sandbox does not
mount, and `evaluate.py compare` returns only accept/reject with aggregate reasons. The full test_challenge
split (417 tasks) is run once, at the end, on the frozen result.

The agent under evaluation never has an oracle. `aw --help` lists only `exec` and `task`, and the server
refuses `evaluate` without the token (`tests/test_evaluator.py` checks this against a live server).

## Running

```
export APPWORLD_ROOT=<appworld data dir> APPWORLD_PY=<python with appworld>
export PHILONT_EVOLVE_HOME=~/.philont-evolve PHILONT_EVOLVE_SEALED=<private dir>
python3 evolve/evaluators/appworld/make_pool.py --name evolve --split test_normal --n 168 --all
python3 evolve/evaluators/appworld/make_pool.py --name screen --split test_normal --n 40 --seed 1
python3 evolve/evaluators/appworld/make_pool.py --name sealed --split test_challenge --n 100 --seed 1 --sealed
python3 evolve/evolver/loop.py init --base-dir <philont checkout> --base-env <env file> \
    --evolve-pool evolve/pools/evolve.json --screen-pool evolve/pools/screen.json \
    --sealed-pool $PHILONT_EVOLVE_SEALED/pools/sealed.json
python3 evolve/evolver/loop.py baseline      # hours: run under systemd-run
python3 evolve/evolver/loop.py step          # one candidate, every gate
python3 evolve/evolver/loop.py approve <id>  # the owner's yes
```

`<env file>` holds the model endpoint and key, and is merged per candidate so that a parameter override
cannot be shadowed by the file. Tests: `python3 -m unittest discover -s evolve/tests -t .` from the repository
root (set `APPWORLD_PY` to include the live oracle-gate test).

## Sources

The ideas are re-implemented from these papers' descriptions. No code was copied: ModularRSI is CC BY-NC.
RRSI (arXiv 2609.24972): non-compensatory selection, cost gate, pruning. RSEA (2606.28374): held-out keep-better.
Meta-Harness (2603.28052): a proposer that reads raw traces and code. ModularRSI (2609.14857): one module per
patch, cross-task support, reward-blind review. HGM: clade-level selection. GEPA (2507.19457): Pareto archive.

## Experiments
- `experiments/137-appworld-selfevo/`: exp 137 (philont self-evolution on/off on AppWorld); its arm A is the RSI root baseline.

## Contemporaneous control and the sealed budget (2026-12-03)

- Each sealed batch runs the parent on the same tasks at the same time (`<cid>-sealed-ctl`); the child is compared
  with that run and the noise band is the control's own seed spread. Baselines from days earlier are not used for
  the sealed decision (learn-freeze still is; noted in its reason).
- A draw of the sealed pool serves `SEALED_DECISIONS_PER_DRAW` (12) decisions; then `evaluate.py redraw` retires
  its tasks and draws one task per scenario from unused ones, fresh scenarios first. When no draw is possible the
  step stops with `"result": "stopped"` and `run_steps.sh` ends.
- The proposer and the review see only the coarse sealed outcome (`proposer.gate_detail`).
- `./try_tasks.sh surface` runs the surface gate on the working copy; each proposal's try runs are recorded as a
  non-blocking `try` entry (tasks the parent fails that passed).

## Repair rounds and the supervisor (2026-12-03, owner: "add supervision, correct problems as they happen")

- In a step, a patch that fails the surface/support check, the build, or whose controller verification flips
  none of its cited tasks goes back to the proposer in the same workspace with what the gate saw (failing tests
  and the build log tail, or the verification runs): up to `REPAIR_MAX` (2) repair rounds before the step rejects.
  Order for patches: surface -> support -> build -> verify -> review -> screen -> sealed.
- After every step `supervisor.py` looks at the steps run under the current evolver code and acts without a
  model call: host fault, 3 steps with no proposal/edit, 3 red builds in a row, or 6 steps never reaching the
  screen stop the run (`SUPERVISOR_ALERT`, `supervisor.log`); 3 rejected patches in a row on the same source file
  with no cited task flipped block that file for 3 steps (surface check + a section in the proposer's archive).
