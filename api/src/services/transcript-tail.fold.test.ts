// A machine turn's replies fold when its closing reply lands quiet, AFTER the earlier replies were sent
// to streaming clients (Claude r1 on #896). Deltas only append, so the fold change on a sent item is
// re-sent as a snapshot, like a late usage. Run: npx tsx --test src/services/transcript-tail.fold.test.ts
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, appendFileSync } from 'node:fs';
import { join } from 'node:path';

const dir = testTmpDir('tail-fold-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {} } }));
const { TranscriptTailer } = await import('./transcript-tail.js');
type TailEvent = any;

const T = (s: number) => `2026-12-11T06:00:${String(s).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } }) + '\n';
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } }) + '\n';
const DAEMON = '[MSG from disk-guard | low] (sent 0m ago) [disk-guard] root 93% used — Read /tmp/agent-msg-x.md and act on it.';

test('a quiet closing reply re-sends the earlier reply of its turn with its fold', () => {
  const f = join(dir, 'sid.jsonl');
  writeFileSync(f, user('p1', 0, 'how is the box?') + said('p2', 1, 'Fine.') + user('d1', 10, DAEMON) + said('d2', 11, 'Reading the notice.'));
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: f, sid: 'sid' }) });
  const got: TailEvent[] = [];
  t.subscribe((ev: TailEvent) => got.push(ev));
  assert.equal(got[0].items.find((i: any) => i.text === 'Reading the notice.')?.fold, undefined, 'drawn while the turn runs');
  appendFileSync(f, said('d3', 12, '⤷ quiet'));
  t.tick();
  const last = got[got.length - 1];
  assert.equal(last.type, 'snapshot', 'the fold change on a sent item goes out as a snapshot');
  assert.equal(last.reset, undefined);
  assert.equal(last.items.find((i: any) => i.text === 'Reading the notice.')?.fold, 'machine');
  assert.ok(!JSON.stringify(last).includes('⤷ quiet'));
});

test('a long quiet turn (many tool items before its closing reply) still re-sends the narration with its fold', () => {
  const f = join(dir, 'sid-long.jsonl');
  const toolUse = (n: number, s: number) => JSON.stringify({ type: 'assistant', uuid: `tu${n}`, timestamp: T(s),
    message: { id: `m-tu${n}`, role: 'assistant', content: [{ type: 'tool_use', id: `t${n}`, name: 'Bash', input: { command: `ls ${n}` } }] } }) + '\n';
  const toolRes = (n: number, s: number) => JSON.stringify({ type: 'user', uuid: `tr${n}`, timestamp: T(s),
    message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: `t${n}`, content: `out ${n}` }] } }) + '\n';
  let body = user('p1', 0, 'how is the box?') + said('p2', 1, 'Fine.') + user('d1', 10, DAEMON) + said('d2', 11, 'Reading the notice.');
  for (let n = 0; n < 15; n++) body += toolUse(n, 12 + n) + toolRes(n, 12 + n);
  writeFileSync(f, body);
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: f, sid: 'sid-long' }) });
  const got: TailEvent[] = [];
  t.subscribe((ev: TailEvent) => got.push(ev));
  assert.equal(got[0].items.find((i: any) => i.text === 'Reading the notice.')?.fold, undefined);
  appendFileSync(f, said('d3', 40, 'all fine\n⤷ quiet'));
  t.tick();
  const last = got[got.length - 1];
  assert.equal(last.type, 'snapshot');
  assert.equal(last.items.find((i: any) => i.text === 'Reading the notice.')?.fold, 'machine');
});
