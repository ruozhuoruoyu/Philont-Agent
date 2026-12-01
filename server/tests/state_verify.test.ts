/**
 * Pre-completion state verification (state_verify.ts): which turns hold the reply for one read-back pass.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  externalEffectCalls,
  shouldVerifyState,
  summarizeEffects,
  renderStateVerifyDirective,
  stateVerifyEnabled,
  type ToolClassifier,
} from '../src/state_verify.js';
import { proseLessonsMode } from '../src/prose_lessons.js';

// Mirrors the real declarations: shell/process/pariGp execute/local, writeFile write/local, memory write/local,
// http read unless the method writes, plan tools in the self domain, webSearch read/network.
const classify: ToolClassifier = (name, input) => {
  switch (name) {
    case 'shell':
    case 'process':
    case 'pariGp':
    case 'z3Verify':
      return { capability: 'execute', domain: 'local' };
    case 'writeFile':
    case 'memory':
      return { capability: 'write', domain: 'local' };
    case 'http':
      return { capability: /^(POST|PUT|DELETE|PATCH)$/i.test(String(input.method ?? 'GET')) ? 'write' : 'read', domain: 'network' };
    case 'planAndExecute':
      return { capability: 'execute', domain: 'self' };
    case 'webSearch':
    case 'readFile':
      return { capability: 'read', domain: 'network' };
    default:
      return null;
  }
};
const rec = (toolName: string, success = true, toolInput?: Record<string, unknown>) => ({ toolName, success, toolInput });

test('a turn that changed external state holds its reply once', () => {
  assert.equal(shouldVerifyState({ records: [rec('webSearch'), rec('shell')], classify, replyText: 'Done.' }), true);
  assert.equal(shouldVerifyState({ records: [rec('http', true, { method: 'POST' })], classify, replyText: 'Posted.' }), true);
  assert.equal(shouldVerifyState({ records: [rec('writeFile')], classify, replyText: 'Saved.' }), true);
});

test('reading, pure computation, own bookkeeping and the self domain never trigger it', () => {
  const records = [rec('webSearch'), rec('readFile'), rec('http', true, { method: 'GET' }), rec('pariGp'), rec('z3Verify'), rec('memory'), rec('planAndExecute')];
  assert.equal(shouldVerifyState({ records, classify, replyText: 'Here is the answer.' }), false);
});

test('failed effect calls, an empty reply and a status question do not trigger it', () => {
  assert.equal(shouldVerifyState({ records: [rec('shell', false)], classify, replyText: 'It failed.' }), false);
  assert.equal(shouldVerifyState({ records: [rec('shell')], classify, replyText: '  ' }), false);
  assert.equal(shouldVerifyState({ records: [rec('shell')], classify, replyText: 'Status: …', statusQuestionTurn: true }), false);
});

test('an unknown tool or a throwing classifier is not counted as an effect', () => {
  const throwing: ToolClassifier = () => { throw new Error('boom'); };
  assert.deepEqual(externalEffectCalls([rec('mystery')], classify), []);
  assert.deepEqual(externalEffectCalls([rec('shell')], throwing), []);
});

test('the directive names what changed and asks for read-only checks before reporting', () => {
  const effects = externalEffectCalls([rec('shell'), rec('shell'), rec('http', true, { method: 'PUT' })], classify);
  assert.equal(summarizeEffects(effects), 'shell ×2, http ×1');
  const d = renderStateVerifyDirective(effects);
  assert.match(d, /^\[state-verify\]/);
  assert.match(d, /READ-ONLY/);
  assert.match(d, /item by item/);
  assert.match(d, /cannot be read back/);
});

test('switches: state verification defaults on, prose lessons default to shadow', () => {
  const saved = { sv: process.env.PHILONT_STATE_VERIFY, pl: process.env.PHILONT_PROSE_LESSONS };
  try {
    delete process.env.PHILONT_STATE_VERIFY;
    delete process.env.PHILONT_PROSE_LESSONS;
    assert.equal(stateVerifyEnabled(), true);
    assert.equal(proseLessonsMode(), 'shadow');
    process.env.PHILONT_STATE_VERIFY = '0';
    process.env.PHILONT_PROSE_LESSONS = 'on';
    assert.equal(stateVerifyEnabled(), false);
    assert.equal(proseLessonsMode(), 'on');
  } finally {
    if (saved.sv === undefined) delete process.env.PHILONT_STATE_VERIFY; else process.env.PHILONT_STATE_VERIFY = saved.sv;
    if (saved.pl === undefined) delete process.env.PHILONT_PROSE_LESSONS; else process.env.PHILONT_PROSE_LESSONS = saved.pl;
  }
});
