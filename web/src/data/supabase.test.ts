import type { SupabaseClient } from '@supabase/supabase-js';
import { describe, expect, it } from 'vitest';
import { LEAN_FIELDS } from './api';
import { ApiError } from './errors';
import { jwtAal, searchFilter, SupabaseApi, SupabaseAuth } from './supabase';

type Op = [string, unknown[]];
type Result = { data?: unknown; error?: { message: string; code?: string } | null; count?: number | null };

/** A chainable stand-in for the PostgREST builder: records every call, answers from a queue per table. */
function stub(queues: Record<string, Result[]> = {}) {
  const log: { table: string; ops: Op[] }[] = [];
  const rpcs: [string, unknown][] = [];
  const channels: { topic: string; tables: string[]; callbacks: Record<string, (p: unknown) => void>; subscribed: boolean }[] = [];
  const removed: string[] = [];
  const sb = {
    from(table: string) {
      const entry = { table, ops: [] as Op[] };
      log.push(entry);
      const b: unknown = new Proxy({}, {
        get: (_t, name: string) => {
          if (name === 'then') return (res: (v: Result) => unknown) => res(queues[table]?.shift() ?? { data: [], error: null });
          return (...args: unknown[]) => { entry.ops.push([name, args]); return b; };
        },
      });
      return b;
    },
    rpc(name: string, args: unknown) { rpcs.push([name, args]); return Promise.resolve(queues.rpc?.shift() ?? { data: 'ok', error: null }); },
    channel(topic: string) {
      const ch = { topic, tables: [] as string[], callbacks: {} as Record<string, (p: unknown) => void>, subscribed: false };
      channels.push(ch);
      const api = {
        on(_t: string, filter: { table: string }, cb: (p: unknown) => void) { ch.tables.push(filter.table); ch.callbacks[filter.table] = cb; return api; },
        subscribe() { ch.subscribed = true; return api; },
      };
      return api;
    },
    removeChannel(c: unknown) { removed.push(channels.find((x) => (c as { on?: unknown }).on !== undefined && x)?.topic ?? ''); return Promise.resolve('ok'); },
  };
  return { sb: sb as unknown as SupabaseClient, log, rpcs, channels, removed };
}
const ops = (e: { ops: Op[] }, name: string) => e.ops.filter(([n]) => n === name).map(([, a]) => a);
const rows = (from: number, n: number) => Array.from({ length: n }, (_, i) => ({ posting_id: from + i, job_key: `k${from + i}` }));

