/** artifact_leakage (2026-10-09): task-specific literals are caught; conventions and generic text pass. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { checkLeakage, extractTaskSpecifics, leakageCheckEnabled } from '../src/artifact_leakage.js';

const TASK = 'Give me the top 3 most played indie songs from my Spotify libraries. My email is ed_wilson@gmail.com, order 50e1ac9_3, file /opt/tool/logs/app.log, "Velvet Shadows".';

test('extractTaskSpecifics: paths, emails, long numbers, quoted strings, id-like tokens; not plain words', () => {
  const s = extractTaskSpecifics([TASK, 'see https://x.test/a/b?q=1 and 12,345 items']);
  for (const k of ['/opt/tool/logs/app.log', 'ed_wilson@gmail.com', '50e1ac9_3', 'Velvet Shadows', 'https://x.test/a/b?q=1', '12,345']) assert.ok(s.has(k), k);
  for (const k of ['Spotify', 'indie', 'songs', 'top']) assert.ok(!s.has(k), `plain word flagged: ${k}`);
});

test('checkLeakage: a general skill passes, a task-copying one leaks, allowlisted convention literals pass', () => {
  assert.equal(checkLeakage('When counting plays across libraries, read show_song_privates for the personal play count and paginate until an empty page.', [TASK]).leaky, false);
  const r = checkLeakage('Log in as ed_wilson@gmail.com and open /opt/tool/logs/app.log to find Velvet Shadows.', [TASK]);
  assert.equal(r.leaky, true);
  assert.deepEqual(new Set(r.hits), new Set(['ed_wilson@gmail.com', '/opt/tool/logs/app.log', 'Velvet Shadows']));
  // a convention distilled from a failing clause may name the fixed file the checker demands
  const conv = checkLeakage('Always create /opt/tool/logs/inventory.txt stating the count.', ['Count ERROR lines in /opt/tool/logs/app.log and write an inventory file.'], ['test -f /opt/tool/logs/inventory.txt']);
  assert.equal(conv.leaky, false);
  assert.equal(checkLeakage('', [TASK]).leaky, false);
});

test('leakageCheckEnabled: on unless PHILONT_LEARN_LEAKAGE_CHECK=0/off/false', () => {
  const prev = process.env.PHILONT_LEARN_LEAKAGE_CHECK;
  try {
    delete process.env.PHILONT_LEARN_LEAKAGE_CHECK; assert.equal(leakageCheckEnabled(), true);
    process.env.PHILONT_LEARN_LEAKAGE_CHECK = 'off'; assert.equal(leakageCheckEnabled(), false);
    process.env.PHILONT_LEARN_LEAKAGE_CHECK = '1'; assert.equal(leakageCheckEnabled(), true);
  } finally { if (prev === undefined) delete process.env.PHILONT_LEARN_LEAKAGE_CHECK; else process.env.PHILONT_LEARN_LEAKAGE_CHECK = prev; }
});
