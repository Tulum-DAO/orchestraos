/**
 * The head cut on tail-first pages: a page and the live stream read a CHUNK of the log (services/transcript-log-cache.ts),
 * and a chunk cannot see the hold phase it may start in. Every page must equal the whole-file build's, whether the
 * promotion falls inside the first tail window, below it, or is not known at all; and every cursor form resolves to
 * the same place or says "unknown cursor", never the wrong items:
 *   `~@<offset>~<uuid>` (a line cursor) names its log line, so the cut moves nothing it names; one that names a line
 *       the cut left out is unknown.
 *   `~<uuid>` resolves to that item, unknown when the cut left it out.
 *   `~#h1.<index>` (a position cursor) counts places in the view as cut; a bare `~#<index>` is from before the cut.
 *
 * Run: npx tsx --test src/routes/chat-transcript.headcut-tail.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, readFileSync, appendFileSync, renameSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const SWAP = '2026-11-20T08:00:00Z';
const root = testTmpDir('transcript-headcut-tail-');
const home = join(root, 'home');
const orch = join(root, 'orch');
const projects = join(home, '.claude', 'projects', '-repo');
mkdirSync(projects, { recursive: true });
mkdirSync(join(orch, 'state', 'agents'), { recursive: true });
process.env.HOME = home;
process.env.ORCHESTRA_DIR = orch;
process.env.MSG_DB_PATH = join(orch, 'no-tasks.db');   // no msg_store: nothing merged
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}

// Three seats, one generation each (never real tmux sessions on any box):
//   INSIDE  promoted with a short hold phase: the takeover lies inside the first tail window.
//   BELOW   promoted with a long chat after the takeover: the first tail window starts after the promotion.
//   NONE    no promotion time: nothing is cut.
const SEATS = {
  inside: { seat: 'zz-ht-inside', sid: '66666666-2222-4333-8444-000000000001', promoted: SWAP, after: 4 },
  below: { seat: 'zz-ht-below', sid: '66666666-2222-4333-8444-000000000002', promoted: SWAP, after: 40 },
  none: { seat: 'zz-ht-none', sid: '66666666-2222-4333-8444-000000000003', promoted: null, after: 4 },
  // LATE: its promote wake and recap, a long chat, then a SECOND promote wake: only the first is the promotion's, so
  // the second turn is left out whole. A tail chunk that starts after the first cannot tell which is first alone.
  late: { seat: 'zz-ht-late', sid: '66666666-2222-4333-8444-000000000004', promoted: SWAP, after: 30 },
  // FWD: its hold phase holds a forwarded mail turn (a person's turn to the audience pass, never the takeover) and its
  // chat is mail alone: every reply's exchange, and whether the newest reply is drawn, come from that hold-phase turn,
  // which a chunk that starts after it cannot see.
  fwd: { seat: 'zz-ht-fwd', sid: '66666666-2222-4333-8444-000000000005', promoted: SWAP, after: 0 },
  // DIGEST: one operator turn, then many turns a queue digest opened (a beat wake: its line emptied, its turn kept). An
  // emptied line is no person's turn: a chunk of digest turns alone must still read the operator's turn below it.
  digest: { seat: 'zz-ht-digest', sid: '66666666-2222-4333-8444-000000000006', promoted: SWAP, after: 1 },
  // NOLATE: LATE's log with no promotion time: the log's first promote turn is the one settled, which a chunk that
  // starts after it cannot tell alone either.
  nolate: { seat: 'zz-ht-nolate', sid: '66666666-2222-4333-8444-000000000007', promoted: null, after: 30 },
  // REPLACED: BELOW's shape; its log is later replaced in place (a rename over it) by one with a shorter hold phase.
  replaced: { seat: 'zz-ht-replaced', sid: '66666666-2222-4333-8444-000000000008', promoted: SWAP, after: 40 },
  // HOOKS: BELOW's shape with Stop-hook continuations (isMeta lines: a marker each, gone before anything is sent) after
  // every reply: a chunk holds more items than the chat it shows.
  hooks: { seat: 'zz-ht-hooks', sid: '66666666-2222-4333-8444-000000000009', promoted: SWAP, after: 40 },
  // QUEUED: LATE's log with a message queued mid-turn just before the second promote wake, its line stamped before the
  // promotion: a chunk that starts there has no line after the promotion before the wake.
  queued: { seat: 'zz-ht-queued', sid: '66666666-2222-4333-8444-00000000000a', promoted: SWAP, after: 30 },
  // GROW: a short log with no promote wake yet; later it grows past a tail window and its first promote wake lands.
  grow: { seat: 'zz-ht-grow', sid: '66666666-2222-4333-8444-00000000000b', promoted: SWAP, after: 2 },
  // WAITING: promoted, but every turn after the promotion is still a machine wake: no takeover yet, nothing shown.
  waiting: { seat: 'zz-ht-waiting', sid: '66666666-2222-4333-8444-00000000000c', promoted: SWAP, after: 0 },
  // HELDQ: a message typed to the green while it read its init file (a queued copy), written as a real turn well after:
  // the whole log drops the copy, so the chat starts at the real turn, which a head read that stops between them lacks.
  heldq: { seat: 'zz-ht-heldq', sid: '66666666-2222-4333-8444-00000000000d', promoted: SWAP, after: 4 },
  // PENDQ: a log that so far ENDS in the green's init read with a message queued in it: the copy is the takeover for
  // now; later its real turn is written, and the chat starts there.
  pendq: { seat: 'zz-ht-pendq', sid: '66666666-2222-4333-8444-00000000000e', promoted: SWAP, after: 0 },
} as const;
{
  const db = new Database(join(orch, 'state', 'orchestra-registry.db'));
  db.exec(`CREATE TABLE lineages (root TEXT PRIMARY KEY, tier TEXT, runtime TEXT, reports_to TEXT,
             always_on INTEGER, purpose TEXT, machine TEXT, cwd TEXT);
           CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INTEGER, session_id TEXT,
             conversation_path TEXT, model TEXT, spawned_at TEXT, spawned_by TEXT, promoted_at TEXT,
             promoted_by TEXT, retired_at TEXT, resume_command TEXT, note TEXT);
           CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER, tmux_session TEXT, status TEXT);`);
  let id = 0;
  for (const s of Object.values(SEATS)) {
    id++;
    db.prepare('INSERT INTO lineages (root, cwd) VALUES (?, ?)').run(s.seat, '/repo');
    db.prepare('INSERT INTO generations (id, root, generation, session_id, promoted_at, retired_at) VALUES (?,?,?,?,?,?)')
      .run(id, s.seat, 3, s.sid, s.promoted, null);
    db.prepare("INSERT INTO canonical VALUES (?, ?, ?, 'online')").run(s.seat, id, s.seat);
  }
  db.close();
}

let seq = 0;
/** Seconds from 07:00 (the hold phase) or from 08:00:30 (after the promotion). */
const at = (base: string, n: number) => new Date(Date.parse(base) + n * 1000).toISOString();
const filler = 'x'.repeat(700);
const user = (uuid: string, ts: string, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: ts, message: { role: 'user', content: text } });
const say = (uuid: string, ts: string, text: string, tool = false) => JSON.stringify({
  type: 'assistant', uuid, timestamp: ts,
  message: { id: `m-${uuid}`, role: 'assistant', model: 'claude-opus-5-5', content: tool
    ? [{ type: 'text', text }, { type: 'tool_use', id: `t-${uuid}`, name: 'Bash', input: { command: 'true' } }]
    : [{ type: 'text', text }] },
});
const result = (uuid: string, ts: string, forUuid: string) => JSON.stringify({ type: 'user', uuid, timestamp: ts,
  message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: `t-${forUuid}`, content: `ok ${filler}` }] } });
