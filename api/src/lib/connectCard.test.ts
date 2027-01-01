/**
 * One-button Connect on the web feed (lib/connectCard.ts): a connect card never carries its raw spec (the expected
 * account, the domain, the OAuth client NAME) or anything to tap, and the masked spec goes only to a client that sends
 * the `connect` capability. Mirrors scripts/test_connect_card.py's gateway and feed tests.
 *
 * Run: npx tsx --test src/lib/connectCard.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Request } from 'express';
import { connectRow, connectSpec, clientConnects, maskAccount, CONNECT_NOTICE } from './connectCard.js';
import { gateMenuRowsForClient, normalizeCanonical } from '../routes/unified-approvals.js';
import { cardLookup } from '../routes/agents.js';

const ACCOUNT = 'reader@example.com';
const CLIENT = 'GOOGLE_CLIENT_A';
const LINK = { url: 'https://gateway.example.org/connect/google/start?card=apr_connect_t1', label: 'Connect Google' };
const RAW_SPEC = { provider: 'google', name: 'GMAIL_TOKEN_A', scopes: ['gmail.readonly'], scopes_words: 'read your Gmail',
  seat: 'seat-a', expires_at: '2027-01-02T00:00:00+00:00', account: ACCOUNT, hd: 'example.com', client: CLIENT };

function req(headers: Record<string, string> = {}): Request {
  return { headers } as unknown as Request;
}

function feedRow(menu: unknown = { connect: RAW_SPEC, options: [] }): any {
  return { id: 'apr_connect_t1', from_agent: 'seat-a', question: 'Connect Google: read your Gmail', op_key: 'connect:seat-a:x',
    options: ['Connect'], status: 'pending', created_at: '2027-01-01T00:00:00Z', kind: 'connect', summary: 's',
    risk_level: null, reversibility: null, feature: 'connect', menu, link: { ...LINK, kind: 'connect', provider: 'google' } };
}

function noRawSpec(v: unknown): void {
  const text = JSON.stringify(v);
  assert.ok(!text.includes(ACCOUNT), 'the expected account never goes out');
  assert.ok(!text.includes(CLIENT), 'the client NAME never goes out');
  assert.ok(!text.includes('"hd"'), 'the domain never goes out');
}

test('the capability is read from X-Client-Capabilities', () => {
  assert.equal(clientConnects(req({ 'x-client-capabilities': 'hydrates-multipart, connect' })), true);
  assert.equal(clientConnects(req({ 'x-client-capabilities': 'secret_form' })), false);
  assert.equal(clientConnects(req()), false);
  assert.equal(maskAccount(ACCOUNT), 'r•••@example.com');
});

test('a connect-capable client gets the masked spec, nothing to tap, the plain link', () => {
  const [out]: any[] = gateMenuRowsForClient([feedRow()], req({ 'x-client-capabilities': 'connect' }));
  assert.deepEqual(out.menu, { options: [], connect: { provider: 'google', name: 'GMAIL_TOKEN_A',
    scopes_words: 'read your Gmail', seat: 'seat-a', expires_at: '2027-01-02T00:00:00+00:00',
    account_masked: 'r•••@example.com' } });
  assert.deepEqual(out.options, []);
  assert.deepEqual(out.link, LINK);
  noRawSpec(out);
  noRawSpec(normalizeCanonical(out));
});

const OTHER_CLIENTS: Record<string, string>[] = [{}, { 'x-client-capabilities': 'hydrates-multipart, secret_form' }];
for (const headers of OTHER_CLIENTS) {
  test(`any other client gets a read-only notice and the plain link (${JSON.stringify(headers)})`, () => {
    const [out]: any[] = gateMenuRowsForClient([feedRow()], req(headers));
    assert.deepEqual(out.menu, { read_only: true, fail_safe: true, options: [], notice: CONNECT_NOTICE });
    assert.deepEqual(out.options, []);
    assert.deepEqual(out.link, LINK);
    noRawSpec(out);
    const n: any = normalizeCanonical(out);
    assert.deepEqual(n.options, []);
    noRawSpec(n);
  });
}

test('a row with no well-formed spec starts nothing: read-only and no link', () => {
  const out: any = connectRow(feedRow({ connect: { provider: 'google' } }), true);
  assert.equal(out.menu.read_only, true);
  assert.equal(out.link, null);
  assert.equal(connectSpec('not json'), null);
});

test('a card opened by reference (the ledger row, raw spec) is gated the same way', () => {
  const ledger = { id: 'apr_connect_t1', status: 'pending', kind: 'connect', options: '["Connect"]',
    menu: JSON.stringify({ connect: RAW_SPEC }), evidence: JSON.stringify({ link: { ...LINK, kind: 'connect', provider: 'google' } }) };
  const ro: any = cardLookup(ledger);
  assert.equal(ro.menu.read_only, true);
  assert.deepEqual(ro.options, []);
  assert.deepEqual(ro.link, LINK);
  noRawSpec(ro);
  const cap: any = cardLookup(ledger, Date.now(), true);
  assert.equal(cap.menu.connect.account_masked, 'r•••@example.com');
  noRawSpec(cap);
});

test('every other row passes through untouched', () => {
  const other: any = { id: 'apr_2', kind: 'menu', options: ['Yes'], menu: { options: [] } };
  assert.equal(connectRow(other, false), other);
});
