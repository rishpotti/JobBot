import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it } from 'vitest';
import { BackendContext } from './backend';
import { FakeApi, FakeAuth } from './fake';
import { PREFETCH_INTENT_MS, PREFETCH_LISTS_IDLE_MS, PREFETCH_TOUCH_MS, REALTIME_DEBOUNCE_MS, keys, prefetchJob, useJob, useJobs, usePrefetchJob, usePrefetchLists, usePrefetchTop, useRealtimeSync } from './queries';
import { clearPersistedCache, makePersistOptions, PERSIST_KEY, shouldPersist, stripPrivate, type KeyValueStore } from './persist';

function setup(data = new FakeApi()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </BackendContext.Provider>
  );
  return { data, client, wrapper };
}
const count = (d: FakeApi, m: string) => d.calls.filter((c) => c.method === m).length;
const methods = (d: FakeApi) => d.calls.map((c) => c.method);

describe('drawer data in one call', () => {
  it('an open from a loaded list answers at once from the list row, then one request fills row, documents and description', async () => {
    const { data, client, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }) }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const row = result.current.jobs.data![0]!;
    data.calls.length = 0;
    const open = renderHook(() => useJob(row.job_key), { wrapper });
    // first render: no wait, the list row stands in
    expect(open.result.current.data?.job_key).toBe(row.job_key);
    expect(open.result.current.isPlaceholderData).toBe(true);
    await waitFor(() => expect(open.result.current.isPlaceholderData).toBe(false));
    expect(methods(data)).toEqual(['getJobDetail']);
    expect(open.result.current.data?.fit_notes).toBe(data.calls.length ? (await data.getJob(row.job_key))!.fit_notes : '');
    // documents and description were seeded: reading them costs no request
    expect(client.getQueryData(keys.documents(row.job_key))).toBeDefined();
    expect(typeof client.getQueryData(keys.description(row.posting_id))).toBe('string');
  });

  it('an unknown key stays pending (no placeholder), then resolves to null', async () => {
    const { wrapper } = setup();
    const { result } = renderHook(() => useJob('nope'), { wrapper });
    expect(result.current.data).toBeUndefined();
    await waitFor(() => expect(result.current.data).toBeNull());
  });
});

describe('prefetch', () => {
  it('rest on a row = one request, then the open needs none; a sweep across rows fetches only where it rests', async () => {
    const { data, client, wrapper } = setup();
    const jobs = renderHook(() => useJobs({ sections: ['ready'] }), { wrapper });
    await waitFor(() => expect(jobs.result.current.data).toBeDefined());
    const [a, b, c] = jobs.result.current.data!;
    const pf = renderHook(() => usePrefetchJob(), { wrapper });
    data.calls.length = 0;
    pf.result.current.schedule(a!.job_key);
    pf.result.current.schedule(b!.job_key);
    pf.result.current.schedule(c!.job_key);
    await waitFor(() => expect(count(data, 'getJobDetail')).toBe(1), { timeout: 1000 });
    expect(client.getQueryData(keys.job(c!.job_key))).toBeTruthy();
    data.calls.length = 0;
    const open = renderHook(() => useJob(c!.job_key), { wrapper });
    expect(open.result.current.isPlaceholderData).toBe(false);
    expect(open.result.current.data?.job_key).toBe(c!.job_key);
    await new Promise((r) => setTimeout(r, PREFETCH_INTENT_MS));
    expect(data.calls).toEqual([]);
    pf.result.current.cancel();
  });

  it('cancel stops a scheduled prefetch', async () => {
    const { data, wrapper } = setup();
    const pf = renderHook(() => usePrefetchJob(), { wrapper });
    pf.result.current.schedule('x');
    pf.result.current.cancel();
    await new Promise((r) => setTimeout(r, PREFETCH_INTENT_MS * 2));
    expect(data.calls).toEqual([]);
  });

  it('the top rows come in ONE request, are skipped when fresh, and leave the descriptions out', async () => {
    const { data, client, wrapper } = setup();
    const jobs = renderHook(() => useJobs({}), { wrapper });
    await waitFor(() => expect(jobs.result.current.data).toBeDefined());
    const rows = jobs.result.current.data!;
    data.calls.length = 0;
    renderHook(() => usePrefetchTop(rows), { wrapper });
    await waitFor(() => expect(count(data, 'getJobDetails')).toBe(1), { timeout: 2000 });
    const call = data.calls.find((c) => c.method === 'getJobDetails')!;
    expect(call.rows).toBe(10);
    expect(call.bytes).toBeLessThan(60_000);
    expect(methods(data)).toEqual(['getJobDetails']);
    await waitFor(() => expect(client.getQueryData(keys.job(rows[9]!.job_key))).toBeTruthy());
    expect(client.getQueryData(keys.description(rows[0]!.posting_id))).toBeUndefined();
    // already fresh: a second pass asks for nothing
    data.calls.length = 0;
    renderHook(() => usePrefetchTop(rows), { wrapper });
    await new Promise((r) => setTimeout(r, 700));
    expect(data.calls).toEqual([]);
  });

  it('prefetchJob on a fresh row is free', async () => {
    const { data, client } = setup();
    await prefetchJob(client, data, 'does-not-matter');
    expect(count(data, 'getJobDetail')).toBe(1);
    const key = (await data.listJobs({ sections: ['ready'] }))[0]!.job_key;
    await prefetchJob(client, data, key);
    data.calls.length = 0;
    await prefetchJob(client, data, key);
    expect(data.calls).toEqual([]);
  });
});

