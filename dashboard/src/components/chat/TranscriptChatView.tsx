/**
 * TranscriptChatView — transcript-driven chat.
 *
 * Renders the conversation from the session transcript (clean, isolated
 * per-message units) and shows live agent state as a pill sourced from the
 * /agents v2 detector (agent-state-truth's lane) — NOT parsed from the pane.
 *
 * This is the single chat rendering grammar intended to be shared with iOS
 * (ConversationView). Send transport reuses the existing gateway injection.
 */
import { ChatSeatContext } from '../../lib/chatSeat';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { isAtBottom, useStickToBottom } from '../../lib/useStickToBottom';
import { addNotice, latestNotice, withNotices, type CompactionItem } from '../../lib/compaction';
import { fetchCallCards, withCallCards, type AgentCallRow } from '../../lib/callCards';
import { useCallStore } from '../../stores/callStore';
import { useCompactionNotices } from '../../stores/compactionNotices';
import { stepFrom } from '../../lib/liveStep';
import { useAgentSteps } from '../../stores/agentSteps';
import { CallAgentContext } from './callAgentContext';
import { useAgentRecord } from '../avatar/agentState';
import { buildRenderList, fetchOlderTranscript, fetchTranscript, type ChatItem } from '../../lib/transcript';
import { pageWatch, useNearTop, useOlderPages } from '../../lib/threadKit/useOlderPages';
import { firstCursor, transcriptKey } from '../../lib/threadKit/paging';
import { catchUpLine, needsOlder, newestReplyTs, readSeen, unreadTarget, writeSeen, type CatchUpNode } from '../../lib/threadKit/catchUp';
import OlderPagesNote from '../kit/OlderPagesNote';
import { liveTextOf, mergeWindow, nextPollDelay, pollItems, POLL_MS, subscribeTranscriptStream } from '../../lib/transcriptStream';
import { CHAT_WINDOW } from '../../lib/transcriptUrl';
import type { LiveTextEvent } from '../../lib/transcript.gen';
import { GroupedNodeView } from './TranscriptCards';
import { groupToolRuns } from '../../lib/toolGroups';
import { normalizeAgentState, STATE_STYLE, type LiveState } from '../../lib/agentStatus';
import { styleForAgentState, isDegraded, type FeedVerdict } from '../../lib/feedLiveness';
import OptionsMenuCard, { type PendingMenu } from './OptionsMenuCard';
import { AgentSide } from './DecisionCard';
import { ChatAgentContext } from './chatAgent';
import { useQuery } from '@tanstack/react-query';
import { BatchRecordsContext, fetchBatchRecords } from '../../lib/batchRecords';
import { fetchDecisions, interleave, takeFocusRequest, focusTarget, FOCUS_DECISION_EVENT, type FocusRequest } from '../../lib/decisions';
import { userRows, visiblePending, type PendingSend } from '../../lib/pendingSends';
import { usePendingSends } from '../../stores/pendingSends';
import { foldCardAnswers } from '../../lib/systemMessages';
import { markResults } from '../../lib/threadKit/results';
import ThreadView from '../kit/ThreadView';
import { ReactionNotice } from '../kit/Reactions';
import { ReactionsContext, type ReactionsCtx } from '../kit/reactionsContext';
import { useReactions } from '../../lib/useReactions';
import type { Reactor } from '../../lib/reactionState';
import { TRANSCRIPT_REFRESH_EVENT } from '../../lib/agentCalls';
import { useAgentTyping } from '../../stores/agentTyping';
import { REPLY_RISE_A, WORKING_ROW_AVATAR } from '../../lib/workingRowLook';
import { LiveJobsContext } from '../kit/liveJobsContext';
import { useAgentJobs } from '../../stores/agentJobs';
import { jobsByToolUse } from '../../lib/agentJobs';
import { agentRows, type LiveText } from '../../lib/threadKit/view';
import { stableLiveBlocks } from '../../lib/threadKit/liveBlocks';
import { findReveal } from '../../lib/revealStore';
import { motionReduced } from '../../lib/motion';
import { useChatStyle } from '../../lib/agentPrefs';
import { useBubbleColour } from './useBubbleColour';
import { clearSeatReady, markSeatReady, useSeatReady } from '../../stores/seatReady';
import { cachedWindow, rememberWindow } from '../../lib/seatWindow';

const NO_PENDING: PendingSend[] = [];
/** A poll read that has not answered by now is given up (the next one is tried, further off). */
const READ_TIMEOUT_MS = 30_000;

export type { LiveState };

