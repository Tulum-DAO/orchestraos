/**
 * arturoBrain store: Arturo's chosen brain for the next turn (null = the install's default).
 * A thin zustand wrapper over lib/arturoBrain.ts (where the tested logic lives). Separate from the older shared
 * model choice on purpose; see that module's header.
 */
import { create } from 'zustand';
import { adoptServerPick, loadArturoBrain, saveArturoBrain, type ArturoBrainChoice } from '../lib/arturoBrain';
import { loadServerBrainPick } from '../lib/arturoThreads';

const storage = (): Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null => {
  try { return typeof localStorage !== 'undefined' ? localStorage : null; } catch { return null; }
};

interface ArturoBrainStore {
  choice: ArturoBrainChoice | null;
  choose: (choice: ArturoBrainChoice | null) => void;
  /** The server's copy of the pick arrived: taken only when this browser has no pick of its own. */
  adopt: (server: { provider: string; model: string } | null) => void;
}

// A pick made on this page, kept in memory: storage may refuse to keep it (private mode, quota), and the server's
// copy arriving after it must not undo it.
let pickedHere = false;

export const useArturoBrain = create<ArturoBrainStore>((set) => ({
  choice: (() => { const s = storage(); return s ? loadArturoBrain(s) : null; })(),
  choose: (choice) => {
    pickedHere = true;
    const s = storage();
    if (s) saveArturoBrain(s, choice);
    set({ choice });
  },
  adopt: (server) => {
    // No storage at all (it threw): nothing local to keep, so the server's pick is taken.
    const s = storage() ?? { getItem: () => null, setItem: () => {}, removeItem: () => {} };
    const cur = useArturoBrain.getState().choice;
    const next = adoptServerPick(s, cur, server, pickedHere);
    if (next !== cur) useArturoBrain.getState().choose(next);
  },
}));

// Once per page load: a browser that lost its pick (days away, another device or profile) takes the server's.
if (typeof window !== 'undefined') void loadServerBrainPick().then((p) => useArturoBrain.getState().adopt(p));