const hook = (uuid: string, ts: string) => JSON.stringify({ type: 'user', isMeta: true, uuid, timestamp: ts,
  message: { role: 'user', content: 'Stop hook feedback: continue' } });
const mail = (from: string, body: string) => `[MSG from ${from} | high] (sent 0m ago) ${body} — Read /tmp/agent-msg-x.md and act on it.`;

/** The router's line for the promote notice (lib/audience.ts promoteWake, shape a). */
const promote = (id: string) => `[MSG from identity-store | critical] (sent 0m ago) [PROMOTE] you are canonical — verify against the DB — Read /tmp/agent-msg-${id}.md and act on it.`;

/** A green's hold phase (its brief, hydrate digests and its answers to them, all machine), then `after` operator turns;
 *  `late`: the promote wake's turn first, and a second promote wake's turn after the operator turns. */
function seatLog(seat: string, after: number, late = false, kind = ''): string[] {
  const hold0 = '2026-11-20T07:00:00Z';
  const lines = [user('h-brief', at(hold0, 0), `You are ${seat}. Read /tmp/agent-init-${seat}.md and follow all instructions in it.`),
    say('h-read', at(hold0, 5), `Reading the init file. ${filler}`, true), result('h-readr', at(hold0, 6), 'h-read')];
  if (kind === 'pendq') {
    for (let i = 0; i < 20; i++) lines.push(say(`h-b${i}`, at(hold0, 10 + i * 3), `reading part ${i}`, true), result(`h-br${i}`, at(hold0, 11 + i * 3), `h-b${i}`));
    lines.push(JSON.stringify({ type: 'attachment', uuid: 'h-q', timestamp: at(hold0, 80),
      attachment: { type: 'queued_command', prompt: 'are you up?', origin: { kind: 'human' } } }));
    for (let i = 20; i < 24; i++) lines.push(say(`h-b${i}`, at(hold0, 81 + i), `reading part ${i}`, true), result(`h-br${i}`, at(hold0, 82 + i), `h-b${i}`));
    return lines;
  }
  if (kind === 'heldq') {
    const t = (n: number) => at(hold0, 10 + n);
    for (let i = 0; i < 34; i++) {
      if (i === 5) {
        lines.push(JSON.stringify({ type: 'attachment', uuid: 'h-q', timestamp: t(i * 3),
          attachment: { type: 'queued_command', prompt: 'are you up?', origin: { kind: 'human' } } }));
      }
      lines.push(say(`h-b${i}`, t(i * 3 + 1), `reading part ${i}`, true), result(`h-br${i}`, t(i * 3 + 2), `h-b${i}`));
    }
    lines.push(user('h-r', at(hold0, 300), 'are you up?'), say('h-rc', at(hold0, 301), `Yes, reading in. ${filler}`));
  }
  if (kind === 'fwd') {
    lines.push(user('h-fwd', at(hold0, 30), `[fwd from peer] ${mail('lineage-daemon', `[WAL DELTA] hydrate from ${seat} blue 0`)}`),
      say('h-fwdc', at(hold0, 31), `Forwarded digest read. ${filler}`));
  }
  for (let i = 0; i < 12; i++) {
    lines.push(user(`h-wal${i}`, at(hold0, 60 + i * 60), mail('lineage-daemon', `[WAL DELTA] hydrate from ${seat} blue ${i}`)),
      say(`h-ans${i}`, at(hold0, 61 + i * 60), `Hydrate ${i} taken in. ${filler}`, true), result(`h-ansr${i}`, at(hold0, 62 + i * 60), `h-ans${i}`));
  }
  const live0 = '2026-11-20T08:00:30Z';
  if (late) {
    lines.push(user('w-1', '2026-11-20T08:00:05Z', promote('m1')), say('w-1a', '2026-11-20T08:00:06Z', 'Checking the registry.', true),
      result('w-1r', '2026-11-20T08:00:07Z', 'w-1a'), say('w-1c', '2026-11-20T08:00:08Z', `I am the live seat now. ${filler}`));
  }
  for (let i = 0; i < after; i++) {
    lines.push(user(`p-u${i}`, at(live0, i * 30), `question ${i} ${filler}`),
      say(`p-a${i}`, at(live0, i * 30 + 1), `working on ${i}`, true), result(`p-r${i}`, at(live0, i * 30 + 2), `p-a${i}`),
      say(`p-c${i}`, at(live0, i * 30 + 3), `answer ${i} ${filler}`));
    if (kind === 'hooks') for (let j = 0; j < 3; j++) lines.push(hook(`p-k${i}.${j}`, at(live0, i * 30 + 4 + j)));
  }
  const hydrate = (i: number, t: string) => [user(`h-wal${i}`, t, mail('lineage-daemon', `[WAL DELTA] hydrate from ${seat} blue ${i}`)),
    say(`h-ans${i}`, at(t, 1), `Hydrate ${i} taken in. ${filler}`, true), result(`h-ansr${i}`, at(t, 2), `h-ans${i}`)];
  if (kind === 'waiting') for (let i = 12; i < 52; i++) lines.push(...hydrate(i, at(live0, (i - 12) * 60)));
  if (kind === 'fwd') {
    lines.push(user('m-1', at(live0, 0), mail('peer', 'status?')), say('m-1c', at(live0, 1), 'status ok'),
      user('m-2', at(live0, 60), `[QUEUE-DIGEST] 1 pending message(s) for ${seat} older than 30s — batch-process now`),
      say('m-2c', at(live0, 61), 'queue drained\n\n⤷ quiet'));   // quiet: the chunk edge must keep its fold
  }
  if (kind === 'digest') {
    for (let i = 0; i < 30; i++) {
      const t = at(live0, 600 + i * 60);
      lines.push(user(`d-u${i}`, t, `[QUEUE-DIGEST] 2 pending message(s) for ${seat} older than 300s — batch-process now`),
        say(`d-a${i}`, at(t, 1), `reading ${i}`, true), result(`d-r${i}`, at(t, 2), `d-a${i}`), say(`d-c${i}`, at(t, 3), `digest ${i} done ${filler}`));
    }
  }
  if (late) {
    const t = at(live0, after * 30 + 60);
    if (kind === 'queued') {
      lines.push(JSON.stringify({ type: 'attachment', uuid: 'q-old', timestamp: '2026-11-20T07:30:00Z',
        attachment: { type: 'queued_command', prompt: `a message typed while it worked ${filler}`, origin: { kind: 'human' } } }));
    }
    lines.push(user('w-2', t, promote('m2')), say('w-2a', at(t, 1), 'Checking the registry again.', true),
      result('w-2r', at(t, 2), 'w-2a'), say('w-2c', at(t, 3), `Still the live seat. ${filler}`),
      user('p-z', at(t, 30), `one more question ${filler}`), say('p-zc', at(t, 31), 'One more answer.'));
  }
  seq += lines.length;
  return lines;
}
const paths: Record<string, string> = {};
for (const [k, s] of Object.entries(SEATS)) {
  paths[k] = join(projects, `${s.sid}.jsonl`);
  writeFileSync(paths[k], seatLog(s.seat, s.after, k === 'late' || k === 'nolate' || k === 'queued', k).join('\n') + '\n');
  writeFileSync(join(orch, 'state', 'agents', `${s.seat}.json`), JSON.stringify({ session_id: s.sid, cwd: '/repo' }));
}

