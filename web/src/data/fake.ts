import { LEAN_FIELDS, toLean, type AuthApi, type ChangeInfo, type DataApi, type JobAction, type JobRow, type JobsQuery, type QuestionRow, type RunRow, type Section } from './api';
import { ApiError } from './errors';
import { makeSeed, sectionOf, type Seed } from './seed';

type Table = 'user_jobs' | 'questions' | 'runs';

// Same rules as jobbot/jobqueue.py and the SQL functions.
const APPLY_FROM = ['ready', 'manual', 'rated', 'new', 'needs_human'];
const MANUAL_FROM = ['ready', 'rated', 'new', 'needs_human'];
const READY_FROM = ['manual', 'needs_human'];
const NOT_INTERESTED = 'user: not interested';
const UNDOABLE: Record<string, string> = { applied: 'applied', skip: 'skip', manual: 'manual', ready: 'ready' };

interface Prior { status: string; apply_notes: string; fit_notes: string; needs_human_reason: string; applied_at: string | null }
interface Event { action: string; prior: Prior; afterStatus: string }

const stamp = () => new Date().toISOString().replace(/\.\d+Z$/, 'Z');
const segs = (s: string) => s.split('|').map((x) => x.trim()).filter(Boolean);
const join = (...p: string[]) => p.filter(Boolean).join(' | ');
const dropTags = (s: string, ...prefixes: string[]) => segs(s).filter((x) => !prefixes.some((p) => x.startsWith(p)));

/** One recorded backend call: what a test counts to check the egress budget (bytes = JSON size of the result). */
export interface Call { method: string; rows: number; bytes: number }

export interface FakeApiOptions { seed?: Seed; latencyMs?: number }

export class FakeApi implements DataApi {
  private jobs: JobRow[];
  private questions: QuestionRow[];
  private runs: RunRow[];
  private descriptions: Record<number, string>;
  private events = new Map<string, Event[]>();
  private listeners = new Set<(t: Table, info?: ChangeInfo) => void>();
  private latencyMs: number;
  readonly calls: Call[] = [];
  /** Test hook: make the next call to `act` / `answerQuestion` fail with this error. */
  failNext: ApiError | null = null;

  constructor(opts: FakeApiOptions = {}) {
    const seed = opts.seed ?? makeSeed();
    this.jobs = seed.jobs.map((j) => ({ ...j }));
    this.questions = seed.questions.map((q) => ({ ...q }));
    this.runs = seed.runs.map((r) => ({ ...r }));
    this.descriptions = { ...seed.descriptions };
    this.latencyMs = opts.latencyMs ?? 0;
  }

  private async tick(): Promise<void> {
    await new Promise((r) => setTimeout(r, this.latencyMs));
  }

  private emit(t: Table, info?: ChangeInfo) {
    for (const l of [...this.listeners]) l(t, info);
  }

  /** Bytes are what the real backend would send: lean list calls carry only the lean columns. */
  private rec<T>(method: string, result: T, leanRows = false): T {
    const wire = leanRows ? (result as JobRow[]).map((r) => Object.fromEntries(LEAN_FIELDS.map((k) => [k, r[k]]))) : result;
    this.calls.push({ method, rows: Array.isArray(result) ? result.length : 1, bytes: JSON.stringify(wire).length });
    return result;
  }

  /** Test hook: a change made elsewhere (the scraper, a rating run, another device), announced like Realtime does. */
  external(jobKey: string, patch: Partial<JobRow> = {}) {
    const row = this.jobs.find((j) => j.job_key === jobKey)!;
    Object.assign(row, patch);
    row.section = sectionOf(row.status, row.fit_score, row.hot);
    row.version += 1;
    this.emit('user_jobs', { postingId: row.posting_id, version: row.version });
  }

  async listJobs(opts: JobsQuery = {}): Promise<JobRow[]> {
    await this.tick();
    const fit = opts.orderBy === 'fit';
    let rows = this.jobs
      .filter((j) => (j.archived ? opts.includeArchived || opts.archivedOnly : !opts.archivedOnly)
        && (!opts.sections?.length || opts.sections.includes(j.section))
        && (!opts.search?.trim() || [j.company, j.title, j.location, j.fit_notes].some((f) => f.toLowerCase().includes((opts.search as string).trim().toLowerCase()))))
      .sort((a, b) => ((fit ? b.fit_score : b.priority) ?? -Infinity) - ((fit ? a.fit_score : a.priority) ?? -Infinity) || a.posting_id - b.posting_id);
    if (opts.limit) rows = rows.slice(0, opts.limit);
    return this.rec('listJobs', rows.map(toLean), true);
  }