interface Props {
  agentId: string;
  /** Harness/fixture mode: render these items instead of fetching. */
  fixtureItems?: ChatItem[];
  /** Live agent state for the status pill (raw detector OR gateway-mapped vocab). */
  state?: string;
  /** Draft text typed-but-unsent in the agent's composer (detector stranded.text). */
  strandedText?: string;
  /** Live decision menu on the agent's screen (detector pending_menu). Renders
   *  an answerable OptionsCard below the transcript when present. */
  pendingMenu?: PendingMenu | null;
  compact?: boolean;
  /** Feed health from the SHARED rule (lib/feedLiveness). When the feed is not live the pill
   *  must not paint a live colour — that is the P1: a cached 'working' pulsed yellow on this
   *  very pill for an hour while the API was down. Optional so the fixture harness, which has
   *  no feed, renders unchanged. */
  feed?: FeedVerdict;
  /** The agent page carries its own working row above the composer, so it suppresses this
   *  bar. Two renderings of one fact is how the sidebar and the page came to disagree. */
  hideStatusBar?: boolean;
  /** Words the agent is still writing that the transcript does not hold yet (a live-text stream): drawn at the end of
   *  the thread until the finished message arrives (components/kit/ThreadView.tsx). */
  liveText?: LiveText | null;
}

// State vocabulary + colors live in lib/agentStatus (shared with the title dot +
// aligned with the iOS app). The pill NEVER renders the raw status string — only
// a fixed STATE_STYLE label — so any unrecognized value (incl. a self-reported
// multi-KB blob) collapses to the neutral 'unknown' pill.
function StatePill({ state, feed }: { state: LiveState; feed?: FeedVerdict }) {
  // One rule with every other surface: stale -> grey, updating -> dimmed last-known colour.
  const s = styleForAgentState(feed, STATE_STYLE[state] || STATE_STYLE.unknown);
  return (
    <span className={`inline-flex items-center gap-1.5 text-px11 ${s.text}`}>
      <span className={`w-2 h-2 rounded-full ${s.dot}`} />
      {s.label}
    </span>
  );
}

const NO_ITEMS: ChatItem[] = [];

