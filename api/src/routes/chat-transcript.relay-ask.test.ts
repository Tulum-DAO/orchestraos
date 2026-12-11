/**
 * Shaw's spoken question relayed to a seat by Arturo (the "[voice ...]" mail) is drawn as ONE line of HIS VERBATIM
 * words, labelled with the relay (`via`), or not at all (gm msg_d334479b, msg_c137d622; #902 ruling A). The router line
 * and the stored subject are clipped and the body is Arturo's own summary, so neither is drawn: his words come from the
 * call record (state/voice-calls), found by the call stamped on the message. Unresolved, the line stays hidden as before
 * #901. Everything else a relay mails stays hidden (#893): telemetry, an unverified caller, an Arturo task, ChatGPT and
 * Grok bot mail. His relayed turn is his: its replies never fold.
 *
 * Run: npx tsx --test src/routes/chat-transcript.relay-ask.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, renameSync, writeFileSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const dir = testTmpDir('relay-ask-');
mkdirSync(join(dir, 'state', 'voice-calls'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'state', 'tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {}, 'peer-dev': {} } }));

// The relay's request (what _ask_brain mails) and the call it was sent from.
const TAG = "[via Arturo voice — relay of the operator's spoken request]";
const FOOT = "\n\nAnswer with a msg_store reply to this message. A reply within 25 s is spoken in the call; later, put the answer in the operator's chat (thread th-sample1).";
const REQUEST = 'Shaw asked whether the docs agent can draft the release notes for the sample project, and said to wait for his outline. Return whether it can.';
const HIS = "Can the docs agent draft the release notes for the sample project? Wait for my outline first, I'll send it.";
const LONG = `${'I want the release notes to cover the sample project migration, the docs agent rewrite and every flag we renamed. '.repeat(8)}Can the docs agent draft the release notes for the sample project?`;
const LONG_REQUEST = 'Shaw wants the docs agent to draft the release notes for the sample project covering the migration and renamed flags.';
const subjectOf = (req: string) => `[voice thread th-sample1 call conv-sample1] ${req.slice(0, 70)}`;
const T0 = 1_800_000_000;
const journal = (file: string, conv: string, turns: any[]) =>
  writeFileSync(join(dir, 'state', 'voice-calls', file), JSON.stringify({ call_id: file.replace('.json', ''), conv_id: conv, turns }));
journal('vc_client_sample1.json', 'conv-sample1', [
  { role: 'arturo', text: 'Hey, how is it going?', ts: T0 },
  { role: 'user', text: 'Hey, can you hear me okay', ts: T0 + 5 },
  { role: 'tool', tool: 'remember_note', input: { note: 'an earlier action' }, ts: T0 + 10 },
  { role: 'user', text: 'Okay great, thanks for that.', ts: T0 + 20 },
  { role: 'user', text: 'Can the docs agent draft the release notes', ts: T0 + 30 },
  { role: 'arturo', text: 'Mhm', ts: T0 + 31 },
  { role: 'tool', tool: 'list_agents', input: {}, ts: T0 + 32 },
  { role: 'user', text: 'for the sample project? [laugh ]Wait for my outline first, I\'ll send it.', ts: T0 + 40 },
  { role: 'tool', tool: 'gm_command', input: { prompt: REQUEST }, ts: T0 + 45 },
  { role: 'user', text: LONG, ts: T0 + 60 },
  { role: 'tool', tool: 'gm_command', input: { prompt: LONG_REQUEST }, ts: T0 + 70 },
  { role: 'user', text: 'Did you hear me yawn', ts: T0 + 80 },
  { role: 'tool', tool: 'gm_command', input: { prompt: 'Shaw asked gm to check the nightly export for the billing seat.' }, ts: T0 + 90 },
]);
journal('vc_client_sample2.json', 'conv-sample2', [
  { role: 'user', text: 'Can the docs agent draft the release notes for the sample project?', ts: T0 },
  { role: 'tool', tool: 'gm_command', input: { prompt: REQUEST }, ts: T0 + 400 },
]);

const VC = { voice_call: 'conv-sample1', thread_id: 'th-sample1' };
const ROWS: Array<[string, string, string, string, string, string | null, any]> = [
  // id, from, subject, body, type, parent, metadata
  ['msg_ask_1', 'arturo', subjectOf(REQUEST), `${TAG} ${REQUEST}${FOOT}`, 'task', null, VC],
  ['msg_ask_long', 'arturo', subjectOf(LONG_REQUEST), `${TAG} ${LONG_REQUEST}${FOOT}`, 'task', null, VC],
  ['msg_ask_nojournal', 'arturo', subjectOf(REQUEST), `${TAG} ${REQUEST}${FOOT}`, 'task', null, { voice_call: 'conv-missing' }],
  ['msg_ask_noturn', 'arturo', subjectOf('Shaw asked about something never relayed in that call'),
    `${TAG} Shaw asked about something never relayed in that call${FOOT}`, 'task', null, VC],
  ['msg_ask_offtopic', 'arturo', subjectOf('Shaw asked gm to check the nightly export for the billing seat.'),
    `${TAG} Shaw asked gm to check the nightly export for the billing seat.${FOOT}`, 'task', null, VC],
  ['msg_ask_old', 'arturo', subjectOf(REQUEST), `${TAG} ${REQUEST}${FOOT}`, 'task', null, { voice_call: 'conv-sample2' }],
  ['msg_ask_nostamp', 'arturo', subjectOf(REQUEST), `${TAG} ${REQUEST}${FOOT}`, 'task', null, {}],
  ['msg_ask_peer', 'peer-dev', subjectOf(REQUEST), `${TAG} ${REQUEST}${FOOT}`, 'task', null, VC],
  ['msg_ask_othersubj', 'arturo', '[voice call conv-sample1] something else entirely', `${TAG} ${REQUEST}${FOOT}`, 'task', null, VC],
  ['msg_ask_task', 'arturo', subjectOf(REQUEST), 'commissioned sample-seat: draft the release notes', 'task', null, VC],
  ['msg_ask_vcall', 'arturo', `[voice-call: thread th-sample1 call conv-sample1] ${REQUEST.slice(0, 70)}`, `${TAG} ${REQUEST}${FOOT}`, 'task', null, VC],
  ['msg_gpt_ask', 'chatgpt', 'Refresh the onboarding doc', 'Refresh the onboarding doc please', 'task', null, {}],
  ['msg_gpt_reply', 'chatgpt', 're: Refresh the onboarding doc', 'Done, refreshed.', 'reply', 'msg_seat_1', {}],
  ['msg_grok_child', 'grok-bot', 'Draft a post about the launch', 'Drafted.', 'task', 'msg_seat_2', {}],
  ['msg_grok_note', 'grok-bot', 'Posted the launch thread', 'Posted.', 'notification', null, {}],
  ['msg_grok_status', 'grok-bot', 'Bot status: ok', 'ok', 'status', null, {}],
  ['msg_grok_req', 'grok-bot', 'Shaw: restart the sample seat', 'restart it', 'task_request', null, {}],
];
{
  const db = new Database(process.env.MSG_DB_PATH!);
  db.exec('CREATE TABLE messages (id TEXT PRIMARY KEY, from_agent TEXT, to_agent TEXT, subject TEXT, body TEXT, type TEXT, parent_id TEXT, metadata TEXT)');
  for (const [id, from, subject, body, type, parent, meta] of ROWS) {
    db.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)').run(id, from, 'gm', subject, body, type, parent, JSON.stringify(meta));
  }
  db.close();
}

const { normalizeTranscript, dropWakeBatchEntries } = await import('./chat-transcript.js');
const { relayAsk, mailCarriesPersonWords } = await import('../lib/audience.js');
const { readRelayMessage } = await import('../services/queued-merge.js');
const { resolveSpokenAsk, spokenWords } = await import('../lib/spokenAsk.js');
const spoken = (conv: unknown, req: string) => resolveSpokenAsk(dir, conv, req);

const T = (s: number) => `2026-12-11T09:${String(10 + Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } });
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
const queuedLine = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'attachment', uuid, timestamp: T(s), attachment: { type: 'queued_command', prompt: text, origin: { kind: 'human' } } });
/** The router's line, as message-router.py types it (subject cut at 80; install path neutral). */
const mail = (from: string, subject: string, id = 'msg_00000000_1') =>
  `[MSG from ${from} | high] (sent 0m ago) ${subject.slice(0, 80)} — Read /tmp/agent-msg-${id}.md and act on it. To reply: python3 /opt/orchestra/msg_store.py send --from YOUR_AGENT_ID --to ${from} --type reply --subject 're: x' --body 'your reply'`;
