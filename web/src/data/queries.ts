import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { LEAN_FIELDS, toLean, type AgentStatus, type CommandKind, type CommandRow, type DataApi, type JobAction, type JobDetail, type JobRow, type JobsQuery,
  type QuestionRow, type Section } from './api';
import { useBackend } from './backend';
import { COMMANDS_LIMIT, isOnline, toCommand } from './remote';

const MIN = 60_000;
/** Realtime events are collected for this long, then the changed rows are fetched in one request. */
export const REALTIME_DEBOUNCE_MS = 1000;
/** After a gap in Realtime (reconnect, or the page hidden this long) the active lists are refetched, at most this often. */
export const HIDDEN_RESYNC_MS = 2 * MIN;
export const RESYNC_MIN_GAP_MS = MIN;
/** A burst with more changed rows than this refetches the lean lists once instead of fetching by id. */
export const BURST_THRESHOLD = 200;
const COUNTS_DELAY_MS = 15_000;

type NormQuery = { sections: Section[] | null; includeArchived: boolean; archivedOnly: boolean; limit: number | null; orderBy: string | null; search: string | null };
const norm = (q: JobsQuery = {}): NormQuery => ({
  sections: q.sections?.length ? q.sections : null, includeArchived: !!q.includeArchived, archivedOnly: !!q.archivedOnly,
  limit: q.limit ?? null, orderBy: q.orderBy ?? null, search: q.search?.trim() || null,
});

export const keys = {
  jobs: ['jobs'] as const,
  jobsList: (q?: JobsQuery) => ['jobs', norm(q)] as const,
  job: (jobKey: string) => ['job', jobKey] as const,
  jobAny: ['job'] as const,
  counts: ['job-counts'] as const,
  description: (id: number) => ['description', id] as const,
  questions: ['questions'] as const,
  questionsList: (openOnly?: boolean) => ['questions', { openOnly: !!openOnly }] as const,
  runs: ['runs'] as const,
  runsList: (limit?: number) => ['runs', { limit: limit ?? 50 }] as const,
  commands: ['commands'] as const,
  agent: ['agent'] as const,
  documents: (jobKey: string) => ['documents', jobKey] as const,
};

/** Lists change only through Realtime and our own actions, so they are not refetched on focus or soon after. */
const LIST_OPTS = { staleTime: 5 * MIN, refetchOnWindowFocus: false } as const;

/** One lean list, as useJobs and the background section prefetch both load it. */
function jobsListQuery(qc: QueryClient, data: DataApi, opts: JobsQuery) {
  return {
    queryKey: keys.jobsList(opts),
    queryFn: async () => {
      const rows = await data.listJobs(opts);
      // Any refetch (focus, invalidation, reconnect) brings the lean rows up to date; cached full rows must not stay behind them.
      if (!opts.search) refreshCachedDetails(qc, rows);
      return rows;
    },
    ...LIST_OPTS,
  };
}

export function useJobs(opts: JobsQuery = {}) {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useQuery({ ...jobsListQuery(qc, data, opts), ...(opts.search ? { placeholderData: keepPreviousData } : {}) });
}

/** After the open list has loaded, the other lists the screen can switch to (the Jobs section chips) are loaded in the
 *  background, one lean request each and none for a list that is fresh in the cache, so the first tap on a chip paints
 *  at once instead of waiting ~0.5 s. Egress: every chip's lean rows are ~1,500 rows x ~450 B, about 70 KB gzipped, and
 *  only when the cached copy is older than LIST_OPTS.staleTime (the lists persist on the device between launches). */
export const PREFETCH_LISTS_IDLE_MS = 600;
export function usePrefetchLists(queries: JobsQuery[], ready: boolean) {
  const { data } = useBackend();
  const qc = useQueryClient();
  const wanted = JSON.stringify(queries);
  useEffect(() => {
    if (!ready || wanted === '[]' || !prefetchAllowed()) return;
    const t = setTimeout(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      for (const q of JSON.parse(wanted) as JobsQuery[]) void qc.prefetchQuery(jobsListQuery(qc, data, q));
    }, PREFETCH_LISTS_IDLE_MS);
    return () => clearTimeout(t);
  }, [wanted, ready, qc, data]);
}

