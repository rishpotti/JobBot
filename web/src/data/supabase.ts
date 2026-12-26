import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import type { AuthApi, DataApi, JobAction, JobRow, QuestionRow, RunRow, Section } from './api';
import { ApiError } from './errors';

const RPC: Record<Exclude<JobAction, never>, string> = {
  applied: 'mark_applied',
  skip: 'mark_not_interested',
  manual: 'mark_manual_only',
  ready: 'back_to_ready',
  undo: 'undo_last',
};
const PAGE = 1000;

/** The browser only ever gets the publishable key; row access is enforced by RLS and aal2 in the database. */
export function createSupabaseClient(url: string, publishableKey: string): SupabaseClient {
  if (!url || !publishableKey) throw new Error('Supabase URL or publishable key missing');
  return createClient(url, publishableKey, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: false },
  });
}

function fail(e: { message: string; code?: string }): never {
  throw new ApiError(e.message, e.code ?? '');
}

function toQuestion(r: Record<string, unknown>): QuestionRow {
  const { user_id: _user, ...rest } = r;
  return rest as unknown as QuestionRow;
}

export class SupabaseApi implements DataApi {
  constructor(private readonly sb: SupabaseClient) {}

  async listJobs(opts: { sections?: Section[]; includeArchived?: boolean } = {}): Promise<JobRow[]> {
    const out: JobRow[] = [];
    for (let from = 0; ; from += PAGE) {
      let q = this.sb.from('jobs_board').select('*');
      if (opts.sections?.length) q = q.in('section', opts.sections);
      if (!opts.includeArchived) q = q.eq('archived', false);
      const { data, error } = await q
        .order('priority', { ascending: false, nullsFirst: false })
        .order('posting_id')
        .range(from, from + PAGE - 1);
      if (error) fail(error);
      const rows = (data ?? []) as unknown as JobRow[];
      out.push(...rows);
      if (rows.length < PAGE) return out;
    }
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
    if (opts.openOnly) q = q.is('answered_at', null);
    const { data, error } = await q.order('asked_at', { ascending: false });
    if (error) fail(error);
    return ((data ?? []) as Record<string, unknown>[]).map(toQuestion);
  }

  async answerQuestion(id: number, answer: string): Promise<QuestionRow> {
    const { data, error } = await this.sb.rpc('answer_question', { p_id: id, p_answer: answer });
    if (error) fail(error);
    return toQuestion(data as Record<string, unknown>);
  }

  async listRuns(limit = 50): Promise<RunRow[]> {
    const { data, error } = await this.sb
      .from('runs')
      .select('id, run_at, mode, slot, status, note, rows_written, errors, duration_s')
      .order('run_at', { ascending: false })
      .limit(limit);
    if (error) fail(error);
    return (data ?? []) as unknown as RunRow[];
  }

  subscribe(onChange: (table: 'user_jobs' | 'questions' | 'runs') => void): () => void {
    let ch = this.sb.channel('jobbot-changes');
    for (const table of ['user_jobs', 'questions', 'runs'] as const) {
      ch = ch.on('postgres_changes', { event: '*', schema: 'public', table }, () => onChange(table));
    }
    ch.subscribe();
    return () => {
      void this.sb.removeChannel(ch);
    };
  }
}

export class SupabaseAuth implements AuthApi {
  constructor(private readonly sb: SupabaseClient) {}

  async session() {
    const { data, error } = await this.sb.auth.getSession();
    if (error) fail(error);
    const s = data.session;
    if (!s) return null;
    const [{ data: lvl }, { data: factors }] = await Promise.all([
      this.sb.auth.mfa.getAuthenticatorAssuranceLevel(),
      this.sb.auth.mfa.listFactors(),
    ]);
    return {
      email: s.user.email ?? '',
      aal: lvl?.currentLevel === 'aal2' ? ('aal2' as const) : ('aal1' as const),
      hasTotp: (factors?.totp ?? []).length > 0,
    };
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
    const { data } = this.sb.auth.onAuthStateChange(() => void setTimeout(cb, 0)) // never call supabase inside its own callback;
    return () => data.subscription.unsubscribe();
  }
}
