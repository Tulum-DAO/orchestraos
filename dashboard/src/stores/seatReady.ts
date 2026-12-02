/**
 * seatReady (store) — whether the seat on screen has its chat (seat switch latency). A switch fires
 * one critical read, the seat's transcript; the seat's other reads (its cards, menus, calls, reactions, held messages,
 * background jobs) wait until that read has answered, so the transcript never queues behind a dozen others on the API.
 *
 * The chat marks its seat ready on the first answer and clears the mark when it closes, so every visit starts not ready
 * (a mark left from an earlier visit would let the reads fire with the click). A seat nobody marks is ready
 * READY_FALLBACK_MS after the reader asks, so nothing waits forever on a slow or failed read.
 */
import { useEffect, useState } from 'react';
import { create } from 'zustand';

export const READY_FALLBACK_MS = 1500;

interface Store { ready: Record<string, true>; mark: (agentId: string) => void; clear: (agentId: string) => void }
export const useSeatReadyStore = create<Store>((set) => ({
  ready: {},
  mark: (agentId) => set((s) => (s.ready[agentId] ? s : { ready: { ...s.ready, [agentId]: true } })),
  clear: (agentId) => set((s) => {
    if (!s.ready[agentId]) return s;
    const ready = { ...s.ready };
    delete ready[agentId];
    return { ready };
  }),
}));

export const markSeatReady = (agentId: string) => useSeatReadyStore.getState().mark(agentId);
export const clearSeatReady = (agentId: string) => useSeatReadyStore.getState().clear(agentId);

/** May this seat's non-critical reads start? Once its chat has answered, and in any case READY_FALLBACK_MS after this
 *  asks. No seat (undefined): yes. */
export function useSeatReady(agentId: string | undefined): boolean {
  const marked = useSeatReadyStore((s) => (agentId ? s.ready[agentId] === true : true));
  const [late, setLate] = useState<string | null>(null);
  useEffect(() => {
    if (!agentId || marked) return;
    const t = setTimeout(() => setLate(agentId), READY_FALLBACK_MS);
    return () => clearTimeout(t);
  }, [agentId, marked]);
  return marked || (!!agentId && late === agentId);
}
