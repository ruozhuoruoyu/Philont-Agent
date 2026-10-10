/** learning_admission (2026-10-09): mode parsing, the unproven rule, and the exploration slot. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { admissionMode, applyAdmission, isUnproven, SHADOW_AFTER_OFFERS, SHADOW_AFTER_OFFERS_NO_SIGNAL, componentVerdict, componentRendersThisTurn, componentMetricKey, COMPONENT_MIN_TURNS } from '../src/learning_admission.js';

const ev = (o: Partial<{ offeredCount: number; successCount: number; failureCount: number; truthPass: number; truthFail: number; maturity: string; name: string }>) =>
  ({ offeredCount: 0, successCount: 0, failureCount: 0, truthPass: 0, truthFail: 0, maturity: 'draft', name: 'x', ...o }) as never;

test('admissionMode: observe by default; gate/on/1; off/0', () => {
  const prev = process.env.PHILONT_LEARNING_ADMISSION;
  try {
    delete process.env.PHILONT_LEARNING_ADMISSION; assert.equal(admissionMode(), 'observe');
    for (const v of ['gate', 'on', '1']) { process.env.PHILONT_LEARNING_ADMISSION = v; assert.equal(admissionMode(), 'gate', v); }
    for (const v of ['off', '0']) { process.env.PHILONT_LEARNING_ADMISSION = v; assert.equal(admissionMode(), 'off', v); }
    process.env.PHILONT_LEARNING_ADMISSION = 'nonsense'; assert.equal(admissionMode(), 'observe');
  } finally { if (prev === undefined) delete process.env.PHILONT_LEARNING_ADMISSION; else process.env.PHILONT_LEARNING_ADMISSION = prev; }
});

test('isUnproven: needs many showings, no positive, and a negative (or very many showings); curated tiers exempt', () => {
  assert.equal(isUnproven(ev({ offeredCount: 3, truthFail: 2 })), false, 'too few showings');
  assert.equal(isUnproven(ev({ offeredCount: SHADOW_AFTER_OFFERS, truthFail: 1 })), true, 'shown enough, one rejection, no positive');
  assert.equal(isUnproven(ev({ offeredCount: SHADOW_AFTER_OFFERS, failureCount: 1 })), true, 'linked failure counts as negative');
  assert.equal(isUnproven(ev({ offeredCount: SHADOW_AFTER_OFFERS, truthFail: 3, truthPass: 1 })), false, 'one true positive keeps it');
  assert.equal(isUnproven(ev({ offeredCount: 50, successCount: 1 })), false, 'a linked success keeps it');
  assert.equal(isUnproven(ev({ offeredCount: SHADOW_AFTER_OFFERS })), false, 'no signal either way, not yet');
  assert.equal(isUnproven(ev({ offeredCount: 500 })), false, 'no signal after many showings is unmeasured, not unproven (exp 118)');
  assert.equal(isUnproven(ev({ offeredCount: 99, truthFail: 9, maturity: 'confirmed' })), false, 'confirmed is exempt');
});

test('applyAdmission: observe shows all but reports hidden; gate hides unproven except one rotating exploration slot', () => {
  const a = ev({ name: 'a', offeredCount: 1 }); const b = ev({ name: 'b', offeredCount: 10, truthFail: 2 }); const c = ev({ name: 'c', offeredCount: 30, failureCount: 1 }); const d = ev({ name: 'd', offeredCount: 5, truthPass: 1 });
  const items = [a, b, c, d];
  const obs = applyAdmission(items, 'observe', 0);
  assert.deepEqual(obs.shown, items); assert.deepEqual(obs.hidden, [b, c]); assert.equal(obs.explored, null);
  const g0 = applyAdmission(items, 'gate', 0);
  assert.deepEqual(g0.shown, [a, b, d]); assert.deepEqual(g0.hidden, [c]); assert.equal(g0.explored, b);
  const g1 = applyAdmission(items, 'gate', 1);
  assert.deepEqual(g1.shown, [a, c, d]); assert.equal(g1.explored, c);
  const none = applyAdmission([a, d], 'gate', 7);
  assert.deepEqual(none.shown, [a, d]); assert.deepEqual(none.hidden, []); assert.equal(none.explored, null);
});

test('componentVerdict: insufficient until both sides have enough judged turns; shadow when shown trails unshown by the margin', () => {
  assert.equal(componentVerdict({ shownPass: 5, shownFail: 10, unshownPass: 30, unshownFail: 2 }), 'insufficient');
  const n = COMPONENT_MIN_TURNS;
  assert.equal(componentVerdict({ shownPass: n * 0.5, shownFail: n * 0.5, unshownPass: n * 0.9, unshownFail: n * 0.1 }), 'shadow', 'shown 50% vs unshown 90%');
  assert.equal(componentVerdict({ shownPass: n * 0.85, shownFail: n * 0.15, unshownPass: n * 0.9, unshownFail: n * 0.1 }), 'ok', 'within the margin');
  assert.equal(componentVerdict({ shownPass: n, shownFail: 0, unshownPass: n * 0.5, unshownFail: n * 0.5 }), 'ok', 'shown better');
});

test('componentRendersThisTurn: holdout every 5th turn while the unshown side is starved (gate only)', () => {
  const starved = { shownPass: 30, shownFail: 5, unshownPass: 1, unshownFail: 0 };
  assert.equal(componentRendersThisTurn('insufficient', 'gate', 5, starved), false, 'tick 5 is a holdout turn');
  assert.equal(componentRendersThisTurn('insufficient', 'gate', 6, starved), true);
  assert.equal(componentRendersThisTurn('insufficient', 'observe', 5, starved), true, 'observe never withholds');
  assert.equal(componentRendersThisTurn('insufficient', 'gate', 5, { shownPass: 3, shownFail: 0, unshownPass: 0, unshownFail: 0 }), true, 'shown side not yet enough: no holdout');
  assert.equal(componentRendersThisTurn('insufficient', 'gate', 5), true, 'no tally given: renders');
});

test('componentRendersThisTurn: shadowed components render only on the exploration cadence in gate mode', () => {
  assert.equal(componentRendersThisTurn('ok', 'gate', 3), true);
  assert.equal(componentRendersThisTurn('shadow', 'observe', 3), true);
  assert.equal(componentRendersThisTurn('shadow', 'gate', 3), false);
  assert.equal(componentRendersThisTurn('shadow', 'gate', 4), true);
  assert.equal(componentMetricKey('replay', true, false), 'admission.comp.replay.shown.fail');
});
