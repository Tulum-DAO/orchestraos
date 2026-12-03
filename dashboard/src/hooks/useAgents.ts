import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { fetchAgents } from '../lib/api';
import { overlayAgentsPayload } from '../lib/liveStatusOverlay';
import { useLiveSeats } from '../stores/liveStatus';

/** When the latest list read STARTED. A stream reading of a held prompt older than this does not lock
 *  a seat the list says is free (lib/liveStatusOverlay staleHold). Not on the query data: react-query's
 *  structural sharing would hand back the old object. */
let polledAt: number | undefined;

async function timedFetchAgents(ctx?: { signal?: AbortSignal }) {
  const started = Date.now();
  const data = await fetchAgents();
  const signal = ctx?.signal;
  if (!signal?.aborted) polledAt = Math.max(polledAt ?? 0, started);
  return data;
}

export function useAgents() {
  const q = useQuery({
    queryKey: ['agents'],
    queryFn: timedFetchAgents,
    // 3 s, like the Quest's /agents poll (gm msg_5f6f2483). Each poll is a cached read; a
    // detector scan only runs when a pane event has actually happened since the last one.
    // The poll stays the source for menus, unsent text and stopped seats; working vs idle comes
    // from the live status stream laid over it (lib/liveStatusOverlay.ts).
    refetchInterval: 3_000,
    staleTime: 2_000,
  });
  const live = useLiveSeats();
  const data = useMemo(() => {
    const base = q.data;
    if (!base) return base;
    const overlaid = overlayAgentsPayload(base, live, q.data && q.dataUpdatedAt ? polledAt : undefined);
    return overlaid;
  }, [q.data, q.dataUpdatedAt, live]);
  return { ...q, data };
}
