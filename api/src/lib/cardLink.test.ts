/**
 * lib/cardLink: the API's own check of a card's link (the rules of scripts/card_link.py validate), for the feeds that
 * read the ledger directly (the chat's /decisions, a card opened by reference). contract/notes/card-links-and-secret-forms.md
 *
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/lib/cardLink.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { servedLink, rowLink, evidenceWithoutLink, cleanSecretMenu } from './cardLink.js';
import { cardLookup } from '../routes/agents.js';

const LONG = 'https://accounts.example.com/o/oauth2/v2/auth?client_id=example-client&state=' + 'a'.repeat(40);

test('a good link passes as exactly {url, label}, the label defaulting and folded to one line', () => {
  assert.deepEqual(servedLink({ url: LONG, label: 'Open Google sign-in', extra: 1 }), { url: LONG, label: 'Open Google sign-in' });
  assert.deepEqual(servedLink({ url: ` ${LONG} `, label: '' }), { url: LONG, label: 'Open link' });
  assert.deepEqual(servedLink({ url: LONG }), { url: LONG, label: 'Open link' });
  assert.deepEqual(servedLink({ url: LONG, label: ' Open \n sign-in ' }), { url: LONG, label: 'Open sign-in' });
  assert.deepEqual(servedLink({ url: 'HTTPS://Example.com:443/x', label: 'x' }), { url: 'HTTPS://Example.com:443/x', label: 'x' });
  assert.equal(servedLink({ url: 'https://xn--mnchen-3ya.example/x', label: 'x' })?.url, 'https://xn--mnchen-3ya.example/x');
});

test('lengths count code points and bracketed hosts must be IPv6, as in Python', () => {
  const emoji = '\u{1F511}';
  assert.ok(servedLink({ url: LONG, label: emoji.repeat(60) }), '60 emoji fit a 60-character label');
  assert.equal(servedLink({ url: LONG, label: emoji.repeat(61) }), null);
  assert.ok(servedLink({ url: 'https://example.com/' + emoji.repeat(4096 - 20), label: 'x' }));
  for (const url of ['https://[1.2.3.4]/', 'https://[1:2]/', 'https://[:::]/', 'https://[v1.x]/']) {
    assert.equal(servedLink({ url, label: 'x' }), null, url);
  }
  assert.ok(servedLink({ url: 'https://[2001:db8::1]:8443/x', label: 'x' }));
  assert.ok(servedLink({ url: 'https://example.com:000443/x', label: 'x' }), 'leading zeros in a port, as Python takes them');
});

test('http only to this machine', () => {
  for (const url of ['http://localhost:8085/cb?code=x', 'http://127.0.0.1/cb', 'http://[::1]:9/cb']) {
    assert.ok(servedLink({ url, label: 'x' }), url);
  }
  assert.equal(servedLink({ url: 'http://accounts.example.com/x', label: 'x' }), null);
  assert.equal(servedLink({ url: 'http://localhost.evil.example/x', label: 'x' }), null);
});

test('every link card_link.py refuses is null here too', () => {
  const bad = [
    'javascript:alert(1)', 'data:text/html,x', 'ftp://example.com/x', 'https:alert(1)', 'https://', 'https:///x',
    'https://accounts.example.com@evil.example.net/x', 'https://a.example:443@evil.example/x',
    'https://example.com/a b', 'https://example.com/‮x', 'https://example.com/​x',
    'https://evil.example.net\\accounts.example.com/x', 'https://accounts.exaмple.com/x',
    'https://example.com:99999/x', 'https://example.com:8o/x', 'https://example.com/' + 'x'.repeat(4090), '',
  ];
  for (const url of bad) assert.equal(servedLink({ url, label: 'x' }), null, JSON.stringify(url));
  for (const label of ['x'.repeat(61), 'see https://example.com', 'a\u0007b', 5]) {
    assert.equal(servedLink({ url: LONG, label }), null, JSON.stringify(label));
  }
  for (const v of [null, undefined, 'x', [LONG], { url: 5, label: 'x' }]) assert.equal(servedLink(v), null);
});

test("a row's link comes from evidence.link; a secure form never has a top-level one", () => {
  const ev = JSON.stringify({ send: 'hi', link: { url: LONG, label: 'Open' } });
  assert.deepEqual(rowLink({ kind: null, evidence: ev }), { url: LONG, label: 'Open' });
  assert.equal(rowLink({ kind: 'secret_form', evidence: ev }), null);
  assert.equal(rowLink({ evidence: null }), null);
  assert.equal(rowLink({ evidence: 'not json' }), null);
  assert.equal(rowLink({ evidence: JSON.stringify({ link: { url: 'javascript:alert(1)', label: 'x' } }) }), null);
});

test('evidence rides out without its raw link', () => {
  assert.deepEqual(evidenceWithoutLink({ send: 'hi', link: { url: LONG } }), { send: 'hi' });
  assert.equal(evidenceWithoutLink({ link: { url: LONG } }), undefined);
  const ev = { action: { state: 'done' } };
  assert.equal(evidenceWithoutLink(ev), ev);
});

test("a secure form's link is checked and digits is true only on an otp form", () => {
  const spec = { name: 'GMAIL_CODE', kind: 'code', digits: true, link: { url: LONG, label: 'Open', x: 1 } };
  assert.deepEqual(cleanSecretMenu({ secret: spec }), { secret: { ...spec, digits: false, link: { url: LONG, label: 'Open' } } });
  assert.equal((cleanSecretMenu({ secret: { kind: 'otp', digits: true } }) as any).secret.digits, true);
  assert.ok(!('digits' in (cleanSecretMenu({ secret: { kind: 'otp', digits: 'yes' } }) as any).secret));
  assert.ok(!('link' in (cleanSecretMenu({ secret: { kind: 'code', link: { url: 'javascript:x', label: 'x' } } }) as any).secret));
  const plain = { options: [{ n: '1', label: 'Yes' }] };
  assert.equal(cleanSecretMenu(plain), plain);
  assert.equal(cleanSecretMenu(null), null);
});

test('a card opened by reference carries its checked link and never its raw evidence', () => {
  const card = cardLookup({ id: 'apr_z', status: 'pending', options: '[]', menu: null,
    evidence: JSON.stringify({ send: 'hi', link: { url: LONG, label: 'Open Google sign-in' } }) });
  assert.deepEqual(card.link, { url: LONG, label: 'Open Google sign-in' });
  assert.ok(!('evidence' in card));
  const none = cardLookup({ id: 'apr_w', status: 'pending', options: '[]', menu: null });
  assert.equal(none.link, null);
  const form = cardLookup({ id: 'apr_f', status: 'pending', kind: 'secret_form', options: '[]',
    menu: JSON.stringify({ secret: { kind: 'code', digits: true, link: { url: 'javascript:alert(1)', label: 'x' } } }) });
  assert.equal(form.link, null);
  assert.deepEqual(form.menu.secret, { kind: 'code', digits: false });
});