const ask = (id: string) => mail('arturo', ROWS.find((r) => r[0] === id)![2], id);

const env = () => normalizeTranscript([
  user('p1', 0, 'start the build'), said('p2', 1, 'Started.'),
  user('v1', 10, ask('msg_ask_1')), said('v2', 11, 'The docs agent can; asking it now.\n\n⤷ quiet'),
  user('c1', 20, mail('chatgpt', 'Refresh the onboarding doc', 'msg_gpt_ask')), said('c2', 21, 'Refreshed.'),
  user('g1', 30, mail('grok-bot', 'Draft a post about the launch', 'msg_grok_child')), said('g2', 31, 'Posted the draft.'),
  user('a1', 40, mail('arturo', 'Investigate the nightly export')), said('a2', 41, 'Investigating.'),
  user('m1', 50, mail('arturo', 'ARTURO MISS call-sample2: Hey, A')), said('m2', 51, 'Miss logged.'),
  user('u1', 60, mail('arturo', '[unverified caller] Investigate the export')), said('u2', 61, 'Checked who asked.'),
  user('s1', 80, mail('peer-dev', 'build report')), said('s2', 81, 'Read it.'),
  user('w1', 90, 'thanks'), said('w2', 91, 'Welcome.'),
], 'gm', 'sid', 500, false, true);

