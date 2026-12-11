/**
 * Shaw's spoken question relayed to a seat by Arturo (the "[voice ...]" mail) is drawn as ONE line in his words,
 * labelled with the relay (`via`), never as relay plumbing (gm msg_d334479b, msg_c137d622, 12-11). The ask is the
 * mail's subject with Arturo's tag taken off. Everything else a relay mails stays hidden, as #893 ruled: telemetry, an
 * unverified caller, an Arturo task, and any ChatGPT / Grok bot mail, which cannot be told from the relay's own reply to
 * a seat (msg_store reply keeps the subject; #901 review). His relayed turn is his: its replies never fold.
 *
 * Run: npx tsx --test src/routes/chat-transcript.relay-ask.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';

const dir = testTmpDir('relay-ask-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {}, 'peer-dev': {} } }));
const { normalizeTranscript } = await import('./chat-transcript.js');
const { relayAsk } = await import('../lib/audience.js');

const T = (s: number) => `2026-12-11T09:${String(10 + Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } });
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
const queuedLine = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'attachment', uuid, timestamp: T(s), attachment: { type: 'queued_command', prompt: text, origin: { kind: 'human' } } });
/** The router's line, as message-router.py types it (install path neutral). */
const mail = (from: string, subject: string) =>
  `[MSG from ${from} | high] (sent 0m ago) ${subject} — Read /tmp/agent-msg-msg_00000000_1.md and act on it. To reply: python3 /opt/orchestra/msg_store.py send --from YOUR_AGENT_ID --to ${from} --type reply --subject 're: x' --body 'your reply'`;

/** Under the router's 80-character cut, as a short ask is typed. */
const VOICE = '[voice thread th-s1 call c-s1] Shaw asked whether the docs agent can draft them';

const env = () => normalizeTranscript([
  user('p1', 0, 'start the build'), said('p2', 1, 'Started.'),
  user('v1', 10, mail('arturo', VOICE)), said('v2', 11, 'The docs agent can; asking it now.\n\n⤷ quiet'),
  user('c1', 20, mail('chatgpt', 'Refresh the onboarding doc')), said('c2', 21, 'Refreshed.'),
  user('g1', 30, mail('grok-bot', 'Draft a post about the launch')), said('g2', 31, 'Posted the draft.'),
  user('a1', 40, mail('arturo', 'Investigate the nightly export')), said('a2', 41, 'Investigating.'),
  user('m1', 50, mail('arturo', 'ARTURO MISS call-sample2: Hey, A')), said('m2', 51, 'Miss logged.'),
  user('u1', 60, mail('arturo', '[unverified caller] Investigate the export')), said('u2', 61, 'Checked who asked.'),
  user('r1', 70, mail('grok-bot', 're: Shaw: restart the sample seat')), said('r2', 71, 'Noted the bot reply.'),
  user('s1', 80, mail('peer-dev', 'build report')), said('s2', 81, 'Read it.'),
  user('w1', 90, 'thanks'), said('w2', 91, 'Welcome.'),
], 'gm', 'sid', 500, false, true);

const userLines = (e: any) => e.items.filter((i: any) => i.kind === 'text' && i.role === 'user' && String(i.text ?? '').trim());

test("a relayed ask is one line in his words, labelled with the relay, in items and render_items", () => {
  const e = env();
  const want = [['Shaw asked whether the docs agent can draft them', 'arturo']];
  for (const [text, via] of want) {
    const it = userLines(e).find((i: any) => i.text === text);
    assert.ok(it, `${via}: "${text}" is drawn`);
    assert.equal(it.via, via);
    assert.equal(it.machine, undefined, 'his words, not a machine card');
    const node = e.render_items.find((n: any) => n.kind === 'user' && n.text === text);
    assert.ok(node, `render node for ${text}`);
    assert.equal(node.via, via);
    assert.equal(node.machine, undefined);
  }
});

test('relay plumbing never reaches a client: no router line, no tag, no reply instructions', () => {
  const e = env();
  const s = JSON.stringify(e);
  for (const bit of ['[MSG from arturo', '[MSG from chatgpt', '[MSG from grok-bot', '[voice thread']) assert.ok(!s.includes(bit), bit);
  // A seat's mail keeps its router line (drawn as its card); a relayed ask carries none of it.
  for (const it of [...e.items, ...e.render_items].filter((i: any) => i.via)) {
    assert.ok(!/agent-msg-|msg_store\.py|To reply:/.test(String(it.text)), it.text);
  }
});

