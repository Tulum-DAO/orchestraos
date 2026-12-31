/**
 * OptionsMenuCard — an agent's live menu (detector `pending_menu`) at the bottom of TranscriptChatView, drawn
 * as the one question card (MultiPartCard's QuestionCard; a single menu is a card of one part).
 *
 * Answering:
 *  - A pick goes straight to the pane through /agent-key, with its confirm in the same call: the pick is the
 *    confirmation, as on every question card.
 *  - Words go alone (a pick and words are exclusive), and only where the menu has a write-in. They can only reach a
 *    live menu through the card the server keeps for it, which appears a few seconds after the menu does
 *    (lib/decisionCard linkedMenuCard); until then the card says so. A permission prompt takes an option only.
 *  - The ✕ refuses the menu (the gateway presses Escape on the checked menu), in two clicks.
 *  - A gone reply frees the composer: a 409, or a dismiss that comes back 404. A newer menu, a prompt
 *    that can only be answered in the terminal, and a busy pane keep the lock. 403 stays a notice.
 *
 * The menu object arrives as a prop from the agents poll (≤10s stale), but the
 * gateway re-checks the LIVE detector on confirm, so a stale render can only
 * fail closed (409), never mis-send.
 */
import { useChatSeat, withChatSeat } from '../../lib/chatSeat';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { post, sendAgentKey, dismissAgentMenu } from '../../lib/api';
import { menuKey as answeredMenuKey, menuReplyFrees } from '../../lib/answeredMenu';
import { useAnsweredMenus } from '../../stores/answeredMenus';
import { CheckboxMenuAnswer, MultiPartAnswer, QuestionCard } from './MultiPartCard';
import { canSendWords, keptMenuCard, linkedMenuCard, withInputKinds, type MenuCardRow } from '../../lib/decisionCard';
import { onePart, singleBody, type PartAnswer } from '../../lib/multiPart';

export interface PendingMenuOption { n: string; label: string; detail?: string; input_kind?: string }
export interface PendingMenu {
  kind: 'options' | 'permission' | 'yes_no';
  question: string;
  /** What the prompt is about (a permission prompt's command), from the detector. */
  context?: string | null;
  options: PendingMenuOption[];
  selected_n?: string | null;
  chrome?: string;
  captured_at?: number;
  /** Several questions on one screen (the detector sees only the first): answered part by part (MultiPartAnswer). */
  multipart?: boolean;
  part_count?: number;
  /** Tick-boxes: one tap only ticks. The card posts every tick at once. */
  checkbox?: boolean;
  /** The bridged menu's id, the same value as its card row's op_key (#836): the card is found by it, never by words
   *  another menu also shows. Absent on a permission prompt, a codex or answer-in-terminal menu and part 2+. */
  op_key?: string | null;
}

const GONE = 'Menu is gone — answered elsewhere.';
const REPLACED = 'This prompt was replaced by a newer one. Check the screen before answering.';
const TERMINAL_ONLY = 'Answer this in the terminal. The menu is still up.';
const BUSY_PANE = 'Another sender is typing. Nothing was sent.';

