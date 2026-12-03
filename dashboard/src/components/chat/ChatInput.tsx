/**
 * ChatInput — the floating pill composer: attach (+), text, caller slots
 * (model, voice) and a round send button that becomes Stop while the seat is mid-turn.
 */
import { useState, useRef, useLayoutEffect, useEffect, type ReactNode } from 'react';
import { clsx } from 'clsx';
import { Plus, Paperclip, X, ClipboardList, MoreHorizontal, AudioLines } from 'lucide-react';
import RoundAction from '../kit/RoundAction';
import { roundView } from '../../lib/roundAction';
import { injectAgentVerified, type InjectResult } from '../../lib/api';
import { sendPanelHeadline, shouldSendPhoto, instantOutcome, retryText, canForceRetry, composerKeyAction, composerKeys, keyArgs } from '../../lib/composerGate';
import { useDeviceSetting } from '../../lib/deviceSettings';
import { logAction } from '../../lib/user-actions';
import { isLargePaste, fencePaste } from '../../lib/pastedText';
import { COMPOSER_ACCEPT, newFiles, pasteAttachesFiles, attachmentMarkers } from '../../lib/composerFiles';
import { pendingFields, type PendingAnswer, type PendingKind } from '../../lib/pendingSends';
import { usePendingSends, rowIdsAtSend, newPendingId } from '../../stores/pendingSends';
import { useComposerDraft, nextDraftId, readDraft, draftSetters, type DraftFile, type DraftPaste } from '../../stores/composerDrafts';
import { newSendId, takeSendId, sendKey, keepSendId, forgetSendId, forgetIfEdited, keptSend } from '../../lib/sendId';
import { unconfirmed } from '../../lib/heldEchoReconcile';

// A held large paste: kept out of the textarea (which shows a compact token at
// the paste's position) and serialized into the fenced grammar on submit.
type HeldPaste = DraftPaste;
// An attached file waiting to be sent. `preview` is an object URL for an image's thumbnail.
type PendingFile = DraftFile;
// Token the composer shows in-place for a held paste. Parseable back to the id;
// user can delete it to drop the paste, and it marks WHERE the paste sits.
const pasteToken = (p: HeldPaste) => `〖paste ${p.id} · ${p.lines} lines〗`;
const TOKEN_RE = /〖paste (\d+) · \d+ lines〗/g;
/** A settled answer clears what an accepted bubble said while its status was read: its tip and its backstop hold. */
const SETTLED = { tooltip: undefined, accepted: undefined, unconfirmed: undefined } as const;

interface Props {
  agentId: string;
  disabled?: boolean;
  placeholder?: string;
  /**
   * Whether file attach is supported for this agent. Attach/upload is ALWAYS
   * allowed regardless of busy state — only the SEND is gated (the gateway 409
   * handles busy). Attach is only disabled for genuinely unsupported targets
   * (machine != vps, SPEC_ios-attach §B.5). Default true.
   */
  attachSupported?: boolean;
  /**
   * B1/B3 controlled-draft seam (Agent Page v1, DEC-1789508247033721) — ALL
   * new props are optional and additive. When BOTH `draft` and
   * `onDraftChange` are supplied, the textarea is controlled by the caller
   * (e.g. Composer.tsx binding it to VoiceControls' onPartial/onFinal)
   * instead of the internal `text` state. Omitted by every other caller
   * (qa-harness.tsx, AgentCard.tsx) — behavior for them is
   * byte-for-byte unchanged.
   */
  draft?: string;
  onDraftChange?: (t: string) => void;
  /**
   * When supplied, handleSend calls this INSTEAD of the internal
   * injectAgentVerified/messageAgent path (e.g. Composer.tsx's
   * sendToAgent bridge). Omitted by every other caller — internal path runs
   * unchanged for them.
   */
  onSend?: (
    payload: { text: string; attachments: File[] },
    opts: { force: boolean; priorRowIds?: ReadonlySet<string>; clientSendId?: string; onAccepted?: (pending: PendingAnswer) => void }
  ) => Promise<{ ok: boolean; note?: string; queued?: boolean; held?: boolean; refused?: boolean;
    forgetSendId?: boolean;
    composer_text?: string; stranded?: { text?: string; age_s?: number };
    /** The server accepted it: the bubble that replaces the box's text (lib/pendingSends). */
    pending?: { text: string; kind: PendingKind; pointer?: string; tooltip?: string; unconfirmed?: boolean } }>;
  /** Rendered INSIDE the pill's right cluster, after the delivery mode and before `trailing`
      (the agent page puts the model chip here). Secondary controls belong on this baseline
      rather than stacked underneath it — a second row of controls under Send reads as a
      junk drawer, which is the defect these two slots exist to prevent. */
  leading?: ReactNode;
  /** Rendered inside the pill, immediately before Send/Stop (the agent page's voice controls). */
  trailing?: ReactNode;
  /** May Stop be offered right now? The caller decides with composerGate.canStopTurn (mid-turn
   *  AND no pending menu): Stop presses Esc, and Esc at a prompt ANSWERS it (#334). */
  canStop?: boolean;
  /** Extra rows for the narrow-phone overflow menu (below 480px the delivery mode and the
   *  caller's secondary controls fold into one "more" button so the text gets the row).
   *  `close` dismisses the menu. Callers that pass nothing still get the delivery-mode rows. */
  menuItems?: (close: () => void) => ReactNode;
  /** Interrupt the agent's turn (the same Esc key the Dev-mode ActionBar sends). Absent = no Stop. */
  onStop?: () => Promise<unknown> | void;
  /** This composer's call, for the round button (lib/roundAction.ts): empty box → Call, End during a call; no call
   *  possible → a dimmed Call with the reason. Absent = no call here (the empty button is a disabled Send). */
  call?: { inCall: boolean; available: boolean; reason?: string; agentName: string; onToggle: () => void };
}

