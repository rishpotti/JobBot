import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import { EMPTY_JOB, LEAN_FIELDS, type AgentStatus, type AuthApi, type ChangeInfo, type CommandKind, type CommandRow,
  type DataApi, type DocumentRow, type JobDetail, type JobAction, type JobRow, type JobsQuery, type QuestionRow, type RunRow, type Section, type Table } from './api';
import type { FunctionName, JobsBoardRow, QuestionsRow, RunsRow } from './db-types';
import { ApiError } from './errors';
import { AGENT_FIELDS, COMMAND_FIELDS, COMMANDS_LIMIT, DOCUMENT_FIELDS, toAgent, toCommand, toDocument } from './remote';

// Typed against the generated db-types.ts: a renamed or dropped column or function fails `tsc`.
const RPC: Record<JobAction, FunctionName> = {
  applied: 'mark_applied',
  skip: 'mark_not_interested',
  manual: 'mark_manual_only',
  ready: 'back_to_ready',
  undo: 'undo_last',
};
const LEAN = LEAN_FIELDS satisfies readonly (keyof JobsBoardRow)[];
const LEAN_SELECT = LEAN.join(',');
const RUN_FIELDS = ['id', 'run_at', 'mode', 'slot', 'status', 'note', 'rows_written', 'errors', 'duration_s'] as const satisfies readonly (keyof RunsRow)[];
const SECTIONS: Section[] = ['hot', 'top_fit', 'ready', 'manual', 'needs', 'applied', 'below', 'new', 'other'];
const PAGE = 1000;
const ID_CHUNK = 200;

/** The browser only ever gets the publishable key; row access is enforced by RLS and aal2 in the database. */
export function createSupabaseClient(url: string, publishableKey: string): SupabaseClient {
  if (!url || !publishableKey) throw new Error('Supabase URL or publishable key missing');
  sharedClient = createClient(url, publishableKey, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: false },
  });
  return sharedClient;
}

let sharedClient: SupabaseClient | undefined;
/** The app's one client (set by createSupabaseClient), for modules outside the DataApi (web push). */
export function getSupabaseClient(): SupabaseClient {
  if (!sharedClient) throw new Error('The app is not connected yet');
  return sharedClient;
}

/** `%`, `_` and backslash are LIKE wildcards/escape: make them literal. */
export const likeEscape = (s: string) => s.replace(/[\\%_]/g, (c) => `\\${c}`);
/** PostgREST `or=` value: each pattern is double-quoted so `,` `(` `)` stay literal; inside the quotes backslash and a double quote are escaped. */
export function searchFilter(term: string): string {
  const pat = `"%${likeEscape(term.trim()).replace(/[\\"]/g, (c) => `\\${c}`)}%"`;
  return ['company', 'title', 'location', 'fit_notes'].map((c) => `${c}.ilike.${pat}`).join(',');
}

function fail(e: { message: string; code?: string }): never {
  throw new ApiError(e.message, e.code ?? '');
}

const DETAIL_BATCH = 25;
const DETAIL_FN = 'job_detail' satisfies FunctionName;
const DETAILS_FN = 'job_details' satisfies FunctionName;
function toDetail(r: Record<string, unknown>): JobDetail {
  return { row: lean(r.row), documents: ((r.documents ?? []) as Record<string, unknown>[]).map(toDocument),
    description: typeof r.description === 'string' ? r.description : null };
}

const lean = (r: unknown): JobRow => ({ ...EMPTY_JOB, ...(r as Partial<JobRow>) });

function toQuestion(r: QuestionsRow): QuestionRow {
  const { user_id: _user, ...rest } = r;
  return rest;
}

let channelSeq = 0;

export class SupabaseApi implements DataApi {
  constructor(private readonly sb: SupabaseClient) {}

