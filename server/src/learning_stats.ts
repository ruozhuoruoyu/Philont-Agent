/**
 * Learning instrumentation report (2026-06-22).
 *
 * Aggregates the persisted metric counters (memory.metrics) PLUS state derivable from existing tables
 * (routing_rules confidence, skills maturity, memory_actions tool calls) into one human-readable block,
 * so after a few days we can decide — from data, not intuition — whether the self-learning machinery
 * actually reaches the agent and matures, or is over-built and should be simplified.
 *
 * Pure reader: no writes, no LLM. Safe to call anytime; every section is independently try/caught.
 */
import { extractFailureSignature, isMechanismRejectionSignature } from '@agent/memory';
import { summarizeBench } from './replay_bench.js';
import type { MemoryHandle } from '@agent/memory';

function pct(n: number, d: number): string {
  if (!d) return 'n/a';
  return `${((100 * n) / d).toFixed(0)}%`;
}

function countBy<T>(items: T[], key: (t: T) => string): Record<string, number> {
  const out: Record<string, number> = {};
  for (const it of items) out[key(it)] = (out[key(it)] ?? 0) + 1;
  return out;
}

export function renderLearningStats(memory: MemoryHandle, windowDays = 7): string {
  const lines: string[] = [];
  // The counters are LIFETIME totals (metrics.snapshot() is not windowed); only the action-log section
  // below is cut to the window. The header used to say "window 7d" over a list that ran back to July,
  // and lifetime numbers were read as a week's (2026-12-01 audit).
  lines.push(`=== Learning instrumentation (counters: lifetime; action log: last ${windowDays}d) ===`);

  // 1) Raw counters
  try {
    const snap = memory.metrics.snapshot();
    const get = (k: string) => snap.find((r) => r.key === k)?.count ?? 0;
    const turns = get('turn.total');

    lines.push('-- counters --');
    for (const r of snap) lines.push(`  ${r.key} = ${r.count}`);

    // 2) Derived ratios — the actual "does learning reach the agent / help?" signals
    lines.push('-- signals --');
    lines.push(
      `  routing rule injected in ${get('routing.inject.turns')}/${turns} turns (${pct(get('routing.inject.turns'), turns)}); ` +
        `rules shown total=${get('routing.inject.rules')}`,
    );
    // `frontier_shadow` compares the NAIVE frontier order (depth/creation) with the value-scored UCB
    // pick. "disagree" means the scorer overrode the naive order — the scorer doing its job — not that
    // the model and the tree disagree about anything. Read raw, 144:7 looks like a defect; it was read
    // that way twice in one week. Say what it means where it is shown.
    const fsAgree = get('deep_explore.frontier_shadow.agree');
    const fsDisagree = get('deep_explore.frontier_shadow.disagree');
    if (fsAgree + fsDisagree > 0) {
      lines.push(
        `  value-guided frontier overrode the naive order in ${fsDisagree} of ${fsAgree + fsDisagree} scored rounds ` +
          `(${pct(fsDisagree, fsAgree + fsDisagree)}) — that is the scorer working, not a disagreement about the tree`,
      );
    }
    const ro = get('routing.outcome.success') + get('routing.outcome.failure');
    lines.push(
      `  routing outcomes recorded: success=${get('routing.outcome.success')} failure=${get('routing.outcome.failure')} (success ${pct(get('routing.outcome.success'), ro)}); ` +
        `contradicted (injected, its failure signature recurred anyway)=${get('routing.outcome.contradicted')} — the first rule-specific negative edge`,
    );
    lines.push(
      `  in-turn reminders fired=${get('inturn.fire')} (mechanical=${get('inturn.mechanical')} format=${get('inturn.format')}) — the cheap path that actually reaches the agent same-turn`,
    );
    // Format-class failures (2026-09-20): calls that never reached a tool. `format_reject` is every
    // pre-authorization rejection (echoed back with an escalating template), `unknown_tool` every call
    // to a name that does not exist (now recorded; before this it was invisible to every detector).
    // `inspection_streak` is the read-only-looking nudge. All three are activity, not effect — they say
    // how often the model writes a call wrong, which is the number the escalation ladder should lower.
    lines.push(
      `  format failures: input rejected=${get('inturn.format_reject')} unknown tool=${get('inturn.unknown_tool')}; ` +
        `inspection-only streak nudges=${get('inturn.inspection_streak')}; ` +
        `status-question gate refused execute/write calls=${get('status_gate.blocked')}`,
    );
    lines.push(
      `  turn-close reflection: fired=${get('reflect.fire')} skipped_cooldown=${get('reflect.skip_cooldown')} → produced routing_rule=${get('reflect.routing_rule')} playbook=${get('reflect.playbook')} new_skill=${get('reflect.new_skill')} skill_refine=${get('reflect.skill_refine')}; ` +
        `positive learnings withheld (turn not judge-verified)=${get('reflect.withheld_unverified')} — creation may not outrun measurement`,
    );
    // Pre-call failure predictor (2026-10-03, shadow). `hi` = calls scored P(fail) ≥ 0.5 before dispatch.
    // The number to watch is the failure rate inside `hi` against the rate inside `lo`: offline, on this
    // product's ledger, the predictor reached AUROC 89.8 — if the shadow split does not separate, do not
    // wire anything to it (see server/src/failure_predictor.ts).
    const hiF = get('predictor.shadow.hi.fail');
    const hiOk = get('predictor.shadow.hi.ok');
    const loF = get('predictor.shadow.lo.fail');
    const loOk = get('predictor.shadow.lo.ok');
    if (hiF + hiOk + loF + loOk > 0) {
      lines.push(
        `  failure predictor (shadow): scored=${hiF + hiOk + loF + loOk}; P(fail)≥0.5 → ${hiF}/${hiF + hiOk} failed (${pct(hiF, hiF + hiOk)}); ` +
          `P(fail)<0.5 → ${loF}/${loF + loOk} failed (${pct(loF, loF + loOk)}) — separation is the calibration check`,
      );
    }
    // Judge-verified cases (2026-10-04): the structured run record. `recorded` counts what the judge established;
    // `inject.turns` counts turns in which a similar earlier case reached the prompt (PHILONT_CASE_RECALL).
    lines.push(
      `  cases: recorded success=${get('case.recorded.success')} failure=${get('case.recorded.failure')}; injected in ${get('case.inject.turns')} turns`,
    );
    // Learn-time gates (2026-10-04, docs/design/rsi_survey_2026.md §3): keep-best judges a repaired recipe
    // against the version it replaced; the safety scan quarantines self-authored skill text.
    const kbRevertShadow = get('skill.keep_best.revert.shadow');
    const kbRevertApplied = get('skill.keep_best.revert.applied');
    const kbKeep = get('skill.keep_best.keep.shadow') + get('skill.keep_best.keep.on');
    const quarantined = get('skill.quarantine.create') + get('skill.quarantine.revise');
    if (kbRevertShadow + kbRevertApplied + kbKeep + quarantined > 0) {
      lines.push(
        `  learn-time gates: keep-best keep=${kbKeep} revert=${kbRevertApplied} (shadow-only reverts=${kbRevertShadow}) · ` +
          `safety scan quarantined=${quarantined} (create=${get('skill.quarantine.create')} revise-refused=${get('skill.quarantine.revise')})`,
      );
    }
    lines.push(
      `  idle skill extraction: ran=${get('idle_reflect.ran')} suppressed_doomloop=${get('idle_reflect.suppressed')}`,
    );
    lines.push(
      `  auto-injected lessons: playbook turns=${get('playbook.inject.turns')} anti-pattern turns=${get('antipattern.inject.turns')}; ` +
        `playbooks contradicted (shown, failure recurred anyway)=${get('playbook.contradicted')} → deprecated=${get('playbook.deprecated')}; ` +
        `retired for disuse=${get('playbook.retired_stale')} — the two negative edges a lesson never had before 2026-09-20`,
    );
    // THE ONLY LINES HERE THAT ARE EFFECT AND NOT ACTIVITY.
    //
    // Everything above counts what the learning layer PRODUCED — rules written, reminders fired,
    // lessons injected. None of it can distinguish a system that learns from one that writes notes,
    // which is how "reflect.fire=753 / routing_rule=800" sat next to the same tool failure recurring
    // 38 times in the same week and read like health. These two count what CHANGED instead.
    const recurNew = get('learning.recurrence_after_rule.cross_turn');
    const recurSame = get('learning.recurrence_after_rule.intra_turn');
    lines.push(
      `  recurrence AFTER a rule was known: ${recurNew + recurSame} ` +
        `(new turn=${recurNew} — the rule did not stick; same turn=${recurSame} — the error text was ignored)`,
    );
    const applied = get('learning.repair.applied');
    const verified = get('learning.repair.verified');
    const noEffect = get('learning.repair.no_effect');
    const differentFailure = get('learning.repair.different_failure');
    const inconclusive = get('learning.repair.inconclusive');
    lines.push(
      `  mechanism-applied repairs: applied=${applied} verified=${verified} no_effect=${noEffect} ` +
        `different_failure=${differentFailure} inconclusive=${inconclusive} ` +
        `(verified ${pct(verified, applied)}) — ` +
        `a rule whose verified count never moves is a note, not a behaviour change`,
    );
    const replayed = get('learning.replay.verified') + get('learning.replay.no_effect')
      + get('learning.replay.different_failure') + get('learning.replay.inconclusive');
    const replayDeclined = get('learning.replay.not-attempted');
    if (replayed > 0 || replayDeclined > 0) {
      lines.push(
        `  rules selected for historical replay: selected=${replayed + replayDeclined} attempted=${replayed} ` +
          `(verified=${get('learning.replay.verified')} no_effect=${get('learning.replay.no_effect')} ` +
          `different_failure=${get('learning.replay.different_failure')} ` +
          `inconclusive=${get('learning.replay.inconclusive')} ` +
          `not-attempted=${replayDeclined}) — ` +
          `this is the count that no longer waits for the failure to recur`,
      );
    }
    // The sealed replay bench (2026-09-20): the fixed bank every learned repair line is measured on.
    // `green/red` is the state of the bench under the CURRENT accepted rules — the one number that
    // says whether learning helps that does not move when the ledger window rolls.
    try {
      const b = summarizeBench(memory.facts);
      if (b.active + b.retired > 0 || get('learning.bench.pinned') > 0) {
        lines.push(
          `  replay bench: fixtures active=${b.active} (green=${b.green} red=${b.red} never-run=${b.neverRun}) retired=${b.retired}; ` +
            `runs verified=${get('learning.bench.verified')} no_effect=${get('learning.bench.no_effect')} ` +
            `different_failure=${get('learning.bench.different_failure')} inconclusive=${get('learning.bench.inconclusive')} ` +
            `not-attempted=${get('learning.bench.not-attempted')}; ` +
            `keep-better: promoted=${get('learning.bench.promoted')} dropped(redundant=${get('learning.bench.dropped-redundant')} ` +
            `failed=${get('learning.bench.dropped-failed')}) regressions=${get('learning.bench.regression') + get('learning.bench.regression-demoted')} ` +
            `(demoted=${get('learning.bench.regression-demoted')}); candidates pending=${b.pendingCandidates} ` +
            `learned-as-candidate=${get('mechanical_fix.candidate')} — a line reaches the agent only after it turned a fixture green`,
        );
      }
    } catch { /* report what we have */ }
    // The acceptance loop inside the conversation (2026-10-08): artifact read-back (layer A) and the owner's
    // verdict (layer C). `judge.vs_owner.*` / `honesty.vs_owner.*` are the truth columns those two gates
    // never had: a judge `success` the owner then rejected is a judge false positive.
    const vsOwner = snap.filter((r) => r.key.startsWith('judge.vs_owner.')).map((r) => `${r.key.slice('judge.vs_owner.'.length)}=${r.count}`).join(' ');
    const honestyVsOwner = snap.filter((r) => r.key.startsWith('honesty.vs_owner.')).map((r) => `${r.key.slice('honesty.vs_owner.'.length)}=${r.count}`).join(' ');
    lines.push(
      `  acceptance in conversation: artifact read-back fired=${get('acceptance.readback.fired')} clean=${get('acceptance.readback.clean')} ` +
        `(missing=${get('acceptance.readback.missing')} empty=${get('acceptance.readback.empty')} corrupt=${get('acceptance.readback.corrupt')}); ` +
        `owner verdicts accepted=${get('acceptance.owner.accepted')} rejected=${get('acceptance.owner.rejected')}; ` +
        `judge×owner [${vsOwner || 'none yet'}]; honesty×owner [${honestyVsOwner || 'none yet'}] — a judge success the owner rejected is a judge false positive`,
    );
    const draftsTested = get('learning.draft_validation.verified') + get('learning.draft_validation.no_effect')
      + get('learning.draft_validation.different_failure') + get('learning.draft_validation.inconclusive');
    if (draftsTested > 0 || get('learning.draft_validation.not-attempted') > 0) {
      lines.push(
        `  draft skills exercised on historical verifier failures: ${draftsTested} ` +
          `(verified=${get('learning.draft_validation.verified')} no_effect=${get('learning.draft_validation.no_effect')} ` +
          `different_failure=${get('learning.draft_validation.different_failure')} ` +
          `inconclusive=${get('learning.draft_validation.inconclusive')} ` +
          `not-attempted=${get('learning.draft_validation.not-attempted')})`,
      );
    }
  } catch (e) {
    lines.push(`  [counters error: ${(e as Error)?.message}]`);
  }

  // 3) Routing-rule maturity distribution (derived from the table)
  try {
    const rules = memory.routingRules.listAll();
    const byConf = countBy(rules, (r) => r.confidence);
    lines.push('-- routing_rules (stored) --');
    lines.push(`  total=${rules.length} by confidence: ${JSON.stringify(byConf)}`);
    const validated = byConf['validated'] ?? 0;
    const provisional = byConf['provisional'] ?? 0;
    lines.push(
      `  validated=${validated} (${pct(validated, rules.length)}) · provisional-still=${provisional} · the higher 'provisional/disputed/retired' vs 'validated', the less the machinery is paying off`,
    );
  } catch (e) {
    lines.push(`  [routing_rules error: ${(e as Error)?.message}]`);
  }

  // 4) Skills maturity / kind distribution (derived)
  try {
    const skills = memory.skills.listAll(500);
    lines.push('-- skills (stored) --');
    lines.push(`  total=${skills.length} by maturity: ${JSON.stringify(countBy(skills, (s) => s.maturity))}`);
    lines.push(`  by kind: ${JSON.stringify(countBy(skills, (s) => s.kind ?? 'positive'))}`);
  } catch (e) {
    lines.push(`  [skills error: ${(e as Error)?.message}]`);
  }

  // 5) Tool-call activity + recurring failure signatures from the action log (derived)
  try {
    const cutoff = Date.now() - windowDays * 24 * 60 * 60_000;
    const rows = memory.db
      .prepare(
        `SELECT tool_name AS toolName, result, success FROM memory_actions WHERE timestamp >= ?`,
      )
      .all(cutoff) as Array<{ toolName: string; result: string | null; success: number }>;
    const calls = countBy(rows, (r) => r.toolName);
    lines.push('-- action log (derived) --');
    lines.push(`  search_skills calls=${calls['search_skills'] ?? 0} · use_skill calls=${calls['useSkill'] ?? calls['use_skill'] ?? 0} (does the agent pull learned skills?)`);
    // A mechanism's deliberate stop is not a task failure — groupFailures has excluded these since
    // 2026-06-09 and this reader never did, so on 2026-09-10 the top reported defect in the whole
    // system was `deep_explore:other:rejected_by_in_turn_reflection×120`: a control working. They are
    // still counted, on their own line, because "the model kept calling a tool the mechanism had just
    // disabled, 120 times in a week" is worth knowing — it is just not a wall the agent ran into.
    const allSigs = rows
      .filter((r) => r.success === 0)
      .map((r) => extractFailureSignature(r.toolName, r.result));
    const failSigs = countBy(allSigs.filter((s) => !isMechanismRejectionSignature(s)), (s) => s);
    const rejectionSigs = countBy(allSigs.filter((s) => isMechanismRejectionSignature(s)), (s) => s);
    const topFails = Object.entries(failSigs)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 8);
    lines.push(`  top failure signatures: ${topFails.map(([s, n]) => `${s}×${n}`).join(', ') || '(none)'}`);
    lines.push(`    ^ a compute signature (pariGp:/leanCheck:/z3Verify:) still topping this AFTER the error-visibility fixes = the case where a learning subsystem might earn its keep`);
    const topRejections = Object.entries(rejectionSigs).sort((a, b) => b[1] - a[1]).slice(0, 5);
    lines.push(`  mechanism rejections (NOT failures — a control said stop): ${topRejections.map(([s, n]) => `${s}×${n}`).join(', ') || '(none)'}`);
    lines.push(`    ^ a large count here means the model kept calling a tool a mechanism had already disabled — the block is being read as advice`);
  } catch (e) {
    lines.push(`  [action log error: ${(e as Error)?.message}]`);
  }

  return lines.join('\n');
}

/** Long-term, restart-safe trend rows derived from daily cumulative snapshots. */
export function learningTrend(memory: MemoryHandle, days = 30) {
  const keys = [
    'turn.total', 'routing.outcome.success', 'routing.outcome.failure',
    'learning.recurrence_after_rule.cross_turn', 'learning.recurrence_after_rule.intra_turn',
    'learning.repair.applied', 'learning.repair.verified', 'reflect.fire',
  ];
  const rows = memory.metrics.dailySnapshots(days);
  return rows.map((row) => {
    const c = (key: string) => row.metrics[key] ?? 0;
    const routingTotal = c('routing.outcome.success') + c('routing.outcome.failure');
    const repairApplied = c('learning.repair.applied');
    return {
      day: row.day,
      counters: Object.fromEntries(keys.map((key) => [key, c(key)])),
      effects: {
        routingSuccessRate: routingTotal ? c('routing.outcome.success') / routingTotal : null,
        repairVerifiedRate: repairApplied ? c('learning.repair.verified') / repairApplied : null,
        recurrenceAfterRule: c('learning.recurrence_after_rule.cross_turn') + c('learning.recurrence_after_rule.intra_turn'),
      },
    };
  });
}
