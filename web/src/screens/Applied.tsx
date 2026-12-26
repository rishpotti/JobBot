import { useMemo } from 'react';
import { useJobs } from '../data/queries';
import { Badge, EmptyState } from '../ui';
import { dateOnly, nowMs, weekStart } from './format';
import { DrawerHost, Loaded, Page, useDrawerParam } from './parts';

const WEEKS = 8;

export function Applied() {
  const q = useJobs({ sections: ['applied'], includeArchived: true });
  const drawer = useDrawerParam();
  const rows = useMemo(() => (q.data ?? [])
    .filter((j) => j.section === 'applied' || j.status === 'applied')
    .sort((a, b) => (Date.parse(b.applied_at ?? '') || 0) - (Date.parse(a.applied_at ?? '') || 0)), [q.data]);
  const weeks = useMemo(() => {
    const out: { week: string; n: number }[] = [];
    const now = nowMs();
    for (let i = WEEKS - 1; i >= 0; i--) out.push({ week: weekStart(now - i * 7 * 86_400_000), n: 0 });
    for (const j of rows) {
      const t = Date.parse(j.applied_at ?? '');
      const w = out.find((x) => !Number.isNaN(t) && x.week === weekStart(t));
      if (w) w.n += 1;
    }
    return out;
  }, [rows]);
  const max = Math.max(1, ...weeks.map((w) => w.n));

  return (
    <Page title="Applied">
      <Loaded q={q}>{() => (
        <>
          <section aria-labelledby="w-h" className="flex flex-col gap-2">
            <h2 id="w-h" className="text-lg font-semibold">Per week</h2>
            <ul className="flex flex-col gap-1">
              {weeks.map((w) => (
                <li key={w.week} className="flex items-center gap-3">
                  <span className="w-28 tabular-nums text-mut">Week of {w.week.slice(5)}</span>
                  <span aria-hidden="true" className="h-3 rounded bg-acc" style={{ width: `${(w.n / max) * 50}%`, minWidth: w.n ? 4 : 0 }} />
                  <span className="tabular-nums">{w.n}<span className="sr-only"> applications</span></span>
                </li>
              ))}
            </ul>
          </section>
          {rows.length === 0 ? <EmptyState title="Nothing applied yet">Jobs you apply to appear here with their dates.</EmptyState> : (
            <ul aria-label="Applications" className="overflow-hidden rounded-lg border border-line">
              {rows.map((j) => (
                <li key={j.job_key}>
                  <button type="button" data-row-key={j.job_key} onClick={() => drawer.open(j.job_key)}
                    className="flex min-h-11 w-full cursor-pointer flex-wrap items-center gap-x-3 border-b border-line px-3 py-2 text-left hover:bg-card">
                    <span className="w-28 tabular-nums text-mut">{dateOnly(j.applied_at) || 'date unknown'}</span>
                    <span className="min-w-0 flex-1"><span className="font-semibold">{j.company}</span> · {j.title}</span>
                    {j.outcome && <Badge>{j.outcome}</Badge>}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}</Loaded>
      <DrawerHost jobKey={drawer.jobKey} onClose={drawer.close} />
    </Page>
  );
}
