/**
 * Prose lessons (reflection-written routing rules and playbooks) in the prompt: on or shadow (2026-12-01).
 *
 * Evidence for shadow by default (docs/design/self_evolution_audit_1201.md):
 *   - production: 1710 routing rules, 1708 retired, 0 validated; playbooks reached 96% of turns
 *     (1471/1531) with 0 contradictions and no measurable effect;
 *   - exp 118 component holdout (ConvStream, judged first-pass): shown vs withheld playbooks and skills
 *     differ by less than the noise band; exp 113: prose memory never beat a plain agent and hurt a 7B one.
 * In shadow the selection still runs and is counted (`routing.shadow.turns`, `playbook.shadow.turns`), so
 * switching back to `on` is an experiment with a before-period, not a guess. Owner corrections (negative
 * skills) and executable artifacts (mechanical-fix lines, recipes, cases) are NOT prose lessons and are
 * unaffected.
 *
 * PHILONT_PROSE_LESSONS = shadow (default) | on.
 */
export type ProseLessonsMode = 'on' | 'shadow';

export function proseLessonsMode(): ProseLessonsMode {
  const v = (process.env.PHILONT_PROSE_LESSONS ?? '').trim().toLowerCase();
  return v === 'on' || v === '1' || v === 'true' ? 'on' : 'shadow';
}