const userLines = (e: any) => e.items.filter((i: any) => i.kind === 'text' && i.role === 'user' && String(i.text ?? '').trim());

test('a relayed ask is HIS verbatim words from the call record, labelled with the relay, in items and render_items', () => {
  const e = env();
  const it = userLines(e).find((i: any) => i.via === 'arturo');
  assert.ok(it, 'his ask is drawn');
  assert.equal(it.text, HIS, 'his own words, joined, sound tags off');
  assert.equal(it.machine, undefined, 'his words, not a machine card');
  const node = e.render_items.find((n: any) => n.kind === 'user' && n.via === 'arturo');
  assert.equal(node?.text, HIS);
  assert.equal(node.machine, undefined);
});

test("Arturo's summary is never drawn: no call record, no relay turn in it, or words that do not match = hidden", () => {
  for (const id of ['msg_ask_nojournal', 'msg_ask_noturn', 'msg_ask_offtopic', 'msg_ask_old']) {
    const e = normalizeTranscript([user('p1', 0, 'start'), said('p2', 1, 'Started.'), user('v1', 10, ask(id)),
      said('v2', 11, 'Noted.')], 'gm', 'sid', 500, false, true);
    assert.ok(!userLines(e).some((i: any) => i.via), `${id}: no "via" line`);
    const s = JSON.stringify(e);
    assert.ok(!s.includes('Shaw asked'), `${id}: Arturo's summary never reaches a client`);
    assert.ok(!s.includes('[MSG from arturo'), `${id}: nor the router line`);
  }
});

test('a long ask is drawn whole: no cut, no ellipsis', () => {
  const e = normalizeTranscript([user('p1', 0, 'start'), said('p2', 1, 'Started.'), user('v1', 10, ask('msg_ask_long')),
    said('v2', 11, 'On it.')], 'gm', 'sid', 500, false, true);
  const it = userLines(e).find((i: any) => i.via === 'arturo');
  assert.equal(it?.text, LONG);
  assert.ok(LONG.length > 900);
});

test('his words reach back to the previous action, past read-only lookups, within the span, greeting left off', () => {
  const turns = [
    { role: 'user', text: 'can you hear me okay', ts: 0 },
    { role: 'user', text: 'Hello there', ts: 100 },
    { role: 'user', text: 'Please check the release notes draft', ts: 110 },
    { role: 'tool', tool: 'knowledge', input: { query: 'notes' }, ts: 120 },
    { role: 'user', text: 'for the sample project docs agent', ts: 130 },
    { role: 'tool', tool: 'gm_command', input: { prompt: 'Shaw wants the docs agent to check the release notes draft for the sample project.' }, ts: 140 },
  ];
  assert.equal(spokenWords(turns, 'Shaw wants the docs agent to check the release notes draft for the sample project.'),
    'Please check the release notes draft for the sample project docs agent');
  const old = turns.map((t) => (t.role === 'user' && t.ts >= 100 ? { ...t, ts: t.ts - 400 } : t));
  assert.equal(spokenWords(old, 'Shaw wants the docs agent to check the release notes draft for the sample project.'), null,
    'words older than the span are not his ask');
  assert.equal(spokenWords(turns, 'not the request that was sent'), null, 'no relay turn with that request');
  assert.equal(spokenWords('nope', 'x'), null);
});

