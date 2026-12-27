export type Section = 'hot' | 'top_fit' | 'ready' | 'manual' | 'needs' | 'applied' | 'below' | 'new' | 'other';
export type JobAction = 'applied' | 'skip' | 'manual' | 'ready' | 'undo';
export interface JobRow { posting_id: number; job_key: string; company: string; title: string; location: string;
  region: string; url: string; ats: string; source: string; posted_at: string; scraped_at: string;
  salary_min: string; salary_max: string; salary_currency: string; status: string; fit_score: number | null;
  pay_score: number | null; priority: number | null; fit_notes: string; must_haves: string; nice_to_haves: string;
  missing_reqs: string; tailor_decision: string; coverage: string; resume_file: string; cover_letter_file: string;
  apply_notes: string; needs_human_reason: string; confirmation: string; outcome: string; outcome_date: string;
  my_notes: string; applied_at: string | null; hot: boolean; archived: boolean; section: Section; version: number;
  updated_at: string }
export interface QuestionRow { id: number; job_key: string; company: string; question: string; field_type: string;
  options: string; answer: string; asked_at: string; answered_at: string | null; copied_to_bank: boolean }
export interface RunRow { id: number; run_at: string; mode: string; slot: string; status: 'ok' | 'error';
  note: string; rows_written: number; errors: string; duration_s: number }
/** Additive to the contract (egress): list queries are lean; the full row is fetched when the drawer opens. */
export interface JobsQuery { sections?: Section[]; includeArchived?: boolean; archivedOnly?: boolean; limit?: number;
  orderBy?: 'priority' | 'fit';
  /** Case-insensitive substring of company, title, location or fit_notes, matched on the server (lean rows back). */
  search?: string }
export const LEAN_FIELDS = ['posting_id', 'job_key', 'company', 'title', 'location', 'url', 'ats', 'status', 'section',
  'fit_score', 'priority', 'resume_file', 'hot', 'archived', 'posted_at', 'applied_at', 'outcome', 'needs_human_reason',
  'version'] as const satisfies readonly (keyof JobRow)[];
export const EMPTY_JOB: JobRow = { posting_id: 0, job_key: '', company: '', title: '', location: '', region: '', url: '',
  ats: '', source: '', posted_at: '', scraped_at: '', salary_min: '', salary_max: '', salary_currency: '', status: '',
  fit_score: null, pay_score: null, priority: null, fit_notes: '', must_haves: '', nice_to_haves: '', missing_reqs: '',
  tailor_decision: '', coverage: '', resume_file: '', cover_letter_file: '', apply_notes: '', needs_human_reason: '',
  confirmation: '', outcome: '', outcome_date: '', my_notes: '', applied_at: null, hot: false, archived: false,
  section: 'other', version: 0, updated_at: '' };
/** A row as the lean list query returns it: the other columns hold their empty values. */
export function toLean(row: JobRow): JobRow {
  const out: Record<string, unknown> = { ...EMPTY_JOB };
  for (const k of LEAN_FIELDS) out[k] = row[k];
  return out as unknown as JobRow;
}
export const SEARCH_MIN = 2;
export const SEARCH_LIMIT = 100;
export type CommandKind = 'apply' | 'tailor' | 'rate' | 'pause' | 'resume';
export type CommandStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | 'expired';
export interface CommandRow { id: number; kind: CommandKind; payload: Record<string, unknown>; status: CommandStatus;
  created_at: string; picked_at: string | null; finished_at: string | null; result: Record<string, unknown> | null;
  error: string; cancel_requested: boolean }
export interface AgentStatus { online: boolean; last_seen_at: string | null; host: string; paused: boolean;
  paused_until: string | null; running: { command_id: number; kind: string; started_at: string; job_keys: string[] }[] }
export type ApprovalKind = 'submit' | 'question' | 'confirm';
export interface ApprovalRow { id: number; command_id: number | null; job_key: string; kind: ApprovalKind; title: string;
  body: string; options: string[]; has_screenshot: boolean; status: 'pending' | 'answered' | 'expired' | 'cancelled';
  verdict: string | null; answer: string; answered_at: string | null; created_at: string; expires_at: string }
export interface DocumentRow { id: number; job_key: string; kind: 'resume' | 'cover_letter'; file_name: string;
  size: number; updated_at: string }
export type Table = 'user_jobs' | 'questions' | 'runs' | 'commands' | 'approvals';
/** Per-event info. Jobs carry the id/version (the row is fetched lean); the small tables carry the changed row itself
 *  (`row` = the new row, or the old key for a delete), so the cache is patched from the payload without a refetch. */
export type ChangeInfo = { postingId?: number; version?: number; event?: 'INSERT' | 'UPDATE' | 'DELETE'; row?: Record<string, unknown> };
export interface DataApi {
  listJobs(opts?: JobsQuery): Promise<JobRow[]>;                    // lean rows (LEAN_FIELDS)
  jobsByPostingIds(ids: number[]): Promise<JobRow[]>;               // lean rows, archived included
  getJob(jobKey: string): Promise<JobRow | null>;                   // the one full row (drawer, after an action)
  countJobs(): Promise<Record<Section, number>>;                    // active rows per section
  jobDescription(postingId: number): Promise<string>;
  act(jobKey: string, action: JobAction): Promise<string>;          // resolves to the new status
  listQuestions(opts?: { openOnly?: boolean }): Promise<QuestionRow[]>;
  answerQuestion(id: number, answer: string): Promise<QuestionRow>;
  listRuns(limit?: number): Promise<RunRow[]>;
  /** `onResync` fires when the live connection came back after a gap (events may have been missed). Returns unsubscribe. */
  subscribe(onChange: (table: Table, info?: ChangeInfo) => void, onResync?: () => void): () => void;
  // Phase 3b: the laptop agent's queue, approvals and documents.
  queueCommand(kind: CommandKind, payload: Record<string, unknown>): Promise<CommandRow>;   // rpc queue_command
  listCommands(limit?: number): Promise<CommandRow[]>;                                      // newest first, <= 30
  cancelCommand(id: number): Promise<CommandRow>;
  agentStatus(): Promise<AgentStatus>;            // online = last_seen_at within 90 s; newest agent row
  listApprovals(opts?: { pendingOnly?: boolean }): Promise<ApprovalRow[]>;   // no bytes
  getApproval(id: number): Promise<ApprovalRow | null>;                      // the one full row (with body)
  approvalScreenshot(id: number): Promise<string | null>;                    // data URL
  answerApproval(id: number, verdict: string, answer?: string): Promise<ApprovalRow>;
  listDocuments(jobKey: string): Promise<DocumentRow[]>;
  documentContent(id: number): Promise<string>;                              // base64
}
export interface AuthApi {
  session(): Promise<{ email: string; aal: 'aal1' | 'aal2'; hasTotp: boolean } | null>;
  signIn(email: string, password: string): Promise<void>;
  enrollTotp(): Promise<{ factorId: string; qrSvg: string; secret: string }>;
  verifyTotp(factorId: string, code: string): Promise<void>;      // enroll confirm or sign-in challenge
  signOut(scope: 'local' | 'global'): Promise<void>;
  onChange(cb: () => void): () => void;
}
