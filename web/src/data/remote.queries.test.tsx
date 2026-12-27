import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { BackendContext } from './backend';
import { FakeApi, FakeAuth } from './fake';
import { useAgent, useAnswerApproval, useApprovals, useCancelCommand, useCommands, useQueueCommand, useRealtimeSync } from './queries';

function setup() {
  const data = new FakeApi();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </BackendContext.Provider>
  );
  return { data, wrapper };
}
const count = (d: FakeApi, m: string) => d.calls.filter((c) => c.method === m).length;

describe('realtime patches small rows from the payload', () => {
  it('a command and an approval change the cache with no refetch', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({
      commands: useCommands(), pending: useApprovals({ pendingOnly: true }), all: useApprovals(), sync: useRealtimeSync(),
    }), { wrapper });
    await waitFor(() => expect(result.current.commands.data && result.current.pending.data && result.current.all.data ).toBeTruthy());
    const before = data.calls.length;

    const running = result.current.commands.data!.find((c) => c.status === 'running')!;
    act(() => data.externalCommand(running.id, { status: 'done', finished_at: new Date().toISOString() }));
    await waitFor(() => expect(result.current.commands.data!.find((c) => c.id === running.id)!.status).toBe('done'));

    const a = act(() => { data.externalApproval({ job_key: 'k', kind: 'confirm', title: 'Continue?' }); });
    await Promise.resolve(a);
    await waitFor(() => expect(result.current.pending.data!.map((x) => x.title)).toContain('Continue?'));
    expect(result.current.all.data!.map((x) => x.title)).toContain('Continue?');

    expect(data.calls.length).toBe(before); // nothing was fetched: the payloads were enough
  });

  it('the agent row is polled every 30 s while a screen using it is mounted, not pushed over realtime', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      const { data, wrapper } = setup();
      const { result, unmount } = renderHook(() => ({ agent: useAgent(), sync: useRealtimeSync() }), { wrapper });
      await vi.waitFor(() => expect(result.current.agent.data).toBeDefined());
      expect(count(data, 'agentStatus')).toBe(1);
      act(() => data.setAgentOnline(false));                     // no realtime event for the agents table any more
      expect(result.current.agent.data!.online).toBe(true);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      await vi.waitFor(() => expect(result.current.agent.data!.online).toBe(false));
      expect(count(data, 'agentStatus')).toBe(2);
      unmount();
      await vi.advanceTimersByTimeAsync(90_000);
      expect(count(data, 'agentStatus')).toBe(2);              // unmounted: no polling
    } finally {
      vi.useRealTimers();
    }
  });

  it('answering an approval drops it from the pending list and marks it answered in the full list', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({ pending: useApprovals({ pendingOnly: true }), all: useApprovals(), answer: useAnswerApproval() }), { wrapper });
    await waitFor(() => expect(result.current.pending.data && result.current.all.data).toBeTruthy());
    const submit = result.current.pending.data!.find((a) => a.kind === 'submit')!;
    await act(async () => { await result.current.answer.mutateAsync({ id: submit.id, verdict: 'go' }); });
    await waitFor(() => expect(result.current.pending.data!.map((a) => a.id)).not.toContain(submit.id));
    expect(result.current.all.data!.find((a) => a.id === submit.id)).toMatchObject({ status: 'answered', verdict: 'go' });
    expect(count(data, 'listApprovals')).toBe(2);
  });

  it('queueing and cancelling update the cached list at once', async () => {
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ commands: useCommands(), q: useQueueCommand(), c: useCancelCommand() }), { wrapper });
    await waitFor(() => expect(result.current.commands.data).toBeDefined());
    let id = 0;
    await act(async () => { id = (await result.current.q.mutateAsync({ kind: 'rate', payload: { fresh: false } })).id; });
    await waitFor(() => expect(result.current.commands.data![0]).toMatchObject({ id, status: 'queued' }));
    await act(async () => { await result.current.c.mutateAsync(id); });
    await waitFor(() => expect(result.current.commands.data![0]).toMatchObject({ id, status: 'cancelled' }));
  });
});