const { default: router, tailFirstForTests, normalizeTranscriptFile } = await import('./chat-transcript.js');
const { clearLogCache, logCacheBytesRead } = await import('../services/transcript-log-cache.js');
const { clearFirstPageCache } = await import('../services/transcript-first-page-cache.js');
const fresh = () => { clearLogCache(); clearFirstPageCache(); };

async function withServer<T>(seat: string, fn: (get: (q: string) => Promise<any>) => Promise<T>): Promise<T> {
  const express = (await import('express')).default;
  const a = express();
  a.use('/api/agents', router);
  const server = a.listen(0);
  try {
    const base = `http://127.0.0.1:${(server.address() as any).port}/api/agents/${seat}/transcript`;
    return await fn(async (q) => (await fetch(`${base}${q}`)).json());
  } finally {
    server.close();
  }
}

/** The first page, then every older page back to the start: every item, oldest first. */
async function walkAll(get: (q: string) => Promise<any>, first: number, limit: number): Promise<any[]> {
  const pages: any[] = [];
  let page = await get(`?limit=${first}`);
  pages.unshift(page);
  for (let n = 0; page.has_older && n < 500; n++) {
    page = await get(`?before=${encodeURIComponent(page.oldest_id)}&limit=${limit}`);
    assert.equal(page.error, undefined, `page ${n + 1}: ${page.error}`);
    pages.unshift(page);
  }
  assert.equal(page.has_older, false);
  return pages.flatMap((p) => p.items);
}

