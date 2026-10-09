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
/** Showings after which an artifact with NO signal at all (never shown in a judged turn) is still unproven. */
export const SHADOW_AFTER_OFFERS_NO_SIGNAL = 20;

export function admissionMode(): AdmissionMode {
  const v = (process.env.PHILONT_LEARNING_ADMISSION ?? '').trim().toLowerCase();
  if (v === 'gate' || v === 'on' || v === '1' || v === 'true') return 'gate';
  if (v === 'off' || v === '0' || v === 'false') return 'off';
  return 'observe';
}

type Evidence = Pick<Skill, 'offeredCount' | 'successCount' | 'failureCount' | 'truthPass' | 'truthFail' | 'maturity'>;

/**
 * Unproven = shown ≥ SHADOW_AFTER_OFFERS times, never credited by any positive signal (no linked success,
 * no true positive), and either a true negative / linked failure exists or it has been shown
 * ≥ SHADOW_AFTER_OFFERS_NO_SIGNAL times with no signal at all. Curated tiers (confirmed / stable) are never
 * unproven: they were promoted by linked outcomes, which is stronger evidence than a shown-turn verdict.
 */
export function isUnproven(s: Evidence): boolean {
  if (s.maturity === 'confirmed' || s.maturity === 'stable') return false;
  if ((s.successCount ?? 0) > 0 || (s.truthPass ?? 0) > 0) return false;
  const offered = s.offeredCount ?? 0;
  if (offered < SHADOW_AFTER_OFFERS) return false;
  const negative = (s.truthFail ?? 0) > 0 || (s.failureCount ?? 0) > 0;
  return negative || offered >= SHADOW_AFTER_OFFERS_NO_SIGNAL;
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