async function uploadImage(file: File): Promise<string> {
  const formData = new FormData();
  formData.append('file', file);
  const res = await fetch('/api/uploads', { method: 'POST', body: formData });
  if (!res.ok) throw new Error(`Upload failed: ${res.status}`);
  const data = await res.json();
  return data.path;
}

export default function ChatInput({ agentId, disabled, placeholder, attachSupported = true, draft, onDraftChange, onSend, leading, trailing, canStop, onStop, menuItems, call }: Props) {
  // Text, held pastes and attached files live in the agent's draft (stores/composerDrafts.ts), so they survive
  // this box being unmounted: switching the page to Dev, or to another agent and back.
  const { draft: stored, setText: setInternalText, setFiles: setPendingFiles, setPastes } = useComposerDraft(agentId);
  const [sendShortcut] = useDeviceSetting('sendShortcut');   // Settings › General › Send shortcut
  const internalText = stored.text;
  // Single accessor pair every read/clear/paste/send path goes through, so
  // there is exactly one send path regardless of controlled vs internal
  // mode. `controlled` only turns true when BOTH props are supplied by the
  // caller — omitting either (as the 3 other callers do) keeps this on the
  // internal-state branch, unchanged from before.
  const controlled = draft !== undefined && onDraftChange !== undefined;
  const getText = () => (controlled ? (draft as string) : internalText);
  const setTextAll = (next: string) => {
    if (controlled) onDraftChange!(next);
    else setInternalText(next);
  };
  const text = getText();
  useEffect(() => { forgetIfEdited(agentId, text); }, [agentId, text]);
  // The box's CURRENT text for callbacks that outlive the render that created them (a send in flight).
  const getTextRef = useRef(getText);
  getTextRef.current = getText;
  const setText = (updater: string | ((prev: string) => string)) => {
    const prev = getText();
    const next = typeof updater === 'function' ? (updater as (p: string) => string)(prev) : updater;
    setTextAll(next);
  };
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  // Success is a BOOLEAN. The styling below tested `result === 'Sent'`, which held only while
  // every success said exactly that — the durable path also reports "Queued — agent is busy"
  // and "Held — will deliver at the next turn boundary", both SUCCESSES, both rendered RED.
  // Same regression as d3cd511 in AgentCard, missed here. Found by the eslint selector rule
  // added in this commit, in seconds, after a grep and two readings had not.
  const [resultOk, setResultOk] = useState(false);
  const [busy, setBusy] = useState<{
    reason?: string; state?: string; activity?: string;
    composer_text?: string; stranded?: { text?: string; age_s?: number };
    attemptText: string;
  } | null>(null);
  // A LIST, not one file: the web chat box used to hold a single attachment, so a second pick,
  // drop or paste replaced the first, while every other surface (iOS, iPad, macOS, Quest)
  // attaches several at once. The send path already carried `attachments: File[]`.
  const pendingFiles = stored.files;
  // addFiles/removeFiles update this at once, so two adds in one frame still dedupe. A thumbnail's object URL is
  // released when its file is removed or sent, not on unmount: the file stays in the draft.
  const pendingFilesRef = useRef<PendingFile[]>(pendingFiles);
  useEffect(() => { pendingFilesRef.current = pendingFiles; }, [pendingFiles]);
  const hasFiles = pendingFiles.length > 0;
  const [isDragging, setIsDragging] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textAreaRef = useRef<HTMLTextAreaElement>(null);
  const pastes = stored.pastes;

  // Intercept a LARGE paste: keep the content as an object, drop a compact token
  // at the caret so its position in the message is preserved, and show a chip.
  // Small pastes fall through to the browser's normal inline paste.
  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const clip = e.clipboardData?.getData('text') ?? '';
    // A pasted screenshot or copied files (no text) attach, all of them.
    const clipFiles = e.clipboardData?.files;
    if (attachSupported && clipFiles && pasteAttachesFiles(clipFiles.length, clip)) {
      e.preventDefault();
      addFiles(clipFiles);
      return;
    }
    if (!clip || !isLargePaste(clip)) return; // small paste → default inline
    e.preventDefault();
    // From this agent's own draft: the box can stay mounted while the page switches agents.
    const id = nextDraftId(pastes);
    const held: HeldPaste = { id, content: clip, lines: clip.split('\n').length, chars: clip.length };
    const el = textAreaRef.current;
    const start = el ? el.selectionStart : text.length;
    const end = el ? el.selectionEnd : text.length;
    const token = pasteToken(held);
    const next = text.slice(0, start) + token + text.slice(end);
    setText(next);
    setPastes((prev) => [...prev, held]);
    // restore caret after the token on next tick
    requestAnimationFrame(() => {
      const e2 = textAreaRef.current;
      if (e2) { const pos = start + token.length; e2.selectionStart = e2.selectionEnd = pos; e2.focus(); }
    });
  };

  const removePaste = (id: number) => {
    const p = pastes.find((x) => x.id === id);
    if (p) setText((t) => t.replace(pasteToken(p), ''));
    setPastes((prev) => prev.filter((x) => x.id !== id));
  };

  // Serialize the composed text: expand each surviving token (in message order)
  // into a fenced paste block, renumbering #1..#k by position. Tokens the user
  // deleted are dropped. Returns the agent-facing string.
  const serializeForSend = (raw: string): string => {
    const byId = new Map(pastes.map((p) => [p.id, p]));
    let n = 0;
    return raw.replace(TOKEN_RE, (_m, idStr) => {
      const p = byId.get(Number(idStr));
      if (!p) return '';           // token for a dropped paste
      n += 1;
      return fencePaste(n, p.content);
    });
  };

  // Remove the given attachments (by id). Used by a chip's X and after a send, which clears ONLY
  // the files it sent: a file attached while the send was in flight stays in the composer.
  const removeFiles = (ids: readonly number[]) => {
    const drop = new Set(ids);
    pendingFilesRef.current = pendingFilesRef.current.filter((p) => !drop.has(p.id));
    setPendingFiles((prev) => {
      prev.forEach((p) => { if (drop.has(p.id) && p.preview) URL.revokeObjectURL(p.preview); });
      return prev.filter((p) => !drop.has(p.id));
    });
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  // Append every file from a pick, drop or paste (a repeat of an attached file is skipped).
  const addFiles = (incoming: ArrayLike<File> | null | undefined) => {
    const fresh = newFiles(pendingFilesRef.current.map((p) => p.file), incoming);
    if (!fresh.length) return;
    const entries = fresh.map((file) => ({
      id: nextDraftId(pendingFilesRef.current) + fresh.indexOf(file),
      file,
      preview: file.type.startsWith('image/') ? URL.createObjectURL(file) : null,
    }));
    pendingFilesRef.current = [...pendingFilesRef.current, ...entries];
    setPendingFiles((prev) => [...prev, ...entries]);
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(true);
  };
  const handleDragLeave = () => setIsDragging(false);
  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
    if (!attachSupported) return;
    addFiles(e.dataTransfer.files);
  };

  // send(force): force re-sends the retained text through the gateway's human
  // override (skips composer/stranded gates; NEVER the active-turn gate).
  const handleSend = async (force = false) => {
    if (disabled) return;
    // On a normal send we compose from the input; on a force retry we reuse the
    // text the gateway just refused (retained in busy.attemptText).
    if (!force && !text.trim() && !hasFiles) return;
    if (force && !canForceRetry(busy?.attemptText, busy?.state, hasFiles)) return;
    logAction('chat.inject', agentId, text.trim().slice(0, 100));
    setSending(true);
    setResultOk(false);
    setResult(null);
    let failed = false;
    try {
      // Expand any held large pastes into the fenced grammar at their position.
      // A forced retry sends what is in the box NOW: the operator may have fixed the text after the
      // refusal, and re-sending the stale attemptText silently discarded that edit (review of #198).
      let messageText = retryText(force, serializeForSend(text).trim(), busy?.attemptText);

      if (onSend) {
        // B1 send-bridge seam: the caller (e.g. Composer.tsx's sendToAgent
        // bridge) owns delivery + upload — pass every pending file through as a
        // raw File attachment (instead of this file's own uploadImage() +
        // inline [IMAGE:]/[FILE:] marker) and let onSend do the upload and
        // P3 state mapping. The internal inject/inbox path below is
        // untouched and only runs when onSend is absent.
        // A forced retry normally carries text only (the photo of a queued/held send was already
        // uploaded and cleared). A forced retry of a REFUSED send must carry the photo the refusal
        // kept, or the operator's screenshot is silently dropped (review of #198).
        const sendPhoto = shouldSendPhoto(hasFiles, force, busy?.state);
        const sent = sendPhoto ? pendingFiles : [];
        const attachments = sent.map((p) => p.file);
        const clearSent = () => removeFiles(sent.map((p) => p.id));
        // THE PHOTO IS NOT CLEARED UNTIL THE SEND SUCCEEDS (P1 2026-10-06: the API was down for
        // an hour and every send failed; clearing here threw the attachment away on the way to a
        // failure, so the operator lost it and had to re-pick it). Nothing is destroyed before
        // the thing that could fail has not failed.
        // A normal send clears the box and shows a sending bubble before the answer, so the words
        // are in the chat while the server types them. They come back only if that send did not go.
        // The row ids on screen now are the ones that can never confirm this send.
        const display = text.trim() ? messageText : (attachments.length ? '(attachments)' : messageText);
        const replyOpt = {};
        if (!force) {
          const sendKeyNow = sendKey(messageText, attachments);
          const taken = takeSendId(agentId, sendKeyNow, false);
          const clientSendId = taken.id;
          const rowsAtSend = taken.priorRowIds ?? rowIdsAtSend(agentId);
          const pendingId = newPendingId();
          const sendAgent = agentId;
          const boxText = getText();
          const boxPastes = [...pastes];
          usePendingSends.getState().add({
            id: pendingId, agentId, display, text: messageText, kind: 'sending', priorRowIds: rowsAtSend, createdAt: Date.now(),
          });
          setTextAll('');
          setPastes([]);
          let landed = false;
          const hasLanded = (id: string) => landed && id === pendingId;
          const onRows = (st: { rows: Record<string, { id: string; text: string }[]> }) => {
            const rows = st.rows[agentId];
            if (landed || !rows || !messageText.trim()) return;
            if (unconfirmed([{ text: messageText, priorRowIds: rowsAtSend }], rows).length === 0) landed = true;
          };
          const unsubscribe = usePendingSends.subscribe(onRows);
          const putBack = (keep: boolean) => {
            usePendingSends.getState().remove(sendAgent, pendingId);
            if (keep) keepSendId(sendAgent, { id: clientSendId, key: sendKeyNow, box: boxText, priorRowIds: rowsAtSend, at: taken.at });
            // The store, not the box this render closed over: after Dev and back that ref is a stale empty string
            // and would overwrite words typed in the new box. A controlled panel still reads its own text.
            const live = controlled ? getTextRef.current() : readDraft(agentId).text;
            if (!live.trim()) { setTextAll(boxText); setPastes(boxPastes); }
          };
          let res: Awaited<ReturnType<NonNullable<typeof onSend>>>;
          try {
            const onAccepted = (p: PendingAnswer) => { if (!hasLanded(pendingId)) usePendingSends.getState().update(sendAgent, pendingId, pendingFields(p)); };
            res = await onSend({ text: messageText, attachments }, { force, priorRowIds: rowsAtSend, clientSendId, onAccepted, ...replyOpt });
          } catch (err) {
            unsubscribe();
            putBack(true);
            throw err;
          } finally {
            unsubscribe();
          }
          if (hasLanded(pendingId)) {
            usePendingSends.getState().remove(sendAgent, pendingId);
            setBusy(null);
            setResultOk(true);
            clearSent();
            return;
          }
          if (instantOutcome(res) === 'settle') {
            forgetSendId(agentId, clientSendId);
            usePendingSends.getState().update(agentId, pendingId, { ...SETTLED, ...(res.pending ? pendingFields(res.pending) : { kind: 'sent' }) });
            clearSent();
            setBusy(null);
            setResultOk(true);
            setResult(res.note || null);
          } else if (res.refused) {
            putBack(true);
            setBusy({
              reason: res.note, state: 'stranded', activity: res.note, attemptText: messageText,
              composer_text: res.composer_text, stranded: res.stranded,
            });
            setResultOk(false);
            setResult(null);
          } else {
            putBack(!res.forgetSendId);
            setBusy(null);
            setResultOk(false);
            setResult(res.note || 'Failed');
            failed = true;
          }
          return;
        }
        const forcedId = newSendId();
        const rowsAtSend = rowIdsAtSend(agentId);
        const priorRowIds = rowsAtSend;
        const boxAtSend = getText();
        const stored = readDraft(agentId);
        const pastesAtSend = stored.pastes;
        const boxNow = () => (controlled ? getTextRef.current() : readDraft(agentId).text);
        const draftNow = draftSetters(agentId);
        // A controlled panel clears its own box. The store is the full page's draft, so clearing it here
        // would wipe words the page still holds and leave the panel full.
        const clearNow = () => { if (controlled) setTextAll(''); else { draftNow.setText(''); draftNow.setPastes([]); } };
        let landedEarly = false;
        let acceptedId: string | null = null;
        const onRows = (st: { rows: Record<string, { id: string; text: string }[]> }) => {
          const rows = st.rows[agentId];
          if (landedEarly || !rows || !messageText.trim()) return;
          if (unconfirmed([{ text: messageText, priorRowIds }], rows).length === 0) {
            landedEarly = true;
            if (boxNow() === boxAtSend) clearNow();
            clearSent();
          }
        };
        const unsubscribe = usePendingSends.subscribe(onRows);
        const keptNow = keptSend(agentId);
        let res: Awaited<ReturnType<NonNullable<typeof onSend>>>;
        try {
          const onAccepted = (p: PendingAnswer) => {
            if (landedEarly) return;
            if (acceptedId) { usePendingSends.getState().update(agentId, acceptedId, pendingFields(p)); return; }
            acceptedId = newPendingId();
            usePendingSends.getState().add({ id: acceptedId, agentId, display, ...pendingFields(p), priorRowIds, createdAt: Date.now() });
            if (boxNow() === boxAtSend) clearNow();
          };
          res = await onSend({ text: messageText, attachments }, { force, priorRowIds, clientSendId: forcedId, onAccepted, ...replyOpt });
        } finally {
          unsubscribe();
        }
        if (landedEarly) { setBusy(null); setResultOk(true); setResult(res.ok ? res.note || null : null); return; }
        if (acceptedId && !landedEarly && instantOutcome(res) !== 'settle') {
          if (!res.forgetSendId && !landedEarly && boxNow() === boxAtSend && keptNow?.box !== boxAtSend) keepSendId(agentId, { id: forcedId, key: sendKey(messageText, attachments), box: boxAtSend, priorRowIds });
          // The bubble goes. Words return only when the box was not typed over.
          usePendingSends.getState().remove(agentId, acceptedId);
          acceptedId = null;
          if (!boxNow().trim()) {
            if (controlled) setTextAll(boxAtSend);
            else { draftNow.setText(boxAtSend); draftNow.setPastes(pastesAtSend); }
          }
        }
        if (res.refused) {
          setBusy({
            reason: res.note, state: 'stranded', activity: res.note, attemptText: messageText,
            composer_text: res.composer_text, stranded: res.stranded,
          });
          setResultOk(false);
          setResult(null);
        }
        if (acceptedId) { setBusy(null); clearSent(); setResultOk(true); setResult(res.note || null); }
        if (acceptedId) {
          usePendingSends.getState().update(agentId, acceptedId, { ...SETTLED, ...(res.pending ? pendingFields(res.pending) : { kind: 'sent' }) });
          return;
        }
        if (!res.pending && instantOutcome(res) === 'failed') {
          setBusy(null);
          setResultOk(false);
          setResult(res.note || 'Failed');
          failed = true;
        }
        if (!res.pending) return;
        if (instantOutcome(res) === 'settle') {
          if (keptNow?.box === boxAtSend) forgetSendId(agentId, keptNow.id);
          clearSent();
          setBusy(null);
          if (!acceptedId) { setText(''); setPastes([]); } else if (boxNow() === boxAtSend) clearNow();
          if (res.pending && !acceptedId) {
            usePendingSends.getState().add({
              id: newPendingId(), agentId, display, text: res.pending.text, kind: res.pending.kind,
              pointer: res.pending.pointer, priorRowIds, createdAt: Date.now(),
            });
          }
          setResultOk(true);
          setResult(res.note || null);
        } else {
          setBusy(null);
          setResultOk(false);
          setResult(res.note || 'Failed');
          failed = true;
        }
        return;
      }

      if (!force && hasFiles) {
        // Upload them ALL before clearing any: if one upload fails the throw lands in the catch
        // below and every file stays attached for another try.
        const sent = pendingFiles;
        const uploaded = await Promise.all(sent.map(async (p) => ({ path: await uploadImage(p.file), type: p.file.type })));
        messageText = attachmentMarkers(uploaded, messageText);
        removeFiles(sent.map((p) => p.id));
      }

      // Every send goes straight into the agent's terminal (the old Now/Inbox picker is gone;
      // a busy agent still gets the queued/held path through the refusal panel below).
      const res: InjectResult = await injectAgentVerified(agentId, messageText, force);
      if (res.status === 200 && res.injected) {
        setBusy(null);
        setResultOk(true);
        setResult('Sent');
        setText('');
        setPastes([]);
      } else if (res.status === 409) {
        // Refused — surface why + retain the text for a possible force retry.
        setBusy({
          reason: res.reason,
          state: res.state,
          activity: res.activity,
          composer_text: res.composer_text,
          stranded: res.stranded,
          attemptText: messageText,
        });
        setResultOk(false);
        setResult(null);
      } else if (res.status === 502) {
        setResultOk(false);
        setResult('Delivery unverified — try again');
      } else {
        setResultOk(false);
        setResult('Failed' + (res.error ? ': ' + res.error : ''));
      }

    } catch (err: unknown) {
      setResultOk(false);
      setResult('Error: ' + ((err instanceof Error && err.message) || 'unknown'));
      failed = true;
    } finally {
      setSending(false);
      // Only a SUCCESS notice is transient. A failure stays until the next attempt — it is the
      // only thing telling the operator their message did not go, and it outlived a 3s timeout
      // by about an hour during the P1.
      if (!failed) setTimeout(() => setResult(null), 3000);
    }
  };

  // The round button is STOP only while the seat is mid-turn with no menu open (the caller's
  // canStop, see composerGate.canStopTurn) AND there is nothing to send: text typed mid-turn is
  // still a send, because the CLI queues it (lib/roundAction.ts).

  // Stop presses Esc in the seat's pane. A ref, not state, guards it: two clicks in one frame
  // both read the same `stopping` state, and Esc pressed twice can land on whatever the first
  // one surfaced.
  const stoppingRef = useRef(false);
  const [stopping, setStopping] = useState(false);
  const handleStop = async () => {
    if (!onStop || !canStop || stoppingRef.current) return;
    stoppingRef.current = true;
    setStopping(true);
    logAction('chat.stop', agentId, '');
    try {
      await onStop();
    } catch (err: unknown) {
      setResultOk(false);
      setResult('Stop failed: ' + ((err instanceof Error && err.message) || 'unknown'));
    } finally {
      stoppingRef.current = false;
      setStopping(false);
    }
  };

  // Grow upward with the text (1 line -> ~8, then scroll). Layout effect so dictation and
  // programmatic clears resize before paint.
  useLayoutEffect(() => {
    const el = textAreaRef.current;
    if (!el) return;
    // Empty: one row, so a long placeholder clips instead of growing the pill on a phone.
    if (!text) { el.style.height = ''; return; }
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
  }, [text]);

  const heldChips = pastes.filter((p) => text.includes(pasteToken(p)));
  // TRUE CIRCLES: .touch-circle (index.css) is 36px, and 44px inside the same media query that
  // forces a 44px min-height on buttons, so a circle is never an oval (Shaw, 2026-10-10).
  const roundBtn = 'touch-circle shrink-0 rounded-full flex items-center justify-center transition-colors';

  // The narrow-phone overflow menu. Closes on an outside press or Esc; Esc here never reaches
  // the textarea's stop path, because focus is on the menu while it is open.
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const closeMenu = () => setMenuOpen(false);
  const menuItemsEls = () =>
    Array.from(menuRef.current?.querySelectorAll<HTMLElement>('[role^="menuitem"]') ?? []);
  // Arrow keys / Home / End move between the rows (WAI-ARIA menu pattern).
  const onMenuKeyDown = (e: React.KeyboardEvent) => {
    const items = menuItemsEls();
    if (!items.length) return;
    const i = items.indexOf(document.activeElement as HTMLElement);
    const go = (n: number) => { e.preventDefault(); items[(n + items.length) % items.length].focus(); };
    if (e.key === 'ArrowDown') go(i + 1);
    else if (e.key === 'ArrowUp') go(i - 1);
    else if (e.key === 'Home') go(0);
    else if (e.key === 'End') go(items.length - 1);
  };
  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    // Esc closes and hands focus back to the trigger. Capture phase + stopPropagation, so it never
    // reaches the textarea's onKeyDown (which would press Esc into the agent: Stop).
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.stopPropagation(); setMenuOpen(false); menuButtonRef.current?.focus(); }
    };
    // Focus the first row on open, so the keyboard lands in the menu.
    requestAnimationFrame(() => menuItemsEls()[0]?.focus());
    document.addEventListener('pointerdown', onDown);
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('pointerdown', onDown);
      document.removeEventListener('keydown', onKey, true);
    };
  }, [menuOpen]);

  return (
    <div
      className="px-3 pt-1 pb-3 shrink-0"
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {/* Send outcome and the refusal/queued panel sit ABOVE the pill, so the pill never moves
          under the operator's thumb when one appears. */}
      {busy && (
        <div className="mb-1.5 mx-2 rounded-xl border border-amber-700/50 bg-card px-2.5 py-1.5 shadow-sm">
          <div className="text-px11 text-tone-amber-300">
            {sendPanelHeadline(busy)}
            {busy.state ? <span className="text-tone-500"> ({busy.state})</span> : null}
          </div>
          {busy.composer_text && (
            <div className="text-px10 text-tone-500 mt-0.5 truncate">
              the agent's box already holds: "{busy.composer_text}" — sending now submits it together with yours
            </div>
          )}
          {busy.stranded?.text && (
            <div className="text-px10 text-tone-500 mt-0.5 truncate">
              agent has an unsent draft: "{busy.stranded.text}"
            </div>
          )}
          <div className="flex items-center gap-2 mt-1">
            {/* A queued/held send already REACHED the server: offering "Send anyway" would send the
                same instruction twice (review of #198). Only a real refusal gets the force path. */}
            {busy.state === 'queued' || busy.state === 'held' ? null : busy.activity !== 'Active turn' ? (
              <button
                onClick={() => handleSend(true)}
                disabled={sending}
                className="text-px10 px-2 py-0.5 rounded bg-amber-500/20 text-tone-amber-300 hover:bg-amber-500/30 disabled:opacity-50"
              >
                {/* the gateway's force APPENDS to the box and submits; it never clears it (review of #198) */}
                {busy.composer_text ? 'Send together with the draft' : 'Send anyway'}
              </button>
            ) : (
              <span className="text-px10 text-tone-600">retry when the agent finishes its turn</span>
            )}
            <button
              onClick={() => { setBusy(null); setResult(null); }}
              className="text-px10 px-2 py-0.5 rounded text-tone-500 hover:text-tone-300"
            >
              Dismiss
            </button>
          </div>
        </div>
      )}
      {result && (
        <span className={clsx('text-px10 mb-1 px-3 block', resultOk ? 'text-green-500' : 'text-tone-red-400')}>
          {result}
        </span>
      )}
      {/* ONE FLOATING PILL (Shaw 2026-10-09: "floating pill CLI in chat mode with a model
          selector, microphone, and a round send/stop button and a plus button on the left for
          attaching"). Left: attach. Middle: the text. Right: delivery mode, the caller's slots
          (model, voice), then send/stop. Attachments and held pastes ride INSIDE it, above the
          text, so what is attached sits with what is being sent. */}
      <div
        data-testid="composer-pill"
        className={clsx(
          'rounded-[26px] border bg-card shadow-lg shadow-black/20 transition-colors',
          isDragging ? 'border-blue-500 bg-blue-500/5' : 'border-border focus-within:border-foreground/25'
        )}
      >
        {(hasFiles || heldChips.length > 0) && (
          <div className="flex flex-wrap items-center gap-1.5 px-3 pt-2.5">
            {/* One removable chip per attached file; images show a thumbnail. */}
            {pendingFiles.map((p) => (
              <span key={p.id} className="inline-flex items-center gap-2 max-w-full pl-1 pr-2 py-1 bg-muted rounded-xl border border-border">
                {p.preview
                  ? <img src={p.preview} alt="preview" className="h-9 w-9 rounded-lg object-cover" />
                  : <Paperclip size={16} className="text-muted-foreground shrink-0 mx-1" />
                }
                <span className="text-xs text-muted-foreground truncate max-w-[180px]">{p.file.name}</span>
                <button type="button" onClick={() => removeFiles([p.id])} aria-label={`Remove ${p.file.name}`} className="text-muted-foreground hover:text-tone-red-400 transition-colors">
                  <X size={14} />
                </button>
              </span>
            ))}
            {/* Held large pastes — chips show WHAT is attached; the token in the text shows
                WHERE. Only chips whose token still survives in the text. */}
            {heldChips.map((p) => (
              <span key={p.id} className="inline-flex items-center gap-1.5 px-2 py-1 bg-muted rounded-xl border border-border text-xs text-foreground/80">
                <ClipboardList size={13} className="text-muted-foreground shrink-0" />
                Pasted text · {p.lines} lines
                <button onClick={() => removePaste(p.id)} aria-label="Remove pasted text" className="text-muted-foreground hover:text-tone-red-400 transition-colors">
                  <X size={12} />
                </button>
              </span>
            ))}
          </div>
        )}
        <div className="flex items-end gap-1 p-1.5">
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            disabled={!attachSupported}
            aria-label="Attach files"
            // touch-circle-tight-right: the + glyph sits centred in its circle, so the circle's own inset already reads
            // as space; without this the text started ~20px after the glyph (Shaw, 2026-10-10).
            className={clsx(
              roundBtn, 'touch-circle-tight-right',
              !attachSupported
                ? 'text-muted-foreground/40 cursor-not-allowed'
                : 'text-foreground/70 hover:text-foreground hover:bg-muted'
            )}
            title={attachSupported ? 'Attach files (images, video, PDF, CSV, audio…)' : 'Attachments not supported for this agent yet'}
          >
            <Plus size={20} />
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept={COMPOSER_ACCEPT}
            multiple
            className="hidden"
            onChange={(e) => {
              addFiles(e.target.files);
              // Reset so picking the same file again after removing its chip still fires onChange.
              e.target.value = '';
            }}
          />
          <textarea
            ref={textAreaRef}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onPaste={handlePaste}
            placeholder={placeholder || 'Message your agent...'}
            rows={1}
            disabled={disabled}
            aria-label="Message"
            className="flex-1 min-w-0 self-center bg-transparent pl-0.5 pr-1.5 py-2 text-sm leading-[calc(1.25rem*var(--ui-text-scale,1))] text-foreground placeholder:text-muted-foreground placeholder:whitespace-nowrap placeholder:text-ellipsis resize-none focus:outline-none disabled:opacity-50"
            onKeyDown={(e) => {
              // BEHAVIOUR CHANGE (2026-10-09): Enter sends, Shift+Enter is a newline. It used to be
              // Cmd/Ctrl+Enter only, which still sends. Touch keyboards keep Enter as a newline.
              // Settings › General › Send shortcut can make Enter a newline too (Cmd/Ctrl+Enter sends).
              const action = composerKeyAction({
                ...keyArgs(e),
                canStop: !!onStop && !!canStop,
                ...composerKeys('agentChat', sendShortcut),
              });
              if (action === 'send') { e.preventDefault(); handleSend(); }
              else if (action === 'stop') { e.preventDefault(); void handleStop(); }
            }}
          />
          {leading}
          {/* BELOW 480px: ONE overflow control instead of the delivery toggle + the caller's
              secondary controls, so the text gets the row (at 390px it showed ~13 characters).
              The non-default "inbox" mode shows on the button itself, so folding it never hides
              where a message will go. */}
          {menuItems && <div ref={menuRef} className="relative shrink-0 min-[480px]:hidden">
            <button
              ref={menuButtonRef}
              type="button"
              onClick={() => setMenuOpen((o) => !o)}
              aria-haspopup="menu"
              aria-expanded={menuOpen}
              aria-label="More options"
              title="More options"
              className={clsx(roundBtn, 'relative text-foreground/70 hover:text-foreground hover:bg-muted', menuOpen && 'bg-muted text-foreground')}
            >
              <MoreHorizontal size={20} />
            </button>
            {menuOpen && (
              <div role="menu" aria-label="More options" onKeyDown={onMenuKeyDown}
                className="absolute bottom-full right-0 mb-2 w-60 rounded-2xl border border-border bg-card p-1.5 shadow-xl shadow-black/30 z-20">
                {menuItems?.(closeMenu)}
              </div>
            )}
          </div>}
          {trailing}
          {/* THE ROUND BUTTON (lib/roundAction.ts): Send with something to send, Stop mid-turn, Call when empty (End during
              a call), a dimmed Call with the reason when no call is possible. One button; its icons crossfade. */}
          <RoundAction
            view={roundView({ hasContent: !!(text.trim() || hasFiles), sending, blocked: !!disabled, canStop: !!onStop && !!canStop,
                              call: call ? { inCall: call.inCall, available: call.available, reason: call.reason } : undefined },
                            { agent: call?.agentName ?? 'the agent' })}
            busy={sending || stopping}
            onAction={(mode) => {
              if (mode === 'send') handleSend();
              else if (mode === 'stop') void handleStop();
              else if (mode === 'call' || mode === 'end') call?.onToggle();
            }}
            // Arturo's button: the same round button as his composer, so the call is his waveform, not a
            // phone. Send, Stop, End and who the call reaches are unchanged.
            callIcon={<AudioLines size={16} />}
            className={clsx(roundBtn, 'bg-foreground text-background hover:opacity-90 disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:opacity-40')}
          />
        </div>
      </div>
    </div>
  );
}
