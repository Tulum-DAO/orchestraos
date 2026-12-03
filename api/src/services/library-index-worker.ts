/**
 * Runs one library-index pass (or the first-start backfill) off the API event loop.
 * Started by startLibraryIndex() in library-index.ts; not imported by the HTTP process.
 */
import { parentPort, workerData, isMainThread } from 'node:worker_threads';
import { LibraryIndex, registryAgents, keepLimitsFromEnv, BACKFILL_DAYS } from './library-index.js';

if (isMainThread) {
  throw new Error('library-index-worker must run as a worker thread');
}

const { dataDir, kind } = workerData as { dataDir: string; kind: 'backfill' | 'pass' };

try {
  const idx = new LibraryIndex({
    dataDir,
    agents: () => registryAgents(dataDir),
    keep: keepLimitsFromEnv(),
  });
  const r = kind === 'backfill'
    ? (idx.backfillIfNeeded() ?? { ms: 0, logs: 0, skipped: true as const })
    : idx.pass(1);
  parentPort!.postMessage({ ok: true, kind, days: kind === 'backfill' ? BACKFILL_DAYS : 1, ...r });
} catch (e) {
  parentPort!.postMessage({ ok: false, kind, error: String(e) });
}
