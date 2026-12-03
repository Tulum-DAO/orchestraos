/**
 * answeredMenu.ts — a menu just answered in this tab never locks the composer.
 *
 * The answer's 200 is the truth for this tab: the lock goes at once, whatever the server still reports.
 * A reading that still lists THAT menu never re-locks. With no menu reported, only the status the seat had
 * when the answer was sent is lag. A different menu, or a different held status, locks again. The hold ends
 * after ANSWER_HOLD_MS.
 *
 * menuKey lives here. Main has no separate gone-menu module; this is only the menu's identity.
 */

export const ANSWER_HOLD_MS = 30_000;

export interface MenuLike {
  question?: string | null;
  context?: string | null;
  options?: Array<{ n?: string; label?: string }> | null;
}

/** One menu's identity: its question, context and options. */
export function menuKey(menu: MenuLike | null | undefined): string | null {
  if (!menu || typeof menu !== 'object') return null;
  const opts = Array.isArray(menu.options) ? menu.options.map((o) => `${o?.n ?? ''}:${o?.label ?? ''}`) : [];
  return JSON.stringify([menu.question ?? '', menu.context ?? '', opts]);
}

export interface AnsweredMenu { key: string | null; seq: number; status: string }

const norm = (s: string | null | undefined) => (s ?? '').trim().toLowerCase();

/** Whether the composer ignores the server's menu and 'waiting' now. */
export function answeredHolds(answered: AnsweredMenu | null | undefined, reportedKey: string | null, status?: string | null): boolean {
  if (!answered) return false;
  if (reportedKey !== null) return reportedKey === answered.key;
  return norm(status) === norm(answered.status);
}