describe('realtime and the open drawer', () => {
  it('a change to ANOTHER row does not refetch the open drawer; a change to its own row merges at once and refetches once', async () => {
    const { data, wrapper } = setup();
    const jobs = renderHook(() => ({ list: useJobs({ sections: ['ready'] }), sync: useRealtimeSync() }), { wrapper });
    await waitFor(() => expect(jobs.result.current.list.data).toBeDefined());
    const [mine, other] = jobs.result.current.list.data!;
    const open = renderHook(() => useJob(mine!.job_key), { wrapper });
    await waitFor(() => expect(open.result.current.isPlaceholderData).toBe(false));
    data.calls.length = 0;
    data.external(other!.job_key, { fit_score: 3 });
    await waitFor(() => expect(count(data, 'jobsByPostingIds')).toBe(1), { timeout: REALTIME_DEBOUNCE_MS * 4 });
    await new Promise((r) => setTimeout(r, 200));
    expect(count(data, 'getJobDetail')).toBe(0);
    data.calls.length = 0;
    act(() => data.external(mine!.job_key, { status: 'manual' }));
    await waitFor(() => expect(open.result.current.data?.status).toBe('manual'), { timeout: REALTIME_DEBOUNCE_MS * 4 });
    await waitFor(() => expect(count(data, 'getJobDetail')).toBe(1), { timeout: REALTIME_DEBOUNCE_MS * 4 });
  });
});

describe('persisted cache', () => {
  const q = (queryKey: unknown[], data: unknown = [1], status = 'success') => ({ queryKey, state: { status, data } }) as never;

  it('keeps only job rows, counts and document metadata; never searches, descriptions, questions or failures', () => {
    expect(shouldPersist(q(['jobs', { search: null }]))).toBe(true);
    expect(shouldPersist(q(['job-counts']))).toBe(true);
    expect(shouldPersist(q(['job', 'k']))).toBe(false); // R2-05: full rows (private notes) are never stored
    expect(shouldPersist(q(['documents', 'k']))).toBe(true);
    expect(shouldPersist(q(['jobs', { search: 'acme' }]))).toBe(false);
    expect(shouldPersist(q(['description', 4], 'text'))).toBe(false);
    for (const root of ['questions', 'runs', 'commands', 'agent']) expect(shouldPersist(q([root]))).toBe(false);
    expect(shouldPersist(q(['job', 'k'], null))).toBe(false);
    expect(shouldPersist(q(['jobs', {}], [1], 'error'))).toBe(false);
  });

  it('is capped at 24 h, busted by the build, and cleared on sign-out', async () => {
    const mem = new Map<string, string>();
    const store: KeyValueStore = {
      getItem: async (k) => mem.get(k) ?? null, setItem: async (k, v) => void mem.set(k, v), removeItem: async (k) => void mem.delete(k),
    };
    const o = makePersistOptions(store, 'build-1');
    expect(o.maxAge).toBe(24 * 60 * 60_000);
    expect(o.buster).toBe('build-1');
    expect(o.dehydrateOptions?.shouldDehydrateQuery).toBe(shouldPersist);
    await o.persister.persistClient({ timestamp: Date.now(), buster: 'build-1', clientState: { mutations: [], queries: [] } });
    await new Promise((r) => setTimeout(r, 2100));
    expect(mem.has(PERSIST_KEY)).toBe(true);
    await clearPersistedCache(store);
    expect(mem.has(PERSIST_KEY)).toBe(false);
  });
});

