/**
 * A card's "Decide by:" opener (FOUNDATION §2: a decision card's summary opens with
 * `Decide by: <when> · If no answer: … · Cost of waiting: …`), read for the web list.
 *
 * decideByText: the <when> text, as written (null when the summary does not open with it).
 * decideByAt:   the instant that text names, as ISO with the zone's offset, only when it is unambiguous:
 *   [weekday] [Mon D | D Mon][,] H:MM [AM|PM] [zone label]
 *   - no label: the install's zone (orchestra.toml [operator] timezone); none set: no instant.
 *     A label: ET/CT/MT/PT/UTC, or one of [operator.zone_labels] (the words your cards write, e.g. a city);
 *     offsets follow the zone's daylight time via Intl;
 *   - month + day: the year that puts it nearest the card's created_at (Dec -> Jan rolls over); a weekday given
 *     with it must agree, or the text contradicts itself and nothing is read;
 *   - a weekday alone: the first such day at or after created_at's date in that zone (the same day counts);
 *   - anything else (today/tomorrow, an unknown zone label, a time alone): null.
 * No new dependency: offsets come from Intl.DateTimeFormat.
 */

const SEP = ' · ';
const PREFIX = 'Decide by:';

export function decideByText(summary: string | null | undefined): string | null {
  if (typeof summary !== 'string' || !summary.startsWith(PREFIX)) return null;
  let rest = summary.slice(PREFIX.length);
  const nl = rest.indexOf('\n');
  if (nl >= 0) rest = rest.slice(0, nl);
  const cut = rest.indexOf(SEP);
  if (cut >= 0) rest = rest.slice(0, cut);
  rest = rest.trim();
  return rest || null;
}

/** Where a card's times are: the install's own zone (no label) and the label words it may write. */
export interface DecideByZones { zone: string; labels?: Record<string, string> }
const BUILTIN: Record<string, string> = {
  et: 'America/New_York', ct: 'America/Chicago', mt: 'America/Denver', pt: 'America/Los_Angeles', utc: 'UTC',
};
function zoneFor(label: string | undefined, z: DecideByZones): string | null {
  if (!label) return z.zone || null;
  const k = label.toLowerCase();
  for (const [name, iana] of Object.entries(z.labels || {})) if (name.toLowerCase() === k) return iana;
  return BUILTIN[k] ?? null;
}
const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
const WEEKDAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
const MON = '(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\\.?';
const DAY = '(sun|mon|tue|wed|thu|fri|sat)[a-z]*\\.?';
const SHAPE = new RegExp(
  `^(?:${DAY},?\\s+)?` +
  `(?:(?:${MON}\\s+(\\d{1,2})|(\\d{1,2})\\s+${MON}),?\\s+)?` +
  `(?:at\\s+)?(\\d{1,2}):(\\d{2})(?:\\s*([ap])\\.?m\\.?)?` +
  `(?:\\s+([a-z][a-z.'-]*))?$`, 'i');

interface Wall { y: number; mo: number; d: number; h: number; mi: number }

const fmtCache = new Map<string, Intl.DateTimeFormat>();
function wallOf(ms: number, zone: string): Wall & { wd: number } {
  let f = fmtCache.get(zone);
  if (!f) {
    f = new Intl.DateTimeFormat('en-US', {
      timeZone: zone, hourCycle: 'h23', weekday: 'short',
      year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric',
    });
    fmtCache.set(zone, f);
  }
  const p: Record<string, string> = {};
  for (const part of f.formatToParts(new Date(ms))) p[part.type] = part.value;
  return { y: +p.year, mo: +p.month, d: +p.day, h: +p.hour % 24, mi: +p.minute,
    wd: WEEKDAYS.indexOf(String(p.weekday).slice(0, 3).toLowerCase()) };
}

/** Minutes east of UTC that `zone` is at instant `ms`. */
function offsetMin(ms: number, zone: string): number {
  const w = wallOf(ms, zone);
  const asUtc = Date.UTC(w.y, w.mo - 1, w.d, w.h, w.mi);
  return Math.round((asUtc - Math.floor(ms / 60000) * 60000) / 60000);
}