  /** Lean columns, active rows unless asked. With `limit`: one request, best first. Without: keyset pages by
   *  posting_id (stable while rows change), checked against an exact count so a short page cannot pass as the end. */
  async listJobs(opts: JobsQuery = {}): Promise<JobRow[]> {
    const base = (count: boolean) => {
      let q = this.sb.from('jobs_board').select(LEAN_SELECT, count ? { count: 'exact' } : undefined);
      if (opts.sections?.length) q = q.in('section', opts.sections);
      if (opts.search?.trim()) q = q.or(searchFilter(opts.search));
      if (opts.archivedOnly) q = q.eq('archived', true);
      else if (!opts.includeArchived) q = q.eq('archived', false);
      return q;
    };
    if (opts.limit) {
      const order = opts.orderBy === 'fit' ? 'fit_score' : 'priority';
      const { data, error } = await base(false).order(order, { ascending: false, nullsFirst: false }).order('posting_id').limit(opts.limit);
      if (error) fail(error);
      return ((data ?? []) as unknown[]).map(lean);
    }
    // Rows can be added or leave the filter between pages; keyset paging never skips or repeats, so a count mismatch
    // means a concurrent change: list once more from the start and accept that second result.
    let out: JobRow[] = [];
    for (let attempt = 0; attempt < 2; attempt++) {
      out = [];
      let total: number | null = null;
      for (let after = 0; ; ) {
        const { data, error, count } = await base(total === null).gt('posting_id', after).order('posting_id').limit(PAGE);
        if (error) fail(error);
        const rows = ((data ?? []) as unknown[]).map(lean);
        if (total === null) total = count ?? null;
        out.push(...rows);
        const last = rows[rows.length - 1];
        if (!last) break;
        after = last.posting_id;
        if (total !== null && out.length >= total) break;
        if (total === null && rows.length < PAGE) break;
      }
      if (total === null || out.length === total) break;
    }
    return out;
  }

  async jobsByPostingIds(ids: number[]): Promise<JobRow[]> {
    const out: JobRow[] = [];
    for (let i = 0; i < ids.length; i += ID_CHUNK) {
      const { data, error } = await this.sb.from('jobs_board').select(LEAN_SELECT).in('posting_id', ids.slice(i, i + ID_CHUNK));
      if (error) fail(error);
      out.push(...((data ?? []) as unknown[]).map(lean));
    }
    return out;
  }

  async getJob(jobKey: string): Promise<JobRow | null> {
    const { data, error } = await this.sb.from('jobs_board').select('*').eq('job_key', jobKey)
      .order('archived').limit(1).maybeSingle();
    if (error) fail(error);
    return data ? lean(data) : null;
  }

  async getJobDetail(jobKey: string): Promise<JobDetail | null> {
    const { data, error } = await this.sb.rpc(DETAIL_FN, { p_job_key: jobKey });
    if (error) fail(error);
    return data ? toDetail(data as Record<string, unknown>) : null;
  }

  async getJobDetails(jobKeys: string[]): Promise<JobDetail[]> {
    if (!jobKeys.length) return [];
    const { data, error } = await this.sb.rpc(DETAILS_FN, { p_job_keys: jobKeys.slice(0, DETAIL_BATCH) });
    if (error) fail(error);
    return ((data ?? []) as Record<string, unknown>[]).map(toDetail);
  }

  async countJobs(): Promise<Record<Section, number>> {
    // One call for every section (job_counts, RLS as for the list); sections it leaves out have no rows.
    const { data, error } = await this.sb.rpc('job_counts');
    if (error) fail(error);
    const got = (data ?? {}) as Partial<Record<Section, number>>;
    return Object.fromEntries(SECTIONS.map((s) => [s, Number(got[s] ?? 0)])) as Record<Section, number>;
  }

  async jobDescription(postingId: number): Promise<string> {
    const { data, error } = await this.sb.from('postings').select('description').eq('id', postingId).maybeSingle();
    if (error) fail(error);
    return (data as { description?: string } | null)?.description ?? '';
  }

  async act(jobKey: string, action: JobAction): Promise<string> {
    const { data, error } = await this.sb.rpc(RPC[action], { p_job_key: jobKey });
    if (error) fail(error);
    return String(data);
  }