test("everything else a relay mails stays hidden: telemetry, unverified, an Arturo task, ChatGPT and Grok bot mail (#893, #901 review)", () => {
  const texts = userLines(env()).map((i: any) => i.text);
  for (const hidden of ['ARTURO MISS', 'unverified caller', 'Investigate the export', 're: Shaw', 'Investigate the nightly export',
    'Refresh the onboarding doc', 'Draft a post about the launch']) {
    assert.ok(!texts.some((t: string) => t.includes(hidden)), hidden);
  }
  assert.ok(texts.some((t: string) => t.includes('build report')), "a seat's mail keeps its own line");
});

test('his relayed turn is his: its replies are for him and never fold, even on the quiet marker', () => {
  const e = env();
  const reply = e.items.find((i: any) => i.role === 'assistant' && i.text === 'The docs agent can; asking it now.');
  assert.ok(reply);
  assert.equal(reply.fold, undefined);
  assert.equal(reply.audience, 'user');
});

test('a relayed ask typed in mid-turn is his line too', () => {
  const e = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Working.'),
    queuedLine('q1', 2, mail('arturo', '[voice call call-sample9] Is the site up?')), said('p3', 3, 'Yes, it is up.'),
  ], 'gm', 'sid', 500, false, true);
  const it = userLines(e).find((i: any) => i.text === 'Is the site up?');
  assert.ok(it, 'the queued relay line is drawn as his words');
  assert.equal(it.via, 'arturo');
});

test('relayAsk: only Arturo\'s voice question is his ask; replies, [FINAL], tasks and other relays are not', () => {
  assert.deepEqual(relayAsk(mail('arturo', VOICE)), { via: 'arturo', ask: 'Shaw asked whether the docs agent can draft them' });
  assert.deepEqual(relayAsk(mail('arturo', '[voice] Is it up?')), { via: 'arturo', ask: 'Is it up?' });
  assert.deepEqual(relayAsk(`[fwd from gm] ${mail('arturo', '[voice call call-sample4] Is it up?')}`), { via: 'arturo', ask: 'Is it up?' });
  const final = mail('arturo', '[voice call call-sample5] Is it up?').replace('| high]', '| high] [FINAL]');
  for (const line of [final, mail('arturo', 'ARTURO TEXT CANARY FAIL: x'), mail('arturo', '[unverified device] x'),
    mail('arturo', 'commissioned sample-seat'), mail('arturo', 'Investigate the export'),
    // gm mails the Grok bot; the bot answers with msg_store reply, which keeps gm's subject (#901 review finding 1)
    mail('grok-bot', 'Draft a post about the launch'), mail('chatgpt', 'Draft messaging notes'), mail('grok-bot', 'RE: x'),
    mail('inspiration-app', 'Weekly digest 12-11'), mail('peer-dev', '[voice] x'), mail('telegram', 'x'),
    mail('grok-bot', '[voice] x'), mail('chatgpt', '[voice call call-sample6] x'),
    mail('arturo', '[voice call call-sample3] '), 'plain words']) {
    assert.equal(relayAsk(line), null, line.slice(0, 70));
  }
});

test('a queued relayed ask is never dropped as covered by its batch (the batch entry is the relay mail, hidden) (#901 review)', async () => {
  const { dropQueuedCommandsCoveredByBatches } = await import('./chat-transcript.js');
  const ask = 'Shaw asked whether the docs agent can draft the release notes for the sample project';
  const items = [
    { kind: 'text', role: 'user', text: ask, queued: true, via: 'arturo', uuid: 'q1' },
    { kind: 'text', role: 'user', text: 'a long typed message of his that the batch below really covers, word for word', queued: true, uuid: 'q2' },
    { kind: 'queued_batch', entries: [
      { agent: 'arturo', body: `[via Arturo voice — relay of the operator's spoken request] ${ask}\n\nAnswer with a reply.` },
      { agent: 'shaw', body: 'a long typed message of his that the batch below really covers, word for word' }] },
  ];
  const out = dropQueuedCommandsCoveredByBatches(items);
  assert.ok(out.some((i: any) => i.uuid === 'q1'), 'his relayed ask stays');
  assert.ok(!out.some((i: any) => i.uuid === 'q2'), 'a typed message its batch covers is still dropped');
});

