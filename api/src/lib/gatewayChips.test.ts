/**
 * gatewayChips: /api/agents carries the gateway's chip, never blocks a poll, and keeps the last good
 * answer when the gateway is down. Run: npx tsx --test src/lib/gatewayChips.test.ts (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { chipsFromAgents, createChipSource, mergeChips, CHIP_TTL_MS, CHIP_MAX_AGE_MS, type Chip, type ChipDeps } from './gatewayChips.js';

const FIXTURE = JSON.parse(readFileSync(new URL('../../../contract/fixtures/agent-chips.json', import.meta.url), 'utf8'));
const BODY = { ok: true, agents: FIXTURE.map((c: any) => ({ id: c.row.id, chip: c.chip })) };

function deps(over: Partial<ChipDeps> & { clock?: { t: number } } = {}) {
  const clock = over.clock || { t: 0 };
  const calls: string[] = [];
  const d: ChipDeps = {
    token: () => 'tok', gatewayUrl: () => 'http://gw.test', now: () => clock.t,
    fetchJson: async (url) => { calls.push(url); return { status: 200, body: BODY }; },
    ...over,
  };
  return { d, calls, clock };
}

test('the published fixture parses into one chip per agent', () => {
  const m = chipsFromAgents(BODY);
  assert.equal(m.size, FIXTURE.length);
  assert.deepEqual(m.get('gm'), FIXTURE[0].chip);
});

test('a row with a malformed chip is skipped, not guessed', () => {
  const m = chipsFromAgents({ agents: [{ id: 'a', chip: { status: 'busy' } }, { id: 'b' }, { chip: FIXTURE[0].chip }] });
  assert.equal(m.size, 0);
});

test('the first poll does not wait for the gateway; the next one has the chips', async () => {
  const { d, calls } = deps();
  const src = createChipSource(d);
  assert.equal(src.current().size, 0);        // served at once, refresh kicked in the background
  await new Promise((r) => setImmediate(r));
  assert.equal(calls.length, 1);
  assert.equal(src.current().get('gm')?.status, 'working');
});

test('a gateway down longer than CHIP_MAX_AGE_MS still keeps the last good chips', async () => {
  const clock = { t: 0 };
  let up = true;
  const { d } = deps({ clock, fetchJson: async () => { if (!up) throw new Error('down'); return { status: 200, body: BODY }; } });
  const src = createChipSource(d);
  await src.refresh();
  const left = src.current().get('gm')?.context_left_pct;
  up = false; clock.t += CHIP_MAX_AGE_MS + 1;
  assert.equal(src.current().size, FIXTURE.length);
  assert.equal(src.current().get('gm')?.context_left_pct, left);
});

test('a gateway that goes down briefly keeps the last good chips', async () => {
  const clock = { t: 0 };
  let up = true;
  const { d } = deps({ clock, fetchJson: async () => { if (!up) throw new Error('down'); return { status: 200, body: BODY }; } });
  const src = createChipSource(d);
  await src.refresh();
  up = false; clock.t += CHIP_TTL_MS + 1;
  src.current();
  await new Promise((r) => setImmediate(r));
  assert.equal(src.current().get('gm')?.provider, 'claude');
});

test('no gateway token means no call and no chips', async () => {
  const { d, calls } = deps({ token: () => '' });
  const src = createChipSource(d);
  await src.refresh();
  assert.equal(calls.length, 0);
  assert.equal(src.current().size, 0);
});

test('an external chip (status null) is kept; a null status on anything else is not', () => {
  const m = chipsFromAgents({ agents: [
    { id: 'remote', chip: { name: 'remote', kind: 'external', status: null } },
    { id: 'bad', chip: { name: 'bad', kind: 'agent', status: null } },
    { id: 'odd', chip: { name: 'odd', kind: 'robot', status: 'idle' } },
    { id: 'nokind', chip: { name: 'nokind', status: 'idle' } },
  ] });
  assert.deepEqual([...m.keys()], ['remote']);
});

test('a later body that nulls context_left_pct keeps the last known value', () => {
  const prev = new Map<string, Chip>([['gm', { name: 'gm', kind: 'agent', provider: 'claude', model_label: 'Opus', status: 'working', context_left_pct: 92 }]]);
  const next = chipsFromAgents({ agents: [{ id: 'gm', chip: { name: 'gm', kind: 'agent', provider: 'claude', model_label: 'Opus', status: 'idle', context_left_pct: null } }] });
  const m = mergeChips(prev, next);
  assert.equal(m.get('gm')?.status, 'idle');
  assert.equal(m.get('gm')?.context_left_pct, 92);
});

test('ingest from a stream poller body fills chips without dropping later null context', () => {
  const { d } = deps();
  const src = createChipSource(d);
  src.ingest({ agents: [{ id: 'gm', chip: { name: 'gm', kind: 'agent', provider: 'claude', model_label: null, status: 'working', context_left_pct: 40 } }] });
  src.ingest({ agents: [{ id: 'gm', chip: { name: 'gm', kind: 'agent', provider: 'claude', model_label: null, status: 'working', context_left_pct: null } }] });
  assert.equal(src.current().get('gm')?.context_left_pct, 40);
});
