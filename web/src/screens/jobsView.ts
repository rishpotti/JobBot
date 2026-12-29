import type { JobAction, JobRow, JobsQuery, Section } from '../data/api';

export type SectionFilter = Section | 'all';
export type SortKey = 'priority' | 'fit' | 'posted';

export const BELOW_TOP = 50;
/** What the All view downloads: the working sections (not the below line or other), best priority first, capped. */
export const ALL_SECTIONS: Section[] = ['hot', 'top_fit', 'ready', 'manual', 'needs', 'applied', 'new'];
export const ALL_LIMIT = 300;

export const SECTION_CHIPS: { id: SectionFilter; label: string }[] = [
  { id: 'all', label: 'All' },
  { id: 'hot', label: 'Hot' },
  { id: 'top_fit', label: 'Top fit' },
  { id: 'ready', label: 'Ready' },
  { id: 'manual', label: 'Manual' },
  { id: 'needs', label: 'Needs you' },
  { id: 'applied', label: 'Applied' },
  { id: 'below', label: 'Below line' },
  { id: 'new', label: 'New' },
  { id: 'other', label: 'Other' },
];

export const SORTS: { id: SortKey; label: string }[] = [
  { id: 'priority', label: 'Priority' },
  { id: 'fit', label: 'Fit' },
  { id: 'posted', label: 'Posted' },
];

const num = (n: number | null) => (n === null ? -Infinity : n);
const time = (s: string) => { const t = Date.parse(s); return Number.isNaN(t) ? 0 : t; };

export function sortJobs(rows: JobRow[], sort: SortKey): JobRow[] {
  const cmp: Record<SortKey, (a: JobRow, b: JobRow) => number> = {
    priority: (a, b) => num(b.priority) - num(a.priority),
    fit: (a, b) => num(b.fit_score) - num(a.fit_score) || num(b.priority) - num(a.priority),
    posted: (a, b) => time(b.posted_at) - time(a.posted_at),
  };
  return [...rows].sort((a, b) => cmp[sort](a, b) || a.posting_id - b.posting_id);
}

/** Local filter over the lean columns (a one-character box); longer searches run on the server. */
export function matchesQuery(j: JobRow, q: string): boolean {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const hay = [j.company, j.title, j.location, j.ats, j.status].join(' ').toLowerCase();
  return words.every((w) => hay.includes(w));
}

export function countBySection(rows: JobRow[]): Record<SectionFilter, number> {
  const out = { all: rows.length } as Record<SectionFilter, number>;
  for (const c of SECTION_CHIPS) if (c.id !== 'all') out[c.id] = 0;
  for (const r of rows) out[r.section] += 1;
  return out;
}

/** Rows for the Jobs list. `below` is cut to the best BELOW_TOP (by fit) unless `showAll`. */
export function viewJobs(all: JobRow[], o: { section: SectionFilter; q: string; sort: SortKey; archived: boolean; showAll: boolean }):
  { rows: JobRow[]; total: number } {
  const base = all.filter((j) => (o.archived || !j.archived) && (o.section === 'all' || j.section === o.section) && matchesQuery(j, o.q));
  let rows = sortJobs(base, o.sort);
  const total = rows.length;
  if (o.section === 'below' && !o.showAll && rows.length > BELOW_TOP) {
    rows = sortJobs(sortJobs(rows, 'fit').slice(0, BELOW_TOP), o.sort);
  }
  return { rows, total };
}

/** Same transition rules as the SQL functions / jobqueue (the server stays the authority). */
const FROM: Partial<Record<JobAction, string[]>> = {
  applied: ['ready', 'manual', 'rated', 'new', 'needs_human'],
  manual: ['ready', 'rated', 'new', 'needs_human'],
  ready: ['manual', 'needs_human'],
};
// Statuses an action refuses even though FROM has no list for it (mark_not_interested in web.sql).
const NOT_FROM: Partial<Record<JobAction, string[]>> = { skip: ['applied', 'applying'] };
/** Mirrors the SQL transition guards, so the drawer offers only actions the database will accept. */
export function canAct(status: string, action: JobAction): boolean {
  const st = status.trim().toLowerCase();
  const from = FROM[action];
  return (!from || from.includes(st)) && !(NOT_FROM[action] ?? []).includes(st);
}

/** Same rules as scripts/dashboard.py: Tailor builds a resume for a rated row that has none... */
export function tailorable(j: Pick<JobRow, 'status' | 'resume_file'>): boolean {
  return j.status.trim().toLowerCase() === 'rated' && !j.resume_file.trim();
}
/** ...Re-tailor rebuilds the resume of a ready or manual row that has one. */
export function retailorable(j: Pick<JobRow, 'status' | 'resume_file'>): boolean {
  return ['ready', 'manual'].includes(j.status.trim().toLowerCase()) && !!j.resume_file.trim();
}

/** Why Apply is refused for a row, or '' when an apply session can claim it. Mirrors `pickable` in scripts/dashboard.py.
 *  Gap: the dashboard also refuses manual rows whose company is on the user's private manual_companies list; that list is not
 *  in the database, so only the `referral:` tag in apply_notes (full row, drawer only; lean rows carry none) is visible here. */
export function applyBlock(j: Pick<JobRow, 'status' | 'url'> & { apply_notes?: string }): string {
  const st = j.status.trim().toLowerCase();
  if (st === 'manual' && (j.apply_notes ?? '').includes('referral:')) return 'Referral company: apply by hand';
  let host = '';
  try { host = new URL(j.url.trim()).hostname.toLowerCase(); } catch { /* not a URL */ }
  if (host === 'indeed.com' || host.endsWith('.indeed.com')) return 'Indeed link: no company page';
  return ['ready', 'manual'].includes(st) ? '' : 'Not ready to apply';
}
export const pickable = (j: Parameters<typeof applyBlock>[0]): boolean => applyBlock(j) === '';

/** What the Jobs list downloads for a chip (no search): the chosen section (or the main sections for All), active rows
 *  unless archived, the below line cut to its best BELOW_TOP on the server unless "Show all". */
export function jobsQueryFor(section: SectionFilter, archived: boolean, showAll: boolean): JobsQuery {
  if (section === 'all') return { sections: ALL_SECTIONS, includeArchived: archived, limit: ALL_LIMIT };
  if (section === 'below') return { sections: ['below'], includeArchived: archived, ...(showAll ? {} : { limit: BELOW_TOP, orderBy: 'fit' as const }) };
  return { sections: [section], includeArchived: archived };
}

export function parseSection(v: string | null): SectionFilter {
  return SECTION_CHIPS.some((c) => c.id === v) ? (v as SectionFilter) : 'all';
}
export function parseSort(v: string | null): SortKey {
  return SORTS.some((s) => s.id === v) ? (v as SortKey) : 'priority';
}