test('a "[voice" line whose message is not _ask_brain\'s is not his ask: no call stamp, another sender, another subject, a task', () => {
  for (const id of ['msg_ask_nostamp', 'msg_ask_peer', 'msg_ask_task']) {
    assert.equal(relayAsk(ask(id), readRelayMessage, spoken), null, id);
  }
  assert.equal(relayAsk(mail('arturo', subjectOf(REQUEST), 'msg_ask_othersubj'), readRelayMessage, spoken), null, 'the line names another subject');
  assert.equal(relayAsk(ask('msg_ask_1')), null, 'no store and no call record: hidden');
  assert.equal(relayAsk(ask('msg_ask_1'), () => null, spoken), null, 'unreadable store: hidden');
  assert.deepEqual(relayAsk(ask('msg_ask_1'), readRelayMessage, spoken), { via: 'arturo', ask: HIS });
  assert.deepEqual(relayAsk(`[fwd from gm] ${ask('msg_ask_1')}`, readRelayMessage, spoken), { via: 'arturo', ask: HIS });
});

test('relayAsk: replies, [FINAL], [LOOP-SUSPECT], tasks, telemetry and other relays are never his ask', () => {
  const a = ask('msg_ask_1');
  for (const line of [a.replace('| high]', '| high] [FINAL]'), a.replace('| high]', '| high] [LOOP-SUSPECT depth=3]'),
    mail('arturo', 'ARTURO TEXT CANARY FAIL: x'), mail('arturo', '[unverified device] x'), mail('arturo', 'commissioned sample-seat'),
    mail('grok-bot', 'Draft a post about the launch'), mail('chatgpt', 'Draft messaging notes'), mail('peer-dev', '[voice] x'),
    mail('grok-bot', '[voice] x'), mail('chatgpt', '[voice call call-sample6] x'), 'plain words']) {
    assert.equal(relayAsk(line, readRelayMessage, spoken), null, line.slice(0, 70));
  }
});

test('only "[voice]" or "[voice <words>]" is the voice tag, never "[voice-call: ...]" or "[voicemail]" (#901 review)', () => {
  const a = ask('msg_ask_1');
  assert.equal(relayAsk(ask('msg_ask_vcall'), readRelayMessage, spoken), null, 'a resolvable call, but not the voice tag');
  assert.equal(relayAsk(a.replace('[voice thread', '[voicemail thread'), readRelayMessage, spoken), null);
});

test('relay plumbing never reaches a client: no router line, no tag, no summary, no reply instructions', () => {
  const e = env();
  const s = JSON.stringify(e);
  for (const bit of ['[MSG from arturo', '[MSG from chatgpt', '[MSG from grok-bot', '[voice thread', 'Shaw asked', 'Answer with a msg_store']) {
    assert.ok(!s.includes(bit), bit);
  }
});

test('everything else a relay mails stays hidden: telemetry, unverified, an Arturo task, ChatGPT and Grok bot mail (#893)', () => {
  const texts = userLines(env()).map((i: any) => i.text);
  for (const hidden of ['ARTURO MISS', 'unverified caller', 'Investigate the export', 'Investigate the nightly export',
    'Refresh the onboarding doc', 'Draft a post about the launch']) {
    assert.ok(!texts.some((t: string) => t.includes(hidden)), hidden);
  }
  assert.ok(texts.some((t: string) => t.includes('build report')), "a seat's mail keeps its own line");
});

test('his relayed turn is his: its replies are for him and never fold, even on the quiet marker', () => {
  const reply = env().items.find((i: any) => i.role === 'assistant' && i.text === 'The docs agent can; asking it now.');
  assert.ok(reply);
  assert.equal(reply.fold, undefined);
  assert.equal(reply.audience, 'user');
});

test('a relayed ask typed in mid-turn is his line too', () => {
  const e = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Working.'),
    queuedLine('q1', 2, ask('msg_ask_1')), said('p3', 3, 'Asking the docs agent.'),
  ], 'gm', 'sid', 500, false, true);
  const it = userLines(e).find((i: any) => i.text === HIS);
  assert.ok(it, 'the queued relay line is drawn as his words');
  assert.equal(it.via, 'arturo');
});

