/**
 * PHILONT_LLM_MAX_TOKENS is parsed in one place.
 *
 * Until 2026-12-02 the adapter (max_tokens sent: default 16000, cap 65536) and the per-call timeout in
 * chat-handler (default 4096, cap 32768) parsed it separately. With the env unset the timeout was sized for
 * 4096 tokens while 16000 were allowed; a value above 32768 fell back to 4096 in the timeout only. Found
 * when the RSI proposer read the `[llm] call timeout: ... 4096 tokens` line as evidence of truncation.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { configuredMaxOutputTokens, DEFAULT_MAX_OUTPUT_TOKENS } from '../src/providers/base.js';

test('unset, valid, out-of-range and junk values', () => {
  assert.equal(DEFAULT_MAX_OUTPUT_TOKENS, 16000);
  assert.equal(configuredMaxOutputTokens({}), 16000);
  assert.equal(configuredMaxOutputTokens({ PHILONT_LLM_MAX_TOKENS: '32000' }), 32000);
  assert.equal(configuredMaxOutputTokens({ PHILONT_LLM_MAX_TOKENS: '65536' }), 65536); // above the old timeout cap
  assert.equal(configuredMaxOutputTokens({ PHILONT_LLM_MAX_TOKENS: '100' }), 16000);
  assert.equal(configuredMaxOutputTokens({ PHILONT_LLM_MAX_TOKENS: 'lots' }), 16000);
});

test('no other source file parses the env on its own', () => {
  for (const f of ['../src/llm-adapter.ts', '../src/chat-handler.ts']) {
    const src = readFileSync(new URL(f, import.meta.url), 'utf8');
    assert.doesNotMatch(src, /process\.env\.PHILONT_LLM_MAX_TOKENS/, f);
    assert.match(src, /configuredMaxOutputTokens\(\)/, f);
  }
});
