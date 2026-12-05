/**
 * The card summary's "Decide by:" opener (FOUNDATION §2): its text, and the instant it names when that is
 * unambiguous. Shapes seen on real cards (the city label replaced by a configured "Home"): "Sat Dec 5, 12:00 PM Home",
 * "Fri Dec 4, 12:00 PM", "Fri 20:00 Home", "Fri 27 Nov 15:00 Local" (an unknown zone label, so no instant).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decideByText, decideByAt as at } from './decide-by.js';

// An install whose operator zone is UTC-5 all year and whose cards write "Home" after a time.
const Z = { zone: 'America/Cancun', labels: { Home: 'America/Cancun' } };
const decideByAt = (t: string | null | undefined, c: string | null | undefined) => at(t, c, Z);

test('decideByText: the text after "Decide by:" up to the first " · "', () => {
  assert.equal(decideByText('Decide by: Sat Dec 5, 12:00 PM Home · If no answer: it waits · Cost: x'),
    'Sat Dec 5, 12:00 PM Home');
  assert.equal(decideByText('Decide by:   Fri 20:00 Home   · If no answer'), 'Fri 20:00 Home');
  assert.equal(decideByText('Decide by: Fri Dec 4, 12:00 PM\n\nWhere things stand'), 'Fri Dec 4, 12:00 PM');
  assert.equal(decideByText('Decide by: tomorrow 12:00'), 'tomorrow 12:00');
});

test('decideByText: null when the summary does not open with it', () => {
  for (const s of [null, undefined, '', 'Ship it?', 'Context. Decide by: Fri 20:00 · x',
    '**Decide by: Fri 18:00 ET.**', 'Decide by:  · If no answer: x']) {
    assert.equal(decideByText(s as any), null, String(s));
  }
});

const DEC = '2026-12-02T15:00:00+00:00';   // a Wednesday, 10:00 at UTC-5

test('decideByAt: month-day with a 12h clock, with and without a zone label', () => {
  assert.equal(decideByAt('Sat Dec 5, 12:00 PM Home', DEC), '2026-12-05T12:00:00-05:00');
  assert.equal(decideByAt('Fri Dec 4, 12:00 PM', DEC), '2026-12-04T12:00:00-05:00');
  assert.equal(decideByAt('Dec 4, 12:00 AM', DEC), '2026-12-04T00:00:00-05:00');
  assert.equal(decideByAt('Fri Dec 4, 9:05 am', DEC), '2026-12-04T09:05:00-05:00');
});

test('decideByAt: day-month order and a 24h clock', () => {
  assert.equal(decideByAt('Fri 27 Nov 15:00', '2026-11-20T12:00:00Z'), '2026-11-27T15:00:00-05:00');
  assert.equal(decideByAt('Fri Dec 4, 18:30 Home', DEC), '2026-12-04T18:30:00-05:00');
});

test('decideByAt: ET follows New York daylight time; the configured label keeps its own zone', () => {
  assert.equal(decideByAt('Fri Dec 4, 12:00 PM ET', DEC), '2026-12-04T12:00:00-05:00');
  assert.equal(decideByAt('Sat Jul 4, 9:00 AM ET', '2026-07-01T12:00:00Z'), '2026-07-04T09:00:00-04:00');
  assert.equal(decideByAt('Sat Jul 4, 9:00 AM Home', '2026-07-01T12:00:00Z'), '2026-07-04T09:00:00-05:00');
  assert.equal(decideByAt('Fri 18:00 ET.', DEC), '2026-12-04T18:00:00-05:00');
});

test('decideByAt: a weekday alone is the first such day at or after the card was made (in that zone)', () => {
  assert.equal(decideByAt('Fri 20:00 Home', DEC), '2026-12-04T20:00:00-05:00');
  assert.equal(decideByAt('Wed 20:00', DEC), '2026-12-02T20:00:00-05:00');          // the same day counts
  // 2026-12-03T03:00Z is still Wednesday Dec 2 at UTC-5
  assert.equal(decideByAt('Thu 9:00 AM', '2026-12-03T03:00:00Z'), '2026-12-03T09:00:00-05:00');
  assert.equal(decideByAt('Tue 9:00 AM', DEC), '2026-12-08T09:00:00-05:00');
});

test('decideByAt: the year is the one nearest the card (Dec -> Jan and back)', () => {
  assert.equal(decideByAt('Fri Jan 1, 9:00 AM', '2026-12-30T15:00:00Z'), '2027-01-01T09:00:00-05:00');
  assert.equal(decideByAt('Wed Dec 30, 5:00 PM', '2027-01-02T15:00:00Z'), '2026-12-30T17:00:00-05:00');
  assert.equal(decideByAt('Jan 1, 9:00 AM ET', '2026-12-31T23:00:00Z'), '2027-01-01T09:00:00-05:00');
});

test('decideByAt: anything not unambiguous is null', () => {
  for (const t of ['tomorrow 12:00', 'today 18:00', 'soon', 'Fri', '12:00', 'Fri 27 Nov 15:00 Local',
    'Feb 30, 9:00 AM', 'Fri Dec 4, 13:00 PM', 'Fri 25:00', 'Fri Dec 4, 0:00 AM', 'Mon Dec 5, 12:00 PM',
    'Fri Dec 4 12:00 PM PST', 'Fri Dec 4, 12:60', '', 'Dec 4, 12:00 PM and then some']) {
    assert.equal(decideByAt(t, DEC), null, t);
  }
  assert.equal(decideByAt(null, DEC), null);
  assert.equal(decideByAt('Fri 20:00', null), null);                    // nothing to anchor a weekday to
  assert.equal(decideByAt('Fri Dec 4, 12:00 PM', 'not a date'), null);
});

test('decideByAt: zones come from the install, not the code', () => {
  // No label and no [operator] timezone: no instant to name.
  assert.equal(at('Fri Dec 4, 12:00 PM', DEC, { zone: '' }), null);
  // No label: the install zone, with its own daylight time.
  assert.equal(at('Sat Jul 4, 9:00 AM', '2026-07-01T12:00:00Z', { zone: 'Europe/Berlin' }), '2026-07-04T09:00:00+02:00');
  // A label only counts when configured (or built in); case does not matter.
  assert.equal(at('Fri Dec 4, 12:00 PM home', DEC, Z), '2026-12-04T12:00:00-05:00');
  assert.equal(at('Fri Dec 4, 12:00 PM Home', DEC, { zone: 'America/Cancun' }), null);
  assert.equal(at('Fri Dec 4, 12:00 PM PT', DEC, { zone: '' }), '2026-12-04T12:00:00-08:00');
  // A bad IANA name in config is no instant, not a throw.
  assert.equal(at('Fri Dec 4, 12:00 PM', DEC, { zone: 'Not/AZone' }), null);
});