  async listQuestions(opts: { openOnly?: boolean } = {}): Promise<QuestionRow[]> {
    let q = this.sb.from('questions').select('*');
    // Open = no answer yet, as in the dashboard and jobbot (answered_at is empty on rows answered before phase 1).
    if (opts.openOnly) q = q.eq('answer', '');
    const { data, error } = await q.order('asked_at', { ascending: false });
    if (error) fail(error);
    return ((data ?? []) as QuestionsRow[]).map(toQuestion);
  }

  async answerQuestion(id: number, answer: string): Promise<QuestionRow> {
    const { data, error } = await this.sb.rpc('answer_question', { p_id: id, p_answer: answer });
    if (error) fail(error);
    return toQuestion(data as QuestionsRow);
  }

  async listRuns(limit = 50): Promise<RunRow[]> {
    const { data, error } = await this.sb.from('runs').select(RUN_FIELDS.join(', '))
      .order('run_at', { ascending: false }).limit(limit);
    if (error) fail(error);
    return (data ?? []) as unknown as RunRow[];
  }

  async queueCommand(kind: CommandKind, payload: Record<string, unknown>): Promise<CommandRow> {
    const { data, error } = await this.sb.rpc('queue_command', { p_kind: kind, p_payload: payload });
    if (error) fail(error);
    return toCommand(data as Record<string, unknown>);
  }

  async listCommands(limit = COMMANDS_LIMIT): Promise<CommandRow[]> {
    const { data, error } = await this.sb.from('commands').select(COMMAND_FIELDS.join(', '))
      .order('id', { ascending: false }).limit(Math.min(limit, COMMANDS_LIMIT));
    if (error) fail(error);
    return ((data ?? []) as unknown as Record<string, unknown>[]).map(toCommand);
  }

  async cancelCommand(id: number): Promise<CommandRow> {
    const { data, error } = await this.sb.rpc('cancel_command', { p_id: id });
    if (error) fail(error);
    return toCommand(data as Record<string, unknown>);
  }

  /** The newest heartbeat row; online when it is under 90 s old. */
  async agentStatus(): Promise<AgentStatus> {
    const { data, error } = await this.sb.from('agents').select(AGENT_FIELDS.join(', '))
      .order('last_seen_at', { ascending: false }).limit(1).maybeSingle();
    if (error) fail(error);
    return toAgent(data as Record<string, unknown> | null);
  }

  /** Never `select('*')`: `content` is a bytea column, fetched only through `document_content`. */
  async listDocuments(jobKey: string): Promise<DocumentRow[]> {
    const { data, error } = await this.sb.from('documents').select(DOCUMENT_FIELDS.join(', ')).eq('job_key', jobKey).order('kind');
    if (error) fail(error);
    return ((data ?? []) as unknown as Record<string, unknown>[]).map(toDocument);
  }

  async documentContent(id: number): Promise<string> {
    const { data, error } = await this.sb.rpc('document_content', { p_id: id });
    if (error) fail(error);
    return typeof data === 'string' ? data : '';
  }

  /** One channel per call (unique topic) so a remount never meets a half-closed channel; the returned function
   *  removes it (supabase-js resolves that asynchronously, which is why the topic must not be reused). */
  subscribe(onChange: (table: Table, info?: ChangeInfo) => void, onResync?: () => void): () => void {
    let ch = this.sb.channel(`jobbot-changes-${++channelSeq}`);
    for (const table of ['user_jobs', 'questions', 'runs', 'commands'] as const) {
      ch = ch.on('postgres_changes', { event: '*', schema: 'public', table }, (payload) => {
        const p = payload as { new?: Record<string, unknown>; old?: Record<string, unknown>; eventType?: ChangeInfo['event'] };
        if (table === 'commands') {
          // Small rows: the payload is the new row (a delete carries only the old key). No bytea ever travels here.
          const row = p.eventType === 'DELETE' ? p.old : p.new;
          onChange(table, row ? { event: p.eventType, row } : undefined);
          return;
        }
        const rec = (p.new?.posting_id !== undefined ? p.new : p.old) ?? {};
        const id = Number(rec.posting_id);
        const v = Number(rec.version);
        onChange(table, table === 'user_jobs' && Number.isFinite(id)
          ? { postingId: id, ...(Number.isFinite(v) && p.new ? { version: v } : {}) } : undefined);
      });
    }
    let down = false;
    ch.subscribe((status) => {
      if (status === 'SUBSCRIBED') {
        if (down) onResync?.();
        down = false;
      } else if (status === 'CHANNEL_ERROR' || status === 'TIMED_OUT' || status === 'CLOSED') down = true;
    });
    return () => { void this.sb.removeChannel(ch); };
  }
}

