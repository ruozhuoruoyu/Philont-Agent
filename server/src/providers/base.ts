/**
 * ProviderProfile layer.
 *
 * 2026-06-07: a declarative per-provider abstraction (modeled on hermes's
 * providers/base.py). Each model family's reasoning/thinking wire-shape and
 * quirks live in one place instead of being smeared across the adapters as
 * ad-hoc `if (model.startsWith('deepseek'))` branches.
 *
 * Design split: a profile contributes request fields keyed by **wire format**
 * (Anthropic-protocol vs OpenAI-compat), because the same model is reachable
 * through both (e.g. DeepSeek's gateway speaks the Anthropic protocol, while
 * its native endpoint speaks OpenAI-compat). The adapter merges only the slice
 * that matches its own wire format. See `ReasoningWire` below.
 */

import type { ReasoningConfig } from '@agent/tools';
export type { ReasoningConfig };

/** Fields a profile contributes to a request, split by wire format. */
export interface ReasoningWire {
  /** Merge into Anthropic SDK messages.create() params (thinking, output_config, …). */
  anthropicParams?: Record<string, unknown>;
  /** Merge into OpenAI-compat request body top-level (reasoning_effort, …). */
  openaiTopLevel?: Record<string, unknown>;
  /** Merge into OpenAI-compat request body.extra_body (thinking, …). */
  openaiExtraBody?: Record<string, unknown>;
}

export interface ProviderProfile {
  readonly name: string;
  /** True if `model` supports a thinking/reasoning mode. */
  supportsThinking(model: string): boolean;
  /**
   * Translate desired reasoning into wire fields. MUST set the thinking field
   * explicitly when `supportsThinking` (the reasoning_content echo-400 fix:
   * DeepSeek V4 defaults thinking ON and then demands `reasoning_content` be
   * echoed every turn; pinning the field dodges that trap).
   */
  buildReasoningWire(model: string, reasoning: ReasoningConfig | undefined): ReasoningWire;
  /** Effective max_tokens given reasoning. `base` = the configured PHILONT_LLM_MAX_TOKENS. */
  resolveMaxTokens(model: string, reasoning: ReasoningConfig | undefined, base: number): number;
  /**
   * True if `model` has a graded effort knob (DeepSeek output_config.effort / reasoning_effort). A
   * profile without one (GLM: a plain on/off toggle) tells the adapter's thinking-only retry to skip
   * the effort ladder and go straight to thinking off — "one notch less" is not a thing it can send.
   */
  supportsEffort(model: string): boolean;
}

/**
 * Default no-op profile. Concrete profiles extend this and override only the
 * hooks they need. Out of the box: no thinking, empty wire, max_tokens = base.
 */
export class BaseProfile implements ProviderProfile {
  constructor(public readonly name: string = 'base') {}

  supportsThinking(_model: string): boolean {
    return false;
  }

  buildReasoningWire(_model: string, _reasoning: ReasoningConfig | undefined): ReasoningWire {
    return {};
  }

  resolveMaxTokens(_model: string, _reasoning: ReasoningConfig | undefined, base: number): number {
    return base;
  }

  supportsEffort(model: string): boolean {
    return this.supportsThinking(model);
  }
}

// ── Shared helpers for concrete profiles ────────────────────────────────────

/**
 * Effort mapping common to the DeepSeek-style wire shapes:
 *   'max' | 'xhigh' → 'max'; 'low' | 'medium' | 'high' → passthrough;
 *   undefined / unknown → undefined (omit → let the server apply its default).
 */
export function mapEffort(effort: ReasoningConfig['effort'] | string | undefined): string | undefined {
  const e = (effort || '').toString().trim().toLowerCase();
  if (e === 'max' || e === 'xhigh') return 'max';
  if (e === 'low' || e === 'medium' || e === 'high') return e;
  return undefined;
}

/** Read a positive-integer env var with a fallback. */
export function envInt(name: string, fallback: number): number {
  const raw = process.env[name];
  if (!raw) return fallback;
  const n = parseInt(raw, 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

/**
 * The model id without any gateway/vendor routing prefix, lowercased: `deepseek/deepseek-v4.1-flash`,
 * `neolink/deepseek-v4.1-flash` → `deepseek-v4.1-flash`. Profile matchers must see the bare id: prod
 * 2026-11-25, the neolink gateway named the model `deepseek/deepseek-v4.1-flash`, deepseekSupportsThinking
 * answered false, the wire carried NO thinking field, DeepSeek defaulted thinking ON — and the
 * synthetic-turn guard's "disable thinking for this call" compiled to nothing, so every force-continue /
 * auth-resume turn died with the content[].thinking echo 400.
 */
/** Default main-model output ceiling when PHILONT_LLM_MAX_TOKENS is unset (thinking tokens count against it). */
export const DEFAULT_MAX_OUTPUT_TOKENS = 16000;
const MAX_OUTPUT_TOKENS_RANGE = [256, 65536] as const;

/**
 * The configured main-model output ceiling: PHILONT_LLM_MAX_TOKENS, else DEFAULT_MAX_OUTPUT_TOKENS.
 *
 * The ONE place this env is parsed. The adapter (what max_tokens is sent) and chat-handler's per-call
 * timeout (how long a generation of that size may take) used to parse it separately with different
 * defaults (16000 vs 4096) and different upper bounds (65536 vs 32768): with the env unset the timeout
 * was sized for a quarter of the ceiling actually sent, and a value above 32768 silently fell back to
 * 4096 in the timeout only.
 */
export function configuredMaxOutputTokens(env: NodeJS.ProcessEnv = process.env): number {
  const raw = env.PHILONT_LLM_MAX_TOKENS;
  if (!raw) return DEFAULT_MAX_OUTPUT_TOKENS;
  const n = parseInt(raw, 10);
  if (Number.isFinite(n) && n >= MAX_OUTPUT_TOKENS_RANGE[0] && n <= MAX_OUTPUT_TOKENS_RANGE[1]) return n;
  return DEFAULT_MAX_OUTPUT_TOKENS;
}

export function bareModelId(model: string): string {
  const m = (model || '').trim().toLowerCase();
  const i = m.lastIndexOf('/');
  return i >= 0 ? m.slice(i + 1) : m;
}