/** Active rows per section (head counts: no row data). */
export function useJobCounts() {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.counts, queryFn: () => data.countJobs(), ...LIST_OPTS });
}

/** A full row stays fresh this long: Realtime refreshes the rows that change, so it need not be refetched on a timer. */
const JOB_STALE_MS = 5 * MIN;
/** Hover/focus/touch must rest this long on a row before its detail is prefetched (a sweep across the list fetches nothing). */
export const PREFETCH_INTENT_MS = 80;
/** How many rows at the top of a list are prefetched, in one request, once the list is idle. */
export const PREFETCH_TOP = 10;
const PREFETCH_IDLE_MS = 400;

/** The detail call put into the caches it feeds: the documents list always, the description when it came along. */
function seedDetail(qc: QueryClient, d: JobDetail) {
  qc.setQueryData(keys.documents(d.row.job_key), d.documents);
  if (d.description !== null) qc.setQueryData(keys.description(d.row.posting_id), d.description);
}

/** One call (job_detail) for the full row, its documents and the description; the extras are cached for the drawer. */
function jobQuery(qc: QueryClient, data: DataApi, jobKey: string) {
  return {
    queryKey: keys.job(jobKey),
    queryFn: async (): Promise<JobRow | null> => {
      const d = await data.getJobDetail(jobKey);
      if (!d) return null;
      seedDetail(qc, d);
      return d.row;
    },
    staleTime: JOB_STALE_MS,
  };
}

/** The lean row of any cached list, to show the drawer's header and actions before the full row arrives. */
function listedRow(qc: QueryClient, jobKey: string): JobRow | undefined {
  for (const [, list] of lists(qc)) {
    const r = list?.find((x) => x.job_key === jobKey);
    if (r) return r;
  }
  return undefined;
}

/** The one full row (every column), for the drawer. While it loads, the row the lists already hold stands in for it
 *  (`isPlaceholderData`): the drawer paints at once and only the heavy fields wait. */
export function useJob(jobKey: string | null) {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useQuery({
    ...jobQuery(qc, data, jobKey ?? ''),
    enabled: !!jobKey,
    refetchOnWindowFocus: false,
    placeholderData: () => (jobKey ? listedRow(qc, jobKey) : undefined),
  });
}

/** Warm the drawer's data for one row (a no-op when it is fresh in the cache). */
export function prefetchJob(qc: QueryClient, data: DataApi, jobKey: string): Promise<void> {
  return prefetchAllowed() ? qc.prefetchQuery(jobQuery(qc, data, jobKey)) : Promise.resolve();
}

/** Touch must rest this long without moving before the row is prefetched (a finger scrolling the list fetches nothing). */
export const PREFETCH_TOUCH_MS = 150;
/** Intent prefetches (hover/focus/touch) per minute, and each key at most once per session. Egress estimate: a prefetch is
 *  one job_detail call, about 5-8 KB plus the 2-3 KB description, so the cap is at most ~300 KB/min and a heavy session
 *  (a few hundred prefetches, deduped) is well under 2 MB; the idle top-10 batch adds ~50 KB per list load, no descriptions. */
export const PREFETCH_PER_MIN = 30;
const prefetchLog = new WeakMap<QueryClient, { seen: Set<string>; times: number[] }>();

function prefetchBudget(qc: QueryClient, jobKey: string): boolean {
  let st = prefetchLog.get(qc);
  if (!st) prefetchLog.set(qc, (st = { seen: new Set(), times: [] }));
  if (st.seen.has(jobKey)) return false;
  const now = Date.now();
  st.times = st.times.filter((t) => now - t < MIN);
  if (st.times.length >= PREFETCH_PER_MIN) return false;
  st.seen.add(jobKey);
  st.times.push(now);
  return true;
}

/** Prefetch for intent: `schedule(key)` after the pointer or focus rests on a row (the last one wins), `cancel()` when it leaves
 *  (also on touchmove/touchend and any scroll). */