describe('SupabaseApi', () => {
  it('lists lean columns only, active rows, section filter, one request with a limit', async () => {
    const s = stub({ jobs_board: [{ data: rows(1, 3), error: null }] });
    const out = await new SupabaseApi(s.sb).listJobs({ sections: ['hot', 'needs'], limit: 300 });
    expect(out.map((r) => r.posting_id)).toEqual([1, 2, 3]);
    expect(out[0]!.fit_notes).toBe(''); // filled with the empty value, never fetched
    const e = s.log[0]!;
    expect(ops(e, 'select')[0]![0]).toBe(LEAN_FIELDS.join(','));
    expect(ops(e, 'select')[0]![0]).not.toMatch(/fit_notes|must_haves|apply_notes|my_notes/);
    expect(ops(e, 'in')).toEqual([['section', ['hot', 'needs']]]);
    expect(ops(e, 'eq')).toEqual([['archived', false]]);
    expect(ops(e, 'limit')).toEqual([[300]]);
    expect(s.log).toHaveLength(1);
  });

  it('pages by posting_id keyset and checks the total', async () => {
    const s = stub({ jobs_board: [{ data: rows(1, 1000), count: 1200, error: null }, { data: rows(1001, 200), error: null }] });
    const out = await new SupabaseApi(s.sb).listJobs({ includeArchived: true });
    expect(out).toHaveLength(1200);
    expect(s.log).toHaveLength(2);
    expect(ops(s.log[1]!, 'gt')).toEqual([['posting_id', 1000]]);
    expect(ops(s.log[0]!, 'eq')).toEqual([]); // archived included
  });

  it('lists again from the start once when the count changed between pages', async () => {
    const s = stub({ jobs_board: [{ data: rows(1, 600), count: 1500, error: null }, { data: [], error: null },
      { data: rows(1, 700), count: 700, error: null }] });
    const out = await new SupabaseApi(s.sb).listJobs();
    expect(out).toHaveLength(700);
    expect(s.log).toHaveLength(3);
  });

  it('escapes LIKE wildcards and quotes the PostgREST value', () => {
    expect(searchFilter('50%_off')).toBe(['company', 'title', 'location', 'fit_notes']
      .map((c) => `${c}.ilike."%50\\\\%\\\\_off%"`).join(','));
    expect(searchFilter('a,b(c)"d')).toContain('ilike."%a,b(c)\\"d%"');
    expect(searchFilter('  x  ')).toContain('ilike."%x%"');
  });

  it('sends the search as one or-filter', async () => {
    const s = stub({ jobs_board: [{ data: rows(1, 2), error: null }] });
    await new SupabaseApi(s.sb).listJobs({ search: 'acme', limit: 100 });
    expect(ops(s.log[0]!, 'or')).toEqual([[searchFilter('acme')]]);
  });

  it('maps every action to its RPC and surfaces the SQLSTATE', async () => {
    const s = stub({ rpc: [{ data: 'applied' }, { data: 'skip' }, { data: 'manual' }, { data: 'ready' }, { data: 'ready' }, { error: { message: 'nope', code: '55000' } }] });
    const api = new SupabaseApi(s.sb);
    for (const a of ['applied', 'skip', 'manual', 'ready', 'undo'] as const) await api.act('k', a);
    expect(s.rpcs.map(([n]) => n)).toEqual(['mark_applied', 'mark_not_interested', 'mark_manual_only', 'back_to_ready', 'undo_last']);
    expect(s.rpcs[0]![1]).toEqual({ p_job_key: 'k' });
    await expect(api.act('k', 'applied')).rejects.toEqual(expect.objectContaining({ code: '55000' }));
  });

  it('fetches one full row, rows by id and head counts', async () => {
    const s = stub({ jobs_board: [{ data: { posting_id: 5, job_key: 'k5', fit_notes: 'x' } }] });
    const api = new SupabaseApi(s.sb);
    expect((await api.getJob('k5'))!.fit_notes).toBe('x');
    expect(ops(s.log[0]!, 'select')[0]).toEqual(['*']);
    await api.jobsByPostingIds([1, 2]);
    expect(ops(s.log[1]!, 'in')).toEqual([['posting_id', [1, 2]]]);
  });

  it('counts every section with one job_counts call; missing sections are 0', async () => {
    const s = stub({ rpc: [{ data: { ready: 166, hot: 11 }, error: null }] });
    const c = await new SupabaseApi(s.sb).countJobs();
    expect(s.rpcs.map(([n]) => n)).toEqual(['job_counts']);
    expect(s.log).toHaveLength(0);                              // no per-section table requests
    expect(Object.keys(c)).toHaveLength(9);
    expect(c.ready).toBe(166);
    expect(c.hot).toBe(11);
    expect(c.needs).toBe(0);
  });

  it('uses a unique channel per subscribe, listens to the five tables (not the agent heartbeat), and removes it on unsubscribe', () => {
    const s = stub();
    const api = new SupabaseApi(s.sb);
    const seen: unknown[] = [];
    const off1 = api.subscribe((t, i) => seen.push([t, i]));
    const off2 = api.subscribe(() => {});
    expect(new Set(s.channels.map((c) => c.topic)).size).toBe(2);
    expect(s.channels[0]!.tables).toEqual(['user_jobs', 'questions', 'runs', 'commands', 'approvals']);
    expect(s.channels.every((c) => c.subscribed)).toBe(true);
    s.channels[0]!.callbacks.user_jobs!({ new: { posting_id: 7, version: 3 } });
    s.channels[0]!.callbacks.user_jobs!({ old: { posting_id: 8 } });
    s.channels[0]!.callbacks.runs!({ new: { id: 1 } });
    expect(seen).toEqual([['user_jobs', { postingId: 7, version: 3 }], ['user_jobs', { postingId: 8 }], ['runs', undefined]]);
    off1(); off2();
    expect(s.removed).toHaveLength(2);
  });

  it('small tables pass the changed row from the payload (a delete passes the old key)', () => {
    const s = stub();
    const seen: unknown[] = [];
    new SupabaseApi(s.sb).subscribe((t, i) => seen.push([t, i]));
    const cb = s.channels[0]!.callbacks;
    cb.commands!({ eventType: 'INSERT', new: { id: 3, kind: 'apply' } });
    cb.approvals!({ eventType: 'UPDATE', new: { id: 4, status: 'answered' } });
    cb.commands!({ eventType: 'DELETE', old: { id: 3 } });
    expect(seen).toEqual([
      ['commands', { event: 'INSERT', row: { id: 3, kind: 'apply' } }],
      ['approvals', { event: 'UPDATE', row: { id: 4, status: 'answered' } }],
      ['commands', { event: 'DELETE', row: { id: 3 } }],
    ]);
  });
});

