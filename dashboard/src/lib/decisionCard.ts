/**
 * decisionCard.ts — the rules behind the one card every decision, menu and approval is drawn as
 * (components/chat/DecisionCard.tsx), kept here so they can be tested without a browser.
 *
 * The card: a header (kind chip, question, agent, risk), the body, then Approve and Deny side by side
 * (approvals). Questions (menus, decisions) are the one question card instead (lib/multiPart.ts).
 */
import type { MenuOption } from './menuAnswer';

export type CardKind = 'decision' | 'approval';

export const CHIP_LABEL: Record<CardKind, string> = { decision: 'Decision', approval: 'Approval' };

/** Claude Code adds these to every menu; the card's own-words field does their job, so they are not shown. */
const BUILT_IN_EXTRA = /^\s*(type something\.?|chat about this\.?)\s*$/i;

export function isBuiltInExtra(opt: Pick<MenuOption, 'label'>): boolean {
  return BUILT_IN_EXTRA.test(opt.label || '');
}

/** The rows the card draws: every option except Claude Code's built-in extras. */
export function visibleOptions<T extends Pick<MenuOption, 'label'>>(options: T[]): T[] {
  return options.filter((o) => !isBuiltInExtra(o));
}

// The write-in and chat label classes, for live menus whose options arrive without a kind. Must match
// watch_gateway._FREE_TEXT_CLASSES / _CHAT_CLASS (and agent-status.py's _FREE_TEXT_LABELS).
const FREE_TEXT_LABELS = ['type something', 'write-in', 'write in', 'custom answer', 'other'];
const CHAT_LABEL = 'chat about this';

/** Each option with its kind: kept when it has one, else read from its label the way the server does. */
export function withInputKinds<T extends Pick<MenuOption, 'label' | 'input_kind'>>(options: T[]): T[] {
  return options.map((o) => {
    if (o.input_kind) return o;
    const l = (o.label || '').trim().replace(/\.+$/, '').toLowerCase();
    return { ...o, input_kind: FREE_TEXT_LABELS.includes(l) ? 'free_text' : l === CHAT_LABEL ? 'chat' : 'direct' };
  });
}

/** Words alone can only be sent when the menu has somewhere to put them: a write-in option, shown or not.
 *  Words with a picked option always go (the server keeps them as a note on that option). */
export function canSendWords(options: Pick<MenuOption, 'input_kind'>[]): boolean {
  return options.some((o) => o.input_kind === 'free_text');
}

/** "medium risk" from the card's risk level; nothing when it has none. */
export function riskText(risk: string | null | undefined): string {
  const r = (risk || '').trim().toLowerCase();
  return r ? `${r} risk` : '';
}

export type ApprovalAction = { kind: 'approve' } | { kind: 'deny'; reason: string } | { kind: 'need-reason' };

/** Approve goes at once. Deny needs a reason (the agent sees it), taken from the card's text field. */
export function approvalAction(which: 'approve' | 'deny', text: string): ApprovalAction {
  if (which === 'approve') return { kind: 'approve' };
  const reason = text.trim();
  return reason ? { kind: 'deny', reason } : { kind: 'need-reason' };
}

const baseId = (id: string | null | undefined) => String(id || '').replace(/-(?:gen|g)\d+$/, '');
const norm = (s: string | null | undefined) => String(s || '').replace(/\s+/g, ' ').trim();

export interface MenuCardRow {
  id: string;
  kind?: string | null;
  agent_id?: string | null;
  title?: string | null;
  /** A bridged menu's id (`menu:<session>:<digest>`), the same value as the live menu's pending_menu.op_key (#836). */
  op_key?: string | null;
  /** pending | approved | rejected: the unified list carries resolved cards too when it is read without ?status. */
  status?: string | null;
  menu?: { question?: string; question_visible?: string; read_only?: boolean } | null;
}