const SCROLL_GRACE_MS = 100;
export function usePrefetchJob() {
  const { data } = useBackend();
  const qc = useQueryClient();
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const scheduledAt = useRef(0);
  useEffect(() => {
    // A scroll that starts while the pointer rests cancels; one within SCROLL_GRACE_MS of scheduling is the row being
    // scrolled (or focused) into view, not the user moving on.
    const stop = () => { if (Date.now() - scheduledAt.current >= SCROLL_GRACE_MS) clearTimeout(timer.current); };
    window.addEventListener('scroll', stop, { capture: true, passive: true });
    return () => { stop(); window.removeEventListener('scroll', stop, { capture: true }); };
  }, []);
  const cancel = useCallback(() => clearTimeout(timer.current), []);
  const schedule = useCallback((jobKey: string, delay = PREFETCH_INTENT_MS) => {
    clearTimeout(timer.current);
    scheduledAt.current = Date.now();
    if (!prefetchAllowed()) return;
    timer.current = setTimeout(() => { if (prefetchBudget(qc, jobKey)) void prefetchJob(qc, data, jobKey); }, delay);
  }, [qc, data]);
  return useMemo(() => ({ schedule, cancel }), [schedule, cancel]);
}

function prefetchAllowed(): boolean {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) return false;
  const c = (navigator as { connection?: { saveData?: boolean } }).connection;
  return !c?.saveData;
}

/** Once a list has settled, the top rows' details come in ONE request (rows + documents, no descriptions: about 5 KB a row),
 *  skipping rows that are already fresh in the cache. Opening any of them then needs no request at all. */
export function usePrefetchTop(rows: JobRow[]) {
  const { data } = useBackend();
  const qc = useQueryClient();
  const wanted = rows.slice(0, PREFETCH_TOP).map((r) => r.job_key).join('\n');
  useEffect(() => {
    if (!wanted || !prefetchAllowed()) return;
    const t = setTimeout(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      const started = Date.now();
      const keysToGet = wanted.split('\n').filter((k) => {
        const st = qc.getQueryState(keys.job(k));
        return !st?.dataUpdatedAt || Date.now() - st.dataUpdatedAt >= JOB_STALE_MS || st.isInvalidated;
      });
      if (!keysToGet.length) return;
      data.getJobDetails(keysToGet).then((details) => {
        for (const d of details) {
          // Something fresher (an action, a realtime refresh, the drawer's own fetch) landed meanwhile: keep that.
          if ((qc.getQueryState(keys.job(d.row.job_key))?.dataUpdatedAt ?? 0) > started) continue;
          qc.setQueryData(keys.job(d.row.job_key), d.row);
          seedDetail(qc, d);
        }
      }, () => { /* a prefetch that fails costs nothing: the drawer fetches on open */ });
    }, PREFETCH_IDLE_MS);
    return () => clearTimeout(t);
  }, [wanted, qc, data]);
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

// ── phase 3b: commands, agent, documents ───────────────────────────────────────────────────────────────

/** Small rows that change only through Realtime and our own actions: no refetch on focus. */
export function useCommands() {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.commands, queryFn: () => data.listCommands(COMMANDS_LIMIT), ...LIST_OPTS });
}

export const AGENT_POLL_MS = 30_000;

/** The newest agent row, polled every 30 s and on window focus while a screen using it is mounted (Activity, Settings):
 *  the heartbeat is not published over Realtime. `online` is recomputed from `last_seen_at` as time passes. */
export function useAgent() {
  const { data } = useBackend();
  const now = useNow(15_000);
  return useQuery({
    queryKey: keys.agent, queryFn: () => data.agentStatus(),
    staleTime: AGENT_POLL_MS, refetchInterval: AGENT_POLL_MS, refetchOnWindowFocus: true,
    select: (a: AgentStatus): AgentStatus => ({ ...a, online: isOnline(a.last_seen_at, now) }),
  });
}
export function useDocuments(jobKey: string | null) {
  const { data } = useBackend();
  return useQuery({ queryKey: keys.documents(jobKey ?? ''), queryFn: () => data.listDocuments(jobKey as string), enabled: !!jobKey, staleTime: 5 * MIN, refetchOnWindowFocus: false });
}