const ids = (items: any[]) => items.map((it) => String(it.uuid));
/** Whole items, not their ids, as the JSON a client gets (key order too): a tag, a text or a flag that differs is a
 *  different page. `ref` names the chunk's position (a cursor), which a chunk numbers its own way. */
const whole = (items: any[]) => items.map(({ ref, ...rest }) => JSON.stringify(rest));
const isHold = (u: string) => u.startsWith('h-');

for (const [k, s] of Object.entries(SEATS)) {
  test(`${k}: every page and the live stream equal the whole-file build, at every chunk size`, async () => {
    await withServer(s.seat, async (get) => {
      tailFirstForTests({ want0: Number.POSITIVE_INFINITY });
      fresh();
      const oracle = await walkAll(get, 6, 5);
      const stream = (n: number) => whole(normalizeTranscriptFile(paths[k], s.seat, s.sid, n, false, false, false, false, true).items);
      const streamOracle = stream(500);
      // A window of n items: the whole-file read's, item for item (a shorter one would read as the whole log).
      const window = (n: number, tailFirst: boolean) =>
        whole(normalizeTranscriptFile(paths[k], s.seat, s.sid, n, false, false, false, false, tailFirst).items);
      const windows = [10, 25, 60].map((n) => window(n, false));
      if (k === 'late') {
        // The first promote turn opens the chat (no verdict: its final reply is kept); the second is left out whole.
        assert.ok(!ids(oracle).some(isHold), 'precondition: the whole-file build cuts the hold phase');
        assert.deepEqual(ids(oracle).slice(0, 4), ['w-1', 'w-1a', 'w-1r', 'w-1c']);
        assert.ok(!ids(oracle).some((u) => u.startsWith('w-2')), 'precondition: the second promote turn is left out');
        assert.ok(ids(oracle).includes('p-zc'));
      } else if (k === 'queued') {
        assert.ok(ids(oracle).includes('q-old') && ids(oracle).includes('w-1c'), 'precondition: the queued message and the first promote turn');
        assert.ok(!ids(oracle).some((u) => u.startsWith('w-2')), 'precondition: the second promote turn is left out');
      } else if (k === 'nolate') {
        assert.ok(ids(oracle).includes('h-brief'), 'precondition: no promotion time, no cut');
        assert.ok(ids(oracle).includes('w-1c'), 'precondition: the first promote turn keeps its final reply');
        assert.ok(!ids(oracle).some((u) => u.startsWith('w-2')), 'precondition: the second promote turn is left out');
      } else if (k === 'pendq') {
        assert.equal(ids(oracle)[0], 'h-q', 'precondition: the queued copy is the takeover until its real turn is written');
      } else if (k === 'heldq') {
        assert.deepEqual(ids(oracle).slice(0, 2), ['h-r', 'h-rc'], 'precondition: the chat starts at the real turn of the queued copy');
        assert.ok(!ids(oracle).includes('h-q'), 'precondition: the copy is dropped for its real turn');
      } else if (k === 'waiting') {
        assert.deepEqual(ids(oracle), [], 'precondition: no takeover yet, nothing shown');
      } else if (k === 'fwd') {
        // Mail alone after the promotion: its reply is the strip, in the forwarded turn's exchange (the whole log has a
        // person's turn, so the newest reply is not drawn for want of one).
        assert.deepEqual(ids(oracle), ['m-1', 'm-1c', 'm-2', 'm-2c'], 'precondition: the chat is the mail turn and a digest turn');
        assert.equal(oracle[2].wake, 'beat', 'precondition: the digest line is a beat wake (emptied after tagging)');
        assert.equal(oracle[3].audience, 'agent', 'precondition: the newest reply is not drawn (the log has a person\'s turn)');
        assert.equal(oracle[1].audience, 'agent', 'precondition: the mail reply is the strip');
        assert.equal(oracle[1].exchange, 'h-fwd', 'precondition: in the hold-phase turn\'s exchange');
      } else if (k === 'digest') {
        assert.equal(ids(oracle)[0], 'p-u0');
        const last = oracle[oracle.length - 1];
        assert.equal(last.uuid, 'd-c29');
        assert.equal(last.audience, 'agent', 'precondition: a digest turn\'s reply is the strip');
        assert.equal(last.exchange, 'p-u0', 'precondition: in the operator\'s exchange');
      } else if (s.promoted) {
        assert.ok(!ids(oracle).some(isHold), 'precondition: the whole-file build cuts the hold phase');
        assert.equal(ids(oracle)[0], 'p-u0', 'the chat opens on the first turn after the promotion');
      } else {
        // No promotion time: nothing is cut at a takeover (the brief and the init read stay); the hydrate turns are
        // machine wakes, which leave whatever the promotion (hideWakes).
        assert.ok(ids(oracle).includes('h-brief') && ids(oracle).includes('h-read'), 'precondition: no promotion time, no cut');
        assert.ok(!ids(oracle).includes('h-ans0'), 'precondition: a hydrate turn is a machine wake');
      }
      for (const want0 of [16 * 1024, 4 * 1024, 1024]) {
        tailFirstForTests({ want0 });
        fresh();
        assert.deepEqual(whole(await walkAll(get, 6, 5)), whole(oracle), `pages at want0 ${want0}`);
        fresh();
        assert.deepEqual(whole(await walkAll(get, 2, 3)), whole(oracle), `pages of 2/3 at want0 ${want0}`);
        fresh();
        assert.deepEqual(stream(500), streamOracle, `stream at want0 ${want0}`);
        assert.deepEqual(stream(4), streamOracle.slice(-stream(4).length), `a short stream window at want0 ${want0}`);
        [10, 25, 60].forEach((n, i) => {
          fresh();
          assert.deepEqual(window(n, true), windows[i], `a stream window of ${n} at want0 ${want0}`);
        });
      }
      tailFirstForTests({ want0: 256 * 1024 });
    });
  });
}

