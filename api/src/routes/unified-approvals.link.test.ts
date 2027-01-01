/**
 * Card links (contract/notes/card-links-and-secret-forms.md): the canonical feed row's top-level `link`
 * ({url, label}, checked by scripts/card_link.py in approval.py's feed) rides out of normalizeCanonical exactly as
 * {url, label} or null. Nothing else rides out on it. A secure form's link is menu.secret.link and passes through
 * the menu untouched.
 *
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/unified-approvals.link.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { normalizeCanonical, cardLink } from './unified-approvals.js';
import type { CanonicalRow } from './_canonical-approvals.js';

const URL = 'https://accounts.example.com/o/oauth2/v2/auth?client_id=example-client&state=' + 'a'.repeat(40);

function row(overrides: Partial<CanonicalRow> = {}): CanonicalRow {
  return {
    id: 'apr_demo0003_0000003', from_agent: 'seat-a', question: 'Connect Gmail?', op_key: null,
    options: ['approve', 'deny', 'hold'], status: 'pending', created_at: '2026-12-31T10:00:00Z', kind: null,
    summary: 'Sign in: (link below)', risk_level: null, reversibility: null, feature: null, provider: null, menu: null,
    ...overrides,
  };
}

test('a card link rides out as exactly {url, label}', () => {
  const out = normalizeCanonical(row({ link: { url: URL, label: 'Open Google sign-in', extra: 'x' } as any }));
  assert.deepEqual(out.link, { url: URL, label: 'Open Google sign-in' });
});

test('no link, or a malformed one, is null', () => {
  assert.equal(normalizeCanonical(row()).link, null);
  assert.equal(normalizeCanonical(row({ link: null })).link, null);
  for (const bad of [{ url: 5, label: 'x' }, { url: URL }, 'x', { url: 'javascript:alert(1)', label: 'x' }]) {
    assert.equal(cardLink(bad), null, JSON.stringify(bad));
  }
});

test("a secure form's link stays in menu.secret.link and its top-level link is null", () => {
  const menu = { secret: { name: 'GMAIL_CODE', kind: 'code', fields: ['value'], purpose: 'p', seat: 'seat-a',
    expires_at: '2027-01-01T10:00:00+00:00', digits: false, link: { url: URL, label: 'Open Google sign-in' } } };
  const out = normalizeCanonical(row({ kind: 'secret_form', menu, link: null }));
  assert.deepEqual((out.menu as any).secret.link, { url: URL, label: 'Open Google sign-in' });
  assert.equal((out.menu as any).secret.digits, false);
  assert.equal(out.link, null);
});