describe('SupabaseApi: laptop agent', () => {
  const cmd = { id: 5, kind: 'apply', payload: { n: 1 }, status: 'queued', created_at: 't', picked_at: null, finished_at: null, result: null, error: '', cancel_requested: false };
  const approval = { id: 9, command_id: null, job_key: 'k', kind: 'submit', title: 'T', body: 'B', options: ['a'], has_screenshot: true,
    status: 'pending', verdict: null, answer: '', answered_at: null, created_at: 't', expires_at: 't2', user_id: 'secret-user' };

  it('queue_command / cancel_command / answer_approval go through the RPCs and map the row', async () => {
    const s = stub({ rpc: [{ data: cmd, error: null }, { data: { ...cmd, status: 'cancelled' }, error: null }, { data: { ...approval, status: 'answered', verdict: 'go' }, error: null }] });
    const api = new SupabaseApi(s.sb);
    expect((await api.queueCommand('apply', { n: 1, dry: true })).id).toBe(5);
    expect((await api.cancelCommand(5)).status).toBe('cancelled');
    const a = await api.answerApproval(9, 'go');
    expect(a.verdict).toBe('go');
    expect(a).not.toHaveProperty('user_id');
    expect(s.rpcs).toEqual([
      ['queue_command', { p_kind: 'apply', p_payload: { n: 1, dry: true } }],
      ['cancel_command', { p_id: 5 }],
      ['answer_approval', { p_id: 9, p_verdict: 'go', p_answer: '' }],
    ]);
  });

  it('turns a refused queue into an ApiError with the SQLSTATE', async () => {
    const s = stub({ rpc: [{ data: null, error: { message: 'too many queued', code: '54000' } }] });
    await expect(new SupabaseApi(s.sb).queueCommand('rate', {})).rejects.toMatchObject({ code: '54000' });
  });

  it('lists commands newest first, capped at 30, with explicit columns', async () => {
    const s = stub({ commands: [{ data: [cmd], error: null }] });
    const out = await new SupabaseApi(s.sb).listCommands(500);
    expect(out[0]!.id).toBe(5);
    const e = s.log[0]!;
    expect(ops(e, 'order')).toEqual([['id', { ascending: false }]]);
    expect(ops(e, 'limit')).toEqual([[30]]);
    expect(String(ops(e, 'select')[0]![0])).not.toContain('*');
  });

  it('agent status: newest row, online only within 90 s', async () => {
    const fresh = new Date(Date.now() - 20_000).toISOString();
    const old = new Date(Date.now() - 200_000).toISOString();
    const s = stub({ agents: [
      { data: { last_seen_at: fresh, host: 'H', paused: true, paused_until: null, running: [{ command_id: 2, kind: 'apply', started_at: 's', job_keys: ['k'] }] }, error: null },
      { data: { last_seen_at: old, host: 'H', paused: false, paused_until: null, running: [] }, error: null },
      { data: null, error: null },
    ] });
    const api = new SupabaseApi(s.sb);
    const a = await api.agentStatus();
    expect(a).toMatchObject({ online: true, host: 'H', paused: true });
    expect(a.running[0]!.job_keys).toEqual(['k']);
    expect(ops(s.log[0]!, 'order')).toEqual([['last_seen_at', { ascending: false }]]);
    expect((await api.agentStatus()).online).toBe(false);
    expect(await api.agentStatus()).toMatchObject({ online: false, last_seen_at: null });
  });

  it('lists approvals without bytes, pending only on request', async () => {
    const s = stub({ approvals: [{ data: [approval], error: null }, { data: [], error: null }] });
    const api = new SupabaseApi(s.sb);
    const all = await api.listApprovals();
    expect(all[0]).toMatchObject({ id: 9, options: ['a'], has_screenshot: true });
    expect(all[0]).not.toHaveProperty('user_id');
    await api.listApprovals({ pendingOnly: true });
    expect(ops(s.log[0]!, 'eq')).toEqual([]);
    expect(ops(s.log[1]!, 'eq')).toEqual([['status', 'pending']]);
    expect(String(ops(s.log[0]!, 'select')[0]![0])).not.toMatch(/\*|content|\bscreenshot\b/);
    expect(String(ops(s.log[0]!, 'select')[0]![0]).split(', ')).not.toContain('body');   // lists carry no body
  });

  it('getApproval reads one row by id with its body (null when there is none)', async () => {
    const s = stub({ approvals: [{ data: { ...approval, body: 'CHECKS ok' }, error: null }, { data: null, error: null }] });
    const api = new SupabaseApi(s.sb);
    expect(await api.getApproval(9)).toMatchObject({ id: 9, body: 'CHECKS ok' });
    expect(await api.getApproval(10)).toBeNull();
    expect(ops(s.log[0]!, 'eq')).toEqual([['id', 9]]);
    expect(ops(s.log[0]!, 'maybeSingle')).toHaveLength(1);
    expect(String(ops(s.log[0]!, 'select')[0]![0]).split(', ')).toContain('body');
    expect(String(ops(s.log[0]!, 'select')[0]![0])).not.toMatch(/\*|\bscreenshot\b/);
  });

  it('screenshot and document content come from RPCs; documents are listed without the content column', async () => {
    const s = stub({
      rpc: [{ data: 'data:image/png;base64,AAA', error: null }, { data: null, error: null }, { data: 'JVBERi0=', error: null }],
      documents: [{ data: [{ id: 1, job_key: 'k', kind: 'resume', file_name: 'r.pdf', size: 10, updated_at: 'u', content: 'NO' }], error: null }],
    });
    const api = new SupabaseApi(s.sb);
    expect(await api.approvalScreenshot(9)).toBe('data:image/png;base64,AAA');
    expect(await api.approvalScreenshot(10)).toBeNull();
    expect(await api.documentContent(1)).toBe('JVBERi0=');
    const docs = await api.listDocuments('k');
    expect(docs[0]).toEqual({ id: 1, job_key: 'k', kind: 'resume', file_name: 'r.pdf', size: 10, updated_at: 'u' });
    const sel = String(ops(s.log[0]!, 'select')[0]![0]);
    expect(sel).not.toContain('*');
    expect(sel).not.toContain('content');
    expect(s.rpcs.map(([n]) => n)).toEqual(['approval_screenshot', 'approval_screenshot', 'document_content']);
  });
});

