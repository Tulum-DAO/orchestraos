/**
 * GET /api/approvals/unified?status=answered — the answered-card history on the web, read through the ONE
 * canonical service (`approval.py history --json`, the same ledger the phone's GET /history reads).
 *
 * Boots the REAL route on a fresh express app against a SCRATCH tasks.db + SCRATCH orchestra dir (the hermetic
 * pattern of unified-approvals-canonical.test.mjs) and runs the REAL approval.py. Nothing live is read or written:
 *   ORCHESTRA_DIR         -> a throwaway tmp dir
 *   ORCHESTRA_SCRIPTS_DIR -> the REAL scripts/
 *   APPROVAL_DB_PATH      -> a scratch tasks.db
 *   HOME                  -> a scratch home (no DDL-arm sentinel from the host's ~/runtime)
 * Identity headers are trusted (ORCHESTRA_API_TRUST_IDENTITY_HEADERS=1) so one run can ask as the operator and as
 * a member scoped to one agent.
 *
 * Run:  node_modules/.bin/tsx --test test/unified-approvals-history.test.mjs
 */
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = join(HERE, '..', '..');
const SCRIPTS = join(REPO, 'scripts');
const ARMED = 'm20260825_answer_attribution,m20260825_human_task,m20261005_answer_device,m20261010_card_retire';

const T = {
  approve: '2026-12-01T10:00:00+00:00',
  deny: '2026-12-02T10:00:00+00:00',
  flat: '2026-12-02T11:00:00+00:00',
  q_sub: '2026-12-02T12:00:00+00:00',
  menu: '2026-12-03T10:00:00+00:00',
  disc: '2026-12-04T10:00:00.250000+00:00',
  retired: '2026-12-05T10:00:00+00:00',
  q_disc: '2026-12-06T10:00:00+00:00',
};
const NEWEST_FIRST = ['q_disc', 'retired', 'disc', 'menu', 'q_sub', 'flat', 'deny', 'approve'];
const ALPHA = ['retired', 'q_sub', 'deny', 'approve'];

let SCRATCH;
let server;
let base;
let ids;

const ADMIN = { 'x-orchestra-user': 'operator', 'x-orchestra-role': 'admin', 'x-orchestra-allowed-agents': '*' };
const MEMBER = { 'x-orchestra-user': 'member1', 'x-orchestra-role': 'member', 'x-orchestra-allowed-agents': 'alpha' };

function py(code) {
  return execFileSync('python3', ['-c', code], { encoding: 'utf-8' }).trim();
}

