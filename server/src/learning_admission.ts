/**
 * Learning admission (2026-10-09) — RRSI's selection side (Regularized Recursive Self-Improvement of agent
 * harnesses, arXiv 2609.24972) applied to philont's learned artifacts, using the true signals the
 * conversation now has (owner verdicts, artifact read-back, headless acceptance checks).
 *
 * What RRSI showed: an unregularized self-improvement loop keeps every edit that raised the training score;
 * those edits were benchmark-specific, noise-chasing or just complexity, and transferred worse (OOD 40.3 vs
 * 43.6) at higher cost (3.80M vs 2.42M tokens). What the philosophers measurements showed for philont:
 * its learned content (skills, playbooks, cases) moved no benchmark score on either model, and one form
 * (trajectory replay) overrode the in-episode checks that did (ConvStream t1/t2 100% → 0%). Both say the
 * same thing: a learned artifact has to earn its place in the prompt.
 *
 * The rule here is deliberately small. An artifact that has been SHOWN many times and never once sat in a
 * turn with a true positive signal — and has at least one true negative — is unproven: in `gate` mode it is
 * not injected, except through one exploration slot that rotates the unproven pool so it can still earn
 * evidence (RRSI's reserved exploratory proposal). Nothing is deleted; the maturity ladder and the existing
 * disuse / decay retirements keep their roles. `observe` (default) only counts what `gate` would have hidden.
 *
 *   PHILONT_LEARNING_ADMISSION = off | observe (default) | gate
 */
import type { Skill } from '@agent/memory';

export type AdmissionMode = 'off' | 'observe' | 'gate';

/** Showings before an artifact without a true positive is considered unproven. */
export const SHADOW_AFTER_OFFERS = 8;
/**
 * Kept for the record, no longer used (exp 118, 2026-10-10): the first version also called an artifact unproven
 * after this many showings with NO signal at all. On ConvStream without an acceptance signal that hid 376 skill
 * offers in 100 turns and dropped stock philont from 98/84 to 91/65 (t1/t2 100% → 50/43%) — absence of
 * evidence was read as evidence of absence. RRSI's floor only moves on measured evidence; so does this one now:
 * where no true signal exists the gate is inert.
 */
export const SHADOW_AFTER_OFFERS_NO_SIGNAL = Infinity;

export function admissionMode(): AdmissionMode {
  const v = (process.env.PHILONT_LEARNING_ADMISSION ?? '').trim().toLowerCase();
  if (v === 'gate' || v === 'on' || v === '1' || v === 'true') return 'gate';
  if (v === 'off' || v === '0' || v === 'false') return 'off';
  return 'observe';
}

type Evidence = Pick<Skill, 'offeredCount' | 'successCount' | 'failureCount' | 'truthPass' | 'truthFail' | 'maturity'>;

/**
 * Unproven = shown ≥ SHADOW_AFTER_OFFERS times, never credited by any positive signal (no linked success,
 * no true positive), AND at least one true negative / linked failure exists. No negative, no verdict: an
 * artifact that has only ever been shown in turns nobody judged is not unproven, it is unmeasured (exp 118).
 * Curated tiers (confirmed / stable) are never unproven: they were promoted by linked outcomes, which is
 * stronger evidence than a shown-turn verdict.
 */
export function isUnproven(s: Evidence): boolean {
  if (s.maturity === 'confirmed' || s.maturity === 'stable') return false;
  if ((s.successCount ?? 0) > 0 || (s.truthPass ?? 0) > 0) return false;
  const offered = s.offeredCount ?? 0;
  if (offered < SHADOW_AFTER_OFFERS) return false;
  return (s.truthFail ?? 0) > 0 || (s.failureCount ?? 0) > 0;
}

export interface AdmissionSplit<T> {
  shown: T[];
  hidden: T[];
  /** The unproven artifact given this turn's exploration slot (already included in `shown`), if any. */
  explored: T | null;
}

/**
 * Apply the admission rule to an ordered candidate list. `exploreTick` selects which unproven artifact gets
 * the exploration slot (round-robin over the hidden list); pass a per-turn counter. In `observe`/`off`
 * everything is shown, but `hidden` still reports what `gate` would have removed, so the mode can be
 * measured before it is switched on.
 */