test('precondition: the chunk sizes put the takeover inside the first window for one seat and below it for the other', () => {
  const size = (k: string) => readFileSync(paths[k]).length;
  const holdBytes = (k: string) => readFileSync(paths[k], 'utf-8').split('\n').filter((l) => l.includes('"h-')).join('\n').length;
  assert.ok(holdBytes('inside') < size('inside') && size('inside') - holdBytes('inside') < 16 * 1024 && size('inside') > 16 * 1024,
    'INSIDE: a 16 KiB tail starts in the hold phase');
  assert.ok(size('below') - holdBytes('below') > 16 * 1024, 'BELOW: a 16 KiB tail starts after the takeover');
  assert.ok(size('fwd') - lineOffset(paths.fwd, 'h-fwdc') > 16 * 1024 && size('fwd') - holdBytes('fwd') < 16 * 1024,
    'FWD: a 16 KiB tail holds the takeover and starts after the forwarded turn');
  const q = lineOffset(paths.heldq, 'h-q'), r = lineOffset(paths.heldq, 'h-r');
  assert.ok(q < 16 * 1024 && r > 32 * 1024, 'HELDQ: the first head read holds the queued copy, not its real turn');
  const digestLines = readFileSync(paths.digest, 'utf-8').split('\n').filter((l) => l.includes('"d-')).join('\n').length;
  assert.ok(digestLines > 16 * 1024, 'DIGEST: a 16 KiB tail holds digest turns alone');
});