// Test precondition (NOT the artifact under assertion): one pending card, six ended cards, two ended questionnaires,
// with fixed ended stamps written by SQL on the scratch DB.
function seedLedger() {
  const code = `
import os, sys, json, sqlite3
sys.path.insert(0, ${JSON.stringify(SCRIPTS)})
from approval_schema import ApprovalStore
from questionnaire_schema import QuestionnaireStore
db = os.environ['APPROVAL_DB_PATH']
s = ApprovalStore(db); s.migrate()
q = QuestionnaireStore(db_path=db); q.migrate()
T = json.loads(${JSON.stringify(JSON.stringify(T))})
ids = {}
ids['pending'] = s.create(from_agent='alpha', question='still waiting?', worker_kind='node', op_key='k-p',
    summary='Decide by: Fri Dec 4, 12:00 PM · If no answer: nothing changes')
ids['approve'] = s.create(from_agent='alpha', question='ship the build?', worker_kind='node', op_key='k-a',
    summary='Decide by: Sat Dec 5, 12:00 PM ET · If no answer: it waits')
ids['deny'] = s.create(from_agent='alpha', question='drop the table?', worker_kind='node', op_key='k-d')
ids['menu'] = s.create(from_agent='beta', question='which way?', worker_kind='node', op_key='k-m', kind='menu',
    options=['Ship it', 'Hold'], menu={'question': 'which way?', 'options': [{'n': '1', 'label': 'Ship it'}, {'n': '2', 'label': 'Hold'}]})
ids['flat'] = s.create(from_agent='beta', question='colour?', worker_kind='node', op_key='k-f', options=['Red', 'Green'])
ids['disc'] = s.create(from_agent='beta', question='tidy the logs?', worker_kind='node', op_key='k-x')
ids['retired'] = s.create(from_agent='alpha', question='old ask?', worker_kind='node', op_key='k-r')
sets = {
  'approve': ("status='answered', answer='approve', answered_at=?, answer_surface='phone', answered_by='operator', answer_device='dev-0123456789:Test Phone'", [T['approve']]),
  'deny': ("status='resumed', answer='deny', answer_text='not now', answered_at=?, answer_surface='web', answered_by='operator'", [T['deny']]),
  'menu': ("status='answered', answer='option', option_n='2', answered_at=?, answer_surface='watch', answered_by='operator'", [T['menu']]),
  'flat': ("status='answered', answer='option', option_n='1', answered_at=?", [T['flat']]),
  'disc': ("status='discarded', answered_at=?, discarded_at=?, answer_surface='web', answered_by='operator'", [T['disc'], T['disc']]),
  'retired': ("status='retired', retired_at=?, retired_by='gm', retire_reason='superseded'", [T['retired']]),
}
c = sqlite3.connect(db)
c.execute("UPDATE approval_requests SET created_at=? WHERE id=?", ['2026-12-02T15:00:00+00:00', ids['pending']])
for k, (sql, args) in sets.items():
    c.execute(f"UPDATE approval_requests SET {sql} WHERE id=?", args + [ids[k]])
c.commit()
ids['q_sub'] = q.create(from_agent='alpha', title='Retreat intake', op_key='q-s', questions=[{'prompt': 'Dates?', 'kind': 'free_text'}])
ids['q_disc'] = q.create(from_agent='beta', title='Old survey', op_key='q-d', questions=[{'prompt': 'Ok?', 'kind': 'free_text'}])
c.execute("UPDATE questionnaires SET status='submitted', submitted_at=? WHERE id=?", [T['q_sub'], ids['q_sub']])
c.execute("UPDATE questionnaires SET status='discarded', discarded_at=? WHERE id=?", [T['q_disc'], ids['q_disc']])
c.commit(); c.close()
print(json.dumps(ids))
`;
  return JSON.parse(py(code).split('\n').pop());
}

function answerOne(rid, stamp) {
  py(`import os, sqlite3; c = sqlite3.connect(os.environ['APPROVAL_DB_PATH']);` +
     `c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=? WHERE id=?", [${JSON.stringify(stamp)}, ${JSON.stringify(rid)}]);` +
     `c.commit()`);
}

async function get(path, headers = ADMIN) {
  const resp = await fetch(`${base}${path}`, { headers });
  const text = await resp.text();
  return { resp, body: text ? JSON.parse(text) : null };
}

before(async () => {
  SCRATCH = mkdtempSync(join(tmpdir(), 'approvals-history-'));
  mkdirSync(join(SCRATCH, 'state'), { recursive: true });
  mkdirSync(join(SCRATCH, 'home'), { recursive: true });
  process.env.ORCHESTRA_DIR = SCRATCH;
  process.env.ORCHESTRA_SCRIPTS_DIR = SCRIPTS;
  process.env.APPROVAL_DB_PATH = join(SCRATCH, 'state', 'tasks.db');
  process.env.OUTWARD_LEDGER_PATH = join(SCRATCH, 'state', 'outward-actions.db');
  process.env.NTFY_TOKEN_FILE = join(SCRATCH, 'no-token');
  process.env.HOME = join(SCRATCH, 'home');
  process.env.APPROVAL_DDL_ARMED = ARMED;
  process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';
  delete process.env.TMUX_PANE;
  delete process.env.G3_ACCEPT_NOTIFY_ENABLED;
  ids = seedLedger();

  const express = (await import('express')).default;
  const unified = (await import('../src/routes/unified-approvals.ts')).default;
  const app = express();
  app.use(express.json());
  app.use('/api/approvals/unified', unified);
  await new Promise((resolve) => { server = app.listen(0, resolve); });
  base = `http://127.0.0.1:${server.address().port}`;
});

after(async () => {
  if (server) await new Promise((r) => server.close(r));
});