/** `aal` claim of the access token, read locally (no network). */
export function jwtAal(token: string | undefined): 'aal1' | 'aal2' {
  try {
    const part = token?.split('.')[1] ?? '';
    const json = atob(part.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(part.length / 4) * 4, '='));
    return (JSON.parse(json) as { aal?: string }).aal === 'aal2' ? 'aal2' : 'aal1';
  } catch {
    return 'aal1';
  }
}

export class SupabaseAuth implements AuthApi {
  constructor(private readonly sb: SupabaseClient) {}

  /** Local reads only for a verified session (aal2 implies a TOTP factor), so the installed app opens offline. */
  async session() {
    const { data, error } = await this.sb.auth.getSession();
    if (error) {
      // A failed token refresh offline is not a sign-out: tell the app so it can show the offline shell.
      if (error.name === 'AuthRetryableFetchError') throw new ApiError(error.message, 'network');
      // The refresh token is gone or rejected (4xx): the session is definitively over. A 5xx, a timeout (408) or a rate
      // limit (429) is transient and keeps the cache.
      if (error.name === 'AuthSessionMissingError' || (typeof error.status === 'number' && error.status >= 400 && error.status < 500
          && error.status !== 408 && error.status !== 429)) {
        throw new ApiError(error.message, 'auth_expired');
      }
      fail(error);
    }
    const s = data.session;
    if (!s) return null;
    const aal = jwtAal(s.access_token);
    if (aal === 'aal2') return { email: s.user.email ?? '', aal, hasTotp: true };
    const { data: factors } = await this.sb.auth.mfa.listFactors();
    return { email: s.user.email ?? '', aal, hasTotp: (factors?.totp ?? []).length > 0 };
  }

  async signIn(email: string, password: string): Promise<void> {
    const { error } = await this.sb.auth.signInWithPassword({ email, password });
    if (error) fail(error);
  }

  async enrollTotp() {
    // An abandoned enrollment leaves an unverified factor that blocks the next one; clear those first.
    const { data: list } = await this.sb.auth.mfa.listFactors();
    for (const f of list?.all ?? []) {
      if (f.factor_type === 'totp' && f.status === 'unverified') await this.sb.auth.mfa.unenroll({ factorId: f.id });
    }
    const { data, error } = await this.sb.auth.mfa.enroll({ factorType: 'totp', friendlyName: 'JobBot web' });
    if (error) fail(error);
    return { factorId: data.id, qrSvg: data.totp.qr_code, secret: data.totp.secret };
  }

  /** `factorId` '' means the user's verified TOTP factor (the sign-in challenge; the UI does not know the id). */
  async verifyTotp(factorId: string, code: string): Promise<void> {
    let id = factorId;
    if (!id) {
      const { data } = await this.sb.auth.mfa.listFactors();
      id = data?.totp[0]?.id ?? '';
      if (!id) throw new ApiError('No authenticator is set up for this account', 'mfa');
    }
    const { error } = await this.sb.auth.mfa.challengeAndVerify({ factorId: id, code });
    if (error) fail(error);
  }

  async signOut(scope: 'local' | 'global'): Promise<void> {
    const { error } = await this.sb.auth.signOut({ scope });
    if (error) fail(error);
  }

  onChange(cb: () => void): () => void {
    const { data } = this.sb.auth.onAuthStateChange(() => void setTimeout(cb, 0)); // never call supabase inside its own callback
    return () => data.subscription.unsubscribe();
  }
}