/** The byte offset of the line holding `uuid` in `path`. */
function lineOffset(path: string, uuid: string): number {
  const raw = readFileSync(path, 'utf-8');
  const i = raw.indexOf(`"uuid":"${uuid}"`);
  return Buffer.byteLength(raw.slice(0, raw.lastIndexOf('\n', i) + 1), 'utf-8');
}

test('cursor forms: a line cursor and a uuid cursor resolve as before; one naming a cut line is unknown', async () => {
  const s = SEATS.inside;
  await withServer(s.seat, async (get) => {
    for (const want0 of [Number.POSITIVE_INFINITY, 4 * 1024]) {
      tailFirstForTests({ want0 });
      fresh();
      const kept = `${s.sid}~@${lineOffset(paths.inside, 'p-u2')}~p-u2`;
      const page = await get(`?before=${encodeURIComponent(kept)}&limit=50`);
      assert.equal(page.error, undefined, `want0 ${want0}`);
      assert.deepEqual(ids(page.items), ['p-u0', 'p-a0', 'p-a0', 'p-r0', 'p-c0', 'p-u1', 'p-a1', 'p-a1', 'p-r1', 'p-c1']);
      // An older server's line cursor at a hold-phase line: the cut left that line out, so it is unknown.
      const cut = `${s.sid}~@${lineOffset(paths.inside, 'h-wal3')}~h-wal3`;
      assert.equal((await get(`?before=${encodeURIComponent(cut)}&limit=5`)).error, 'unknown cursor', `want0 ${want0}`);
      assert.equal((await get(`?before=${encodeURIComponent(`${s.sid}~h-ans3`)}&limit=5`)).error, 'unknown cursor');
      assert.deepEqual(ids((await get(`?before=${encodeURIComponent(`${s.sid}~p-u1`)}&limit=50`)).items),
        ['p-u0', 'p-a0', 'p-a0', 'p-r0', 'p-c0']);
    }
    tailFirstForTests({ want0: 256 * 1024 });
  });
});