export function useNow(ms: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

const byIdDesc = <T extends { id: number }>(a: T, b: T) => b.id - a.id;

/** Insert or replace one row in the cached commands list (newest first, capped). A cache that was never loaded is left alone. */
export function patchCommand(qc: QueryClient, row: CommandRow) {
  qc.setQueryData<CommandRow[]>(keys.commands, (list) => list && [...list.filter((c) => c.id !== row.id), row].sort(byIdDesc).slice(0, COMMANDS_LIMIT));
}

/** Queue a command: the row goes into the cache at once; the caller shows the toast (see useQueue). */
export function useQueueCommand() {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ kind, payload }: { kind: CommandKind; payload: Record<string, unknown> }) => data.queueCommand(kind, payload),
    onSuccess: (row) => patchCommand(qc, row),
  });
}

export function useCancelCommand() {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: number) => data.cancelCommand(id),
    onSuccess: (row) => patchCommand(qc, row),
  });
}

// ── cache patching: one changed row touches only the lists it belongs to ─────────────────────────────────────────

function belongs(row: JobRow, q: NormQuery): boolean {
  if (q.sections && !q.sections.includes(row.section)) return false;
  return row.archived ? q.includeArchived || q.archivedOnly : !q.archivedOnly;
}

type ListEntry = [readonly unknown[], JobRow[] | undefined];
const lists = (qc: QueryClient) => qc.getQueriesData<JobRow[]>({ queryKey: keys.jobs }) as ListEntry[];

/** Replace/insert `rows` in every cached list they belong to, drop them from lists they no longer belong to, and
 *  drop `gone` posting ids everywhere. Lean rows only: other columns stay as the list had them. */
export function patchJobs(qc: QueryClient, rows: JobRow[], gone: number[] = []) {
  const seen = seenVersions(qc);
  for (const r of rows) seen.set(r.posting_id, Math.max(seen.get(r.posting_id) ?? -1, r.version));
  const byId = new Map(rows.map((r) => [r.posting_id, r]));
  const goneSet = new Set(gone);
  for (const [key, list] of lists(qc)) {
    if (!list) continue;
    const q = key[1] as NormQuery;
    const pending = new Map(byId);
    const out: JobRow[] = [];
    let changed = false;
    for (const r of list) {
      const nr = pending.get(r.posting_id);
      if (goneSet.has(r.posting_id)) { changed = true; continue; }
      if (!nr) { out.push(r); continue; }
      pending.delete(r.posting_id);
      changed = true;
      if (belongs(nr, q)) out.push(nr);
    }
    // A search list holds what the server matched; a changed row is updated there but never newly added.
    if (!q.search) for (const nr of pending.values()) if (belongs(nr, q)) { out.push(nr); changed = true; }
    if (changed) qc.setQueryData(key, out);
  }
}

// Highest version seen per row, also for rows that left every cached list (so our own action's echo is recognised).
const seenByClient = new WeakMap<QueryClient, Map<number, number>>();
function seenVersions(qc: QueryClient): Map<number, number> {
  let m = seenByClient.get(qc);
  if (!m) { m = new Map(); seenByClient.set(qc, m); }
  return m;
}

function cachedVersion(qc: QueryClient, postingId: number): number {
  const seen = seenVersions(qc).get(postingId) ?? -1;
  for (const [, list] of lists(qc)) {
    const r = list?.find((x) => x.posting_id === postingId);
    if (r) return Math.max(r.version, seen);
  }
  return seen;
}

/** A cached full row that is behind a changed row takes the new lean fields at once (status, section, fit...), and only
 *  the drawer showing that very row refetches for the rest. Unrelated events no longer refetch the open drawer. */
function refreshCachedDetails(qc: QueryClient, rows: JobRow[]) {
  for (const r of rows) {
    const key = keys.job(r.job_key);
    const old = qc.getQueryData<JobRow | null>(key);
    if (!old || old.version >= r.version) continue;
    const merged: Record<string, unknown> = { ...old };
    for (const k of LEAN_FIELDS) merged[k] = r[k];
    qc.setQueryData(key, merged as unknown as JobRow);
    void qc.invalidateQueries({ queryKey: key, refetchType: 'active' });
  }
}

