import type { JobRow, QuestionRow, RunRow, Section } from './api';

const DAY = 86_400_000;
const iso = (offsetDays: number, now: number) => new Date(now - offsetDays * DAY).toISOString().replace(/\.\d+Z$/, 'Z');

type Spec = [company: string, title: string, status: string, fit: number | null, hot: boolean, ageDays: number, extra?: Partial<JobRow>];

const SPECS: Spec[] = [
  ['Northwind Labs', 'ML Engineer, Retrieval', 'ready', 10, true, 1],
  ['Acme Robotics', 'Machine Learning Engineer', 'ready', 9, true, 2],
  ['Globex', 'Applied Scientist', 'ready', 9, false, 1],
  ['Initech', 'Backend Engineer, Data Platform', 'ready', 8, false, 3],
  ['Umbrella AI', 'Software Engineer, Evals', 'ready', 8, false, 2],
  ['Hooli', 'Research Engineer', 'ready', 7, false, 5],
  ['Stark Systems', 'Embedded Software Engineer', 'ready', 7, false, 4],
  ['Wayne Analytics', 'Data Engineer', 'ready', 6, false, 6],
  ['Soylent', 'Platform Engineer', 'manual', 9, true, 3, { apply_notes: 'manual:user' }],
  ['Cyberdyne', 'Full-Stack Engineer', 'manual', 8, false, 4, { apply_notes: 'manual:daily' }],
  ['Tyrell', 'Machine Learning Engineer', 'manual', 7, false, 7, { apply_notes: 'referral:alumni' }],
  ['Oscorp', 'Software Engineer', 'needs_human', 8, false, 2, { needs_human_reason: 'Question needs an answer: work authorization' }],
  ['Vandelay', 'Backend Engineer', 'needs_human', 7, false, 3, { needs_human_reason: 'Account needed on Workday' }],
  ['Pied Piper', 'Compression Engineer', 'needs_human', 8, false, 5, { needs_human_reason: 'CAPTCHA on submit' }],
  ['Massive Dynamic', 'Software Engineer', 'applied', 9, false, 9, { applied_at: iso(6, Date.now()), apply_notes: 'manual-apply:2026-12-20' }],
  ['Aperture', 'Systems Engineer', 'applied', 8, false, 12, { applied_at: iso(9, Date.now()) }],
  ['Black Mesa', 'Test Engineer', 'applied', 7, false, 14, { applied_at: iso(11, Date.now()), outcome: 'rejected' }],
  ['Gringotts Tech', 'Software Engineer', 'rated', 6, false, 4],
  ['Monsters Inc', 'Frontend Engineer', 'rated', 5, false, 5],
  ['Duff Brewing', 'Software Engineer', 'rated', 5, false, 8],
  ['Los Pollos', 'Data Analyst', 'new', null, false, 0],
  ['Bluth Co', 'Software Engineer', 'new', null, false, 0],
  ['Dunder Tech', 'Sales Engineer', 'skip', 4, false, 10, { fit_notes: 'user: not interested' }],
  ['Prestige Worldwide', 'Support Engineer', 'rated', 3, false, 12],
];

function sectionOf(status: string, fit: number | null, hot: boolean, topFitMin = 9): Section {
  const st = status.trim().toLowerCase();
  if ((st === 'ready' || st === 'manual') && hot) return 'hot';
  if ((st === 'ready' || st === 'manual') && fit !== null && fit >= topFitMin) return 'top_fit';
  if (st === 'ready') return 'ready';
  if (st === 'manual') return 'manual';
  if (st === 'needs_human') return 'needs';
  if (st === 'applied') return 'applied';
  if (st === 'rated' && fit !== null && fit >= 5) return 'below';
  if (st === 'new') return 'new';
  return 'other';
}
export { sectionOf };

export interface Seed { jobs: JobRow[]; descriptions: Record<number, string>; questions: QuestionRow[]; runs: RunRow[] }