  async jobsByPostingIds(ids: number[]): Promise<JobRow[]> {
    await this.tick();
    return this.rec('jobsByPostingIds', this.jobs.filter((j) => ids.includes(j.posting_id)).map(toLean), true);
  }

  async getJob(jobKey: string): Promise<JobRow | null> {
    await this.tick();
    const row = this.jobs.find((j) => j.job_key === jobKey);
    return this.rec('getJob', row ? { ...row } : null);
  }

  async countJobs(): Promise<Record<Section, number>> {
    await this.tick();
    const out = { hot: 0, top_fit: 0, ready: 0, manual: 0, needs: 0, applied: 0, below: 0, new: 0, other: 0 } as Record<Section, number>;
    for (const j of this.jobs) if (!j.archived) out[j.section] += 1;
    return this.rec('countJobs', out);
  }

  async jobDescription(postingId: number): Promise<string> {
    await this.tick();
    return this.rec('jobDescription', this.descriptions[postingId] ?? '');
  }

  async act(jobKey: string, action: JobAction): Promise<string> {
    await this.tick();
    this.consumeFailure();
    const row = this.jobs.find((j) => j.job_key === jobKey && !j.archived);
    if (!row) throw new ApiError(`job_key ${jobKey} not found`, 'P0002');
    const st = row.status.trim().toLowerCase();
    const prior: Prior = {
      status: row.status, apply_notes: row.apply_notes, fit_notes: row.fit_notes,
      needs_human_reason: row.needs_human_reason, applied_at: row.applied_at,
    };
    const stateError = (msg: string) => new ApiError(msg, '55000');
    let log = true;
    switch (action) {
      case 'applied':
        if (!APPLY_FROM.includes(st)) throw stateError(`row is '${row.status}'; only ${APPLY_FROM.join(', ')} rows can be marked`);
        row.status = 'applied';
        row.applied_at = stamp();
        row.apply_notes = join(...dropTags(row.apply_notes, 'claimed:', 'manual-apply:'), `manual-apply:${stamp().slice(0, 10)}`);
        break;
      case 'skip':
        if (st === 'applied' || st === 'applying') throw stateError(`row is '${row.status}'; cannot mark it not interested`);
        row.status = 'skip';
        if (!row.fit_notes.startsWith(NOT_INTERESTED)) row.fit_notes = row.fit_notes ? `${NOT_INTERESTED} | ${row.fit_notes}` : NOT_INTERESTED;
        break;
      case 'manual':
        if (!MANUAL_FROM.includes(st)) throw stateError(`row is '${row.status}'; only ${MANUAL_FROM.join(', ')} rows can be set manual`);
        row.status = 'manual';
        row.apply_notes = join('manual:user', ...dropTags(row.apply_notes, 'manual:', 'claimed:'));
        break;
      case 'ready':
        if (!READY_FROM.includes(st)) throw stateError(`row is '${row.status}'; only ${READY_FROM.join(', ')} rows can go back to ready`);
        if (segs(row.apply_notes).some((s) => s.startsWith('referral:'))) throw stateError("a referral company's job: ask for the referral and apply by hand");
        row.status = 'ready';
        row.needs_human_reason = '';
        row.apply_notes = join('ready:user', ...dropTags(row.apply_notes, 'manual:', 'claimed:', 'ready:'));
        break;
      case 'undo': {
        const stack = this.events.get(jobKey) ?? [];
        const last = stack[stack.length - 1];
        if (!last) throw stateError('nothing to undo');
        if (row.status !== last.afterStatus) throw stateError(`row is '${row.status}', no longer '${last.afterStatus}'; cannot undo`);
        Object.assign(row, last.prior);
        stack.pop();
        log = false;
        break;
      }
    }
    if (log) {
      const stack = this.events.get(jobKey) ?? [];
      stack.push({ action: UNDOABLE[action] ?? action, prior, afterStatus: row.status });
      this.events.set(jobKey, stack);
    }
    row.section = sectionOf(row.status, row.fit_score, row.hot);
    row.version += 1;
    row.updated_at = stamp();
    this.emit('user_jobs', { postingId: row.posting_id, version: row.version });
    return this.rec('act', row.status);
  }

  async listQuestions(opts: { openOnly?: boolean } = {}): Promise<QuestionRow[]> {
    await this.tick();
    return this.rec('listQuestions', this.questions.filter((q) => !opts.openOnly || q.answered_at === null).map((q) => ({ ...q }))
      .sort((a, b) => b.asked_at.localeCompare(a.asked_at)));
  }

