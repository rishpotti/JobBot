import type { AgentStatus, ApprovalRow, CommandRow, DocumentRow, JobRow, QuestionRow, RunRow, Section } from './api';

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

/** A 1x1 PNG: the seeded "filled form" screenshot. */
export const TINY_PNG = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
/** A minimal one-page PDF, base64 (what `document_content` returns). */
export const TINY_PDF_B64 = btoa('%PDF-1.1\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n' +
  '3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF');

export interface Seed {
  jobs: JobRow[]; descriptions: Record<number, string>; questions: QuestionRow[]; runs: RunRow[];
  approvals: ApprovalRow[]; screenshots: Record<number, string>; commands: CommandRow[]; agent: AgentStatus;
  documents: DocumentRow[]; documentContents: Record<number, string>;
}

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
  const stamp = (offsetMin: number) => new Date(now + offsetMin * 60_000).toISOString().replace(/\.\d+Z$/, 'Z');
  const first = jobs[0]!;
  const second = jobs[1]!;
  const approvals: ApprovalRow[] = [
    { id: 1, command_id: 11, job_key: first.job_key, kind: 'submit', title: `${first.company}: ${first.title}`,
      body: 'CHECKS\n- resume: tailored (coverage 86%)\n- unticked agreements: none\n- questions: all answered from the profile\n\nFILLED\nName, email, phone, resume, work authorization: Yes',
      options: [], has_screenshot: true, status: 'pending', verdict: null, answer: '', answered_at: null,
      created_at: stamp(-6), expires_at: stamp(114) },
    { id: 2, command_id: 11, job_key: second.job_key, kind: 'question', title: `${second.company}: Expected salary?`,
      body: 'The form asks for your expected salary. It is not in the profile or answer bank.', options: ['Open to discuss', '$150,000'],
      has_screenshot: false, status: 'pending', verdict: null, answer: '', answered_at: null, created_at: stamp(-4), expires_at: stamp(116) },
  ];
  const commands: CommandRow[] = [
    { id: 12, kind: 'tailor', payload: { job_keys: [jobs[3]!.job_key], force: false }, status: 'done', created_at: stamp(-300),
      picked_at: stamp(-299), finished_at: stamp(-290), result: { tailored: 1 }, error: '', cancel_requested: false },
    { id: 11, kind: 'apply', payload: { n: 2, job_keys: [first.job_key, second.job_key], dry: false }, status: 'running', created_at: stamp(-10),
      picked_at: stamp(-9), finished_at: null, result: null, error: '', cancel_requested: false },
    { id: 10, kind: 'rate', payload: { fresh: false }, status: 'failed', created_at: stamp(-1500), picked_at: stamp(-1499),
      finished_at: stamp(-1498), result: null, error: 'exit 1', cancel_requested: false },
  ];
  const agent = { online: true, last_seen_at: stamp(0), host: 'LAPTOP-DEMO', paused: false, paused_until: null,
    running: [{ command_id: 11, kind: 'apply', started_at: stamp(-9), job_keys: [first.job_key, second.job_key] }] };
  const documents: DocumentRow[] = [
    { id: 1, job_key: first.job_key, kind: 'resume', file_name: `${first.company.replace(/\s+/g, '_')}_resume.pdf`, size: 61_440, updated_at: stamp(-400) },
  ];
  return { jobs, descriptions, questions, runs, approvals, screenshots: { 1: TINY_PNG }, commands, agent, documents,
    documentContents: { 1: TINY_PDF_B64 } };
}
