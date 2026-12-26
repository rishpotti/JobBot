import { useMemo, useRef } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Button, Checkbox, EmptyState, Kbd, cn } from '../ui';
import { INPUT } from '../auth/AuthLayout';
import { BELOW_TOP, SECTION_CHIPS, SORTS, countBySection, parseSection, parseSort, viewJobs } from './jobsView';
import { DrawerHost, JobList, Loaded, Page, useAllJobs, useDrawerParam } from './parts';
import { useTriageKeys } from './useTriageKeys';

export function Jobs() {
  const q = useAllJobs();
  const [params, setParams] = useSearchParams();
  const drawer = useDrawerParam();
  const search = useRef<HTMLInputElement>(null);
  const section = parseSection(params.get('section'));
  const sort = parseSort(params.get('sort'));
  const text = params.get('q') ?? '';
  const archived = params.get('archived') === '1';
  const showAll = params.get('all') === '1';

  const set = (k: string, v: string | null) => setParams((p) => {
    const n = new URLSearchParams(p);
    if (v) n.set(k, v); else n.delete(k);
    return n;
  }, { replace: true });

  const all = q.data;
  const counts = useMemo(() => countBySection((all ?? []).filter((j) => archived || !j.archived)), [all, archived]);
  const view = useMemo(() => viewJobs(all ?? [], { section, q: text, sort, archived, showAll }), [all, section, text, sort, archived, showAll]);
  useTriageKeys(view.rows, () => search.current?.focus());

  return (
    <Page title="Jobs">
      <div className="flex flex-wrap items-center gap-2">
        <input ref={search} type="search" aria-label="Search jobs" placeholder="Search company, title, place ( / )"
          value={text} onChange={(e) => set('q', e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Escape') search.current?.blur(); }}
          className={cn(INPUT, 'max-w-sm flex-1')} />
        <label className="flex items-center gap-2 text-mut">Sort
          <select value={sort} onChange={(e) => set('sort', e.target.value === 'priority' ? null : e.target.value)} className={cn(INPUT, 'w-auto')}>
            {SORTS.map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
          </select>
        </label>
        <Checkbox label="Show archived" checked={archived} onChange={(e) => set('archived', e.target.checked ? '1' : null)} />
      </div>
      <div role="group" aria-label="Section" className="flex flex-wrap gap-2">
        {SECTION_CHIPS.map((c) => (
          <button key={c.id} type="button" aria-pressed={section === c.id}
            onClick={() => setParams((p) => { const n = new URLSearchParams(p); n.delete('all'); if (c.id === 'all') n.delete('section'); else n.set('section', c.id); return n; }, { replace: true })}
            className={cn('min-h-11 cursor-pointer rounded-full border px-3 md:min-h-8',
              section === c.id ? 'border-acc bg-card text-fg' : 'border-line text-mut hover:text-fg')}>
            {c.label} <span className="tabular-nums">{counts[c.id]}</span>
          </button>
        ))}
      </div>
      <Loaded q={q}>{() => view.rows.length === 0 ? (
        <EmptyState title="No jobs here">
          {text || section !== 'all' ? 'Nothing matches these filters. Clear the search or pick another section.' : 'New postings appear after the next scrape.'}
        </EmptyState>
      ) : (
        <>
          <JobList rows={view.rows} label="Jobs" onOpen={drawer.open} />
          {section === 'below' && view.total > BELOW_TOP && (
            <Button onClick={() => set('all', showAll ? null : '1')}>
              {showAll ? `Show only the top ${BELOW_TOP}` : `Showing the top ${BELOW_TOP} of ${view.total}. Show all`}
            </Button>
          )}
          <p className="hidden text-mut md:block">
            <Kbd>j</Kbd>/<Kbd>k</Kbd> move · <Kbd>Enter</Kbd> details · <Kbd>a</Kbd> applied · <Kbd>x</Kbd> not interested · <Kbd>m</Kbd> manual only ·
            <Kbd>r</Kbd> back to ready · <Kbd>z</Kbd> undo · <Kbd>o</Kbd> open posting · <Kbd>/</Kbd> search
          </p>
        </>
      )}</Loaded>
      <DrawerHost jobs={all} jobKey={drawer.jobKey} onClose={drawer.close} />
    </Page>
  );
}