export function makeSeed(now: number = Date.now()): Seed {
  const descriptions: Record<number, string> = {};
  const jobs = SPECS.map(([company, title, status, fit, hot, age, extra], i): JobRow => {
    const id = 100 + i;
    const slug = company.toLowerCase().replace(/[^a-z0-9]+/g, '-');
    descriptions[id] = `${company} is hiring a ${title}.\n\nYou will build and ship production systems with a small team. ` +
      `Requirements: Python, SQL, strong fundamentals.\n\n<b>This text is shown as plain text.</b>`;
    const row: JobRow = {
      posting_id: id, job_key: `${slug}-${id}`, company, title,
      location: i % 3 === 0 ? 'Remote (US)' : i % 3 === 1 ? 'New York, NY' : 'San Francisco, CA',
      region: i % 3 === 0 ? 'remote' : 'us', url: `https://jobs.example.com/${slug}/${id}`,
      ats: ['greenhouse', 'lever', 'ashby', 'workday'][i % 4] ?? 'greenhouse', source: 'seed',
      posted_at: iso(age, now), scraped_at: iso(Math.max(age - 1, 0), now),
      salary_min: fit ? String(120000 + fit * 5000) : '', salary_max: fit ? String(150000 + fit * 6000) : '',
      salary_currency: fit ? 'USD' : '', status, fit_score: fit, pay_score: fit ? Math.min(10, fit + 1) : null,
      priority: fit === null ? null : Math.round((fit * 10 + (hot ? 8 : 0) - age) * 10) / 10,
      fit_notes: fit ? `Strong: Python, retrieval. Gap: ${i % 2 ? 'chip design' : 'Kubernetes at scale'}.` : '',
      must_haves: 'Python; SQL', nice_to_haves: 'Rust', missing_reqs: '', tailor_decision: fit && fit >= 7 ? 'reword' : '',
      coverage: fit && fit >= 7 ? '86%' : '', resume_file: fit && fit >= 7 ? `resumes/${slug}.pdf` : '',
      cover_letter_file: '', apply_notes: '', needs_human_reason: '', confirmation: '', outcome: '', outcome_date: '',
      my_notes: '', applied_at: null, hot, archived: false, section: sectionOf(status, fit, hot), version: 1,
      updated_at: iso(0, now), ...extra,
    };
    row.section = sectionOf(row.status, row.fit_score, row.hot);
    return row;
  });
  const questions: QuestionRow[] = [
    { id: 1, job_key: jobs[11]!.job_key, company: 'Oscorp', question: 'Are you legally authorized to work in the United States?',
      field_type: 'radio', options: 'Yes|No', answer: '', asked_at: iso(1, now), answered_at: null, copied_to_bank: false },
    { id: 2, job_key: jobs[12]!.job_key, company: 'Vandelay', question: 'Describe a project you are proud of.',
      field_type: 'text', options: '', answer: '', asked_at: iso(2, now), answered_at: null, copied_to_bank: false },
    { id: 3, job_key: jobs[14]!.job_key, company: 'Massive Dynamic', question: 'Earliest start date?',
      field_type: 'text', options: '', answer: 'Two weeks after an offer.', asked_at: iso(8, now), answered_at: iso(7, now), copied_to_bank: true },
  ];
  const runs: RunRow[] = [
    { id: 5, run_at: iso(0.1, now), mode: 'ats', slot: 'morning', status: 'ok', note: '', rows_written: 31, errors: '', duration_s: 212 },
    { id: 6, run_at: iso(0.2, now), mode: 'contacts', slot: '', status: 'error', note: '', rows_written: 0, errors: 'HUNTER_API_KEY is not set', duration_s: 30 },
    { id: 4, run_at: iso(0.3, now), mode: 'rate', slot: 'morning', status: 'ok', note: 'rated 24', rows_written: 24, errors: '', duration_s: 640 },
    { id: 3, run_at: iso(1.1, now), mode: 'boards,lists', slot: 'evening', status: 'error', note: '', rows_written: 0, errors: 'source timeout: greenhouse', duration_s: 95 },
    { id: 2, run_at: iso(1.4, now), mode: 'contacts', slot: 'morning', status: 'ok', note: '', rows_written: 4, errors: '', duration_s: 180 },
    { id: 1, run_at: iso(2.1, now), mode: 'ats', slot: 'morning', status: 'ok', note: '', rows_written: 28, errors: '', duration_s: 205 },
  ];
  return { jobs, descriptions, questions, runs };
}