test('status=answered: ended cards and questionnaires, newest first, with the answer spelled out', async () => {
  const { resp, body } = await get('/api/approvals/unified?status=answered');
  assert.equal(resp.status, 200);
  assert.deepEqual(body.items.map((i) => i.id), NEWEST_FIRST.map((k) => ids[k]));
  assert.equal(body.total, body.items.length);
  assert.equal(body.next_before, null, 'fewer than the limit: no next page');
  const by = Object.fromEntries(body.items.map((i) => [i.id, i]));
  const a = by[ids.approve];
  assert.equal(a.status, 'answered');
  assert.equal(a.type, 'agent');
  assert.equal(a.source, 'agent_request');
  assert.equal(a.agent_id, 'alpha');
  assert.equal(a.answered_at, T.approve);
  assert.equal(a.answer, 'approve');
  assert.equal(a.answer_label, 'Approve');
  assert.deepEqual(a.answered_by, { surface: 'phone', label: 'Test Phone' });
  assert.equal(a.outcome, 'approved');
  assert.equal(a.decide_by, 'Sat Dec 5, 12:00 PM ET');
  assert.equal(a.decide_by_at, '2026-12-05T12:00:00-05:00');
  const d = by[ids.deny];
  assert.equal(d.status, 'resumed');
  assert.equal(d.answer_label, 'Deny');
  assert.equal(d.answer_text, 'not now');
  assert.equal(d.outcome, 'denied');
  assert.deepEqual(d.answered_by, { surface: 'web', label: null });
  assert.equal(d.decide_by, null);
  assert.equal(d.decide_by_at, null);
  assert.equal(by[ids.menu].answer_label, 'Hold', 'option_n "2" is the menu option n=2');
  assert.equal(by[ids.menu].outcome, 'answered');
  assert.equal(by[ids.flat].answer_label, 'Red', 'option_n "1" on a flat option list is its first option');
  assert.deepEqual(by[ids.flat].answered_by, { surface: null, label: null });
  assert.equal(by[ids.disc].status, 'discarded');
  assert.equal(by[ids.disc].outcome, 'retired');
  assert.equal(by[ids.disc].answer_label, null);
  assert.equal(by[ids.disc].answered_at, T.disc);
  assert.equal(by[ids.retired].status, 'retired');
  assert.equal(by[ids.retired].outcome, 'retired');
  assert.equal(by[ids.retired].answered_at, T.retired);
  const qs = by[ids.q_sub];
  assert.equal(qs.kind, 'questionnaire');
  assert.equal(qs.title, 'Retreat intake');
  assert.equal(qs.status, 'submitted');
  assert.equal(qs.outcome, 'answered');
  assert.equal(qs.answered_at, T.q_sub);
  assert.equal(qs.questionnaire.question_count, 1);
  assert.equal(by[ids.q_disc].outcome, 'retired');
  assert.ok(!JSON.stringify(body).includes('dev-0123456789'), 'never the paired-device id');
  assert.ok(!body.items.some((i) => i.id === ids.pending), 'pending cards are not history');
});

test('?limit pages by next_before, and paging walks every row once', async () => {
  const seen = [];
  let cursor = null;
  for (let i = 0; i < 10; i += 1) {
    const q = `/api/approvals/unified?status=answered&limit=3${cursor ? `&before=${encodeURIComponent(cursor)}` : ''}`;
    const { resp, body } = await get(q);
    assert.equal(resp.status, 200);
    seen.push(...body.items.map((x) => x.id));
    if (body.items.length === 3) assert.equal(body.next_before, body.items[2].answered_at);
    else assert.equal(body.next_before, null);
    cursor = body.next_before;
    if (!cursor) break;
  }
  assert.deepEqual(seen, NEWEST_FIRST.map((k) => ids[k]));
});

