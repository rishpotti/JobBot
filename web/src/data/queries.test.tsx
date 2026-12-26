import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { describe, expect, it } from 'vitest';
import { BackendContext } from './backend';
import { ApiError } from './errors';
import { FakeApi, FakeAuth } from './fake';
import { optimisticPatch, useAct, useAnswer, useJobs, useQuestions } from './queries';
import { EMPTY_JOB } from './api';

function setup(latencyMs = 0) {
  const data = new FakeApi({ latencyMs });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </BackendContext.Provider>
  );
  return { data, wrapper };
}

describe('useAct', () => {
  it('updates the row at once, then settles on the server value', async () => {
    const { wrapper } = setup(300);
    const { result } = renderHook(() => ({ jobs: useJobs({ includeArchived: true }), act: useAct() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const target = result.current.jobs.data!.find((j) => j.section === 'ready')!;
    act(() => result.current.act.mutate({ jobKey: target.job_key, action: 'skip' }));
    await waitFor(() => expect(result.current.jobs.data!.find((j) => j.job_key === target.job_key)!.status).toBe('skip'));
    expect(result.current.act.isPending).toBe(true); // visible before the server answered
    await waitFor(() => expect(result.current.act.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.jobs.data!.find((j) => j.job_key === target.job_key)!.status).toBe('skip'));
  });

  it('rolls back when the server refuses', async () => {
    const { data, wrapper } = setup(300);
    const { result } = renderHook(() => ({ jobs: useJobs({ includeArchived: true }), act: useAct() }), { wrapper });
    await waitFor(() => expect(result.current.jobs.data).toBeDefined());
    const target = result.current.jobs.data!.find((j) => j.section === 'ready')!;
    data.failNext = new ApiError('row is changed', '55000');
    act(() => result.current.act.mutate({ jobKey: target.job_key, action: 'applied' }));
    await waitFor(() => expect(result.current.jobs.data!.find((j) => j.job_key === target.job_key)!.status).toBe('applied'));
    await waitFor(() => expect(result.current.act.isError).toBe(true));
    await waitFor(() => expect(result.current.jobs.data!.find((j) => j.job_key === target.job_key)!.status).toBe('ready'));
    expect((result.current.act.error as ApiError).code).toBe('55000');
  });
});

describe('useAnswer', () => {
  it('drops the question from the open list, and restores it on failure', async () => {
    const { data, wrapper } = setup(300);
    const { result } = renderHook(() => ({ q: useQuestions({ openOnly: true }), ans: useAnswer() }), { wrapper });
    await waitFor(() => expect(result.current.q.data).toHaveLength(2));
    const id = result.current.q.data![0]!.id;
    data.failNext = new ApiError('nope', '55000');
    act(() => result.current.ans.mutate({ id, answer: 'Yes' }));
    await waitFor(() => expect(result.current.q.data).toHaveLength(1));
    await waitFor(() => expect(result.current.ans.isError).toBe(true));
    await waitFor(() => expect(result.current.q.data).toHaveLength(2));
    act(() => result.current.ans.mutate({ id, answer: 'Yes' }));
    await waitFor(() => expect(result.current.ans.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.q.data).toHaveLength(1));
  });
});

describe('optimisticPatch', () => {
  it('keeps a top-fit row in top_fit for manual/ready', () => {
    const row = { ...EMPTY_JOB, section: 'top_fit' as const };
    expect(optimisticPatch(row, 'manual')).toMatchObject({ section: 'top_fit' });
    expect(optimisticPatch(row, 'ready')).toMatchObject({ section: 'top_fit' });
    expect(optimisticPatch({ ...row, section: 'ready' }, 'manual')).toMatchObject({ section: 'manual' });
  });
});