  async answerQuestion(id: number, answer: string): Promise<QuestionRow> {
    await this.tick();
    this.consumeFailure();
    const text = answer.trim();
    if (!text) throw new ApiError('answer is empty', '22023');
    if (text.length > 2000) throw new ApiError('answer is longer than 2000 characters', '22023');
    const q = this.questions.find((x) => x.id === id);
    if (!q) throw new ApiError(`question ${id} not found`, 'P0002');
    if (q.answer) throw new ApiError(`question ${id} is already answered`, '55000');
    q.answer = text;
    q.answered_at = stamp();
    this.emit('questions');
    return { ...q };
  }

  async listRuns(limit = 50): Promise<RunRow[]> {
    await this.tick();
    return [...this.runs].sort((a, b) => b.run_at.localeCompare(a.run_at)).slice(0, limit).map((r) => ({ ...r }));
  }

  private resyncs = new Set<() => void>();
  /** Test hook: the live connection came back after a gap. */
  emitResync() { for (const r of this.resyncs) r(); }

  subscribe(onChange: (table: Table, info?: ChangeInfo) => void, onResync?: () => void): () => void {
    this.listeners.add(onChange);
    if (onResync) this.resyncs.add(onResync);
    return () => { this.listeners.delete(onChange); if (onResync) this.resyncs.delete(onResync); };
  }

  private consumeFailure() {
    if (this.failNext) {
      const e = this.failNext;
      this.failNext = null;
      throw e;
    }
  }
}

// ── auth ───────────────────────────────────────────────────────────────────────────────────────────────────────────
export const FAKE_PASSWORD = 'demo-password';
export const FAKE_TOTP_CODE = '123456';
export const FAKE_FACTOR_ID = 'fake-factor';
const QR = 'data:image/svg+xml;utf-8,' + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 21 21" width="168" height="168"><rect width="21" height="21" fill="#fff"/>' +
    '<path d="M1 1h7v7H1zM13 1h7v7h-7zM1 13h7v7H1zM10 10h3v3h-3zM15 14h5v2h-5zM10 16h3v4h-3z" fill="#000"/></svg>',
);

export interface FakeAuthOptions { hasTotp?: boolean; signedIn?: boolean; aal?: 'aal1' | 'aal2' }

export class FakeAuth implements AuthApi {
  private email: string | null = null;
  private aal: 'aal1' | 'aal2' = 'aal1';
  private hasTotp: boolean;
  private pendingEnroll: string | null = null;
  private listeners = new Set<() => void>();
  /** Test hook: when set, every call to `session` rejects with it. */
  sessionError: Error | null = null;

  constructor(opts: FakeAuthOptions = {}) {
    this.hasTotp = opts.hasTotp ?? true;
    if (opts.signedIn) {
      this.email = 'demo@example.com';
      this.aal = opts.aal ?? 'aal2';
    }
  }

  private notify() {
    for (const l of [...this.listeners]) l();
  }

  async session() {
    if (this.sessionError) throw this.sessionError;
    return this.email ? { email: this.email, aal: this.aal, hasTotp: this.hasTotp } : null;
  }

  async signIn(email: string, password: string): Promise<void> {
    if (!email.trim() || password !== FAKE_PASSWORD) throw new ApiError('Invalid login credentials', 'invalid_credentials');
    this.email = email.trim();
    this.aal = 'aal1';
    this.notify();
  }

  async enrollTotp() {
    if (!this.email) throw new ApiError('Not signed in', 'no_session');
    this.pendingEnroll = FAKE_FACTOR_ID;
    return { factorId: FAKE_FACTOR_ID, qrSvg: QR, secret: 'JBSWY3DPEHPK3PXP' };
  }

  async verifyTotp(factorId: string, code: string): Promise<void> {
    if (!this.email) throw new ApiError('Not signed in', 'no_session');
    const enrolling = this.pendingEnroll !== null && factorId === this.pendingEnroll;
    if (!enrolling && !this.hasTotp) throw new ApiError('No authenticator is set up for this account', 'mfa');
    if (code !== FAKE_TOTP_CODE) throw new ApiError('Invalid TOTP code entered', 'mfa_verification_failed');
    this.hasTotp = true;
    this.pendingEnroll = null;
    this.aal = 'aal2';
    this.notify();
  }

  async signOut(_scope: 'local' | 'global'): Promise<void> {
    this.email = null;
    this.aal = 'aal1';
    this.notify();
  }

  onChange(cb: () => void): () => void {
    this.listeners.add(cb);
    return () => void this.listeners.delete(cb);
  }
}
