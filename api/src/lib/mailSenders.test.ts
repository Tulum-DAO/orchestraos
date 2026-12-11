/**
 * Machine mail never draws as a chat bubble (lib/mailSenders.ts). Shaw, 2026-12-10, on a "Message from bg-arm-fleet"
 * bubble with a raw JSON body in gm's chat: "I shouldn't ever see this (a user shouldn't ever see this)."
 */
import { testTmpDir } from './testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, rmSync, utimesSync } from 'fs';
import { join } from 'path';

const root = testTmpDir('mail-senders-');
const orch = join(root, 'orch');
const bare = join(root, 'bare');                     // an install with no registry
mkdirSync(join(orch, 'state'), { recursive: true });
mkdirSync(join(bare, 'state'), { recursive: true });
process.env.HOME = join(root, 'home');
process.env.ORCHESTRA_DIR = orch;
process.env.MSG_DB_PATH = join(orch, 'no-tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
const REGISTRY = join(orch, 'registry.json');
const register = (ids: string[]) => writeFileSync(REGISTRY, JSON.stringify({ agents: Object.fromEntries(ids.map((i) => [i, {}])) }));
register(['gm', 'peer-dev', 'pm-demo']);

const { wakeKind, mailWake } = await import('./audience.js');
const { humanFacingSender } = await import('./mailSenders.js');
const { hideWakes, dropWakeBatchEntries } = await import('../routes/chat-transcript.js');

/** The line the router typed into gm's pane at 2026-12-11T01:15:17Z (msg_6bf5850b_51711397), install path and seat name neutral. */
const BG_ARM = "[MSG from bg-arm-fleet | low] (sent 0m ago) [bg-arm-fleet] armed=1 refused=0 — Read /tmp/agent-msg-msg_6bf5850b_51711397.md and act on it. To reply: python3 /opt/orchestra/msg_store.py send --from YOUR_AGENT_ID --to bg-arm-fleet --type reply --subject 're: [bg-arm-fleet] armed=1 refused=0' --body 'your reply'";
/** Its body as the store holds it (a raw JSON map), as a queued batch entry carries it. */
const BG_ARM_BODY = '{"disabled": false, "eligible": ["pm-demo"], "armed": ["pm-demo"], "refused": [], "skipped": {"codex-gm": "already-armed"}}';
const mail = (from: string, subject: string) => `[MSG from ${from} | high] (sent 0m ago) ${subject} — Read /tmp/agent-msg-x.md and act on it.`;
const t = (uuid: string, role: string, text: string) => ({ kind: 'text', role, text, uuid });

test("the bg-arm-fleet mail Shaw saw in gm's chat is a hidden wake: its line is emptied, the turn's work stays folded", () => {
  assert.equal(wakeKind(BG_ARM), 'beat');
  const out = hideWakes([t('u1', 'user', 'hi gm'), t('a1', 'assistant', 'hi'), t('m1', 'user', BG_ARM), t('a2', 'assistant', 'noted')]);
  assert.deepEqual(out.map((i: any) => [i.uuid, i.text, i.wake ?? null]),
    [['u1', 'hi gm', null], ['a1', 'hi', null], ['m1', '', 'beat'], ['a2', 'noted', null]]);
});

test('a queued batch never carries a daemon row (its raw JSON body included)', () => {
  const out = dropWakeBatchEntries([{ kind: 'queued_batch', count: 2, entries: [
    { agent: 'bg-arm-fleet', sent_ts: '', body: BG_ARM_BODY },
    { agent: 'peer-dev', sent_ts: '', body: 'the real note' }] }]);
  assert.deepEqual(out[0].entries.map((e: any) => e.body), ['the real note']);
  // A seat's raw JSON body is left out too; a batch with nothing else left goes.
  const seatJson = dropWakeBatchEntries([{ kind: 'queued_batch', count: 1, entries: [{ agent: 'peer-dev', sent_ts: '', body: BG_ARM_BODY }] }]);
  assert.deepEqual(seatJson, []);
});

test('the allowlist: registered seats (and their generations) and person surfaces draw; every other sender does not', () => {
  for (const from of ['gm', 'gm-g172', 'peer-dev', 'pm-demo', 'shaw', 'operator', 'web']) {
    assert.equal(wakeKind(mail(from, 'a real note')), null, from);
    assert.equal(mailWake(from, 'a real note'), null, from);
  }
  // A process nobody listed, a retired seat no longer registered, and every daemon gm named.
  for (const from of ['some-new-daemon', 'retired-seat', 'bg-arm-fleet', 'disk-guard', 'card-hygiene', 'alarm-digest',
                      'completion-watcher', 'fallback-reaper', 'codex-respawn', 'approval-loop']) {
    assert.equal(wakeKind(mail(from, 'routine report')), 'beat', from);
  }
  // Forwarded: the original sender decides.
  assert.equal(wakeKind(`[fwd from gm-g3] ${mail('disk-guard', '[disk-guard] root 93% used')}`), 'beat');
  assert.equal(wakeKind(`[fwd from gm-g3] ${mail('peer-dev', 'please look')}`), null);
  // A person typing the words is not mail.
  assert.equal(wakeKind('[bg-arm-fleet] armed=1 refused=0 why do I see this?'), null);
});

test('a seat registered after the API started is drawn from its first message (the registry is re-read on change)', () => {
  assert.equal(humanFacingSender('fresh-seat'), false);
  register(['gm', 'peer-dev', 'pm-demo', 'fresh-seat']);
  const later = new Date(Date.now() + 5000);
  utimesSync(REGISTRY, later, later);
  assert.equal(humanFacingSender('fresh-seat'), true);
});

test('with no readable registry only the known daemons are left out', () => {
  process.env.ORCHESTRA_DIR = bare;
  try {
    assert.equal(humanFacingSender('bg-arm-fleet'), false);
    assert.equal(wakeKind(BG_ARM), 'beat');
    assert.equal(humanFacingSender('peer-dev'), true);
    assert.equal(humanFacingSender('some-new-daemon'), true);
    writeFileSync(join(bare, 'registry.json'), '{not json');
    assert.equal(humanFacingSender('peer-dev'), true);
    rmSync(join(bare, 'registry.json'));
  } finally {
    process.env.ORCHESTRA_DIR = orch;
  }
});
