/**
 * A card's person-job fields (contract now-tray v1.6): job_id + prep_done ride out of the canonical feed
 * (normalizeCanonical), the legacy feed and the ledger reads exactly as checked strings, or null. The same rules as
 * scripts/card_job.py.
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/lib/cardJob.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { servedJobId, servedPrepDone, rowJob } from './cardJob.js';
import { normalizeCanonical } from '../routes/unified-approvals.js';
import { cardLookup } from '../routes/agents.js';
import { testTmpDir } from './testTmp.js';
import type { CanonicalRow } from '../routes/_canonical-approvals.js';

const JOB = 'job_0123456789ab';
const DONE = 'Pulled 40 leads and drafted the note; nothing sent.';

function row(overrides: Partial<CanonicalRow> = {}): CanonicalRow {
  return {
    id: 'apr_demo0004_0000004', from_agent: 'seat-a', question: 'Send the pack?', op_key: null,
    options: ['approve', 'deny', 'hold'], status: 'pending', created_at: '2026-12-31T10:00:00Z', kind: null,
    summary: 'Ready.', risk_level: null, reversibility: null, feature: null, provider: null, menu: null,
    ...overrides,
  };
}

test('job_id and prep_done ride out of the canonical feed; null when absent', () => {
  const out = normalizeCanonical(row({ job_id: JOB, prep_done: DONE }));
  assert.equal(out.job_id, JOB);
  assert.equal(out.prep_done, DONE);
  const none = normalizeCanonical(row());
  assert.equal(none.job_id, null);
  assert.equal(none.prep_done, null);
});

test('the legacy feed carries them too, null when absent', async () => {
  // routes/approvals.ts reads ORCHESTRA_DIR when it loads: a scratch one, never the live data dir
  process.env.ORCHESTRA_DIR = testTmpDir('cardjob-legacy-');
  const { canonicalToLegacy } = await import('../routes/approvals.js');
  const out: any = canonicalToLegacy(row({ job_id: JOB, prep_done: DONE }));
  assert.equal(out.job_id, JOB);
  assert.equal(out.prep_done, DONE);
  const none: any = canonicalToLegacy(row({ job_id: 'bad' as any }));
  assert.equal(none.job_id, null);
  assert.equal(none.prep_done, null);
});

test('a malformed job_id or prep_done is served as null', () => {
  for (const bad of ['0123', 'job_', 'job_a/b', `job_${'a'.repeat(65)}`, 5, null, undefined]) {
    assert.equal(servedJobId(bad), null, String(bad));
  }
  for (const bad of ['', '   ', 'x'.repeat(301), 7, ['a']]) assert.equal(servedPrepDone(bad), null, String(bad));
  assert.equal(servedPrepDone('  two\n lines  '), 'two lines');
  // invisible format, control and separator characters are refused (cardLink's CONTROL set), as in card_job.py
  for (const bad of ['a\u202eb', 'a\u200bb', 'a\ufeffb', 'a\u001cb', 'a\u0085b', 'a\u2028b', 'a\u0000b']) {
    assert.equal(servedPrepDone(bad), null, JSON.stringify(bad));
  }
  assert.equal(servedPrepDone('é'.repeat(300)), 'é'.repeat(300));       // code points, as Python counts
  const out = normalizeCanonical(row({ job_id: '../x' as any, prep_done: 'x'.repeat(400) }));
  assert.equal(out.job_id, null);
  assert.equal(out.prep_done, null);
});

test('a ledger read takes them from evidence, checked', () => {
  assert.deepEqual(rowJob({ evidence: JSON.stringify({ job_id: JOB, prep_done: DONE, link: null }) }),
    { job_id: JOB, prep_done: DONE });
  assert.deepEqual(rowJob({ evidence: { job_id: 'nope' } }), { job_id: null, prep_done: null });
  assert.deepEqual(rowJob({ evidence: 'not json' }), { job_id: null, prep_done: null });
  assert.deepEqual(rowJob({}), { job_id: null, prep_done: null });
  const card = cardLookup({ id: 'apr_demo0004_0000004', status: 'pending', options: '[]', menu: null,
    evidence: JSON.stringify({ job_id: JOB, prep_done: DONE }) });
  assert.equal(card.job_id, JOB);
  assert.equal(card.prep_done, DONE);
  assert.ok(!('evidence' in card));
});