export function applyAdmission<T extends Evidence>(items: readonly T[], mode: AdmissionMode, exploreTick = 0): AdmissionSplit<T> {
  const unproven = items.filter((s) => isUnproven(s));
  if (mode !== 'gate' || unproven.length === 0) return { shown: [...items], hidden: unproven, explored: null };
  const explored = unproven[Math.abs(exploreTick) % unproven.length];
  const hiddenSet = new Set(unproven.filter((s) => s !== explored));
  return { shown: items.filter((s) => !hiddenSet.has(s)), hidden: [...hiddenSet], explored };
}

/**
 * Component-level gate (RRSI's pruning of a *component* with no recent gain), 2026-10-09. The artifact rule
 * above cannot reach a mechanism that injects fresh content every turn — trajectory replay drove ConvStream
 * t1/t2 from 100% to 0% (philont §3m) and no single case would ever collect eight showings. So each
 * injecting component (skill index, playbooks, case replay) also carries two pass/fail tallies from the
 * same true signals: turns in which it was shown and turns in which it was not. The stream itself supplies
 * the counterfactual (a component is shown only when something matched). Once both sides have
 * COMPONENT_MIN_TURNS judged turns and the shown side's pass rate trails the unshown side's by more than
 * COMPONENT_MARGIN, the component is shadowed: in `gate` mode it renders only every COMPONENT_EXPLORE_EVERY
 * turns, so it can still earn its way back.
 */
export const LEARNING_COMPONENTS = ['skills', 'playbooks', 'replay'] as const;
export type LearningComponent = (typeof LEARNING_COMPONENTS)[number];
export const COMPONENT_MIN_TURNS = 20;
export const COMPONENT_MARGIN = 0.10;
export const COMPONENT_EXPLORE_EVERY = 4;

export interface ComponentTally {
  shownPass: number;
  shownFail: number;
  unshownPass: number;
  unshownFail: number;
}

export function componentVerdict(t: ComponentTally): 'ok' | 'shadow' | 'insufficient' {
  const shownN = t.shownPass + t.shownFail;
  const unshownN = t.unshownPass + t.unshownFail;
  if (shownN < COMPONENT_MIN_TURNS || unshownN < COMPONENT_MIN_TURNS) return 'insufficient';
  const shownRate = t.shownPass / shownN;
  const unshownRate = t.unshownPass / unshownN;
  return shownRate < unshownRate - COMPONENT_MARGIN ? 'shadow' : 'ok';
}

/** In gate mode, withhold a component every Nth turn while its unshown side is starved, to build the counterfactual. */
export const COMPONENT_HOLDOUT_EVERY = 5;

/**
 * Should a component render this turn?
 *  - shadowed: only on the exploration cadence (every COMPONENT_EXPLORE_EVERY turns), so it can earn its way back;
 *  - insufficient because the UNSHOWN side is starved while the shown side already has enough judged turns:
 *    withhold every COMPONENT_HOLDOUT_EVERY-th turn (gate mode only). Exp 118 found that a component that
 *    matches almost every task (case replay on ConvStream: 55 shown turns, 1 unshown) never acquires a
 *    counterfactual on its own; RRSI reserves a slot for exploration for the same reason. The holdout is
 *    the controlled ablation the stream does not provide, bounded at one turn in five.
 */
export function componentRendersThisTurn(
  verdict: 'ok' | 'shadow' | 'insufficient',
  mode: AdmissionMode,
  tick: number,
  tally?: ComponentTally,
): boolean {
  if (mode !== 'gate') return true;
  if (verdict === 'shadow') return Math.abs(tick) % COMPONENT_EXPLORE_EVERY === 0;
  if (verdict === 'insufficient' && tally) {
    const shownN = tally.shownPass + tally.shownFail;
    const unshownN = tally.unshownPass + tally.unshownFail;
    if (shownN >= COMPONENT_MIN_TURNS && unshownN < COMPONENT_MIN_TURNS) return Math.abs(tick) % COMPONENT_HOLDOUT_EVERY !== 0;
  }
  return true;
}

export function componentMetricKey(c: LearningComponent, shown: boolean, passed: boolean): string {
  return `admission.comp.${c}.${shown ? 'shown' : 'unshown'}.${passed ? 'pass' : 'fail'}`;
}
