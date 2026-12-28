import { memo, useCallback, useEffect, useRef, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import type { UseQueryResult } from '@tanstack/react-query';
import type { JobRow } from '../data/api';
import { errorMessage } from '../data/errors';
import { PREFETCH_TOUCH_MS, useJob, usePrefetchJob } from '../data/queries';
import { Badge, cn, ErrorState, Spinner, StatusPill } from '../ui';

/** Select mode: which jobs are ticked, and how to tick one. */
export interface Selection { keys: ReadonlySet<string>; toggle: (jobKey: string) => void }
import { age } from './format';
import { JobDrawer } from './JobDrawer';

export function Page({ title, children, actions }: { title: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <div className="mx-auto flex max-w-5xl flex-col gap-4 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-xl font-semibold">{title}</h1>
        {actions}
      </div>
      {children}
    </div>
  );
}

/** Loading / error states around a query; renders `children(data)` once there is data. */
export function Loaded<T>({ q, children }: { q: UseQueryResult<T>; children: (data: T) => ReactNode }) {
  if (q.data !== undefined) return <>{children(q.data)}</>;
  if (q.isError) return <ErrorState message={errorMessage(q.error)} onRetry={() => void q.refetch()} />;
  return <div className="p-6"><Spinner /></div>;
}

/** Hover, keyboard focus or a touch resting on a row warms the drawer's data, so opening it needs no request. */
export type Prefetch = ReturnType<typeof usePrefetchJob>;

/** Memoised: opening the drawer changes the URL and re-renders the screen, but the (up to 300) rows have not changed. */
export const JobItem = memo(function JobItem({ job, onOpen, selection, prefetch }: { job: JobRow; onOpen: (jobKey: string) => void; selection?: Selection; prefetch?: Prefetch }) {
  const posted = age(job.posted_at);
  return (
    <li className={selection ? 'flex items-center gap-2' : undefined}>
      {selection && (
        <input type="checkbox" aria-label={`Select ${job.company}: ${job.title}`} checked={selection.keys.has(job.job_key)}
          onChange={() => selection.toggle(job.job_key)} className="size-6 shrink-0 accent-[var(--acc-solid)] md:size-4" />
      )}
      <button type="button" data-row-key={job.job_key} onClick={() => onOpen(job.job_key)}
        onPointerEnter={prefetch && (() => prefetch.schedule(job.job_key))} onPointerLeave={prefetch?.cancel}
        onFocus={prefetch && (() => prefetch.schedule(job.job_key))} onBlur={prefetch?.cancel}
        onTouchStart={prefetch && (() => prefetch.schedule(job.job_key, PREFETCH_TOUCH_MS))}
        onTouchMove={prefetch?.cancel} onTouchEnd={prefetch?.cancel} onTouchCancel={prefetch?.cancel}
        className={cn('flex w-full min-w-0 flex-1 cursor-pointer flex-col gap-1 rounded-lg border border-line bg-card p-3 text-left hover:border-link',
          'md:min-h-11 md:flex-row md:items-center md:gap-3 md:rounded-none md:border-0 md:border-b md:bg-transparent md:px-3 md:py-1.5')}>
        <span className="w-14 shrink-0 tabular-nums text-mut md:text-right">
          {job.fit_score === null ? 'Fit –' : `Fit ${job.fit_score}`}
        </span>
        <span className="min-w-0 flex-1 md:flex md:gap-3">
          <span className="block font-semibold md:w-48 md:shrink-0 md:truncate">{job.company}</span>
          <span className="block min-w-0 md:flex-1 md:truncate">{job.title}</span>
        </span>
        <span className="flex flex-wrap items-center gap-2 text-mut md:shrink-0">
          {job.hot && <Badge tone="hot">Hot</Badge>}
          <span className="md:w-36 md:truncate">{job.location}</span>
          <span className="md:w-12 md:text-right" title={job.posted_at}>{posted && `${posted} ago`}</span>
          <StatusPill status={job.status} />
          {job.archived && <Badge>Archived</Badge>}
        </span>
      </button>
    </li>
  );
});

export function JobList({ rows, label, onOpen, selection }: { rows: JobRow[]; label: string; onOpen: (key: string) => void; selection?: Selection }) {
  const prefetch = usePrefetchJob();
  const latest = useRef(onOpen);
  useEffect(() => { latest.current = onOpen; });
  const open = useCallback((key: string) => latest.current(key), []);
  return (
    <ul aria-label={label} className="flex flex-col gap-2 md:gap-0 md:overflow-hidden md:rounded-lg md:border md:border-line">
      {rows.map((j) => <JobItem key={j.job_key} job={j} onOpen={open} selection={selection} prefetch={prefetch} />)}
    </ul>
  );
}

/** The drawer is addressed by `?job=<job_key>`, so any screen can open it and the back button closes it. */
export function useDrawerParam() {
  const [params, setParams] = useSearchParams();
  const open = (key: string) => setParams((p) => { const n = new URLSearchParams(p); n.set('job', key); return n; });
  const close = () => setParams((p) => { const n = new URLSearchParams(p); n.delete('job'); return n; }, { replace: true });
  return { jobKey: params.get('job'), open, close };
}

/** Opens the drawer for `?job=`: the one full row is fetched when it opens (lists carry only the lean columns). */
export function DrawerHost({ jobKey, onClose }: { jobKey: string | null; onClose: () => void }) {
  const q = useJob(jobKey);
  const missing = !!jobKey && q.isSuccess && !q.isPlaceholderData && q.data === null;
  useEffect(() => { if (missing) onClose(); }, [missing, onClose]);
  // While the list's lean row stands in (`partial`), the header, status and actions show at once; the rest follows.
  return <JobDrawer job={q.data ?? null} partial={q.isPlaceholderData} loading={!!jobKey && (q.isPending || q.isError)} onClose={onClose} />;
}
