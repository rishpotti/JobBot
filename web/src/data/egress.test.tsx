import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it } from 'vitest';
import { LEAN_FIELDS } from './api';
import { BackendContext } from './backend';
import { ApiError } from './errors';
import { FakeApi, FakeAuth } from './fake';
import { BURST_THRESHOLD, REALTIME_DEBOUNCE_MS, useAct, useJobCounts, useJobs, useRealtimeSync } from './queries';
import { makeSeed } from './seed';

function setup(data = new FakeApi()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </BackendContext.Provider>
  );
  return { data, wrapper };
}
const count = (d: FakeApi, m: string) => d.calls.filter((c) => c.method === m).length;
const WAIT = { timeout: REALTIME_DEBOUNCE_MS * 4 };

describe('egress budget', () => {
  it('opening Today downloads lean rows for three sections plus head counts, nothing else', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['hot', 'top_fit', 'needs'] }), counts: useJobCounts() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data && result.current.counts.data).toBeTruthy());
    expect(data.calls.map((c) => c.method).sort()).toEqual(['countJobs', 'listJobs']);
    const rows = result.current.jobs.data!;
    expect(rows.length).toBeGreaterThan(0);
    for (const r of rows) {
      expect(r.fit_notes).toBe('');
      expect(r.must_haves).toBe('');
      expect(r.apply_notes).toBe('');
      expect(Object.entries(r).filter(([k, v]) => !(LEAN_FIELDS as readonly string[]).includes(k) && v !== '' && v !== null && v !== false && v !== 0)).toEqual([]);
    }
    const full = JSON.stringify((await data.getJob(rows[0]!.job_key))).length;
    const perRow = data.calls.find((c) => c.method === 'listJobs')!.bytes / rows.length;
    expect(perRow).toBeLessThan(full * 0.6); // a lean row is well under the full row
  });

  it('one action = the RPC and one single-row fetch, no list reload', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), act: useAct() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const before = data.calls.length;
    const target = result.current.jobs.data![0]!;
    act(() => result.current.act.mutate({ jobKey: target.job_key, action: 'skip' }));
    await waitFor(() => expect(count(data, 'getJob')).toBe(1));
    await waitFor(() => expect(result.current.jobs.data!.some((j) => j.job_key === target.job_key)).toBe(false));
    const made = data.calls.slice(before);
    expect(made.map((c) => c.method)).toEqual(['act', 'getJob']);
    expect(made.reduce((n, c) => n + c.bytes, 0)).toBeLessThan(4096);
    expect(count(data, 'listJobs')).toBe(1);
  });

  it('a few changes elsewhere = one fetch of just those rows after the debounce', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), sync: useRealtimeSync() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const rows = result.current.jobs.data!;
    data.calls.length = 0;
    for (const r of rows.slice(0, 3)) data.external(r.job_key, { status: 'rated', fit_score: 6 });
    data.external(rows[0]!.job_key, { fit_score: 5 }); // same row again: still one id
    await waitFor(() => expect(count(data, 'jobsByPostingIds')).toBe(1), WAIT);
    const call = data.calls.find((c) => c.method === 'jobsByPostingIds')!;
    expect(call.rows).toBe(3);
    expect(call.bytes).toBeLessThan(4096);
    expect(count(data, 'listJobs')).toBe(0);
    await waitFor(() => expect(result.current.jobs.data!.length).toBe(rows.length - 3));
  });

  it('a rating-run burst above the threshold reloads the lean list once, not row by row', async () => {
    const seed = makeSeed();
    const extra = Array.from({ length: BURST_THRESHOLD + 20 }, (_, i) => ({
      ...seed.jobs[3]!, posting_id: 1000 + i, job_key: `bulk-${i}`, section: 'ready' as const, status: 'ready',
    }));
    seed.jobs.push(...extra);
    const { data, wrapper } = setup(new FakeApi({ seed }));
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), sync: useRealtimeSync() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    data.calls.length = 0;
    for (const e of extra) data.external(e.job_key, { fit_score: 8 });
    await waitFor(() => expect(count(data, 'listJobs')).toBe(1), WAIT);
    expect(count(data, 'jobsByPostingIds')).toBe(0);
    await new Promise((r) => setTimeout(r, REALTIME_DEBOUNCE_MS + 200));
    expect(count(data, 'listJobs')).toBe(1);
  });

  it('our own action echoed by Realtime costs no extra fetch (same version)', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), act: useAct(), sync: useRealtimeSync() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const target = result.current.jobs.data![0]!;
    act(() => result.current.act.mutate({ jobKey: target.job_key, action: 'manual' }));
    await waitFor(() => expect(count(data, 'getJob')).toBe(1));
    await new Promise((r) => setTimeout(r, REALTIME_DEBOUNCE_MS + 300));
    expect(count(data, 'jobsByPostingIds')).toBe(0);
  });
});

describe('rollback', () => {
  it('a refused action restores only its own row; another row acted on meanwhile keeps its change', async () => {
    const { data, wrapper } = setup(new FakeApi({ latencyMs: 300 }));
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), act: useAct() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const [a, b] = result.current.jobs.data!;
    data.failNext = new ApiError('refused', '55000');
    const status = (k: string) => result.current.jobs.data!.find((j) => j.job_key === k);
    act(() => { result.current.act.mutate({ jobKey: a!.job_key, action: 'skip' }); });
    await waitFor(() => expect(status(a!.job_key)).toBeUndefined()); // optimistic: left the ready list
    act(() => { result.current.act.mutate({ jobKey: b!.job_key, action: 'skip' }); });
    await waitFor(() => expect(status(b!.job_key)).toBeUndefined());
    await waitFor(() => expect(status(a!.job_key)?.status).toBe('ready'), { timeout: 2000 }); // A rolled back
    expect(status(b!.job_key)).toBeUndefined(); // B was not reverted by A's rollback
  });

  it('a job beyond the top 300 is found by the server-side search', async () => {
    const seed = makeSeed();
    const extra = Array.from({ length: 320 }, (_, i) => ({
      ...seed.jobs[3]!, posting_id: 2000 + i, job_key: `bulk-${i}`, section: 'ready' as const, company: `Filler ${i}`,
      priority: 90 - i * 0.01, fit_notes: '',
    }));
    extra.push({ ...extra[0]!, posting_id: 3000, job_key: 'needle', company: 'Zed_100%', priority: 1, fit_notes: 'loves RUST' });
    seed.jobs.push(...extra);
    const { wrapper } = setup(new FakeApi({ seed }));
    const { result } = renderHook(() => ({ top: useJobs({ limit: 300 }), hit: useJobs({ limit: 100, search: 'rust' }) }), { wrapper });
    await waitFor(() => expect(result.current.hit.data).toBeDefined());
    await waitFor(() => expect(result.current.top.data).toBeDefined());
    expect(result.current.top.data!.some((j) => j.job_key === 'needle')).toBe(false);
    expect(result.current.hit.data!.map((j) => j.job_key)).toContain('needle');
  });

  it('refetches the lists once after the connection comes back, at most once a minute', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ jobs: useJobs({ sections: ['ready'] }), sync: useRealtimeSync() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    data.calls.length = 0;
    data.emitResync();
    data.emitResync();
    await waitFor(() => expect(count(data, 'listJobs')).toBe(1), WAIT);
    await new Promise((r) => setTimeout(r, 200));
    expect(count(data, 'listJobs')).toBe(1);
  });
});