export default function TranscriptChatView({ agentId, fixtureItems, state = 'unknown', strandedText, pendingMenu, compact, feed, hideStatusBar, liveText: liveTextProp }: Props) {
  // Fixture mode (the QA harness) draws its items as given, in the same render as its live words, as the stream's
  // items and live words are read together (liveTextOf below).
  // A seat opened before draws its last window at once (lib/seatWindow), refreshed by its own read below; the view is
  // keyed by seat (components/agent/Feed.tsx), so no frame of the last seat survives a switch.
  const [streamItems, setItems] = useState<ChatItem[]>(() => (fixtureItems ? [] : cachedWindow(agentId) ?? []));
  const items = fixtureItems ?? streamItems;
  // A headless seat's reply still being written, from this view's own stream (a caller's liveText wins).
  // Kept with the agent it came from, so a page that switches agents never draws the last one's words.
  const [liveEv, setLiveEv] = useState<{ agentId: string; ev: LiveTextEvent } | null>(null);
  const [loading, setLoading] = useState(() => !fixtureItems && !cachedWindow(agentId));
  // The seat's other reads (cards, menus, calls, reactions) wait for its chat's first answer (stores/seatReady).
  const seatReady = useSeatReady(fixtureItems ? undefined : agentId);
  // The seat whose rows this visit has had fresh from the server (a read the route answered with no error, or the
  // stream's first rows): catching up waits for this, never for seatReady, which a failed read or READY_FALLBACK_MS
  // also sets. On a slow revisit the open would otherwise run on the cached window alone, find nothing, and the fresh
  // replies would then be marked seen without the jump or the line.
  const [freshFor, setFreshFor] = useState<string | null>(null);
  useEffect(() => { if (!fixtureItems) rememberWindow(agentId, streamItems); }, [agentId, streamItems, fixtureItems]);
  const [err, setErr] = useState<string | null>(null);
  // Compaction notices the stream sent (lib/compaction.ts), by id, kept with the agent they came from: the stream's
  // snapshots and deltas carry the transcript's lines only, so these are laid into the items on read.
  const [notices, setNotices] = useState<{ agentId: string; byId: Record<string, CompactionItem> }>({ agentId, byId: {} });
  const scrollRef = useRef<HTMLDivElement>(null);
  // Whose calls this chat's call cards are (their transcript and thumbs): this agent's.
  const agentName = useAgentRecord(agentId).name || agentId;
  const callAgent = useMemo(() => (fixtureItems ? null : { agentId, name: agentName }), [agentId, agentName, fixtureItems]);
  const columnRef = useRef<HTMLDivElement>(null);
  // FOLLOW THE TAIL ONLY WHILE THE READER IS AT IT, and otherwise keep what they are reading exactly where it is
  // while the thread changes (lib/useStickToBottom.ts; the rows are the column's children).
  const stick = useStickToBottom(scrollRef, { rows: columnRef });

  // fixture mode: render given items (above), no polling
  // A hand-off moved a call's card (lib/agentCalls refreshTranscript): read the thread again (a fresh snapshot).
  const [refreshKey, setRefreshKey] = useState(0);
  useEffect(() => {
    const on = (e: Event) => { if ((e as CustomEvent<{ agentId?: string }>).detail?.agentId === agentId) setRefreshKey((k) => k + 1); };
    window.addEventListener(TRANSCRIPT_REFRESH_EVENT, on);
    return () => window.removeEventListener(TRANSCRIPT_REFRESH_EVENT, on);
  }, [agentId]);

  // This agent's calls, for their cards on the live stream (lib/callCards.ts): read on open, on a hand-off's refresh,
  // and again once a call on this page ends (its journal is finalized a moment after the call bar goes).
  const [calls, setCalls] = useState<{ agentId: string; rows: AgentCallRow[] }>({ agentId, rows: [] });
  const onCallHere = useCallStore((s) => !!s.call && s.call.agentId === agentId);
  useEffect(() => {
    if (fixtureItems || onCallHere || !seatReady) return;
    let alive = true;
    const read = () => { void fetchCallCards(agentId).then((rows) => { if (alive) setCalls({ agentId, rows }); }); };
    read();
    const again = setTimeout(read, 2500);   // the call just ended: the journal's end time lands shortly after
    return () => { alive = false; clearTimeout(again); };
  }, [agentId, fixtureItems, refreshKey, onCallHere, seatReady]);

  // live mode: SSE stream (F1) with the poll as the fallback lane.
  // One immediate poll fetch always runs first so the chat renders instantly
  // even if the stream endpoint is unavailable (deploy skew, proxy, old API) —
  // the working poll path never regresses.
  // The newest window only (CHAT_WINDOW; older pages on scroll), and every answer MERGES into the thread drawn
  // (lib/transcriptStream.ts mergeWindow): a slow, short or empty window never takes rows off the screen.
  useEffect(() => {
    if (fixtureItems) return;
    let cancelled = false;
    let streamLive = false; // once stream items arrive, poll results never overwrite
    let polling = false;
    let pollTo: ReturnType<typeof setTimeout> | undefined;
    const stop = new AbortController();   // the read in flight ends with this view (an agent switch, unmount)
    // The seat's one critical read is in flight: its other reads wait (stores/seatReady) until the first answer.
    const answered = () => { if (!cancelled) markSeatReady(agentId); };

    const read = async (): Promise<boolean> => {
      // A read that never settles (a stalled proxy, a laptop waking) gives up after READ_TIMEOUT_MS, so the poll goes on.
      const ctl = new AbortController();
      const timer = setTimeout(() => ctl.abort(), READ_TIMEOUT_MS);
      const onStop = () => ctl.abort();
      stop.signal.addEventListener('abort', onStop);
      try {
        const r = await fetchTranscript(agentId, CHAT_WINDOW, { signal: ctl.signal });
        answered();
        if (cancelled || streamLive) return true;
        setItems((prev) => mergeWindow(prev, pollItems(prev, r)));
        if (!r.error) setFreshFor(agentId);
        setErr(r.error || null);
        setLoading(false);
        return true;                      // the route answered (its "no transcript" too): the poll keeps its cadence
      } catch (e) {
        answered();
        if (!cancelled && !streamLive) { setErr(String(e)); setLoading(false); }
        return false;
      } finally {
        clearTimeout(timer);
        stop.signal.removeEventListener('abort', onStop);
      }
    };
    /** One read (the one in flight, if there is one); true when the route answered (false: it failed or timed out). */
    let inFlight: Promise<boolean> | null = null;
    const tick = (): Promise<boolean> => (inFlight ??= read().finally(() => { inFlight = null; }));
    // The poll lane: one read at a time, the next after the last one answers, further apart while it keeps failing.
    const poll = (wait: number) => {
      pollTo = setTimeout(async () => {
        const ok = await tick();
        if (!cancelled) poll(nextPollDelay(wait, ok));
      }, wait);
    };

    void tick(); // instant backfill regardless of stream health
    const disposeStream = subscribeTranscriptStream(agentId, CHAT_WINDOW, {
      onLiveText: (ev) => { if (!cancelled) setLiveEv(ev.text ? { agentId, ev } : null); },
      // What the agent is doing now, for the line under the chat (stores/agentSteps).
      onStep: (st) => { if (!cancelled) useAgentSteps.getState().set(agentId, stepFrom(st)); },
      onCompaction: (n) => {
        if (!cancelled) setNotices((s) => ({ agentId, byId: addNotice(s.agentId === agentId ? s.byId : {}, n) }));
      },
      onItems: (its) => {
        if (cancelled) return;
        answered();
        streamLive = true;
        setItems((prev) => mergeWindow(prev, its));
        if (its.length) setFreshFor(agentId);   // an empty snapshot (an API restart) keeps the cached rows: not fresh
        setErr(null);
        setLoading(false);
      },
      onFallback: () => {
        if (cancelled || polling) return;
        polling = true;
        streamLive = false;
        setLiveEv(null);                          // the poll carries no live words
        poll(POLL_MS);
      },
    });

    return () => {
      cancelled = true;
      clearSeatReady(agentId);           // the next visit starts not ready
      useAgentSteps.getState().drop(agentId);
      disposeStream();
      if (pollTo) clearTimeout(pollTo);
      stop.abort();
    };
  }, [agentId, fixtureItems, refreshKey]);

  // Scrolling up reads the chat's history a page at a time (lib/threadKit/useOlderPages.ts): the live window above,
  // kept current by the stream or the poll, with older pages added above it. A page is read from the route's own
  // cursor (`oldest_id`); the first from the first item of the live window that starts a log line of its own, since
  // the window's top can start partway through one line (the older page brings that line back whole).
  const loadPage = useCallback(async (before: string) => fetchOlderTranscript(agentId, before), [agentId]);
  // The live window with the stream's notices in it (a notice the window already holds is updated where it stands).
  // And each ended call's card where it started (lib/callCards.ts; the poll window may already hold it).
  const liveItems = useMemo(() => {
    const withN = (notices.agentId === agentId ? withNotices(items, notices.byId) : items) as ChatItem[];
    return calls.agentId === agentId ? withCallCards(withN, calls.rows) : withN;
  }, [items, notices, calls, agentId]);
  // The newest notice, for "Compact now" in the slideout (stores/compactionNotices).
  const newest = useMemo(() => latestNotice(liveItems), [liveItems]);
  useEffect(() => { if (!fixtureItems) useCompactionNotices.getState().set(agentId, newest); }, [agentId, newest, fixtureItems]);
  const paged = useOlderPages<ChatItem>({ live: liveItems, keyOf: transcriptKey, firstCursor, load: loadPage, resetKey: agentId,
    enabled: !fixtureItems && !loading });
  const sentinelRef = useRef<HTMLDivElement>(null);
  // The first frame of a seat is light: the loading line only, so a switch replaces the last seat's chat at once, and
  // the rows (a cached window can be 150 items) draw on the next frame (never a frame of the old seat).
  const [firstFrame, setFirstFrame] = useState(!fixtureItems);
  useEffect(() => {
    if (!firstFrame) return;
    const f = requestAnimationFrame(() => setFirstFrame(false));
    return () => cancelAnimationFrame(f);
  }, [firstFrame]);
  // Not while the light first frame's empty column puts the sentinel in range, and not before the seat's first answer
  // (an older page is a non-critical read; a warm switch read one on every visit before this).
  // Watched by the first row too, not its count alone: a list held at its cap (lib/transcriptStream MAX_CLIENT_ITEMS)
  // keeps its length while its top row moves on, and a page dropped for that (landOlderPage) is read again.
  useNearTop(scrollRef, sentinelRef, () => { void paged.loadOlder(); }, pageWatch(paged.items, transcriptKey),
    !fixtureItems && !loading && !firstFrame && seatReady && paged.hasOlder);
  const shownItems = firstFrame ? NO_ITEMS : paged.items;
  const flat = useMemo(() => buildRenderList(shownItems), [shownItems]);
  const streamedLive = useMemo(
    // The live words belong after the newest line, so the live window is all they are checked against (older pages
    // hold nothing still being written).
    // Each block keeps its id across frames (lib/threadKit/liveBlocks.ts), so its word-by-word reveal follows it.
    () => {
      const lt = fixtureItems || liveEv?.agentId !== agentId ? null : liveTextOf(liveEv.ev, items);
      const blocks = stableLiveBlocks(agentId, lt?.blocks ?? []);
      return lt ? { ...lt, blocks } : null;
    },
    [liveEv, items, fixtureItems, agentId]);
  const liveText = liveTextProp !== undefined ? liveTextProp : streamedLive;
  // The agent is writing its reply: its working row says "Typing…" and its face melts into the dots.
  const typingNow = !fixtureItems && !!liveText;
  useEffect(() => {
    if (fixtureItems) return;
    useAgentTyping.getState().set(agentId, typingNow);
  }, [agentId, typingNow, fixtureItems]);
  useEffect(() => () => { useAgentTyping.getState().set(agentId, false); }, [agentId]);
  // Just-sent bubbles (lib/pendingSends): drawn until their own row arrives. Derived in render as
  // well as retired in the store, so the frame that brings the row never also draws the bubble.
  const rows = useMemo(() => userRows(items), [items]);
  const setRows = usePendingSends((s) => s.setRows);
  const onAgentState = usePendingSends((s) => s.onAgentState);
  const pendingAll = usePendingSends((s) => s.byAgent[agentId] ?? NO_PENDING);
  const pending = useMemo(() => visiblePending(pendingAll, rows), [pendingAll, rows]);
  // A layout effect, so a composer waiting on this row clears its box before the row is painted.
  useLayoutEffect(() => { if (!fixtureItems && !loading) setRows(agentId, rows); }, [agentId, rows, loading, fixtureItems, setRows]);
  // Folding consecutive tool calls (C3) means a new call can join an existing group without
  // changing the number of rendered nodes, so autoscroll keys on the UNGROUPED count below.
  // Finished work (a background job, a subagent's report) becomes a result card first, so a subagent call is not
  // folded into a run of tool calls (lib/threadKit/results.ts).
  const nodes = useMemo(() => groupToolRuns(markResults(flat, agentId)), [flat, agentId]);
  // The agent's approval cards, as bubbles under the messages they belong to (DecisionBubble). Polled, so a
  // card answered anywhere else shows as answered here too, and stays as history.
  const decisionsQ = useQuery({
    queryKey: ['agent-decisions', agentId], queryFn: () => fetchDecisions(agentId),
    enabled: !fixtureItems && seatReady, refetchInterval: 10_000, staleTime: 5_000,
  });
  // Recorded multi-part answers: an answered AskUserQuestion in the thread is drawn from these where they exist.
  const batchesQ = useQuery({
    queryKey: ['agent-menu-batches', agentId], queryFn: () => fetchBatchRecords(agentId),
    enabled: !fixtureItems && seatReady, refetchInterval: 15_000, staleTime: 5_000,
  });
  // A machine line that answers a card drawn in this chat ([DECISION ANSWERED <id>], an approval, a
  // closed human task) is shown BY that card, its outcome row; it is not drawn a second time as its
  // own card. One whose card is not here (an earlier generation's) still shows as a card.
  const shownNodes = useMemo(
    () => foldCardAnswers(nodes as { kind: string; text?: string; machine?: string }[], new Set((decisionsQ.data ?? []).map((d) => d.id))) as typeof nodes,
    [nodes, decisionsQ.data]);
  const entries = useMemo(() => interleave(shownNodes, decisionsQ.data ?? [], { cutAbove: paged.hasOlder }),
    [shownNodes, decisionsQ.data, paged.hasOlder]);
  // "Needs you" sends you to this agent's first open decision; the bell, to a named one. A card that
  // is no longer here (answered and gone, or never drawn in this chat) says so instead of doing nothing.
  const [focusNotice, setFocusNotice] = useState<string | null>(null);
  useEffect(() => {
    if (!focusNotice) return;
    const t = window.setTimeout(() => setFocusNotice(null), 5000);
    return () => window.clearTimeout(t);
  }, [focusNotice]);
  useEffect(() => {
    const show = (req: FocusRequest) => {
      const target = focusTarget(decisionsQ.data ?? [], req.decisionId);
      const el = target ? document.getElementById(`decision-${target.id}`) : null;
      if (el) {
        stick.hold();
        el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      } else if (req.decisionId) {
        setFocusNotice('That card is no longer waiting here — it may have been answered elsewhere.');
      }
    };
    const waiting = decisionsQ.data ? takeFocusRequest(agentId) : null;
    if (waiting) window.setTimeout(() => show(waiting), 50);
    const onFocusReq = (e: Event) => {
      const req = (e as CustomEvent<FocusRequest>).detail;
      if (req?.agentId === agentId && decisionsQ.data) { takeFocusRequest(agentId); show(req); }
    };
    window.addEventListener(FOCUS_DECISION_EVENT, onFocusReq);
    return () => window.removeEventListener(FOCUS_DECISION_EVENT, onFocusReq);
  }, [agentId, decisionsQ.data, stick.hold]); // eslint-disable-line react-hooks/exhaustive-deps
  // Catching up (lib/threadKit/catchUp.ts, gm msg_b387d7bd, Shaw 12-02 "I haven't seen ANYTHING since" 23:49): the first
  // read is the newest 40 items, on a busy seat a few minutes of tool work, and the near-top sentinel reads more only
  // when the reader scrolls. So on open, and whenever the first page moves on, older pages are read without a scroll
  // until the operator's last message is in the chat (at most CATCH_UP_PAGES a visit); then, once a visit, the chat
  // opens on the first reply not seen yet, with a line saying how many follow. Not if the reader scrolled meanwhile.
  // Not before this visit's fresh rows (freshFor above): the cached window alone is where the reader left off.
  const catchNodes = flat as unknown as CatchUpNode[];
  const catchingUp = !fixtureItems && !compact && !loading && !firstFrame && freshFor === agentId;
  const caught = useRef<{ agentId: string; pages: number; seen: string | null; phase: 'open' | 'jumping' | 'done' } | null>(null);
  const [catchUp, setCatchUp] = useState<{ agentId: string; replies: number } | null>(null);
  const [openDone, setOpenDone] = useState<string | null>(null);   // the seat whose open is done: seen marks may start
  useEffect(() => {
    if (caught.current?.agentId !== agentId) caught.current = { agentId, pages: 0, seen: readSeen(agentId), phase: 'open' };
    const c = caught.current;
    if (!catchingUp) return undefined;
    // No page can be read now (nothing a cursor can name: only turns not stored, or the window moved under the last
    // read): none is counted or waited for, and the open goes on to where it lands.
    if (paged.canLoad && needsOlder({ nodes: catchNodes, hasOlder: paged.hasOlder, loading: paged.loading, pagesRead: c.pages })) {
      c.pages += 1;
      void paged.loadOlder();
      return undefined;
    }
    if (c.phase !== 'open' || paged.loading) return undefined;
    const target = unreadTarget(catchNodes, c.seen);
    c.phase = 'jumping';
    // In the next frame, when the page that brought the target is laid out.
    const frame = requestAnimationFrame(() => {
      c.phase = 'done';
      setOpenDone(agentId);
      const sc = scrollRef.current;
      // Not if the reader scrolled meanwhile: the hook's own flag, since a reveal or a glide in progress keeps the
      // scroller a little above the real bottom while the reader is still there (review: busy seats lost the jump).
      if (!target || !sc || !stick.following()) return;
      const rowMark = (k: string) => columnRef.current?.querySelector(`[data-row-key="${CSS.escape(k)}"]`) ?? null;
      const mark = rowMark(target.key) ?? (target.fallbackKey ? rowMark(target.fallbackKey) : null);
      const el = mark?.nextElementSibling as HTMLElement | null;
      if (!el) return;
      el.style.scrollMarginTop = '48px';   // below the line that says how many follow
      const before = sc.scrollTop;
      el.scrollIntoView({ block: 'start' });
      // Everything from it down fits on screen: nothing moved, so the chat keeps following and no line is needed.
      if (Math.abs(sc.scrollTop - before) < 1) return;
      stick.hold();
      setCatchUp({ agentId, replies: target.replies });
    });
    return () => { cancelAnimationFrame(frame); if (c.phase === 'jumping') c.phase = 'open'; };
  }, [agentId, catchingUp, flat, paged.hasOlder, paged.loading, paged.canLoad]); // eslint-disable-line react-hooks/exhaustive-deps
  // Seen: the newest reply, while the page is visible and the chat is at its bottom (after the open's jump, so a
  // chat opened at the bottom does not mark what it is about to open on as seen). There, the line goes.
  const newestReply = useMemo(() => newestReplyTs(catchNodes), [catchNodes]);
  const markSeen = useCallback(() => {
    const sc = scrollRef.current;
    if (freshFor !== agentId || caught.current?.agentId !== agentId || caught.current.phase !== 'done' || !sc) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
    if (!isAtBottom(sc)) return;
    writeSeen(agentId, newestReply);
    setCatchUp((v) => (v ? null : v));
  }, [agentId, newestReply, freshFor]);
  useEffect(() => { markSeen(); }, [markSeen, catchUp, openDone]);
  useEffect(() => {
    document.addEventListener('visibilitychange', markSeen);
    return () => document.removeEventListener('visibilitychange', markSeen);
  }, [markSeen]);
  const onThreadScroll = useCallback(() => { stick.onScroll(); markSeen(); }, [stick.onScroll, markSeen]); // eslint-disable-line react-hooks/exhaustive-deps
  const st = normalizeAgentState(state);
  // The thread as the kit's thread view draws it: the feed's nodes and cards, then the sends still waiting for their rows.
  // How you see this agent (lib/agentPrefs.ts): Bubbles, its own look, or Modern, Arturo's. A switch only re-draws the
  // thread; the session, the draft and pending sends are untouched. The compact card (a dark box) stays Bubbles.
  const chatStyle = useChatStyle(agentId);
  const modern = !compact && chatStyle === 'modern';
  const bubbleColour = useBubbleColour(agentId);
  // Its calls' transcripts are drawn in this chat's skin, so a call reads like the chat around it.
  // Its background jobs (polled by the agent page): the launching tool card shows each one's live status.
  const agentJobs = useAgentJobs(fixtureItems ? undefined : agentId);
  const liveJobs = useMemo(() => jobsByToolUse(agentJobs), [agentJobs]);
  const callAgentInSkin = useMemo(() => (callAgent ? { ...callAgent, skin: modern ? 'modern' as const : 'bubbles' as const } : null), [callAgent, modern]);
  // Reactions on this chat's messages (lib/useReactions: read, kept live by the reactions stream, a tap shown at once),
  // laid onto the rows by the server's message ref (lib/threadKit/view agentRows) and drawn by the kit (kit/Reactions).
  const reactions = useReactions('agent-chat', seatReady || fixtureItems ? agentId : null);
  const reactionsCtx = useMemo<ReactionsCtx>(() => ({
    map: reactions.map, me: reactions.me, error: reactions.error, toggle: reactions.toggle, agentId,
    nameOf: (r: Reactor) => (r.kind === 'agent' && r.id === agentId ? agentName : r.id),
  }), [reactions.map, reactions.me, reactions.error, reactions.toggle, agentId, agentName]);
  const threadRows = useMemo(() => agentRows(entries, loading ? [] : pending, st, { modern, reactions: reactions.map }),
    [entries, pending, loading, st, modern, reactions.map]);
  // THE HAND-OFF: when the reply lands after "Typing…", it enters where the row was: up from 0.39 of the row's avatar
  // size and from 35% to full in 165 ms, ease-out (transform and opacity only; nothing else moves).
  const lastKey = threadRows.length ? threadRows[threadRows.length - 1].key : null;
  const typedAt = useRef(0);
  // when typing started or stopped (it stops in the very render the reply lands in); before the hand-off below
  useLayoutEffect(() => { typedAt.current = Date.now(); }, [typingNow]);
  const prevLast = useRef(lastKey);
  useLayoutEffect(() => {
    const before = prevLast.current;
    prevLast.current = lastKey;
    if (!lastKey || lastKey === before || Date.now() - typedAt.current > 2000) return;
    // A reply that streamed in here is already in place, word by word: it carries on as it was, it does not enter.
    if (findReveal(lastKey)) return;
    const mark = columnRef.current?.querySelector(`[data-row-key="${CSS.escape(lastKey)}"]`);
    const el = mark?.nextElementSibling as HTMLElement | null;
    if (!el || motionReduced()) return;
    el.animate([{ transform: `translateY(${REPLY_RISE_A * WORKING_ROW_AVATAR}px)`, opacity: 0.35 }, { transform: 'none', opacity: 1 }],
      { duration: 165, easing: 'cubic-bezier(0.16, 1, 0.3, 1)' });
  }, [lastKey]);
  // The idle backstop: a bubble no row could match (a long message arrives as a shorter banner)
  // goes once the agent is idle again. Only from a live feed: a stale "idle" proves nothing.
  const feedLive = !feed || !isDegraded(feed);
  // Re-checked every few seconds while a bubble shows, since a short turn can begin and end between
  // two status readings and the state then never changes here.
  const hasPending = pendingAll.length > 0;
  useEffect(() => {
    if (!feedLive || st === 'unknown') return;
    onAgentState(agentId, st === 'idle');
    if (!hasPending) return;
    const iv = window.setInterval(() => onAgentState(agentId, st === 'idle'), 5000);
    return () => window.clearInterval(iv);
  }, [agentId, st, feedLive, hasPending, onAgentState]);
  // No feed prop at all (the fixture harness) means "not fed from a live feed", which must not
  // become "the feed is dead" — it renders as before. Only an ACTUAL non-live verdict suppresses.
  // CONNECTING is not 'not live' — on first paint nothing has been contradicted yet.
  // UPDATING is not live either: the state is minutes old until the refresh lands, so no
  // "agent is working…" claim from it.
  const live = !feed || (!isDegraded(feed) && feed.health !== 'updating');

  // Another seat's transcript (the panel and the page keep this view mounted across seats) opens
  // at ITS newest message, not wherever the previous one was left.
  useLayoutEffect(() => { stick.toBottom(); }, [agentId, stick.toBottom]); // eslint-disable-line react-hooks/exhaustive-deps
  // Tapping into a composer, or the keyboard shrinking the column, brings the conversation to the
  // latest message (Shaw, 2026-10-11). The xterm's hidden textarea is the terminal, not a composer.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const onFocus = (e: FocusEvent) => {
      const t = e.target as HTMLElement | null;
      if (!t || !/^(TEXTAREA|INPUT)$/.test(t.tagName) || t.classList.contains('xterm-helper-textarea') || el.contains(t)) return;
      stick.toBottom();
      window.setTimeout(stick.toBottom, 350);   // after the keyboard has finished opening
    };
    document.addEventListener('focusin', onFocus);
    return () => document.removeEventListener('focusin', onFocus);
  }, [stick.toBottom]); // eslint-disable-line react-hooks/exhaustive-deps
  // The thread view follows (or holds the reader) whenever its rows change, in a layout effect.
  const follow = useMemo(() => ({ follow: stick.follow }), [stick.follow]);

  return (
    // A card answered from inside this chat names it (lib/chatSeat.ts): the seat gets the "answered here" notice.
    <ChatSeatContext.Provider value={agentId}>
    <BatchRecordsContext.Provider value={batchesQ.data}>
    <CallAgentContext.Provider value={callAgentInSkin}>
    <LiveJobsContext.Provider value={liveJobs}>
    {/* In Bubbles the person's bubbles take this agent's look colour (useBubbleColour); Modern never reads it. */}
    <div className={compact ? 'space-y-2' : 'flex flex-col flex-1 min-h-0'} style={bubbleColour}>
      <div
        ref={scrollRef}
        onScroll={onThreadScroll}
        data-testid="transcript-scroll"
        className={
          compact
            // A step off the page in either theme (the tone scale: near-black in dark, near-white in light), so
            // the theme-token prose inside it reads in both.
            ? 'bg-tone-950 rounded-lg p-3 max-h-96 overflow-y-auto overflow-x-hidden space-y-2.5'
            // CAPPED AND CENTRED (Shaw: prose ran ~1460px wide and the input ~1660px — unreadable,
            // and the right edges of tool cards and user bubbles were 130px apart because each
            // sized itself to a different container). ONE column, one pair of edges, shared with
            // the composer. The column below is anchored to the BOTTOM like every chat app by its
            // `mt-auto`, NOT by `justify-end` here: in a scrolling flex column `justify-end` makes
            // the overflow spill out of the TOP edge, where no scrollbar, wheel or touch can reach,
            // so a transcript taller than the pane could never be scrolled back (Shaw, 2026-10-11).
            // An auto margin only takes free space, so a short chat still sits on the composer and
            // a long one overflows downward and scrolls.
            // Never sideways (overflow-x-hidden, both layouts): nothing in the thread may widen it; wide code and
            // tables scroll in their own boxes, popovers are portaled, sticky notes still stick (2026-11-04).
            : 'flex-1 overflow-y-auto min-h-0 overflow-x-hidden overscroll-y-contain flex flex-col'
        }
      >
        {/* --composer-h: the agent page's FLOATING composer height, so the last message clears the
            pill. Unset everywhere else (the Agents-page panel, the harness): 0, i.e. py-4 as before. */}
        <ChatAgentContext.Provider value={agentId}>
        {/* A screen and a half above the first row, the next older page is read (useNearTop). No height of its own,
            and outside the rows, so neither it nor its "loading" line ever moves what the reader is looking at. */}
        {!compact && <div ref={sentinelRef} data-anchor-skip data-older-sentinel aria-hidden className="h-0 shrink-0" />}
        {!compact && <OlderPagesNote show={paged.loading} />}
        {/* Opened on replies not seen yet (catchUp above): how many, and the way to the newest. Above the rows and of no
            height, so it sticks to the top wherever the reader is and never moves a row. */}
        {catchUp?.agentId === agentId && (
          <div className="sticky z-[5] top-2 h-0 shrink-0 flex justify-center overflow-visible">
            <button type="button" data-testid="catch-up-line" onClick={() => { setCatchUp(null); stick.toBottom(); }}
              className="h-fit w-fit max-w-[92%] text-px11 text-tone-300 px-3 py-1 rounded-full border border-tone-700 bg-tone-900/95 shadow">
              {catchUpLine(catchUp.replies)} · Newest ↓
            </button>
          </div>
        )}
        <div ref={columnRef}
          className={compact ? undefined : ["mt-auto w-full max-w-[calc(860px+var(--ui-col-extra,0px))] mx-auto px-4 pt-4 ui-feed-gap", modern ? 'kit-modern' : ''].join(' ').trim()}
          style={compact ? undefined : { paddingBottom: 'calc(var(--composer-h, 0px) + 1rem)' }}
        >
        {loading || firstFrame ? (
          <div className="flex items-center gap-2 px-1 py-2">
            <div className="w-2 h-2 bg-tone-500 rounded-full animate-pulse" />
            <span className="text-xs text-tone-500">Loading conversation…</span>
          </div>
        ) : entries.length === 0 ? (
          <span className="text-xs text-tone-600">{err ? `No transcript (${err})` : 'No messages yet'}</span>
        ) : null}
        {/* The thread through the kit's thread view (components/kit/ThreadView.tsx), in the agent chat's own skin. */}
        {!loading && !firstFrame && (entries.length > 0 || pending.length > 0 || liveText) && (
          <ReactionsContext.Provider value={reactionsCtx}>
            <ThreadView rows={threadRows} skin={modern ? 'modern' : 'bubbles'} times={modern} stick={follow} liveText={liveText}
              renderNode={(node, interrupted) => <GroupedNodeView node={node} interrupted={interrupted} look="lines" />}
              onDecisionAnswered={() => void decisionsQ.refetch()} />
            <ReactionNotice />
          </ReactionsContext.Provider>
        )}
        {focusNotice && (
          <div role="status" className="sticky z-[5] bottom-2 mx-auto w-fit max-w-[92%] text-px11 text-tone-300 px-3 py-1.5 rounded-full border border-tone-700 bg-tone-900/95 shadow">
            {focusNotice}
          </div>
        )}

        {/* live decision menu (detector pending_menu) — answerable below the last
            message; menus render no transcript line so this IS how chat surfaces
            a decision-waiting agent (previously invisible/unanswerable in chat). */}
        {/* A menu from a DEAD feed is the page's version of the P1's blue chip: it offers an
            answer to a question that may no longer be on screen, and the answer cannot be
            delivered anyway. Staleness outranks a pending menu here exactly as it does in
            chipStateFor. */}
        {live && pendingMenu && pendingMenu.options?.length > 0 && (
          <AgentSide><OptionsMenuCard agentId={agentId} menu={pendingMenu} status={state} /></AgentSide>
        )}

        {/* In-flight indicator when the agent is mid-turn (transcript not flushed yet).
            THIS IS THE "FLASHING YELLOW" OF THE P1 — it pulsed amber for an hour off a cached
            'working' while the API was down. It is a claim about RIGHT NOW, so it requires a
            live feed, not just a remembered state. */}
        {live && st === 'working' && !hideStatusBar && (
          <div className="flex items-center gap-2 px-1 py-1">
            <div className="w-1.5 h-1.5 bg-amber-400 rounded-full animate-pulse" />
            <span className="text-px11 text-tone-500 italic">agent is working…</span>
          </div>
        )}
        </div>
        </ChatAgentContext.Provider>
      </div>

      {/* Status bar. The AGENT PAGE now carries a working row above its composer, so this
          bar is the compact/embedded surface's version of it (AgentCard). Two renderings of one
          fact is how the sidebar and the page came to disagree; they share lib/feedLiveness so
          they cannot say different things, and the page does not show both. */}
      {!hideStatusBar && (
      <div className="flex items-center gap-3 px-3 py-1.5 border-t border-tone-800/50">
        <StatePill state={st} feed={feed} />
        {strandedText && (
          <span className="text-px10 text-yellow-500/90 truncate">
            ✎ unsent: "{strandedText.slice(0, 60)}"
          </span>
        )}
      </div>
      )}
    </div>
    </LiveJobsContext.Provider>
    </CallAgentContext.Provider>
    </BatchRecordsContext.Provider>
    </ChatSeatContext.Provider>
  );
}