// The router line and the stored subject are both clipped (live 12-08: "Shaw asked whether I can m"); the ask is the
// message body, read by the id in the line (avatar-dev, #901 follow-up).
const Database = (await import('better-sqlite3')).default;
const { readRelayMessage } = await import('../services/queued-merge.js');
const TAG = "[via Arturo voice — relay of the operator's spoken request]";
const FOOT = '\n\nAnswer with a msg_store reply to this message. A reply within 25 s is spoken in the call; later, put the answer in the operator\'s chat (thread th-sample1).';
const FULL = 'Shaw asked whether the docs agent can draft the release notes for the sample project, and said to wait for his outline. Return whether it can.';
const mailId = (id: string, subject: string) => mail('arturo', subject).replace('msg_00000000_1', id);
function withStore(rows: Array<{ id: string; from_agent?: string; subject: string; body: string; metadata?: any }>, fn: () => void) {
  const path = join(dir, `tasks-${rows.map((r) => r.id).join('-')}.db`);
  const db = new Database(path);
  db.exec('CREATE TABLE messages (id TEXT PRIMARY KEY, from_agent TEXT, to_agent TEXT, subject TEXT, body TEXT, metadata TEXT)');
  for (const r of rows) {
    db.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)').run(r.id, r.from_agent ?? 'arturo', 'gm', r.subject, r.body,
      r.metadata === undefined ? JSON.stringify({ voice_call: 'call-sample1', thread_id: 'th-sample1' }) : JSON.stringify(r.metadata));
  }
  db.close();
  const prev = process.env.MSG_DB_PATH;
  process.env.MSG_DB_PATH = path;
  try { fn(); } finally { process.env.MSG_DB_PATH = prev; }
}
const stored = `[voice thread th-sample1 call call-sample1] ${FULL.slice(0, 70)}`;
const clipped = stored.slice(0, 80);

test('a clipped relayed ask is drawn whole: the ask is the message body, without the tag or the reply instructions', () => {
  withStore([{ id: 'msg_relay_1', subject: stored, body: `${TAG} ${FULL}${FOOT}` }], () => {
    const e = normalizeTranscript([user('v1', 10, mailId('msg_relay_1', clipped)), said('v2', 11, 'Asking it now.')], 'gm', 'sid', 500, false, true);
    const it = userLines(e).find((i: any) => i.via === 'arturo');
    assert.ok(it, 'his ask is drawn');
    assert.equal(it.text, FULL);
    const node = e.render_items.find((n: any) => n.kind === 'user' && n.via === 'arturo');
    assert.equal(node?.text, FULL);
    assert.ok(!JSON.stringify(e).includes('Answer with a msg_store reply'), 'reply instructions never reach a client');
  });
});

test('a "[voice" line whose message is not _ask_brain\'s is not his ask: no call stamp, another sender, another subject', () => {
  const cases = [
    { id: 'msg_relay_2', subject: stored, body: `${TAG} ${FULL}${FOOT}`, metadata: {} },
    { id: 'msg_relay_3', subject: stored, body: `${TAG} ${FULL}${FOOT}`, from_agent: 'peer-dev' },
    { id: 'msg_relay_4', subject: '[voice call call-sample1] something else entirely', body: `${TAG} ${FULL}${FOOT}` },
    { id: 'msg_relay_5', subject: stored, body: 'commissioned sample-seat: draft the release notes' },
  ];
  withStore(cases, () => {
    for (const c of cases) {
      assert.equal(relayAsk(mailId(c.id, clipped), readRelayMessage), null, c.id);
      const e = normalizeTranscript([user('v1', 10, mailId(c.id, clipped)), said('v2', 11, 'Noted.')], 'gm', 'sid', 500, false, true);
      assert.ok(!userLines(e).some((i: any) => i.via || String(i.text).includes('docs agent')), `${c.id}: never drawn as his`);
    }
  });
});

test('no readable store: the subject is the fallback, marked when it was cut', () => {
  assert.deepEqual(relayAsk(mailId('msg_relay_none', clipped), () => null), { via: 'arturo', ask: `${clipped.replace(/^\[voice[^\]]*\] /, '')}…` });
  assert.deepEqual(relayAsk(mail('arturo', '[voice] Is it up?'), () => null), { via: 'arturo', ask: 'Is it up?' });
});

test('only "[voice]" or "[voice <words>]" is the voice tag, never "[voice-call: ...]" (#901 review)', () => {
  assert.equal(relayAsk(mail('arturo', '[voice-call: call-sample1] Is it up?')), null);
  assert.equal(relayAsk(mail('arturo', '[voicemail] Is it up?')), null);
});
