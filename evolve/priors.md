# What has already been measured (read before proposing)

These results come from controlled runs (philosophers experiments 89–118, and philont's own production
counters). Each line names its source. A proposal that contradicts one of them needs evidence in your
evidence.md that this situation is different. Sources: docs/design/memory_interface_evidence.md,
docs/design/self_evolution_audit_1201.md.

## How memory reaches behaviour
- Memory works through the CANDIDATE SET, not the prompt. With the same experience, removing failed actions
  from the choices scored 37.3, writing "do not repeat X" into the prompt scored 18.3, and no memory scored
  34.2 (exp 104).
- Unrelated recall is harmful, not neutral. It turned a 5/5-solved task into 5/5 failures (exp 103). An empty
  recall section beats one filled with the global top-N; this was the learning layer's only measured net win
  (exp 103, 112).
- Memory pays only when task conventions RECUR and the model has a GAP. On AppWorld (conventions recur:
  pagination, login, private fields), success-trajectory replay gave a plain agent +7 / +10. Inside philont
  the same replay gave −1, and it lowered difficulty-3 tasks from 67% to 52% because it overrode philont's
  own in-task planning (exp 116).
- There are two families with different triggers. A convention the model can imitate is learned from
  SUCCESSFUL trajectories. A convention it cannot guess, such as an unnamed status file or a literal mode, is
  invisible in successes (replay 0–14% on those templates) and is recoverable only from earlier FAILED
  checks (exp 115).
- Reflection prose (routing rules, playbooks, distilled lessons) is the weakest form. It never beat a plain
  agent on a frontier-class model and it hurt a 7B model. In production, 1708 of 1710 rules retired, 0 were
  validated, and playbooks appeared in 96% of turns with no measurable effect (exp 113, audit 1201).
- Growth does not degrade memory. Merging or forgetting at write time made no difference beyond noise
  (exp 105).

## What moves the score
- The acceptance–repair loop is the only mechanism that moved a frontier-class model by more than noise
  (+12 to +22), and diagnosis granularity is what makes it work: exit code only, 6/32 repaired; failing
  clauses named, 28/33 (exp 113, 115, 116). Its measured gains all used a checker. A self-derived check
  written by the same model shares that model's blind spots (exp 112).
- Failure can be predicted BEFORE a call from STATE (tool + recent failing streak), AUROC 0.93; content
  embeddings add nothing (exp 100). philont's predictor runs in shadow and does nothing yet.
- philont's in-task machinery (tool affordance, planning, gates) accounts for most of its advantage over a
  plain agent where it has one (ScienceWorld: +17 affordance, +27 in-task machinery, +7 cross-task memory;
  exp 114). On AppWorld and LifelongAgentBench, stock philont ties a plain ReAct agent (exp 116, 112).

## How to read results
- One run is not a result. The same configuration scored 48.6 and 30.9 (exp 105). Effects smaller than the
  run-to-run spread are noise.
- Wall-clock limits produce failures that look like capability failures. On ScienceWorld most failures were
  the 900 s wall (exp 118). Check `sec` against the limit before blaming the reasoning.
- Truncation lines name their component: `[aux-llm]` is the auxiliary model, not the main model's
  PHILONT_LLM_MAX_TOKENS (rehearsal 2026-12-01, rejected by the review gate).
- `[llm] call timeout: 439600ms (formula: ... 4096 tokens ...)` is a CONFIG line printed at the start of every task, not
  a timeout event. Across 585 root tasks (exp 137 arm A) no main-model call timed out and no main-model output was
  truncated; every truncation line is `[aux-llm]`. (The 4096 is the timeout code's default when PHILONT_LLM_MAX_TOKENS
  is unset, while the adapter's default is 16000: a default mismatch, not evidence of cut-off generations. Dry-run
  proposal c-12020326 was rejected by the review gate on this.)