describe('launch from the persisted cache', () => {
  it('lists render from the device cache with no request, and a different build ignores it', async () => {
    const { persistQueryClientSave } = await import('@tanstack/react-query-persist-client');
    const { PersistQueryClientProvider } = await import('@tanstack/react-query-persist-client');
    const mem = new Map<string, string>();
    const store: KeyValueStore = {
      getItem: async (k) => mem.get(k) ?? null, setItem: async (k, v) => void mem.set(k, v), removeItem: async (k) => void mem.delete(k),
    };
    const seedData = new FakeApi();
    const rows = await seedData.listJobs({ sections: ['ready'] });
    const first = new QueryClient();
    first.setQueryData(keys.jobsList({ sections: ['ready'] }), rows);
    first.setQueryData(['questions', { openOnly: false }], [{ id: 1 }]); // not allowed to persist
    const o1 = makePersistOptions(store, 'b1');
    await persistQueryClientSave({ queryClient: first, persister: o1.persister, buster: 'b1', dehydrateOptions: o1.dehydrateOptions });
    expect(mem.get(PERSIST_KEY)).not.toContain('questions');

    const launch = (build: string) => {
      const data = new FakeApi({ latencyMs: 400 });
      const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 24 * 60 * 60_000 } } });
      const wrapper = ({ children }: { children: ReactNode }) => (
        <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
          <PersistQueryClientProvider client={client} persistOptions={makePersistOptions(store, build)}>{children}</PersistQueryClientProvider>
        </BackendContext.Provider>
      );
      return { data, ...renderHook(() => useJobs({ sections: ['ready'] }), { wrapper }) };
    };
    const same = launch('b1');
    await waitFor(() => expect(same.result.current.data?.length).toBe(rows.length), { timeout: 300 });
    expect(same.data.calls).toEqual([]);
    const other = launch('b2'); // another build: the old cache is discarded, the list is fetched
    await new Promise((r) => setTimeout(r, 100));
    expect(other.result.current.data).toBeUndefined();
    await waitFor(() => expect(other.result.current.data).toBeDefined(), { timeout: 2000 });
    expect(other.data.calls.map((c) => c.method)).toEqual(['listJobs']);
  });
});