test('?since / ?before / ?agent pass through', async () => {
  let { body } = await get(`/api/approvals/unified?status=answered&before=${encodeURIComponent(T.menu)}`);
  assert.deepEqual(body.items.map((i) => i.id), ['q_sub', 'flat', 'deny', 'approve'].map((k) => ids[k]));
  ({ body } = await get(`/api/approvals/unified?status=answered&since=${encodeURIComponent(T.menu)}`));
  assert.deepEqual(body.items.map((i) => i.id), ['q_disc', 'retired', 'disc', 'menu'].map((k) => ids[k]));
  ({ body } = await get('/api/approvals/unified?status=answered&since=2026-12-02T05:00:00-05:00&before=2026-12-04T00:00:00Z'));
  assert.deepEqual(body.items.map((i) => i.id), ['menu', 'q_sub', 'flat', 'deny'].map((k) => ids[k]));
  // a next_before pasted into a URL unencoded: "+00:00" arrives as " 00:00" and still means the same instant
  ({ body } = await get(`/api/approvals/unified?status=answered&before=${T.menu}`));
  assert.deepEqual(body.items.map((i) => i.id), ['q_sub', 'flat', 'deny', 'approve'].map((k) => ids[k]));
  ({ body } = await get('/api/approvals/unified?status=answered&agent=alpha'));
  assert.deepEqual(body.items.map((i) => i.id), ALPHA.map((k) => ids[k]));
});

test('a scoped member sees only the history of agents it may see, in full pages', async () => {
  let { resp, body } = await get('/api/approvals/unified?status=answered', MEMBER);
  assert.equal(resp.status, 200);
  assert.deepEqual(body.items.map((i) => i.id), ALPHA.map((k) => ids[k]));
  // a page of 2 is 2 of ITS rows (never short because other agents' rows came first), and the cursor continues it
  ({ body } = await get('/api/approvals/unified?status=answered&limit=2', MEMBER));
  assert.deepEqual(body.items.map((i) => i.id), ['retired', 'q_sub'].map((k) => ids[k]));
  assert.equal(body.next_before, T.q_sub);
  ({ body } = await get(`/api/approvals/unified?status=answered&limit=2&before=${encodeURIComponent(body.next_before)}`, MEMBER));
  assert.deepEqual(body.items.map((i) => i.id), ['deny', 'approve'].map((k) => ids[k]));
  ({ body } = await get('/api/approvals/unified?status=answered&agent=beta', MEMBER));
  assert.deepEqual(body.items, [], 'asking for another agent shows nothing');
  ({ resp } = await get('/api/approvals/unified?status=answered', {}));
  assert.equal(resp.status, 401);
});

test('a bad ?limit, ?since or ?before is a 400', async () => {
  for (const q of ['limit=0', 'limit=201', 'limit=x', 'limit=1.5', 'limit=', 'since=garbage', 'before=nope',
    'before=2026-13-45T00:00:00Z']) {
    const { resp, body } = await get(`/api/approvals/unified?status=answered&${q}`);
    assert.equal(resp.status, 400, q);
    assert.ok(body.error, q);
  }
});

