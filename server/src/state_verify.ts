/**
 * Pre-completion state verification (2026-12-01).
 *
 * The acceptance loop is the one mechanism that measured as a stable gain (+12–22 on LAB/AppWorld), but
 * every one of those runs borrowed the benchmark's own checker as the verdict, and production has no
 * checker. artifact_readback closed the gap for local files only; most of what an agent changes lives
 * elsewhere (an app's records behind an API, a remote service, a database reached through shell).
 *
 * The external reference that needs no oracle: an AppWorld leaderboard entry for the same model family
 * (deepseek-v4.1-flash, "pre-completion verification", StonyBrookNLP/appworld-leaderboard PR #32) has
 * the same model re-read fresh application records before it reports, and continue working on a
 * discrepancy — Test-Challenge SGC 64.8 against 48.9 for a plain ReAct entry (PR #29). Re-implemented
 * here from that description; no code was taken.
 *
 * Shape: once per turn, when the turn changed external state and is about to give its final reply, the
 * reply is held and the model is asked to re-read the state with read-only calls, compare it with the
 * request item by item, fix what is off, and only then report what it verified. It never fires on a turn
 * that only read, computed, or wrote its own bookkeeping.
 */
import type { InTurnToolRecord } from './in_turn_reflection.js';

/** Execute-class tools that compute and leave nothing behind outside the call. */
export const PURE_COMPUTE_TOOLS: ReadonlySet<string> = new Set(['pariGp', 'z3Verify', 'leanCheck', 'magnitude']);

/** Write-class tools whose writes are the agent's own notes, not the world the owner asked about. */
export const SELF_BOOKKEEPING_TOOLS: ReadonlySet<string> = new Set(['memory']);

/** PHILONT_STATE_VERIFY — default ON; `0|off|false|no` disables. */
export function stateVerifyEnabled(): boolean {
  const v = (process.env.PHILONT_STATE_VERIFY ?? '').trim().toLowerCase();
  return !['0', 'off', 'false', 'no'].includes(v);
}

export type ToolClassifier = (
  name: string,
  input: Record<string, unknown>,
) => { capability: string; domain: string } | null | undefined;

/** Successful calls this turn that changed state outside the agent (write/execute, not self, not pure compute). */
export function externalEffectCalls(
  records: ReadonlyArray<InTurnToolRecord>,
  classify: ToolClassifier,
): InTurnToolRecord[] {
  return records.filter((r) => {
    if (!r.success) return false;
    if (PURE_COMPUTE_TOOLS.has(r.toolName) || SELF_BOOKKEEPING_TOOLS.has(r.toolName)) return false;
    let cls: ReturnType<ToolClassifier>;
    try {
      cls = classify(r.toolName, r.toolInput ?? {});
    } catch {
      return false;
    }
    if (!cls) return false;
    return (cls.capability === 'write' || cls.capability === 'execute') && cls.domain !== 'self';
  });
}

export interface StateVerifyDecisionInput {
  records: ReadonlyArray<InTurnToolRecord>;
  classify: ToolClassifier;
  replyText: string;
  /** The owner asked how things stand; execute/write is refused on such turns, so there is nothing to verify. */
  statusQuestionTurn?: boolean;
}

/** Whether to hold the final reply for one verification pass. Pure. */
export function shouldVerifyState(input: StateVerifyDecisionInput): boolean {
  if (input.statusQuestionTurn) return false;
  if (!input.replyText || !input.replyText.trim()) return false; // the empty-conclusion gate owns that case
  return externalEffectCalls(input.records, input.classify).length > 0;
}

/** "shell ×3, http ×1" — what changed state this turn, for the directive and the log line. */
export function summarizeEffects(effects: ReadonlyArray<InTurnToolRecord>): string {
  const counts = new Map<string, number>();
  for (const e of effects) counts.set(e.toolName, (counts.get(e.toolName) ?? 0) + 1);
  return [...counts.entries()].map(([n, c]) => `${n} ×${c}`).join(', ');
}

export function renderStateVerifyDirective(effects: ReadonlyArray<InTurnToolRecord>): string {
  return [
    `[state-verify] Hold the reply. This turn changed state outside this conversation (${summarizeEffects(effects)}). ` +
      'Before reporting, check the outcome against the world, not against your memory of what you ran:',
    '1. Re-read the current state with READ-ONLY calls — list / show / get / status queries, GET requests, ' +
      'reading back the records or files you changed. Do not repeat a write in order to "check" it.',
    '2. Compare it with the request, item by item: every requested change is present, nothing else was changed, ' +
      'and the values are exactly right (names, amounts, dates, counts; paginated lists read to the end). ' +
      'If the request asked for an answer, recompute it from what you just read.',
    '3. If anything is missing or wrong, fix it now and read it back once more. If you had already marked the ' +
      'task complete or submitted an answer and it was wrong, submit the corrected one.',
    '4. Then give the final reply and say briefly what you verified. If the state cannot be read back, say that ' +
      'plainly instead of calling the task done.',
  ].join('\n');
}
