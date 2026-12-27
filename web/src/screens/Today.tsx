import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { INPUT } from '../auth/AuthLayout';
import { useApprovals, useJobCounts, useJobs, useQuestions } from '../data/queries';
import { Button, Card, Checkbox, EmptyState } from '../ui';
import { SECTION_CHIPS, sortJobs } from './jobsView';
import { DrawerHost, JobList, Loaded, Page, useDrawerParam } from './parts';
import { useQueue } from './queue';
import { useTriageKeys } from './useTriageKeys';

const TILES = ['hot', 'top_fit', 'ready', 'manual', 'needs', 'applied', 'below', 'new'] as const;
const SHOWN = 8;

export function Today() {
  const q = useJobs({ sections: ['hot', 'top_fit', 'needs'] });
  const counts = useJobCounts();
  const open = useQuestions({ openOnly: true });
  const approvals = useApprovals({ pendingOnly: true }).data ?? [];
  const drawer = useDrawerParam();
  const live = useMemo(() => (q.data ?? []).filter((j) => !j.archived), [q.data]);
  const lists = useMemo(() => ({
    hot: sortJobs(live.filter((j) => j.section === 'hot'), 'priority').slice(0, SHOWN),
    top: sortJobs(live.filter((j) => j.section === 'top_fit'), 'priority').slice(0, SHOWN),
    needs: live.filter((j) => j.section === 'needs'),
    hotTotal: live.filter((j) => j.section === 'hot').length,
    topTotal: live.filter((j) => j.section === 'top_fit').length,
  }), [live]);
  const keyRows = useMemo(() => [...lists.hot, ...lists.top], [lists]);
  useTriageKeys(keyRows);
  const questions = open.data?.length ?? 0;

  return (
    <Page title="Today">
      {approvals.length > 0 && (
        <div role="status" className="rounded-lg border border-hot bg-card p-3">
          <Link to={approvals.length === 1 ? `/approvals/${approvals[0]!.id}` : '/inbox'} className="font-semibold">
            {approvals.length} waiting for you
          </Link>
          <p className="text-mut">{approvals[0]!.title}{approvals.length > 1 ? ` and ${approvals.length - 1} more` : ''}</p>
        </div>
      )}
      <QuickActions />
      <Loaded q={q}>{() => (
        <>
          <section aria-label="Counts" className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {TILES.map((id) => (
              // Needs you = blocked jobs + open questions, as on the dashboard; the Inbox shows both.
              <Link key={id} to={id === 'needs' ? '/inbox' : `/jobs?section=${id}`} className="rounded-lg border border-line bg-card p-3 no-underline hover:border-link">
                <span className="block text-2xl font-semibold tabular-nums text-fg">
                  {counts.data ? counts.data[id] + (id === 'needs' ? questions : 0) : '–'}
                </span>
                <span className="text-mut">{SECTION_CHIPS.find((c) => c.id === id)?.label}</span>
              </Link>
            ))}
          </section>

          <section aria-labelledby="needs-h" className="flex flex-col gap-2">
            <h2 id="needs-h" className="text-lg font-semibold">Needs you</h2>
            {questions + lists.needs.length === 0 ? (
              <Card className="text-mut">Nothing is waiting on you.</Card>
            ) : (
              <Card className="flex flex-col gap-1">
                <p>
                  <Link to="/inbox">{questions} open question{questions === 1 ? '' : 's'}</Link>
                  {' · '}
                  <Link to="/jobs?section=needs">{lists.needs.length} blocked job{lists.needs.length === 1 ? '' : 's'}</Link>
                </p>
                <ul className="text-mut">
                  {lists.needs.slice(0, 3).map((j) => <li key={j.job_key}>{j.company}: {j.needs_human_reason || 'needs a look'}</li>)}
                </ul>
              </Card>
            )}
          </section>

          <section aria-labelledby="hot-h" className="flex flex-col gap-2">
            <h2 id="hot-h" className="text-lg font-semibold">Hot</h2>
            {lists.hot.length ? <JobList rows={lists.hot} label="Hot jobs" onOpen={drawer.open} />
              : <EmptyState title="No hot jobs">Hot companies with ready jobs show up here.</EmptyState>}
            <ShowAll section="hot" total={lists.hotTotal} />
          </section>

          <section aria-labelledby="top-h" className="flex flex-col gap-2">
            <h2 id="top-h" className="text-lg font-semibold">Top fit</h2>
            {lists.top.length ? <JobList rows={lists.top} label="Top fit jobs" onOpen={drawer.open} />
              : <EmptyState title="No top-fit jobs">Jobs at or above your top-fit score show up here.</EmptyState>}
            <ShowAll section="top_fit" total={lists.topTotal} />
          </section>
        </>
      )}</Loaded>
      <DrawerHost jobKey={drawer.jobKey} onClose={drawer.close} />
    </Page>
  );
}

/** Queue work for the laptop: an apply session on the best ready jobs, or a rating run. */
function QuickActions() {
  const { queue, pending } = useQueue();
  const [n, setN] = useState(3);
  const [dry, setDry] = useState(false);
  const count = Math.min(10, Math.max(1, Math.round(n) || 1));
  return (
    <section aria-labelledby="qa-h" className="flex flex-col gap-2">
      <h2 id="qa-h" className="text-lg font-semibold">Run from here</h2>
      <Card className="flex flex-col gap-3">
        <div className="flex flex-wrap items-end gap-3">
          <label className="flex flex-col gap-1">Jobs to apply to (1 to 10)
            <input type="number" min={1} max={10} value={n} onChange={(e) => setN(Number(e.target.value))} className={`${INPUT} w-28`} />
          </label>
          <Checkbox label="Dry run (never submits)" checked={dry} onChange={(e) => setDry(e.target.checked)} />
          <Button variant="primary" disabled={pending}
            onClick={() => void queue('apply', { n: count, dry }, `${dry ? 'dry run of ' : ''}apply to the top ${count}`)}>
            Apply to top {count}
          </Button>
        </div>
        <div>
          <Button disabled={pending} onClick={() => void queue('rate', { fresh: false }, 'rate new jobs')}>Rate new jobs now</Button>
        </div>
      </Card>
    </section>
  );
}

function ShowAll({ section, total }: { section: string; total: number }) {
  return total > SHOWN ? <Link to={`/jobs?section=${section}`} className="self-start">Show all {total}</Link> : null;
}