export default function OptionsMenuCard({ agentId, menu, status }: { agentId: string; menu: PendingMenu; status?: string }) {
  const queryClient = useQueryClient();
  const [done, setDone] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  // The seat's status as the answer is sent, not after the await (a new prompt may already be up).
  const atPick = useRef(status ?? '');
  atPick.current = status ?? '';
  const markAnswered = useAnsweredMenus((s) => s.answered);
  const thisMenu = answeredMenuKey(menu);
  const refreshAgents = () => { void queryClient.invalidateQueries({ queryKey: ['agents'] }); };
  const answered = (statusAtPick: string | undefined) => { markAnswered(agentId, thisMenu, statusAtPick ?? ''); refreshAgents(); };

  // A new menu (different question / capture) starts clean.
  const menuKey = useMemo(() => `${menu.question}|${menu.options.map((o) => o.n + o.label).join('|')}`, [menu]);
  useEffect(() => { setDone(false); setDismissed(false); }, [menuKey]);

  const isPermission = menu.kind === 'permission';
  // The same list (and query key) the Approvals page polls, so the two share one request.
  const cardsQ = useQuery({
    queryKey: ['unified-approvals', 'live-menu'],
    queryFn: async () => {
      // hydrates-multipart: a multi-part menu's card comes back whole (answerable), not rewritten read-only.
      const r = await fetch('/api/approvals/unified', { headers: { 'X-Client-Capabilities': 'hydrates-multipart' } });
      if (!r.ok) throw new Error(`approvals: ${r.status}`);
      return r.json() as Promise<{ items: MenuCardRow[] }>;
    },
    refetchInterval: 5000,
    enabled: !isPermission && !done && !dismissed,
  });
  const found = isPermission ? undefined : linkedMenuCard(cardsQ.data?.items ?? [], agentId, menu.question, menu.op_key);
  // The server's card for this menu, kept once seen: a send marks it answered before its reply comes back, and the
  // next refresh then no longer lists it as pending; the card being answered must not lose it mid-send.
  // Only for a send of ITS OWN: a kept card the list now shows answered, or no longer lists at all (an answered bridged
  // card drops out of the pending list), while this card sent nothing was answered elsewhere, and a same-words menu
  // re-asked on that row is not this card's to answer.
  const [seen, setSeen] = useState<{ key: string; card: MenuCardRow } | null>(null);
  const [sent, setSent] = useState(false);
  if (found && (seen?.key !== menuKey || seen.card.id !== found.id)) { setSeen({ key: menuKey, card: found }); setSent(false); }
  const keptNow = seen ? cardsQ.data?.items.find((i) => i.id === seen.card.id) : undefined;
  const card = found ?? keptMenuCard(seen, menuKey, menu.op_key,
    !sent && !!cardsQ.data && (!keptNow || (keptNow.status ?? 'pending') !== 'pending'));
  const expect = { question: menu.question, context: menu.context ?? '' };
  const options = withInputKinds<PendingMenuOption>(menu.options);
  // A permission prompt takes an option only; words go only where the menu has a write-in.
  const words = !isPermission && canSendWords(options);
  const lean = menu.selected_n && menu.options.some((o) => o.n === menu.selected_n) ? menu.selected_n : null;
  const parts = onePart(menu.question || 'The agent is asking', options, { words, lean });
  // A tick-box menu takes several ticks. Words are not armed on that route.
  const tickParts = onePart(menu.question || 'The agent is asking', options, { words: false, multi: true, lean });

  const seat = useChatSeat();
  const submit = async (answers: PartAnswer[]): Promise<string | null> => {
    const statusAtPick = atPick.current;
    const body = singleBody(answers[0]);
    if (!body) return 'Pick an option, or type your answer.';
    try {
      if (body.answer_text) {
        if (!card) return 'Your words can be sent in a moment, once this menu reaches the server.';
        await post(`/approvals/unified/${encodeURIComponent(card.id)}/answer`, withChatSeat(body, seat));
        void queryClient.invalidateQueries({ queryKey: ['unified-approvals'] });
        setDone(true);
        answered(statusAtPick);
        return null;
      }
      const r = await sendAgentKey(agentId, body.option_n!, true, expect);
      if (r.status === 200 && r.ok) { setDone(true); answered(statusAtPick); return null; }
      if (r.reason === 'instance_mismatch') return REPLACED;
      if (r.reason === 'answer_in_terminal') return r.error || TERMINAL_ONLY;
      if (r.reason === 'busy') return r.activity || BUSY_PANE;
      if (menuReplyFrees(r, 'pick')) { answered(statusAtPick); return GONE; }
      if (r.status === 403) return r.error || 'That key is not enabled yet.';
      if (r.status === 428) return r.confirm_text || 'Confirmation required — send again.';
      return r.error || 'Could not send — try again.';
    } catch (e) {
      return e instanceof Error ? e.message.replace(/^API [^:]+: /, 'Could not send: ') : 'Network error — try again.';
    }
  };

  const dismiss = async (): Promise<string | null> => {
    const statusAtPick = atPick.current;
    try {
      const r = await dismissAgentMenu(agentId, expect);
      if (r.status === 200 && r.ok) { setDismissed(true); answered(statusAtPick); return null; }
      if (r.reason === 'instance_mismatch') return REPLACED;
      if (r.reason === 'answer_in_terminal') return r.error || TERMINAL_ONLY;
      if (r.reason === 'busy') return r.activity || BUSY_PANE;
      if (menuReplyFrees(r, 'dismiss')) { answered(statusAtPick); return GONE; }
      return r.error || 'Could not dismiss — try again.';
    } catch {
      return 'Network error — try again.';
    }
  };

  // A send holds the kept card while it goes; one that did not go through lets it go.
  const submitCard = async (answers: PartAnswer[]): Promise<string | null> => {
    setSent(true);
    const problem = await submit(answers);
    if (problem !== null) setSent(false);
    return problem;
  };

  // `sent` holds the kept card for this send; a send that did not go through lets it go.
  const beginAnswer = () => { setSent(true); const at = atPick.current; return (ok = true) => { if (ok) answered(at); else setSent(false); }; };

  if (menu.multipart) {
    return (
      <div className="mt-1">
        <MultiPartAnswer agentId={agentId} cardId={card?.id ?? null} onDismiss={dismiss} dismissed={dismissed} beginAnswer={beginAnswer} />
      </div>
    );
  }
  if (menu.checkbox) {
    return (
      <div className="mt-1">
        <CheckboxMenuAnswer key={menuKey} agentId={agentId} cardId={card?.id ?? null} parts={tickParts} title="The agent is asking"
          context={menu.context ? <div className="text-px13 font-mono break-words text-card-foreground/85">{menu.context}</div> : null}
          onDismiss={dismiss} dismissed={dismissed} onAnswered={() => setDone(true)} beginAnswer={beginAnswer} />
      </div>
    );
  }

  return (
    <div className="mt-1">
      <QuestionCard key={menuKey} title={isPermission ? 'Permission' : 'The agent is asking'}
        context={menu.context ? <div className="text-px13 font-mono break-words text-card-foreground/85">{menu.context}</div> : null}
        parts={parts} onSubmit={submitCard} onDismiss={dismiss} dismissed={dismissed}
        report={{ id: card?.id ?? `menu:${agentId}`, kind: isPermission ? 'permission' : 'menu', from: agentId,
          summary: menu.context ?? null }} />
    </div>
  );
}
