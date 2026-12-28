import { QueryClient } from '@tanstack/react-query';
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client';
import { act, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { BackendContext } from '../data/backend';
import { ApiError } from '../data/errors';
import { FakeApi, FakeAuth } from '../data/fake';
import { allowPersist, makePersistOptions, PERSIST_KEY, type KeyValueStore } from '../data/persist';
import { ToastProvider } from '../ui/Toast';
import { AuthProvider, useAuth } from './AuthProvider';

afterEach(() => allowPersist());

function mount(auth: FakeAuth) {
  const mem = new Map<string, string>();
  const store: KeyValueStore = {
    getItem: async (k) => mem.get(k) ?? null, setItem: async (k, v) => void mem.set(k, v), removeItem: async (k) => void mem.delete(k),
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 24 * 3600_000 } } });
  let ctx!: ReturnType<typeof useAuth>;
  const Probe = () => { ctx = useAuth(); return <p>{ctx.state.status}</p>; };
  render(
    <BackendContext.Provider value={{ data: new FakeApi(), auth }}>
      <PersistQueryClientProvider client={client} persistOptions={makePersistOptions(store, 'b')}>
        <ToastProvider><AuthProvider><Probe /></AuthProvider></ToastProvider>
      </PersistQueryClientProvider>
    </BackendContext.Provider>,
  );
  return { mem, client, ctx: () => ctx };
}
const seeded = async (c: QueryClient) => { await wait(100); act(() => { c.setQueryData(['jobs', { search: null }], [{ job_key: 'k' }]); }); };
const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));

describe('R2-04: clearing the device cache sticks', () => {
  it('an expired session clears memory and the device, and a later cache event does not rewrite it', async () => {
    const auth = new FakeAuth({ signedIn: true });
    const { mem, client, ctx } = mount(auth);
    await screen.findByText('ready');
    await seeded(client);
    await waitFor(() => expect(mem.has(PERSIST_KEY)).toBe(true), { timeout: 4000 });
    auth.sessionError = new ApiError('Invalid Refresh Token', 'auth_expired');
    await act(async () => { await ctx().refresh(); });
    await screen.findByText('error');
    expect(mem.has(PERSIST_KEY)).toBe(false);
    expect(client.getQueryCache().getAll()).toHaveLength(0);
    act(() => { client.setQueryData(['jobs', { search: null }], [{ job_key: 'x' }]); }); // a refetch / realtime flush
    await wait(2300);
    expect(mem.has(PERSIST_KEY)).toBe(false);
  });

  it('a transient failure (network or 5xx) keeps the cache', async () => {
    const auth = new FakeAuth({ signedIn: true });
    const { mem, client, ctx } = mount(auth);
    await screen.findByText('ready');
    await seeded(client);
    await waitFor(() => expect(mem.has(PERSIST_KEY)).toBe(true), { timeout: 4000 });
    for (const err of [new ApiError('offline', 'network'), new ApiError('upstream', '')]) {
      auth.sessionError = err;
      await act(async () => { await ctx().refresh(); });
    }
    expect(mem.has(PERSIST_KEY)).toBe(true);
    expect(client.getQueryCache().getAll()).toHaveLength(1);
  });

  it('sign-out empties memory and the device, and a racing cache event does not rewrite it', async () => {
    const auth = new FakeAuth({ signedIn: true });
    const { mem, client, ctx } = mount(auth);
    await screen.findByText('ready');
    await seeded(client);
    await waitFor(() => expect(mem.has(PERSIST_KEY)).toBe(true), { timeout: 4000 });
    await act(async () => { await ctx().signOut('local'); });
    expect(mem.has(PERSIST_KEY)).toBe(false);
    expect(client.getQueryCache().getAll()).toHaveLength(0);
    act(() => { client.setQueryData(['jobs', { search: null }], [{ job_key: 'x' }]); });
    await wait(2300);
    expect(mem.has(PERSIST_KEY)).toBe(false);
  });
});
