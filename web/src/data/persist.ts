import { createAsyncStoragePersister } from '@tanstack/query-async-storage-persister';
import type { Query } from '@tanstack/react-query';
import type { PersistQueryClientOptions } from '@tanstack/react-query-persist-client';
import { createStore, del, get, set } from 'idb-keyval';

/** What the query cache keeps on this device between launches (IndexedDB), so lists paint at once and revalidate in the
 *  background. Only job rows, section counts, and document METADATA: never PDF bytes (those are not queries), never
 *  descriptions, questions, commands or the agent. Cleared on sign-out. */
export const PERSIST_MAX_AGE_MS = 24 * 60 * 60_000;
export const PERSIST_KEY = 'jobbot-query-cache';
const PERSISTED_ROOTS: ReadonlySet<unknown> = new Set(['jobs', 'job-counts', 'job', 'documents']);

/** Changes with every build, so a new release never reads a cache written in another shape. */
export const APP_BUILD = (import.meta.env.VITE_APP_BUILD as string | undefined) ?? 'dev';

/** Free-text fields of a full job row that stay off the device (they refetch when the drawer opens). */
const PRIVATE_FIELDS: ReadonlySet<string> = new Set(['my_notes', 'confirmation']);
export const stripPrivate = (_k: string, v: unknown) => (PRIVATE_FIELDS.has(_k) ? undefined : v);

export function shouldPersist(q: Pick<Query, 'queryKey' | 'state'>): boolean {
  if (q.state.status !== 'success' || q.state.data === undefined || q.state.data === null) return false;
  const [root, arg] = q.queryKey;
  if (!PERSISTED_ROOTS.has(root)) return false;
  // Search results are throwaway: only the lists the screens open with.
  return !(root === 'jobs' && (arg as { search?: unknown } | undefined)?.search);
}

export interface KeyValueStore {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  removeItem(key: string): Promise<void>;
}

let idb: ReturnType<typeof createStore> | undefined;
const store = () => (idb ??= createStore('jobbot-cache', 'queries'));
const idbStore: KeyValueStore = {
  getItem: async (k) => (await get<string>(k, store())) ?? null,
  setItem: async (k, v) => set(k, v, store()),
  removeItem: async (k) => del(k, store()),
};

/** Quota or private-mode failures must never break the app: the cache is an optimisation. */
function safe(s: KeyValueStore): KeyValueStore {
  return {
    getItem: (k) => s.getItem(k).catch(() => null),
    setItem: (k, v) => s.setItem(k, v).catch(() => undefined),
    removeItem: (k) => s.removeItem(k).catch(() => undefined),
  };
}

export function makePersistOptions(storage: KeyValueStore = idbStore, buster: string = APP_BUILD): Omit<PersistQueryClientOptions, 'queryClient'> {
  return {
    persister: createAsyncStoragePersister({ storage: safe(storage), key: PERSIST_KEY, throttleTime: 2000, serialize: (c) => JSON.stringify(c, stripPrivate) }),
    maxAge: PERSIST_MAX_AGE_MS,
    buster,
    dehydrateOptions: { shouldDehydrateQuery: shouldPersist },
  };
}

/** Sign-out (or an expired session): nothing of the user's stays on the device. */
export async function clearPersistedCache(storage: KeyValueStore = idbStore): Promise<void> {
  await safe(storage).removeItem(PERSIST_KEY);
}