test('ChatGPT / Grok bot mail is his words only when it is an unsolicited ask: not a reply, a notification or a status (gm ruling C, #902)', () => {
  const look = readRelayMessage;
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 'Refresh the onboarding doc', 'msg_gpt_ask'), look), true, 'unsolicited');
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 're: Refresh the onboarding doc', 'msg_gpt_reply'), look), false, 'type reply');
  assert.equal(mailCarriesPersonWords(mail('grok-bot', 'Draft a post about the launch', 'msg_grok_child'), look), false, 'has a parent');
  assert.equal(mailCarriesPersonWords(mail('grok-bot', 'Posted the launch thread', 'msg_grok_note'), look), false, 'a notification: seat mail');
  assert.equal(mailCarriesPersonWords(mail('grok-bot', 'Bot status: ok', 'msg_grok_status'), look), false, 'a status: seat mail');
  assert.equal(mailCarriesPersonWords(mail('grok-bot', 'Shaw: restart the sample seat', 'msg_grok_req'), look), true, 'a task_request: his ask');
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 'Refresh the onboarding doc', 'msg_gpt_ask')), false, 'no row: no evidence');
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 'Refresh the onboarding doc', 'msg_ask_1'), look), false, 'another sender\'s row');
  const e = normalizeTranscript([
    user('c1', 20, mail('chatgpt', 'Refresh the onboarding doc', 'msg_gpt_ask')), said('c2', 21, 'Refreshed.\n\n⤷ quiet'),
    user('c3', 30, mail('chatgpt', 're: Refresh the onboarding doc', 'msg_gpt_reply')), said('c4', 31, 'Thanks, closed.\n\n⤷ quiet'),
    user('w1', 40, 'thanks'), said('w2', 41, 'Welcome.'),   // the newest reply is never folded
  ], 'gm', 'sid', 500, false, true);
  const fold = (t: string) => e.items.find((i: any) => i.role === 'assistant' && i.text === t)?.fold ?? null;
  assert.equal(fold('Refreshed.'), null, 'his relayed ask: never folds');
  assert.equal(fold('Thanks, closed.'), 'machine', 'a reply to a seat: folds on the marker');
});

test("Arturo's voice-ask batch entry is dropped even with no registry: the ask is never drawn twice (#901 review)", () => {
  const entry = { agent: 'arturo', body: `${TAG} ${REQUEST}${FOOT}` };
  const keep = { agent: 'shaw', body: 'a typed message of his' };
  const reg = join(dir, 'registry.json');
  renameSync(reg, `${reg}.away`);   // no readable registry: only known daemons are hidden, so Arturo's entry was kept
  try {
    const out = dropWakeBatchEntries([{ kind: 'queued_batch', entries: [entry, keep], count: 2 }]);
    assert.deepEqual(out[0].entries, [keep]);
    assert.equal(dropWakeBatchEntries([{ kind: 'queued_batch', entries: [entry], count: 1 }]).length, 0);
    assert.equal(dropWakeBatchEntries([{ kind: 'queued_batch', entries: [{ agent: 'arturo', body: 'a task' }], count: 1 }]).length, 1,
      'other Arturo mail is not dropped by this rule');
  } finally { renameSync(`${reg}.away`, reg); }
});

test('a queued relayed ask is never dropped as covered by its batch (the batch entry is the relay mail, hidden) (#901 review)', async () => {
  const { dropQueuedCommandsCoveredByBatches } = await import('./chat-transcript.js');
  const items = [
    { kind: 'text', role: 'user', text: HIS, queued: true, via: 'arturo', uuid: 'q1' },
    { kind: 'text', role: 'user', text: 'a long typed message of his that the batch below really covers, word for word', queued: true, uuid: 'q2' },
    { kind: 'queued_batch', entries: [
      { agent: 'arturo', body: `${TAG} ${HIS}${FOOT}` },
      { agent: 'shaw', body: 'a long typed message of his that the batch below really covers, word for word' }] },
  ];
  const out = dropQueuedCommandsCoveredByBatches(items);
  assert.ok(out.some((i: any) => i.uuid === 'q1'), 'his relayed ask stays');
  assert.ok(!out.some((i: any) => i.uuid === 'q2'), 'a typed message its batch covers is still dropped');
});

