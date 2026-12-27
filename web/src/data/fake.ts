import { LEAN_FIELDS, toLean, type AgentStatus, type ApprovalRow, type AuthApi, type ChangeInfo, type CommandKind, type CommandRow, type DataApi,
  type DocumentRow, type JobAction, type JobRow, type JobsQuery, type QuestionRow, type RunRow, type Section, type Table } from './api';
import { ApiError } from './errors';
import { makeSeed, sectionOf, type Seed } from './seed';

import { COMMANDS_LIMIT, isOnline } from './remote';

const JOB_KEY_RE = /^[A-Za-z0-9:._\-/%?=~+]{1,300}$/;
const MAX_QUEUED = 20;
const VERDICTS: Record<ApprovalRow['kind'], string[]> = { submit: ['go', 'fix', 'skip'], question: ['answer', 'skip'], confirm: ['yes', 'no'] };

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
  private approvals: ApprovalRow[];
  private screenshots: Record<number, string>;
  private commands: CommandRow[];
  private agent: AgentStatus;
  private documents: DocumentRow[];
  private documentContents: Record<number, string>;
  private heartbeat: ReturnType<typeof setInterval> | undefined;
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
    this.approvals = seed.approvals.map((a) => ({ ...a, options: [...a.options] }));
    this.screenshots = { ...seed.screenshots };
    this.commands = seed.commands.map((c) => ({ ...c, payload: { ...c.payload } }));
    this.agent = { ...seed.agent, running: seed.agent.running.map((r) => ({ ...r })) };
    this.documents = seed.documents.map((d) => ({ ...d }));
    this.documentContents = { ...seed.documentContents };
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
    return this.rec('listQuestions', this.questions.filter((q) => !opts.openOnly || q.answer.trim() === '').map((q) => ({ ...q }))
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

  // ── laptop agent: queue, approvals, documents (same rules as the SQL functions) ─────────────────────────────────

  /** Test hook: the laptop goes offline / comes back (the heartbeat stops / resumes). */
  setAgentOnline(online: boolean) {
    this.agent = { ...this.agent, online, last_seen_at: new Date(Date.now() - (online ? 0 : 10 * 60_000)).toISOString() };
  }

  /** Test hook: a command changes state elsewhere (the agent starts, finishes or fails it). */
  externalCommand(id: number, patch: Partial<CommandRow>) {
    const c = this.commands.find((x) => x.id === id)!;
    Object.assign(c, patch);
    this.emit('commands', { event: 'UPDATE', row: { ...c } });
  }

  /** Test hook: the applier asks something (a new approval row). */
  externalApproval(a: Partial<ApprovalRow> & { job_key: string; kind: ApprovalRow['kind']; title: string }): ApprovalRow {
    const now = Date.now();
    const row: ApprovalRow = { id: Math.max(0, ...this.approvals.map((x) => x.id)) + 1, command_id: null, body: '', options: [],
      has_screenshot: false, status: 'pending', verdict: null, answer: '', answered_at: null,
      created_at: new Date(now).toISOString(), expires_at: new Date(now + 2 * 3_600_000).toISOString(), ...a };
    this.approvals.push(row);
    this.emit('approvals', { event: 'INSERT', row: { ...row } });
    return { ...row };
  }

  async queueCommand(kind: CommandKind, payload: Record<string, unknown>): Promise<CommandRow> {
    await this.tick();
    this.consumeFailure();
    const bad = (m: string) => new ApiError(m, '22023');
    if (!['apply', 'tailor', 'rate', 'pause', 'resume'].includes(kind)) throw bad(`unknown command kind ${kind}`);
    const keys = (payload.job_keys ?? []) as unknown[];
    if (!Array.isArray(keys)) throw bad('job_keys must be a list');
    if (kind === 'apply') {
      const n = Number(payload.n);
      if (!Number.isInteger(n) || n < 1 || n > 10) throw bad('n must be 1 to 10');
      if (keys.length > 10) throw bad('at most 10 job_keys');
      if (n < keys.length) throw bad('n must be at least the number of job_keys');
    } else if (kind === 'tailor') {
      if (keys.length < 1 || keys.length > 25) throw bad('job_keys must hold 1 to 25 keys');
    } else if (kind === 'pause') {
      const h = payload.hours;
      if (h !== null && h !== undefined && !(typeof h === 'number' && h >= 0.5 && h <= 168)) throw bad('hours must be 0.5 to 168 or null');
    }
    for (const k of keys) {
      if (typeof k !== 'string' || !JOB_KEY_RE.test(k)) throw bad('invalid job_key');
      if (!this.jobs.some((j) => j.job_key === k && !j.archived)) throw new ApiError(`job_key ${k} not found`, 'P0002');
    }
    const dupe = this.commands.find((c) => c.status === 'queued' && c.kind === kind && JSON.stringify(c.payload) === JSON.stringify(payload));
    if (dupe) return { ...dupe };
    if (this.commands.filter((c) => c.status === 'queued').length >= MAX_QUEUED) throw new ApiError('too many queued commands', '54000');
    const row: CommandRow = { id: Math.max(0, ...this.commands.map((c) => c.id)) + 1, kind, payload: { ...payload }, status: 'queued',
      created_at: new Date().toISOString(), picked_at: null, finished_at: null, result: null, error: '', cancel_requested: false };
    this.commands.push(row);
    this.emit('commands', { event: 'INSERT', row: { ...row } });
    return this.rec('queueCommand', { ...row });
  }

  async listCommands(limit = COMMANDS_LIMIT): Promise<CommandRow[]> {
    await this.tick();
    return this.rec('listCommands', [...this.commands].sort((a, b) => b.id - a.id).slice(0, Math.min(limit, COMMANDS_LIMIT)).map((c) => ({ ...c })));
  }

  async cancelCommand(id: number): Promise<CommandRow> {
    await this.tick();
    this.consumeFailure();
    const c = this.commands.find((x) => x.id === id);
    if (!c) throw new ApiError(`command ${id} not found`, 'P0002');
    if (c.status === 'queued') { c.status = 'cancelled'; c.finished_at = new Date().toISOString(); }
    else if (c.status === 'running') c.cancel_requested = true;
    else throw new ApiError(`command is ${c.status}; only queued or running commands can be cancelled`, '55000');
    this.emit('commands', { event: 'UPDATE', row: { ...c } });
    return this.rec('cancelCommand', { ...c });
  }

  async agentStatus(): Promise<AgentStatus> {
    await this.tick();
    const online = isOnline(this.agent.last_seen_at);
    return this.rec('agentStatus', { ...this.agent, online, running: this.agent.running.map((r) => ({ ...r })) });
  }

  async listApprovals(opts: { pendingOnly?: boolean } = {}): Promise<ApprovalRow[]> {
    await this.tick();
    this.expireDue();
    return this.rec('listApprovals', this.approvals.filter((a) => !opts.pendingOnly || a.status === 'pending')
      .sort((a, b) => b.id - a.id).slice(0, COMMANDS_LIMIT).map((a) => ({ ...a, body: '', options: [...a.options] })));
  }

  async getApproval(id: number): Promise<ApprovalRow | null> {
    await this.tick();
    this.expireDue();
    const a = this.approvals.find((x) => x.id === id);
    return this.rec('getApproval', a ? { ...a, options: [...a.options] } : null);
  }

  async approvalScreenshot(id: number): Promise<string | null> {
    await this.tick();
    if (!this.approvals.some((a) => a.id === id)) return null;
    return this.rec('approvalScreenshot', this.screenshots[id] ?? null);
  }

  async answerApproval(id: number, verdict: string, answer = ''): Promise<ApprovalRow> {
    await this.tick();
    this.consumeFailure();
    const a = this.approvals.find((x) => x.id === id);
    if (!a) throw new ApiError(`approval ${id} not found`, 'P0002');
    this.expireDue();
    if (a.status !== 'pending') throw new ApiError(`approval is ${a.status}`, '55000');
    if (!VERDICTS[a.kind].includes(verdict)) throw new ApiError(`verdict ${verdict} is not allowed for a ${a.kind} approval`, '22023');
    const text = answer.trim();
    if ((verdict === 'fix' || verdict === 'answer') && !text) throw new ApiError('answer is empty', '22023');
    if (text.length > 2000) throw new ApiError('answer is longer than 2000 characters', '22023');
    Object.assign(a, { status: 'answered', verdict, answer: text, answered_at: new Date().toISOString() });
    this.emit('approvals', { event: 'UPDATE', row: { ...a } });
    return this.rec('answerApproval', { ...a, options: [...a.options] });
  }

  /** Past `expires_at` a pending approval becomes expired (the SQL function does this when it is asked). */
  private expireDue() {
    for (const a of this.approvals) {
      if (a.status === 'pending' && Date.parse(a.expires_at) <= Date.now()) {
        a.status = 'expired';
        this.emit('approvals', { event: 'UPDATE', row: { ...a } });
      }
    }
  }

  async listDocuments(jobKey: string): Promise<DocumentRow[]> {
    await this.tick();
    return this.rec('listDocuments', this.documents.filter((d) => d.job_key === jobKey).map((d) => ({ ...d })));
  }

  async documentContent(id: number): Promise<string> {
    await this.tick();
    if (!this.documents.some((d) => d.id === id)) throw new ApiError(`document ${id} not found`, 'P0002');
    return this.rec('documentContent', this.documentContents[id] ?? '');
  }

  private resyncs = new Set<() => void>();
  /** Test hook: the live connection came back after a gap. */
  emitResync() { for (const r of this.resyncs) r(); }

  subscribe(onChange: (table: Table, info?: ChangeInfo) => void, onResync?: () => void): () => void {
    this.listeners.add(onChange);
    if (onResync) this.resyncs.add(onResync);
    // The laptop's heartbeat (every 30 s) while someone is listening and the agent is up, so a long demo stays online.
    if (!this.heartbeat) {
      this.heartbeat = setInterval(() => {
        if (!this.agent.online) return;
        this.agent = { ...this.agent, last_seen_at: new Date().toISOString() };
      }, 30_000);
      (this.heartbeat as { unref?: () => void }).unref?.();
    }
    return () => {
      this.listeners.delete(onChange);
      if (onResync) this.resyncs.delete(onResync);
      if (this.listeners.size === 0) { clearInterval(this.heartbeat); this.heartbeat = undefined; }
    };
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