function authStub(opts: { token?: string; factors?: { totp: { id: string }[]; all: { id: string; factor_type: string; status: string }[] } }) {
  const calls: string[] = [];
  const sb = {
    auth: {
      getSession: async () => ({ data: { session: opts.token === undefined ? null : { access_token: opts.token, user: { email: 'me@x.io' } } }, error: null }),
      signOut: async () => ({ error: null }),
      onAuthStateChange: () => ({ data: { subscription: { unsubscribe() {} } } }),
      mfa: {
        listFactors: async () => { calls.push('listFactors'); return { data: opts.factors ?? { totp: [], all: [] }, error: null }; },
        unenroll: async (a: { factorId: string }) => { calls.push(`unenroll:${a.factorId}`); return { error: null }; },
        enroll: async () => { calls.push('enroll'); return { data: { id: 'f2', totp: { qr_code: 'data:image/svg+xml;utf-8,<svg/>', secret: 'S' } }, error: null }; },
        challengeAndVerify: async (a: { factorId: string; code: string }) => { calls.push(`verify:${a.factorId}:${a.code}`); return { error: null }; },
      },
    },
  };
  return { sb: sb as unknown as SupabaseClient, calls };
}
const jwt = (aal: string) => `h.${btoa(JSON.stringify({ aal })).replace(/=/g, '')}.s`;

describe('SupabaseAuth', () => {
  it('reads aal from the token and makes no network call for a verified session', async () => {
    expect(jwtAal(jwt('aal2'))).toBe('aal2');
    expect(jwtAal('garbage')).toBe('aal1');
    const a = authStub({ token: jwt('aal2') });
    expect(await new SupabaseAuth(a.sb).session()).toEqual({ email: 'me@x.io', aal: 'aal2', hasTotp: true });
    expect(a.calls).toEqual([]);
  });

  it('looks up factors only for an unverified session; null without a session', async () => {
    const a = authStub({ token: jwt('aal1'), factors: { totp: [{ id: 'f1' }], all: [] } });
    expect(await new SupabaseAuth(a.sb).session()).toEqual({ email: 'me@x.io', aal: 'aal1', hasTotp: true });
    expect(a.calls).toEqual(['listFactors']);
    expect(await new SupabaseAuth(authStub({}).sb).session()).toBeNull();
  });

  it('verifies against the verified factor when no id is given, and refuses when there is none', async () => {
    const a = authStub({ factors: { totp: [{ id: 'f1' }], all: [] } });
    await new SupabaseAuth(a.sb).verifyTotp('', '123456');
    expect(a.calls).toContain('verify:f1:123456');
    await expect(new SupabaseAuth(authStub({}).sb).verifyTotp('', '1')).rejects.toBeInstanceOf(ApiError);
  });

  it('clears abandoned unverified factors before enrolling', async () => {
    const a = authStub({ factors: { totp: [], all: [{ id: 'old', factor_type: 'totp', status: 'unverified' }, { id: 'ok', factor_type: 'totp', status: 'verified' }] } });
    const e = await new SupabaseAuth(a.sb).enrollTotp();
    expect(a.calls).toEqual(['listFactors', 'unenroll:old', 'enroll']);
    expect(e).toEqual({ factorId: 'f2', qrSvg: 'data:image/svg+xml;utf-8,<svg/>', secret: 'S' });
  });
});
