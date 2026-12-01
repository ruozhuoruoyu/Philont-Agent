/**
 * Artifact leakage check (2026-10-09) — the "leakage critic" of RRSI (Regularized RSI of agent harnesses,
 * arXiv 2609.24972) applied to philont's learned artifacts (skills, playbooks, conventions).
 *
 * RRSI rejects a harness edit before evaluation when its diff "explicitly encode[s] task names, entity
 * names, task-specific values, answers". The failure it prevents is benchmark-specific fitting: an edit
 * that scores on the tasks it was learned from and cannot fire anywhere else. philont's reflector
 * distils skills from the session it just saw, so the same risk exists at every learn-time write; the
 * philosophers measurements saw its harness-side cousin (an acceptance signal that carried the expected
 * answer) inflate a method arm by half.
 *
 * Deterministic, no model: the task-specific literals of the source texts (paths, URLs, emails, long
 * numbers, quoted strings, id-like tokens) are extracted; an artifact that repeats any of them leaks.
 * Tokens that appear in `allow` (e.g. the failing acceptance clause a convention is distilled from — the
 * convention IS the literal) are not counted. Generic words are never flagged: a skill may say
 * "paginate until an empty page" but not "page through playlist 47 for erikabail@gmail.com".
 */

const RE_PATH = /(?:^|[\s"'`(])((?:~|\.{1,2})?\/[\w.\-]+(?:\/[\w.\-]+)+)/g;
const RE_URL = /https?:\/\/[^\s"'`)]+/g;
const RE_EMAIL = /[\w.+-]+@[\w-]+\.[\w.-]+/g;
const RE_LONGNUM = /(?<![\w.])\d[\d,]{2,}(?:\.\d+)?(?![\w])/g;
const RE_QUOTED = /["“'‘「『]([^"”'’」』\n]{3,60})["”'’」』]/g;
const RE_IDLIKE = /\b(?=[a-z0-9_-]{6,}\b)(?=[a-z0-9_-]*\d)(?=[a-z0-9_-]*[a-z])[a-z0-9_-]+\b/gi;

export interface LeakageResult {
  leaky: boolean;
  /** The task-specific literals the artifact repeats. */
  hits: string[];
}

/** Literals that identify THIS task rather than the environment's conventions. */
export function extractTaskSpecifics(texts: readonly string[]): Set<string> {
  const out = new Set<string>();
  for (const t of texts) {
    if (!t) continue;
    for (const m of t.matchAll(RE_PATH)) out.add(m[1]);
    for (const m of t.matchAll(RE_URL)) out.add(m[0].replace(/[.,;:]+$/, ''));
    for (const m of t.matchAll(RE_EMAIL)) out.add(m[0]);
    for (const m of t.matchAll(RE_LONGNUM)) out.add(m[0]);
    for (const m of t.matchAll(RE_QUOTED)) out.add(m[1].trim());
    for (const m of t.matchAll(RE_IDLIKE)) {
      const tok = m[0];
      // id-like: letters and digits mixed, not a plain word with a trailing version (v2, gpt4 are fine)
      if (/^v?\d+$/i.test(tok) || /^[a-z]+\d{1,2}$/i.test(tok)) continue;
      out.add(tok);
    }
  }
  return out;
}

/** Does `artifact` repeat any task-specific literal of its source texts (minus `allow`)? */
export function checkLeakage(artifact: string, sourceTexts: readonly string[], allow: Iterable<string> = []): LeakageResult {
  const specifics = extractTaskSpecifics(sourceTexts);
  const allowed = new Set<string>();
  for (const a of allow) for (const s of extractTaskSpecifics([a])) allowed.add(s.toLowerCase());
  const art = (artifact ?? '').toLowerCase();
  const hits: string[] = [];
  for (const s of specifics) {
    const k = s.toLowerCase();
    if (k.length < 3 || allowed.has(k)) continue;
    if (art.includes(k)) hits.push(s);
  }
  return { leaky: hits.length > 0, hits: hits.slice(0, 8) };
}

export function leakageCheckEnabled(): boolean {
  const v = (process.env.PHILONT_LEARN_LEAKAGE_CHECK ?? '').trim().toLowerCase();
  return !(v === '0' || v === 'off' || v === 'false');
}