let countsTimer: ReturnType<typeof setTimeout> | undefined;
/** Section counts change with every action; refresh them at most once per COUNTS_DELAY_MS (head requests, tiny). */
function countsSoon(qc: QueryClient, delay = COUNTS_DELAY_MS) {
  if (countsTimer) clearTimeout(countsTimer);
  countsTimer = setTimeout(() => void qc.invalidateQueries({ queryKey: keys.counts }), delay);
}

/** After our own action: fetch just that row in full, patch the lists, refresh the open drawer's copy. */
async function refreshRow(qc: QueryClient, data: DataApi, jobKey: string) {
  try {
    const full = await data.getJob(jobKey);
    if (!full) return;
    qc.setQueryData(keys.job(jobKey), full);
    patchJobs(qc, [toLean(full)]);
  } catch {
    void qc.invalidateQueries({ queryKey: keys.jobs });
  }
  countsSoon(qc);
}

// ── optimistic action ────────────────────────────────────────────────────────────────────────────────────────────

/** Status/section a row shows right after an action, before the server answers (undo has no local guess). */
export function optimisticPatch(row: JobRow, action: JobAction): Partial<JobRow> | null {
  switch (action) {
    case 'applied': return { status: 'applied', section: 'applied' };
    case 'skip': return { status: 'skip', section: 'other' };
    // The server files hot and top-fit rows under those sections whatever their status, so they stay put.
    case 'manual': return { status: 'manual', section: row.hot ? 'hot' : row.section === 'top_fit' ? 'top_fit' : 'manual' };
    case 'ready': return { status: 'ready', section: row.hot ? 'hot' : row.section === 'top_fit' ? 'top_fit' : 'ready' };
    default: return null;
  }
}

interface Held { key: readonly unknown[]; index: number; row: JobRow }

function findRows(qc: QueryClient, jobKey: string): Held[] {
  const out: Held[] = [];
  for (const [key, list] of lists(qc)) {
    const index = list?.findIndex((r) => r.job_key === jobKey) ?? -1;
    if (list && index >= 0) out.push({ key, index, row: list[index] as JobRow });
  }
  return out;
}

/** Put back only this one row: where it was before, and out of lists it only joined optimistically. */
function restoreRow(qc: QueryClient, postingId: number, held: Held[]) {
  const heldKeys = new Set(held.map((h) => JSON.stringify(h.key)));
  for (const [key, list] of lists(qc)) {
    if (!list) continue;
    const h = held.find((x) => JSON.stringify(x.key) === JSON.stringify(key));
    const rest = list.filter((r) => r.posting_id !== postingId);
    if (h) {
      const at = Math.min(h.index, rest.length);
      qc.setQueryData(key, [...rest.slice(0, at), h.row, ...rest.slice(at)]);
    } else if (!heldKeys.has(JSON.stringify(key)) && rest.length !== list.length) {
      qc.setQueryData(key, rest);
    }
  }
}

/** Optimistic update of the one row, then the RPC; a refusal restores that row only, success refreshes that row only. */
export function useAct() {
  const { data } = useBackend();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ jobKey, action }: { jobKey: string; action: JobAction }) => data.act(jobKey, action),
    onMutate: async ({ jobKey, action }) => {
      await qc.cancelQueries({ queryKey: keys.jobs });
      const held = findRows(qc, jobKey);
      const first = held[0]?.row;
      const patch = first ? optimisticPatch(first, action) : null;
      if (first && patch) patchJobs(qc, [{ ...first, ...patch }]);
      return { held, postingId: first?.posting_id ?? null };
    },
    onError: (_e, _v, ctx) => { if (ctx && ctx.postingId !== null) restoreRow(qc, ctx.postingId, ctx.held); },
    onSuccess: (_status, { jobKey }) => { void refreshRow(qc, data, jobKey); },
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
      const snap = qc.getQueriesData<QuestionRow[]>({ queryKey: keys.questions });
      const now = new Date().toISOString();
      for (const [key, rows] of snap) {
        if (!rows) continue;
        const open = (key[1] as { openOnly?: boolean } | undefined)?.openOnly;
        qc.setQueryData<QuestionRow[]>(key, open
          ? rows.filter((q) => q.id !== id)
          : rows.map((q) => (q.id === id ? { ...q, answer, answered_at: now } : q)));
      }
      return { snap };
    },
    onError: (_e, _v, ctx) => { for (const [key, value] of ctx?.snap ?? []) qc.setQueryData(key, value); },
    onSettled: () => qc.invalidateQueries({ queryKey: keys.questions }),
  });
}

