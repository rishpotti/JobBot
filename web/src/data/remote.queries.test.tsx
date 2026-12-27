import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it } from 'vitest';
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
  it('a command, an approval and the agent row change the cache with no refetch', async () => {
    const { data, wrapper } = setup();
    const { result } = renderHook(() => ({
      commands: useCommands(), pending: useApprovals({ pendingOnly: true }), all: useApprovals(), agent: useAgent(), sync: useRealtimeSync(),
    }), { wrapper });
    await waitFor(() => expect(result.current.commands.data && result.current.pending.data && result.current.all.data && result.current.agent.data).toBeTruthy());
    const before = data.calls.length;

    const running = result.current.commands.data!.find((c) => c.status === 'running')!;
    act(() => data.externalCommand(running.id, { status: 'done', finished_at: new Date().toISOString() }));
    await waitFor(() => expect(result.current.commands.data!.find((c) => c.id === running.id)!.status).toBe('done'));

    const a = act(() => { data.externalApproval({ job_key: 'k', kind: 'confirm', title: 'Continue?' }); });
    await Promise.resolve(a);
    await waitFor(() => expect(result.current.pending.data!.map((x) => x.title)).toContain('Continue?'));
    expect(result.current.all.data!.map((x) => x.title)).toContain('Continue?');

    act(() => data.setAgentOnline(false));
    await waitFor(() => expect(result.current.agent.data!.online).toBe(false));

    expect(data.calls.length).toBe(before); // nothing was fetched: the payloads were enough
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