/** The question a stored menu card showed ON THE AGENT'S PANE, for matching it with the live menu: a long question
 *  the pane showed only a slice of has its full text filled in from the agent's log (menu.question), with the slice
 *  kept as menu.question_visible. The live menu carries the slice, so a match on the full text never finds it. */
export function shownQuestion(menu: { question?: string; question_visible?: string } | null | undefined,
                              fallback?: string | null): string {
  return menu?.question_visible || menu?.question || fallback || '';
}

/** The card the server keeps for an agent's live menu (it appears a few seconds after the menu does), which is
 *  the only way words reach a live menu. Matched by agent and question; none while it doesn't exist yet. The question
 *  is what the pane showed (a live menu) or the full text (the transcript's own AskUserQuestion when no live menu is
 *  reported), so a card matches on either. */
export function linkedMenuCard<T extends MenuCardRow>(items: T[], agentId: string, question: string,
                                                   menuId?: string | null): T | undefined {
  // A pending card only: inside the bridge's 15-minute re-card guard the same question + context reuses the answered
  // row, so its op_key (and its words) can belong to a card that is no longer pending (orchestraos-builder, #836 review).
  const open = (i: T) => i.kind === 'menu' && !i.menu?.read_only && baseId(i.agent_id) === baseId(agentId)
    && (i.status ?? 'pending') === 'pending';
  // The live menu names its card (op_key, #836): only that card, never an older one with the same words; none until
  // it appears. Without an id (a permission prompt, a codex or answer-in-terminal menu, part 2+ of a multi-part
  // question, a gateway before #836) the question words are all there is.
  const id = menuIdOf({ op_key: menuId });
  if (id) return items.find((i) => open(i) && i.op_key === id);
  const q = norm(question);
  if (!q) return undefined;
  return items.find((i) => open(i)
    && (norm(shownQuestion(i.menu, i.title)) === q || norm(i.menu?.question || i.title) === q));
}

/** The id one bridged terminal menu carries on its card row and on the live menu (`menu:<session>:<16-hex>`, #836),
 *  or null: any other op_key (an agent's own decision, a red alert) names no live menu. */
export function menuIdOf(row: { op_key?: string | null } | null | undefined): string | null {
  const k = String(row?.op_key || '');
  return /^menu:/.test(k) ? k : null;
}

/** The card a live menu card kept from an earlier read (a send marks it answered and the next read drops it), for this
 *  same menu only: a newer menu with the same words and options keeps the key, so when the live menu names its card
 *  (op_key) the kept card must carry that id; another menu's card is never reused (codex r86 r1 MAJOR). Never a card
 *  answered elsewhere (the list shows it resolved and this card sent nothing: codex r86 r2 MAJOR). */
export function keptMenuCard<T extends MenuCardRow>(seen: { key: string; card: T } | null, menuKey: string,
                                                    menuId?: string | null, answeredElsewhere = false): T | undefined {
  if (!seen || seen.key !== menuKey || answeredElsewhere) return undefined;
  const id = menuIdOf({ op_key: menuId });
  return !id || seen.card.op_key === id ? seen.card : undefined;
}

/** Is this live menu the one this card was bridged from? By id when both carry one (the words can repeat across
 *  menus: a slice of one question can equal another's whole text); by the words the pane showed otherwise. */
export function cardIsLiveMenu(cardOpKey: string | null | undefined, question: string,
                               live: { question?: string; op_key?: string | null }): boolean {
  const cardId = menuIdOf({ op_key: cardOpKey });
  const liveId = menuIdOf(live);
  if (cardId && liveId) return cardId === liveId;
  const q = norm(question);
  return !!q && norm(live.question) === q;
}

/** A decision row bridged from an agent's terminal menu (menu_bridge mints `menu:<session>:<digest>` op_keys): the
 *  agent is blocked on it and the pane takes a pick OR words, never both. Rows an agent posts itself have other keys. */
export function isTerminalMenu(row: { op_key?: string | null }): boolean {
  return /^menu:/.test(row.op_key || '');
}
