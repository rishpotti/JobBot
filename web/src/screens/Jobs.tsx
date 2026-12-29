import { useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { SEARCH_LIMIT, SEARCH_MIN, type JobsQuery } from '../data/api';
import { useJobCounts, useJobs, usePrefetchLists, usePrefetchTop } from '../data/queries';
import { Button, Checkbox, EmptyState, Kbd, cn } from '../ui';
import { INPUT } from '../auth/AuthLayout';
import { ALL_LIMIT, ALL_SECTIONS, BELOW_TOP, SECTION_CHIPS, SORTS, jobsQueryFor, parseSection, parseSort, viewJobs } from './jobsView';
import { DrawerHost, JobList, Loaded, Page, useDrawerParam, type Selection } from './parts';
import { SelectBar } from './SelectBar';
import { useTriageKeys } from './useTriageKeys';

export function Jobs() {
  const [params, setParams] = useSearchParams();
  const drawer = useDrawerParam();
  const search = useRef<HTMLInputElement>(null);
  const section = parseSection(params.get('section'));
  const sort = parseSort(params.get('sort'));
  // The box keeps its own text and copies it to ?q= after a pause: bound straight to the URL, whose updates land as
  // a transition, React reset the box between fast keystrokes and dropped characters.
  const [text, setText] = useState(() => params.get('q') ?? '');
  const archived = params.get('archived') === '1';
  const showAll = params.get('all') === '1';
  // Select mode: tick jobs, then queue tailoring or an apply session for them on the laptop.
  const [selecting, setSelecting] = useState(false);
  const [picked, setPicked] = useState<ReadonlySet<string>>(() => new Set());
  const selection: Selection = {
    keys: picked,
    toggle: (k) => setPicked((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n; }),
  };

  const set = (k: string, v: string | null) => setParams((p) => {
    const n = new URLSearchParams(p);
    if (v) n.set(k, v); else n.delete(k);
    return n;
  }, { replace: true });

  // Only what the list shows is downloaded: the chosen section (or the main sections for All), lean columns, active
  // rows unless "Show archived"; the below line is cut to its best BELOW_TOP on the server unless "Show all".
  // Two or more characters (after a short pause) search the whole database on the server; one character filters locally.
  const [debounced, setDebounced] = useState(text.trim());
  useEffect(() => {
    const t = setTimeout(() => {
      setDebounced(text.trim());
      setParams((p) => {
        if ((p.get('q') ?? '') === text) return p;
        const n = new URLSearchParams(p);
        if (text) n.set('q', text); else n.delete('q');
        return n;
      }, { replace: true });
    }, 300);
    return () => clearTimeout(t);
  }, [text, setParams]);
  const serverSearch = debounced.length >= SEARCH_MIN ? debounced : '';
  const query: JobsQuery = serverSearch
    ? { sections: section === 'all' ? undefined : [section], includeArchived: archived, limit: SEARCH_LIMIT, search: serverSearch }
    : jobsQueryFor(section, archived, showAll);
  const q = useJobs(query);
  // The other chips' lists load in the background once this one is in, so switching sections paints at once.
  const chipQueries = useMemo(() => SECTION_CHIPS.map((c) => jobsQueryFor(c.id, archived, false)), [archived]);
  usePrefetchLists(chipQueries, q.isSuccess);
  const counts = useJobCounts().data;
  const all = q.data;
  const view = useMemo(() => viewJobs(all ?? [], { section, q: serverSearch || text.trim().length >= SEARCH_MIN ? '' : text, sort, archived, showAll: showAll || !!serverSearch }), [all, section, text, serverSearch, sort, archived, showAll]);
  const total = section === 'below' ? counts?.below ?? view.total : section === 'all' ? ALL_SECTIONS.reduce((n, s) => n + (counts?.[s] ?? 0), 0) : view.total;
  usePrefetchTop(serverSearch || text ? [] : view.rows);
  useTriageKeys(view.rows, () => search.current?.focus());

  return (
    <Page title="Jobs">
      <div className="flex flex-wrap items-center gap-2">
        <input ref={search} type="search" aria-label="Search jobs" placeholder="Search company, title, place, notes ( / )"
          value={text} onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Escape') search.current?.blur(); }}
          className={cn(INPUT, 'max-w-sm flex-1')} />
        <label className="flex items-center gap-2 text-mut">Sort
          <select value={sort} onChange={(e) => set('sort', e.target.value === 'priority' ? null : e.target.value)} className={cn(INPUT, 'w-auto')}>
            {SORTS.map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
          </select>
        </label>
        <Checkbox label="Show archived" checked={archived} onChange={(e) => set('archived', e.target.checked ? '1' : null)} />
        <Button onClick={() => { setSelecting((s) => !s); setPicked(new Set()); }}>
          {selecting ? 'Done selecting' : 'Select'}
        </Button>
      </div>
      <div role="group" aria-label="Section" className="flex flex-wrap gap-2">
        {SECTION_CHIPS.map((c) => (
          <button key={c.id} type="button" aria-pressed={section === c.id}
            onClick={() => setParams((p) => { const n = new URLSearchParams(p); n.delete('all'); if (c.id === 'all') n.delete('section'); else n.set('section', c.id); return n; }, { replace: true })}
            className={cn('min-h-11 cursor-pointer rounded-full border px-3 md:min-h-8',
              section === c.id ? 'border-acc bg-card text-fg' : 'border-line text-mut hover:text-fg')}>
            {c.label} <span className="tabular-nums">{c.id === 'all' ? ALL_SECTIONS.reduce((n, s) => n + (counts?.[s] ?? 0), 0) : counts?.[c.id] ?? '–'}</span>
          </button>
        ))}
      </div>
      <Loaded q={q}>{() => view.rows.length === 0 ? (
        <EmptyState title="No jobs here">
          {text || section !== 'all' ? 'Nothing matches these filters. Clear the search or pick another section.' : 'New postings appear after the next scrape.'}
        </EmptyState>
      ) : (
        <>
          {!serverSearch && section === 'all' && total > ALL_LIMIT && (
            <p className="text-mut">Showing the top {ALL_LIMIT} by priority of {total}. Pick a section to see the rest.</p>
          )}
          {serverSearch && view.rows.length >= SEARCH_LIMIT && (
            <p className="text-mut">Showing the first {SEARCH_LIMIT} matches by priority. Type more to narrow it.</p>
          )}
          <JobList rows={view.rows} label="Jobs" onOpen={drawer.open} selection={selecting ? selection : undefined} />
          {!serverSearch && section === 'below' && total > BELOW_TOP && (
            <Button onClick={() => set('all', showAll ? null : '1')}>
              {showAll ? `Show only the top ${BELOW_TOP}` : `Showing the top ${BELOW_TOP} of ${total}. Show all`}
            </Button>
          )}
          <p className="hidden text-mut md:block">
            <Kbd>j</Kbd>/<Kbd>k</Kbd> move · <Kbd>Enter</Kbd> details · <Kbd>a</Kbd> applied · <Kbd>x</Kbd> not interested · <Kbd>m</Kbd> manual only ·
            <Kbd>r</Kbd> back to ready · <Kbd>z</Kbd> undo · <Kbd>o</Kbd> open posting · <Kbd>/</Kbd> search
          </p>
        </>
      )}</Loaded>
      {selecting && <SelectBar rows={(all ?? []).filter((r) => picked.has(r.job_key))} keys={[...picked]} onClear={() => setPicked(new Set())} />}
      <DrawerHost jobKey={drawer.jobKey} onClose={drawer.close} />
    </Page>
  );
}