describe('round-1 fixes (F)', () => {
  it('R1-10: a list refetch brings an older cached full row up to the list row', async () => {
    const { client, wrapper } = setup();
    const jobs = renderHook(() => useJobs({ sections: ['ready'] }), { wrapper });
    await waitFor(() => expect(jobs.result.current.data).toBeDefined());
    const row = jobs.result.current.data![0]!;
    client.setQueryData(keys.job(row.job_key), { ...row, version: row.version - 1, status: 'applied', fit_notes: 'old' });
    await act(async () => { await client.invalidateQueries({ queryKey: keys.jobs }); });
    await waitFor(() => expect(client.getQueryData<{ status: string }>(keys.job(row.job_key))?.status).toBe(row.status));
    expect(client.getQueryData<{ fit_notes: string }>(keys.job(row.job_key))?.fit_notes).toBe('old'); // heavy fields kept until the refetch
  });

  it('R1-11: touch prefetch waits, is cancelled by movement; each key once, capped per minute', async () => {
    const { data, wrapper } = setup();
    const jobs = renderHook(() => useJobs({}), { wrapper });
    await waitFor(() => expect(jobs.result.current.data).toBeDefined());
    const [a] = jobs.result.current.data!;
    const pf = renderHook(() => usePrefetchJob(), { wrapper });
    data.calls.length = 0;
    pf.result.current.schedule(a!.job_key, PREFETCH_TOUCH_MS);
    pf.result.current.cancel(); // touchmove
    await new Promise((r) => setTimeout(r, PREFETCH_TOUCH_MS + 60));
    expect(count(data, 'getJobDetail')).toBe(0);
    pf.result.current.schedule(a!.job_key, 5);
    await waitFor(() => expect(count(data, 'getJobDetail')).toBe(1));
    pf.result.current.schedule(a!.job_key, 5); // same key again in this session: no request
    await new Promise((r) => setTimeout(r, 50));
    expect(count(data, 'getJobDetail')).toBe(1);
  });

  it('R1-13: my_notes and confirmation never reach the stored cache', () => {
    const out = JSON.stringify({ rows: [{ job_key: 'k', my_notes: 'private', confirmation: 'c', title: 't' }] }, stripPrivate);
    expect(out).toBe('{"rows":[{"job_key":"k","title":"t"}]}');
  });

  it('R2-01: a scroll right after scheduling (row scrolled into view) keeps the prefetch; a later scroll cancels it', async () => {
    const { data, wrapper } = setup();
    const jobs = renderHook(() => useJobs({}), { wrapper });
    await waitFor(() => expect(jobs.result.current.data).toBeDefined());
    const [a, b] = jobs.result.current.data!;
    const pf = renderHook(() => usePrefetchJob(), { wrapper });
    data.calls.length = 0;
    pf.result.current.schedule(a!.job_key, 150);
    window.dispatchEvent(new Event('scroll')); // within the grace window
    await waitFor(() => expect(count(data, 'getJobDetail')).toBe(1));
    pf.result.current.schedule(b!.job_key, 400);
    await new Promise((r) => setTimeout(r, 150));
    window.dispatchEvent(new Event('scroll')); // the user scrolls on
    await new Promise((r) => setTimeout(r, 450));
    expect(count(data, 'getJobDetail')).toBe(1);
  });
});

describe('section lists in the background', () => {
  it('once the open list is in, every chip list loads (one request each, none for one already fresh), then a chip opens from the cache', async () => {
    const { data, client, wrapper } = setup();
    const { jobsQueryFor, SECTION_CHIPS } = await import('../screens/jobsView');
    const chips = SECTION_CHIPS.map((c) => jobsQueryFor(c.id, false, false));
    const open = jobsQueryFor('all', false, false);
    const h = renderHook(() => { const q = useJobs(open); usePrefetchLists(chips, q.isSuccess); return q; }, { wrapper });
    await waitFor(() => expect(h.result.current.isSuccess).toBe(true));
    expect(count(data, 'listJobs')).toBe(1);
    await waitFor(() => expect(count(data, 'listJobs')).toBe(SECTION_CHIPS.length), { timeout: PREFETCH_LISTS_IDLE_MS + 1000 });
    for (const q of chips) expect(client.getQueryData(keys.jobsList(q))).toBeDefined();
    // a chip tap now paints from the cache, with no request
    data.calls.length = 0;
    const hot = renderHook(() => useJobs(jobsQueryFor('hot', false, false)), { wrapper });
    expect(hot.result.current.data).toBeDefined();
    expect(count(data, 'listJobs')).toBe(0);
  });

  it('nothing loads in the background before the open list is in, or with no lists asked for', async () => {
    const { data, wrapper } = setup();
    const { jobsQueryFor } = await import('../screens/jobsView');
    renderHook(() => usePrefetchLists([jobsQueryFor('hot', false, false)], false), { wrapper });
    renderHook(() => usePrefetchLists([], true), { wrapper });
    await act(async () => { await new Promise((r) => setTimeout(r, PREFETCH_LISTS_IDLE_MS + 200)); });
    expect(count(data, 'listJobs')).toBe(0);
  });
});