test('the call record is written after the ask is delivered: a cached transcript draws his words once it lands (review r2)', async () => {
  const { normalizeTranscriptFile } = await import('./chat-transcript.js');
  const { unlinkSync } = await import('fs');
  const iso = (ms: number) => new Date(ms).toISOString();
  const now = Date.now();
  const line = (uuid: string, ms: number, role: 'user' | 'assistant', text: string) => JSON.stringify(role === 'user'
    ? { type: 'user', uuid, timestamp: iso(ms), message: { role: 'user', content: text } }
    : { type: 'assistant', uuid, timestamp: iso(ms), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
  const REQ = 'Shaw asked the docs agent to publish the sample changelog after his review.';
  const db = new Database(process.env.MSG_DB_PATH!);
  db.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)').run('msg_ask_late', 'arturo', 'gm', subjectOf(REQ), `${TAG} ${REQ}${FOOT}`,
    'task', null, JSON.stringify({ voice_call: 'conv-late' }));
  db.close();
  const log = join(dir, 'late.jsonl');
  writeFileSync(log, [line('p1', now - 60_000, 'user', 'start'), line('p2', now - 59_000, 'assistant', 'Started.'),
    line('v1', now - 30_000, 'user', mail('arturo', subjectOf(REQ), 'msg_ask_late')), line('v2', now - 29_000, 'assistant', 'Publishing it.'),
  ].join('\n') + '\n');
  const draw = () => normalizeTranscriptFile(log, 'gm', 'sid', 500, false, true).items.find((i: any) => i.via === 'arturo');
  assert.equal(draw(), undefined, 'no call record yet: hidden');
  const SAID = 'Have the docs agent publish the sample changelog once I have reviewed it.';
  journal('vc_late.json', 'conv-late', [
    { role: 'user', text: SAID, ts: now / 1000 - 40 },
    { role: 'tool', tool: 'gm_command', input: { prompt: REQ }, ts: now / 1000 - 35 },
  ]);
  try {
    assert.equal(draw()?.text, SAID, 'the same cached log, finished again once the call record moved');
  } finally { unlinkSync(join(dir, 'state', 'voice-calls', 'vc_late.json')); }
});

test('an old unresolved ask does not keep its transcript re-finishing', async () => {
  const { REFINISH } = await import('../services/transcript-log-cache.js');
  const { logItems } = await import('./chat-transcript.js');
  const old = logItems([user('p1', 0, 'start'), said('p2', 1, 'Started.'), user('v1', 10, ask('msg_ask_nojournal'))], false);
  assert.equal((old as any)[REFINISH], undefined, 'an ask from long ago is not waited on');
});

test('his words must share at least 3 content words with the request', () => {
  const turns = (text: string) => [{ role: 'user', text, ts: 10 }, { role: 'tool', tool: 'gm_command', input: { prompt: REQUEST }, ts: 20 }];
  assert.equal(spokenWords(turns('Check the release status tonight'), REQUEST), null, '1 shared word');
  assert.equal(spokenWords(turns('Check the release notes status tonight'), REQUEST), null, '2 shared words');
  assert.equal(spokenWords(turns('Check the release notes for the project tonight'), REQUEST), 'Check the release notes for the project tonight', '3');
});

test('a transcription\'s U+FFFD replacement characters are dropped from his words (gm msg_6a5624ae)', () => {
  const turns = (...texts: string[]) => [...texts.map((text, i) => ({ role: 'user', text, ts: 10 + i })),
    { role: 'tool', tool: 'gm_command', input: { prompt: REQUEST }, ts: 20 }];
  assert.equal(spokenWords(turns('Check the release notes, I figured that you\uFFFDa might', 'for the\uFFFD project tonight\uFFFD'), REQUEST),
    'Check the release notes, I figured that you a might for the project tonight');
  assert.equal(spokenWords(turns('Check the release notes', '\uFFFD\uFFFD', 'for the project tonight'), REQUEST),
    'Check the release notes for the project tonight', 'a turn that is only replacement characters is no turn');
  assert.equal(spokenWords(turns('Check the release notes [laugh\uFFFD] for the project tonight'), REQUEST),
    'Check the release notes for the project tonight', 'a sound tag with one in it is still a sound tag');
});