/** The instant of a wall-clock time in `zone`, with the offset in force then. */
function instantOf(w: Wall, zone: string): { ms: number; off: number } {
  const guess = Date.UTC(w.y, w.mo - 1, w.d, w.h, w.mi);
  let off = offsetMin(guess, zone);
  let ms = guess - off * 60000;
  const off2 = offsetMin(ms, zone);
  if (off2 !== off) { off = off2; ms = guess - off * 60000; }
  return { ms, off };
}

const pad = (n: number, w = 2) => String(Math.abs(n)).padStart(w, '0');

function iso(w: Wall, off: number): string {
  const sign = off < 0 ? '-' : '+';
  return `${pad(w.y, 4)}-${pad(w.mo)}-${pad(w.d)}T${pad(w.h)}:${pad(w.mi)}:00${sign}${pad(Math.trunc(off / 60))}:${pad(off % 60)}`;
}

/** Day-of-week (0 = Sunday) of a calendar date; null when the date does not exist (Feb 30). */
function weekdayOf(y: number, mo: number, d: number): number | null {
  const t = new Date(Date.UTC(y, mo - 1, d));
  if (t.getUTCFullYear() !== y || t.getUTCMonth() !== mo - 1 || t.getUTCDate() !== d) return null;
  return t.getUTCDay();
}

export function decideByAt(text: string | null | undefined, createdAt: string | null | undefined,
  zones: DecideByZones): string | null {
  if (typeof text !== 'string' || typeof createdAt !== 'string') return null;
  const created = Date.parse(createdAt);
  if (Number.isNaN(created)) return null;
  const m = SHAPE.exec(text.trim().replace(/\.+$/, ''));   // "Fri 18:00 ET." (a sentence's full stop)
  if (!m) return null;
  const [, wdS, monA, dayA, dayB, monB, hS, miS, ap, zoneS] = m;
  const zone = zoneFor(zoneS, zones);
  if (!zone) return null;
  try { new Intl.DateTimeFormat('en-US', { timeZone: zone }); } catch { return null; }   // a bad IANA name in config
  let h = Number(hS);
  const mi = Number(miS);
  if (mi > 59) return null;
  if (ap) {
    if (h < 1 || h > 12) return null;
    h = (h % 12) + (ap.toLowerCase() === 'p' ? 12 : 0);
  } else if (h > 23) return null;
  const wd = wdS ? WEEKDAYS.indexOf(wdS.slice(0, 3).toLowerCase()) : null;
  const monS = monA || monB;
  const here = wallOf(created, zone);

  if (monS) {
    const mo = MONTHS.indexOf(monS.slice(0, 3).toLowerCase()) + 1;
    const d = Number(dayA || dayB);
    let best: { w: Wall; ms: number; off: number } | null = null;
    for (const y of [here.y - 1, here.y, here.y + 1]) {
      const dow = weekdayOf(y, mo, d);
      if (dow === null) continue;
      const w = { y, mo, d, h, mi };
      const { ms, off } = instantOf(w, zone);
      if (!best || Math.abs(ms - created) < Math.abs(best.ms - created)) best = { w, ms, off };
    }
    if (!best) return null;
    if (wd !== null && weekdayOf(best.w.y, best.w.mo, best.w.d) !== wd) return null;
    return iso(best.w, best.off);
  }

  if (wd === null) return null;                 // a time alone names no day
  const ahead = (wd - here.wd + 7) % 7;
  const day = new Date(Date.UTC(here.y, here.mo - 1, here.d + ahead));
  const w = { y: day.getUTCFullYear(), mo: day.getUTCMonth() + 1, d: day.getUTCDate(), h, mi };
  return iso(w, instantOf(w, zone).off);
}

/** Both fields for a card whose description (summary, else question) was written at `createdAt`: the approvals list,
 *  the chat's decisions feed and a card opened by reference all read them from here. */
export function decideByFields(description: string | null | undefined, createdAt: string | null | undefined,
  zones: DecideByZones): { decide_by: string | null; decide_by_at: string | null } {
  const text = decideByText(description);
  return { decide_by: text, decide_by_at: text ? decideByAt(text, createdAt, zones) : null };
}