test('ETag, then If-None-Match is a 304; a change to the history changes the tag', async () => {
  const first = await get('/api/approvals/unified?status=answered');
  const tag = first.resp.headers.get('etag');
  assert.match(tag || '', /^W\/"/);
  const again = await fetch(`${base}/api/approvals/unified?status=answered`, { headers: { ...ADMIN, 'if-none-match': tag } });
  assert.equal(again.status, 304);
  assert.equal(await again.text(), '');
  answerOne(ids.pending, '2026-12-07T10:00:00+00:00');
  const after = await fetch(`${base}/api/approvals/unified?status=answered`, { headers: { ...ADMIN, 'if-none-match': tag } });
  assert.equal(after.status, 200);
  assert.notEqual(after.headers.get('etag'), tag);
  const body = await after.json();
  assert.equal(body.items[0].id, ids.pending);
  py(`import os, sqlite3; c = sqlite3.connect(os.environ['APPROVAL_DB_PATH']);` +
     `c.execute("UPDATE approval_requests SET status='pending', answer=NULL, answered_at=NULL WHERE id=?", [${JSON.stringify(ids.pending)}]);` +
     `c.commit()`);
});

test('the pending list: items carry decide_by / decide_by_at and are otherwise unchanged', async () => {
  const { resp, body } = await get('/api/approvals/unified?type=agent');
  assert.equal(resp.status, 200);
  assert.deepEqual(Object.keys(body).sort(), ['items', 'total']);
  const p = body.items.find((i) => i.id === ids.pending);
  assert.ok(p, 'the pending card is listed');
  assert.deepEqual(Object.keys(p).sort(), ['agent_id', 'created_at', 'decide_by', 'decide_by_at', 'description',
    'evidence_summary', 'id', 'job_id', 'kind', 'link', 'menu', 'not_sent', 'onepager_url', 'op_key', 'options',
    'prep_done', 'qa_verdict', 'risk_level', 'sandbox_result', 'snoozed_until', 'source', 'status', 'title', 'type',
    'updated_at', 'urgency']);
  assert.equal(p.status, 'pending');
  assert.equal(p.title, 'still waiting?');
  assert.equal(p.description, 'Decide by: Fri Dec 4, 12:00 PM · If no answer: nothing changes');
  assert.equal(p.decide_by, 'Fri Dec 4, 12:00 PM');
  // orchestra.example.toml sets no [operator] timezone, so a time with no zone label names no instant.
  assert.equal(p.decide_by_at, null);
  assert.equal(p.not_sent, null);                    // only a card whose last tap was refused carries words
  assert.equal(p.link, null);                        // no button on a card filed without one
  assert.equal(p.job_id, null);                      // no person-job (contract now-tray v1.6)
  assert.equal(p.prep_done, null);
  assert.ok(!body.items.some((i) => i.id === ids.approve), 'answered cards stay out of the pending list');
});

// Keyset paging by (ended, id): rows that END ON THE SAME STAMP must not be lost at a page boundary. Seeded last
// (agent 'gamma') so the lists above are unchanged: three approvals and a questionnaire, all ended at one instant.
test('a page boundary between rows with the same ended stamp loses none (next_before + next_before_id)', async () => {
  const TIE = '2026-12-08T10:00:00+00:00';
  const tied = JSON.parse(py(`
import os, sys, json, sqlite3
sys.path.insert(0, ${JSON.stringify(SCRIPTS)})
from approval_schema import ApprovalStore
from questionnaire_schema import QuestionnaireStore
db = os.environ['APPROVAL_DB_PATH']
s = ApprovalStore(db); q = QuestionnaireStore(db_path=db)
ids = [s.create(from_agent='gamma', question=f'tie {n}?', worker_kind='node', op_key=f'k-tie-{n}') for n in range(3)]
ids.append(q.create(from_agent='gamma', title='tie survey', op_key='q-tie', questions=[{'prompt': 'x?', 'kind': 'free_text'}]))
c = sqlite3.connect(db)
for rid in ids[:3]:
    c.execute("UPDATE approval_requests SET status='answered', answer='approve', answered_at=? WHERE id=?", [${JSON.stringify(TIE)}, rid])
c.execute("UPDATE questionnaires SET status='submitted', submitted_at=? WHERE id=?", [${JSON.stringify(TIE)}, ids[3]])
c.commit(); c.close()
print(json.dumps(ids))`).split('\n').pop());
  const want = [...tied].sort().reverse();                 // one stamp: ordered by id, descending
  const GAMMA = { 'x-orchestra-user': 'member2', 'x-orchestra-role': 'member', 'x-orchestra-allowed-agents': 'gamma' };
  for (const [who, extra] of [[ADMIN, '&agent=gamma'], [GAMMA, '']]) {
    const seen = [];
    let cur = null;
    for (let i = 0; i < 10; i += 1) {
      const c = cur ? `&before=${encodeURIComponent(cur[0])}&before_id=${encodeURIComponent(cur[1])}` : '';
      const { resp, body } = await get(`/api/approvals/unified?status=answered&limit=1${extra}${c}`, who);
      assert.equal(resp.status, 200);
      seen.push(...body.items.map((x) => x.id));
      if (body.items.length) {
        assert.equal(body.next_before, TIE);
        assert.equal(body.next_before_id, body.items[0].id);
        cur = [body.next_before, body.next_before_id];
      } else {
        assert.equal(body.next_before, null);
        assert.equal(body.next_before_id, null);
        break;
      }
    }
    assert.deepEqual(seen, want);
  }
  const { resp, body } = await get(`/api/approvals/unified?status=answered&before_id=${encodeURIComponent(tied[0])}`);
  assert.equal(resp.status, 400, 'before_id names a place only together with before');
  assert.ok(body.error);
});
