import { useEffect } from 'react';
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import type { JobAction, JobRow, QuestionRow, Section } from './api';
import { useBackend } from './backend';

export const keys = {
  jobs: ['jobs'] as const,
  jobsList: (sections?: Section[], includeArchived?: boolean) => ['jobs', { sections: sections ?? null, includeArchived: !!includeArchived }] as const,
  description: (id: number) => ['description', id] as const,
  questions: ['questions'] as const,
  questionsList: (openOnly?: boolean) => ['questions', { openOnly: !!openOnly }] as const,
  runs: ['runs'] as const,
  runsList: (limit?: number) => ['runs', { limit: limit ?? 50 }] as const,
};

export function useJobs(opts: { sections?: Section[]; includeArchived?: boolean } = {}) {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.jobsList(opts.sections, opts.includeArchived), queryFn: () => data.listJobs(opts) });
}

export function useJobDescription(postingId: number | null) {
  const { data } = useBackend();
  return useQuery({
    queryKey: keys.description(postingId ?? -1),
    queryFn: () => data.jobDescription(postingId as number),
    enabled: postingId !== null,
    staleTime: Infinity,
  });
}

export function useQuestions(opts: { openOnly?: boolean } = {}) {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.questionsList(opts.openOnly), queryFn: () => data.listQuestions(opts) });
}

export function useRuns(limit?: number) {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.runsList(limit), queryFn: () => data.listRuns(limit) });
}

/** Status/section a row shows right after an action, before the server answers (undo has no local guess). */
export function optimisticPatch(row: JobRow, action: JobAction): Partial<JobRow> | null {
  switch (action) {
    case 'applied': return { status: 'applied', section: 'applied' };
    case 'skip': return { status: 'skip', section: 'other' };
    case 'manual': return { status: 'manual', section: row.hot ? 'hot' : 'manual' };
    case 'ready': return { status: 'ready', section: row.hot ? 'hot' : 'ready' };
    default: return null;
  }
}

type Snapshot = [readonly unknown[], unknown][];

function rollback(qc: QueryClient, snap: Snapshot | undefined) {
  for (const [key, value] of snap ?? []) qc.setQueryData(key, value);
}

/** Runs an action with an optimistic update (rows keep their position until the refetch) and rolls back on error. */
export function useAct() {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ jobKey, action }: { jobKey: string; action: JobAction }) => data.act(jobKey, action),
    onMutate: async ({ jobKey, action }) => {
      await qc.cancelQueries({ queryKey: keys.jobs });
      const snap: Snapshot = qc.getQueriesData<JobRow[]>({ queryKey: keys.jobs });
      for (const [key, rows] of snap as [readonly unknown[], JobRow[] | undefined][]) {
        if (!rows) continue;
        qc.setQueryData<JobRow[]>(key, rows.map((r) => {
          const patch = r.job_key === jobKey ? optimisticPatch(r, action) : null;
          return patch ? { ...r, ...patch } : r;
        }));
      }
      return { snap };
    },
    onError: (_e, _v, ctx) => rollback(qc, ctx?.snap),
    onSettled: () => qc.invalidateQueries({ queryKey: keys.jobs }),
  });
}

/** Answers a question; the open list drops it at once and gets it back if the server refuses. */
export function useAnswer() {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, answer }: { id: number; answer: string }) => data.answerQuestion(id, answer),
    onMutate: async ({ id, answer }) => {
      await qc.cancelQueries({ queryKey: keys.questions });
      const snap: Snapshot = qc.getQueriesData<QuestionRow[]>({ queryKey: keys.questions });
      const now = new Date().toISOString();
      for (const [key, rows] of snap as [readonly unknown[], QuestionRow[] | undefined][]) {
        if (!rows) continue;
        const open = (key[1] as { openOnly?: boolean } | undefined)?.openOnly;
        qc.setQueryData<QuestionRow[]>(key, open
          ? rows.filter((q) => q.id !== id)
          : rows.map((q) => (q.id === id ? { ...q, answer, answered_at: now } : q)));
      }
      return { snap };
    },
    onError: (_e, _v, ctx) => rollback(qc, ctx?.snap),
    onSettled: () => qc.invalidateQueries({ queryKey: keys.questions }),
  });
}

/** One Realtime subscription for the signed-in app: a change event invalidates the matching queries. */
export function useRealtimeInvalidation() {
  const { data } = useBackend();
  const qc = useQueryClient();
  useEffect(() => {
    const byTable = { user_jobs: keys.jobs, questions: keys.questions, runs: keys.runs } as const;
    return data.subscribe((table) => void qc.invalidateQueries({ queryKey: byTable[table] }));
  }, [data, qc]);
}
