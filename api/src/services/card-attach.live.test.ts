// OPT-IN: the card attach decider against the REAL model over a small recorded set of operator-facing replies.
// Skipped unless CARD_ATTACH_LIVE=1. It costs cents and needs keys, so CI never runs it.
//
//   CARD_ATTACH_LIVE=1 CARD_ATTACH_LIVE_SET=/path/to/set.json [CARD_ATTACH_LIVE_ORCH=<data dir with .env.secrets>] \
//     npx tsx --test src/services/card-attach.live.test.ts
//
// The set is a JSON list of {name, agent, operator, reply, expect: "<full id>"|null, accept?: [ids or null that count as
// right, when the labeller allows more than one reading], candidates: [{id, from_agent, title, summary, rest?}]}
// Each case runs the live verdict (the cheap judge, then the strong judge on a pick of another seat's card), and the
// summary splits precision and recall by own card vs another seat's card (gm msg_894eddfe).
// (candidates as lib/cardAttach.ts candidatesFor chose them). It lives OUTSIDE the repo: real replies, with every person
// and client name replaced by a fictional one. Prints precision (attaches right / wrong), recall on the cards that
// should attach, skips by reason, latency and tokens.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { ownCard } from '../lib/cardAttach.js';
import { modelAttach, strongAttach, verdict } from './card-attach.js';

const live = process.env.CARD_ATTACH_LIVE === '1';

test('card attach against the real model: precision over the recorded set', { skip: !live && 'CARD_ATTACH_LIVE=1 to run' }, async () => {
  const setPath = process.env.CARD_ATTACH_LIVE_SET;
  assert.ok(setPath, 'CARD_ATTACH_LIVE_SET names the recorded set');
  const cases = JSON.parse(readFileSync(setPath, 'utf-8')) as any[];
  const orch = process.env.CARD_ATTACH_LIVE_ORCH || process.env.ORCHESTRA_DIR || join(homedir(), '.orchestra');
  const model = modelAttach(orch);
  const strong = strongAttach(orch);
  const tier = { own: { right: 0, wrong: 0, should: 0 }, cross: { right: 0, wrong: 0, should: 0 } };
  let strongCalls = 0;
  let right = 0, wrong = 0, missed = 0, skippedRight = 0, tin = 0, tout = 0;
  const lat: number[] = [];
  const reasons: Record<string, number> = {};
  const models: Record<string, number> = {};
  for (const c of cases) {
    const t0 = Date.now();
    const r = await verdict(model, strong, c.agent, c.operator, c.reply, c.candidates);
    const a = r.a;
    const ms = Date.now() - t0;
    lat.push(ms);
    tin += (a?.tokensIn ?? 0) + (r.s?.tokensIn ?? 0); tout += (a?.tokensOut ?? 0) + (r.s?.tokensOut ?? 0);
    if (a) models[a.model] = (models[a.model] ?? 0) + 1;
    if (r.s) { strongCalls++; models[r.s.model] = (models[r.s.model] ?? 0) + 1; }
    const v = { card: r.card, reason: r.reason };
    const kind = (id: string | null) => {
      const k = c.candidates.find((x: any) => x.id === id);
      return k && ownCard(k, c.agent) ? 'own' : 'cross';
    };
    if (c.expect) tier[kind(c.expect)].should++;
    if (v.card) tier[kind(v.card)][(Array.isArray(c.accept) ? c.accept : [c.expect ?? null]).includes(v.card) ? 'right' : 'wrong']++;
    reasons[v.reason] = (reasons[v.reason] ?? 0) + 1;
    const accept: (string | null)[] = Array.isArray(c.accept) ? c.accept : [c.expect ?? null];
    let mark: string;
    if (v.card && accept.includes(v.card)) { right++; mark = 'RIGHT'; }
    else if (v.card) { wrong++; mark = 'WRONG'; }
    else if (!accept.includes(null)) { missed++; mark = 'MISSED'; }
    else { skippedRight++; mark = 'ok-skip'; }
    console.log(`${mark.padEnd(7)} ${c.name.padEnd(14)} got=${v.card ?? '-'} want=${c.expect ?? '-'} reason=${v.reason} conf=${a?.value.confidence ?? '-'}`
      + `${r.s ? `/${r.s.value.confidence}` : ''} ${ms}ms ${a?.model ?? ''}${r.s ? `+${r.s.model}` : ''} first=${a?.value.id ?? '-'}`
      + ` subject=${(r.s ?? a)?.value.subject || '-'} why=${(r.s ?? a)?.value.why ?? ''}`);
  }
  lat.sort((x, y) => x - y);
  const p = (q: number) => lat[Math.min(lat.length - 1, Math.floor(q * lat.length))];
  const should = cases.filter((c) => !(Array.isArray(c.accept) ? c.accept : [c.expect ?? null]).includes(null)).length;
  console.log(`\ncases ${cases.length}: attaches ${right + wrong} (right ${right}, wrong ${wrong}), missed ${missed} of ${should} that should attach, correct skips ${skippedRight} of ${cases.length - should}`);
  console.log(`precision ${right + wrong ? ((right / (right + wrong)) * 100).toFixed(0) : 'n/a'}%, recall ${should ? ((right / should) * 100).toFixed(0) : 'n/a'}%`);
  console.log(`reasons ${JSON.stringify(reasons)} models ${JSON.stringify(models)} strong calls ${strongCalls}`);
  for (const k of ['own', 'cross'] as const) {
    const t = tier[k];
    console.log(`${k}: attaches ${t.right + t.wrong} (right ${t.right}, wrong ${t.wrong}), recall ${t.should ? `${t.right}/${t.should}` : 'n/a'}`);
  }
  console.log(`latency ms p50 ${p(0.5)} p95 ${p(0.95)} max ${lat[lat.length - 1]}; tokens ${tin} in / ${tout} out (${(tin / cases.length).toFixed(0)} / ${(tout / cases.length).toFixed(0)} per reply)`);
  assert.equal(wrong, 0, 'no wrong attach on the recorded set');
});