// ── Realtime ─────────────────────────────────────────────────────────────────────────────────────────────────────

/** One subscription for the signed-in app. Row events are collected (REALTIME_DEBOUNCE_MS), then only the changed rows
 *  are fetched (lean) and patched into the cache; a burst above BURST_THRESHOLD refetches the lean lists once. */
export function useRealtimeSync() {
  const { data } = useBackend();
  const qc = useQueryClient();
  useEffect(() => {
    const pending = new Map<number, number | undefined>();
    let overflow = false;
    let jobsTimer: ReturnType<typeof setTimeout> | undefined;
    const small = new Map<string, ReturnType<typeof setTimeout>>();
    let alive = true;

    const flush = async () => {
      jobsTimer = undefined;
      const entries = [...pending];
      pending.clear();
      const over = overflow || entries.length > BURST_THRESHOLD;
      overflow = false;
      if (over) {
        void qc.invalidateQueries({ queryKey: keys.jobs });
        void qc.invalidateQueries({ queryKey: keys.jobAny, refetchType: 'active' });
        countsSoon(qc, 0);
        return;
      }
      const ids = entries.filter(([id, v]) => v === undefined || cachedVersion(qc, id) < v).map(([id]) => id);
      if (ids.length) {
        try {
          const rows = await data.jobsByPostingIds(ids);
          if (!alive) return;
          const found = new Set(rows.map((r) => r.posting_id));
          patchJobs(qc, rows, ids.filter((id) => !found.has(id)));
          refreshCachedDetails(qc, rows);
        } catch {
          void qc.invalidateQueries({ queryKey: keys.jobs });
        }
      }
      countsSoon(qc);
    };

    let lastResync = -Infinity;
    const resync = () => {
      const now = Date.now();
      if (!alive || now - lastResync < RESYNC_MIN_GAP_MS) return;
      lastResync = now;
      void qc.invalidateQueries({ queryKey: keys.jobs });
      void qc.invalidateQueries({ queryKey: keys.jobAny, refetchType: 'active' });
      void qc.invalidateQueries({ queryKey: keys.questions });
      void qc.invalidateQueries({ queryKey: keys.runs });
      void qc.invalidateQueries({ queryKey: keys.commands });
      void qc.invalidateQueries({ queryKey: keys.agent });
      countsSoon(qc, 0);
    };
    let hiddenAt: number | null = document.visibilityState === 'hidden' ? Date.now() : null;
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') { hiddenAt = hiddenAt ?? Date.now(); return; }
      const was = hiddenAt;
      hiddenAt = null;
      if (was !== null && Date.now() - was > HIDDEN_RESYNC_MS) resync();
    };
    document.addEventListener('visibilitychange', onVisibility);

    const off = data.subscribe((table, info) => {
      if (table === 'user_jobs') {
        if (info?.postingId === undefined) overflow = true;
        else pending.set(info.postingId, info.version);
        if (!jobsTimer) jobsTimer = setTimeout(() => void flush(), REALTIME_DEBOUNCE_MS);
        return;
      }
      if (table === 'commands') {
        // Small rows carried in the payload: patch the cache, no request.
        const row = info?.row;
        if (!row) { void qc.invalidateQueries({ queryKey: keys.commands }); return; }
        if (info.event === 'DELETE') {
          const id = Number(row.id);
          qc.setQueryData<CommandRow[]>(keys.commands, (l) => l?.filter((c) => c.id !== id));
          return;
        }
        patchCommand(qc, toCommand(row));
        return;
      }
      if (small.has(table)) return;
      small.set(table, setTimeout(() => {
        small.delete(table);
        void qc.invalidateQueries({ queryKey: table === 'questions' ? keys.questions : keys.runs });
      }, REALTIME_DEBOUNCE_MS));
    }, resync);
    return () => {
      alive = false;
      document.removeEventListener('visibilitychange', onVisibility);
      off();
      clearTimeout(jobsTimer);
      for (const t of small.values()) clearTimeout(t);
    };
  }, [data, qc]);
}
