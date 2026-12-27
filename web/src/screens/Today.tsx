import { useMemo } from 'react';
import { Link } from 'react-router-dom';
import { useJobCounts, useJobs, useQuestions } from '../data/queries';
import { Card, EmptyState } from '../ui';
import { SECTION_CHIPS, sortJobs } from './jobsView';
import { DrawerHost, JobList, Loaded, Page, useDrawerParam } from './parts';
import { useTriageKeys } from './useTriageKeys';

const TILES = ['hot', 'top_fit', 'ready', 'manual', 'needs', 'applied', 'below', 'new'] as const;
const SHOWN = 8;

export function Today() {
  const q = useJobs({ sections: ['hot', 'top_fit', 'needs'] });
  const counts = useJobCounts();
  const open = useQuestions({ openOnly: true });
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

function ShowAll({ section, total }: { section: string; total: number }) {
  return total > SHOWN ? <Link to={`/jobs?section=${section}`} className="self-start">Show all {total}</Link> : null;
}