test('every journal of a call is tried (a server and a client journal share its conv_id), and ask_gm / async_task turns count', () => {
  journal('vc_dup_server.json', 'conv-dup', [{ role: 'user', text: 'unrelated', ts: 1 }]);
  journal('vc_client_dup.json', 'conv-dup', [
    { role: 'user', text: HIS, ts: T0 },
    { role: 'tool', tool: 'ask_gm', input: { request: REQUEST }, ts: T0 + 5 },
  ]);
  assert.equal(resolveSpokenAsk(dir, 'conv-dup', REQUEST), HIS);
  const viaTask = [{ role: 'user', text: HIS, ts: 1 }, { role: 'tool', tool: 'async_task', input: { tool_name: 'gm_command', tool_args: { prompt: REQUEST } }, ts: 2 }];
  assert.equal(spokenWords(viaTask, REQUEST), HIS);
});

test('the live stream re-reads an unchanged log once the call record lands, and sends his words (review r3)', async () => {
  const { TranscriptTailer } = await import('../services/transcript-tail.js');
  const { unlinkSync } = await import('fs');
  const iso = (ms: number) => new Date(ms).toISOString();
  const now = Date.now();
  const line = (uuid: string, ms: number, role: 'user' | 'assistant', text: string) => JSON.stringify(role === 'user'
    ? { type: 'user', uuid, timestamp: iso(ms), message: { role: 'user', content: text } }
    : { type: 'assistant', uuid, timestamp: iso(ms), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
  const REQ = 'Shaw asked the docs agent to archive the sample roadmap after the release ships.';
  const db = new Database(process.env.MSG_DB_PATH!);
  db.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)').run('msg_ask_stream', 'arturo', 'gm', subjectOf(REQ), `${TAG} ${REQ}${FOOT}`,
    'task', null, JSON.stringify({ voice_call: 'conv-stream' }));
  db.close();
  const log = join(dir, 'stream.jsonl');
  // The relay journals its turn when the call's turn ends: by then the seat may have written a whole turn after the ask
  // (grok r4), so the resolved line is well above the window's tail.
  const work = Array.from({ length: 12 }, (_, k) => line(`w${k}`, now - 28_000 + k * 100, 'assistant', `Step ${k} of the archive.`));
  writeFileSync(log, [line('p1', now - 60_000, 'user', 'start'), line('p2', now - 59_000, 'assistant', 'Started.'),
    line('v1', now - 30_000, 'user', mail('arturo', subjectOf(REQ), 'msg_ask_stream')), line('v2', now - 29_000, 'assistant', 'Archiving it.'),
    ...work, line('v9', now - 20_000, 'assistant', 'Archived.'),
  ].join('\n') + '\n');
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: log, sid: 'stream' }) });
  const got: any[] = [];
  t.subscribe((ev: any) => got.push(ev));
  const via = () => got[got.length - 1]?.items?.find((i: any) => i.via === 'arturo');
  assert.equal(via(), undefined, 'no call record yet: hidden');
  t.tick();
  const before = got.length;
  const SAID = 'Have the docs agent archive the sample roadmap once the release ships.';
  journal('vc_stream.json', 'conv-stream', [
    { role: 'user', text: SAID, ts: now / 1000 - 40 },
    { role: 'tool', tool: 'gm_command', input: { prompt: REQ }, ts: now / 1000 - 35 },
  ]);
  try {
    t.tick();
    assert.ok(got.length > before, 'the stream sent something although the log did not grow');
    assert.equal(via()?.text, SAID, 'his words reach the stream, though 13 items follow the ask');
    assert.equal(got[got.length - 1].type, 'snapshot', 'a line above the tail goes out as a snapshot');
  } finally { unlinkSync(join(dir, 'state', 'voice-calls', 'vc_stream.json')); }
});

test('an unresolved ask keeps its log re-finishing for 15 minutes from its line, then stops', async () => {
  const { REFINISH } = await import('../services/transcript-log-cache.js');
  const { logItems, RELAY_PENDING_MS } = await import('./chat-transcript.js');
  const at = (ms: number) => JSON.stringify({ type: 'user', uuid: `u${ms}`, timestamp: new Date(ms).toISOString(),
    message: { role: 'user', content: ask('msg_ask_nojournal') } });
  const now = Date.now();
  const recent = logItems([user('p1', 0, 'start'), said('p2', 1, 'Started.'), at(now - RELAY_PENDING_MS + 60_000)], false);
  assert.equal(typeof (recent as any)[REFINISH], 'function', 'a recent unresolved ask is waited on');
  const stale = logItems([user('p1', 0, 'start'), said('p2', 1, 'Started.'), at(now - RELAY_PENDING_MS - 60_000)], false);
  assert.equal((stale as any)[REFINISH], undefined, 'past the window it is not');
});
