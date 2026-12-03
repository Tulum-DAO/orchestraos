import { create } from 'zustand';
import { ANSWER_HOLD_MS, answeredHolds, type AnsweredMenu } from '../lib/answeredMenu';

/** Menus answered in this tab, per agent: the lock goes when the answer is recorded, and a stale reading
 *  of that menu never re-locks it. Each record ends by itself after ANSWER_HOLD_MS. */
interface AnsweredMenus {
  byAgent: Record<string, AnsweredMenu>;
  /** `status`: the seat's status when the answer was sent (its lag). */
  answered: (agentId: string, key: string | null, status: string) => void;
  /** A reading that is neither the answered menu nor the status at the answer ends the hold. */
  saw: (agentId: string, reportedKey: string | null, status: string | null | undefined) => void;
}

let seq = 0;

export const useAnsweredMenus = create<AnsweredMenus>((set, get) => ({
  byAgent: {},
  answered: (agentId, key, status) => {
    const mine = ++seq;
    set((s) => ({ byAgent: { ...s.byAgent, [agentId]: { key, seq: mine, status } } }));
    const timer = setTimeout(() => {
      if (get().byAgent[agentId]?.seq !== mine) return;
      set((s) => {
        const byAgent = { ...s.byAgent };
        delete byAgent[agentId];
        return { byAgent };
      });
    }, ANSWER_HOLD_MS);
    (timer as { unref?: () => void }).unref?.();
  },
  saw: (agentId, reportedKey, status) => {
    const rec = get().byAgent[agentId];
    if (!rec) return;
    if (answeredHolds(rec, reportedKey, status)) return;
    set((s) => {
      const byAgent = { ...s.byAgent };
      delete byAgent[agentId];
      return { byAgent };
    });
  },
}));