test('cursor forms: a position cursor is versioned; a bare one is from before the cut and unknown', async () => {
  const s = SEATS.inside;
  await withServer(s.seat, async (get) => {
    fresh();
    // Position 3 of the cut view is p-r0; without the cut it was a hold-phase line.
    const now = await get(`?before=${encodeURIComponent(`${s.sid}~#h1.3`)}&limit=50`);
    assert.equal(now.error, undefined);
    assert.deepEqual(ids(now.items), ['p-u0', 'p-a0', 'p-a0']);
    assert.equal((await get(`?before=${encodeURIComponent(`${s.sid}~#3`)}&limit=5`)).error, 'unknown cursor');
    assert.equal((await get(`?before=${encodeURIComponent(`${s.sid}~#h0.3`)}&limit=5`)).error, 'unknown cursor');
  });
});

test('a stream id from before the head cut gets a snapshot, never a delta at a count the cut moved', async () => {
  const { TranscriptTailer } = await import('../services/transcript-tail.js');
  const s = SEATS.inside;
  fresh();
  const make = () => new TranscriptTailer({
    agentId: s.seat, resolve: () => ({ path: paths.inside, sid: s.sid }),
    interrupted: { read: () => [], sig: () => '' }, windowGone: () => false,
  });
  const first: any[] = [];
  make().subscribe((ev) => first.push(ev));
  assert.equal(first.length, 1);
  assert.equal(first[0].type, 'snapshot');
  const id = String(first[0].id);
  const seq = Number(id.slice(id.lastIndexOf(':') + 1));
  assert.ok(id.startsWith(`${s.sid}~`), `an id names the cut it counts in: ${id}`);
  // An id this server sent resumes (nothing missed: no event).
  const again: any[] = [];
  make().subscribe((ev) => again.push(ev), id);
  assert.equal(again.length, 0);
  // The same count in the form a server without the cut sent (`<sid>:<n>`, counting the hold phase too): its count
  // names another place, so it is a snapshot, whatever the number.
  let renewed = '';
  for (const n of [seq, seq - 3, seq + 30]) {
    const old: any[] = [];
    make().subscribe((ev) => old.push(ev), `${s.sid}:${n}`);
    assert.equal(old.length, 1, `pre-cut id ${n}`);
    assert.equal(old[0].type, 'snapshot', `pre-cut id ${n}`);
    renewed = String(old[0].id);
  }
  // That snapshot is the only one: the client resumes with the id it carries, and gets deltas from then on.
  assert.equal(renewed, id, 'the snapshot carries the new form');
  appendFileSync(paths.inside, [user('p-new', at('2026-11-20T12:00:00Z', 0), `a new question ${filler}`),
    say('p-newc', at('2026-11-20T12:00:00Z', 1), 'A new answer.')].join('\n') + '\n');
  const next: any[] = [];
  make().subscribe((ev) => next.push(ev), renewed);
  assert.equal(next.length, 1, 'one event on the resume');
  assert.equal(next[0].type, 'delta', 'a delta, not a second snapshot');
  assert.deepEqual(ids(next[0].items), ['p-new', 'p-newc']);
});

test('a log replaced in place (another file at the same path) is cut at its own takeover, not the old one\'s', async () => {
  const s = SEATS.replaced;
  await withServer(s.seat, async (get) => {
    tailFirstForTests({ want0: 4 * 1024 });
    fresh();
    assert.equal(ids(await walkAll(get, 6, 5))[0], 'p-u0', 'precondition: the old log is cut and kept');
    // One hydrate turn fewer (the takeover's line moves up) and more chat after it (the file is longer).
    const gone = (l: string) => /"(?:h-wal11|h-ans11|h-ansr11)"/.test(l);
    const next = seatLog(s.seat, 44).filter((l) => !gone(l));
    const tmp = `${paths.replaced}.next`;
    writeFileSync(tmp, next.join('\n') + '\n');
    renameSync(tmp, paths.replaced);
    tailFirstForTests({ want0: Number.POSITIVE_INFINITY });
    fresh();
    const oracle = await walkAll(get, 6, 5);
    assert.equal(ids(oracle)[0], 'p-u0', 'precondition: the new log opens on its first turn after the promotion');
    tailFirstForTests({ want0: 4 * 1024 });
    fresh();
    assert.deepEqual(whole(await walkAll(get, 6, 5)), whole(oracle));
    tailFirstForTests({ want0: 256 * 1024 });
  });
});

test('a chunk that starts at a line stamped before the promotion still settles the log\'s first promote turn, not its own', async () => {
  const s = SEATS.queued;
  const want = readFileSync(paths.queued).length - lineOffset(paths.queued, 'q-old');
  const read = (n: number, tailFirst: boolean) =>
    whole(normalizeTranscriptFile(paths.queued, s.seat, s.sid, n, false, false, false, false, tailFirst).items);
  await withServer(s.seat, async (get) => {
    for (const n of [4, 8]) {
      tailFirstForTests({ want0: Number.POSITIVE_INFINITY });
      fresh();
      const oracle = { stream: read(n, false), page: whole((await get(`?limit=${n}`)).items) };
      // The chunk starts at the queued line: its first time is before the promotion.
      tailFirstForTests({ want0: want });
      fresh();
      assert.deepEqual(read(n, true), oracle.stream, `stream window of ${n}`);
      fresh();
      assert.deepEqual(whole((await get(`?limit=${n}`)).items), oracle.page, `first page of ${n}`);
    }
    tailFirstForTests({ want0: 256 * 1024 });
  });
});

test('a promote wake that lands after the head was read without one is the log\'s first promote turn', async () => {
  const s = SEATS.grow;
  await withServer(s.seat, async (get) => {
    tailFirstForTests({ want0: 1024 });
    fresh();
    assert.equal(ids(await walkAll(get, 6, 5))[0], 'p-u0', 'precondition: the head is read (no promote wake yet)');
    // More than a tail window of turns after the promotion, then the promote wake's turn and a question.
    const t0 = '2026-11-20T09:00:00Z';
    const more: string[] = [];
    for (let i = 0; i < 12; i++) {
      more.push(user(`g-u${i}`, at(t0, i * 30), `later question ${i} ${filler}`), say(`g-c${i}`, at(t0, i * 30 + 1), `later answer ${i} ${filler}`));
    }
    const t1 = at(t0, 600);
    more.push(user('w-1', t1, promote('m1')), say('w-1a', at(t1, 1), 'Checking the registry.', true),
      result('w-1r', at(t1, 2), 'w-1a'), say('w-1c', at(t1, 3), `I am the live seat now. ${filler}`),
      user('p-z', at(t1, 30), `one more question ${filler}`), say('p-zc', at(t1, 31), 'One more answer.'));
    appendFileSync(paths.grow, more.join('\n') + '\n');
    tailFirstForTests({ want0: Number.POSITIVE_INFINITY });
    fresh();
    const oracle = await walkAll(get, 6, 5);
    assert.ok(ids(oracle).includes('w-1c'), 'precondition: the first promote turn keeps its final reply');
    tailFirstForTests({ want0: 4 * 1024 });
    fresh();
    assert.deepEqual(whole(await walkAll(get, 6, 5)), whole(oracle));
    tailFirstForTests({ want0: 256 * 1024 });
  });
});

test('a log with no takeover yet reads only what it appended when it grows, not its head again', async () => {
  const s = SEATS.waiting;
  assert.ok(readFileSync(paths.waiting).length > 64 * 1024, 'precondition: the head read takes more than two steps');
  await withServer(s.seat, async (get) => {
    tailFirstForTests({ want0: 1024 });
    fresh();
    assert.deepEqual((await get('?limit=6')).items, [], 'precondition: nothing shown');
    // The first growth reads the log whole once (the head's cache was cleared above: the page kept a tail chunk only),
    // never the head again in doubling steps on top; after that, only what was appended.
    for (let i = 0; i < 4; i++) {
      const added = [user(`h-wal${60 + i}`, at('2026-11-20T09:00:00Z', i * 60), mail('lineage-daemon', `[WAL DELTA] hydrate from ${s.seat} blue ${60 + i}`)),
        say(`h-ans${60 + i}`, at('2026-11-20T09:00:00Z', i * 60 + 1), 'Taken in.')].join('\n') + '\n';
      appendFileSync(paths.waiting, added);
      const before = logCacheBytesRead();
      assert.deepEqual((await get('?limit=6')).items, []);
      const read = logCacheBytesRead() - before;
      const cap = i === 0 ? readFileSync(paths.waiting).length * 1.25 : 8 * 1024;
      assert.ok(read < cap, `growth ${i}: ${added.length} bytes appended, ${read} bytes read`);
    }
    tailFirstForTests({ want0: 256 * 1024 });
  });
});

test('a queued copy that is the takeover for now gives way to its real turn when that is written', async () => {
  const s = SEATS.pendq;
  await withServer(s.seat, async (get) => {
    tailFirstForTests({ want0: 4 * 1024 });
    fresh();
    assert.equal(ids(await walkAll(get, 6, 5))[0], 'h-q', 'precondition: the copy opens the chat for now');
    const more: string[] = [];
    for (let i = 24; i < 40; i++) more.push(say(`h-b${i}`, at('2026-11-20T07:02:00Z', i * 2), `reading part ${i}`, true), result(`h-br${i}`, at('2026-11-20T07:02:00Z', i * 2 + 1), `h-b${i}`));
    more.push(user('h-r', '2026-11-20T07:05:00Z', 'are you up?'), say('h-rc', '2026-11-20T07:05:01Z', `Yes, reading in. ${filler}`));
    for (let i = 0; i < 6; i++) more.push(user(`p-u${i}`, at('2026-11-20T08:00:30Z', i * 30), `question ${i} ${filler}`), say(`p-c${i}`, at('2026-11-20T08:00:30Z', i * 30 + 3), `answer ${i} ${filler}`));
    appendFileSync(paths.pendq, more.join('\n') + '\n');
    tailFirstForTests({ want0: Number.POSITIVE_INFINITY });
    fresh();
    const oracle = await walkAll(get, 6, 5);
    assert.deepEqual(ids(oracle).slice(0, 2), ['h-r', 'h-rc'], 'precondition: the chat now starts at the real turn');
    tailFirstForTests({ want0: 4 * 1024 });
    fresh();
    assert.deepEqual(whole(await walkAll(get, 6, 5)), whole(oracle));
    tailFirstForTests({ want0: 256 * 1024 });
  });
});
