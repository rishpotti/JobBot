import { describe, expect, it, vi } from 'vitest';
import { ApiError } from './errors';
import { FAKE_FACTOR_ID, FAKE_PASSWORD, FAKE_TOTP_CODE, FakeApi, FakeAuth } from './fake';

const code = async (p: Promise<unknown>) => p.then(() => 'ok', (e: ApiError) => e.code);

describe('FakeApi jobs', () => {
  it('filters by section, hides archived, sorts by priority', async () => {
    const api = new FakeApi();
    const all = await api.listJobs();
    expect(all.length).toBeGreaterThan(20);
    const prios = all.map((j) => j.priority ?? -Infinity);
    expect(prios).toEqual([...prios].sort((a, b) => b - a));
    const hot = await api.listJobs({ sections: ['hot'] });
    expect(hot.length).toBeGreaterThan(0);
    expect(hot.every((j) => j.section === 'hot')).toBe(true);
  });

  it('applies the jobqueue transitions and errors', async () => {
    const api = new FakeApi();
    const [ready] = await api.listJobs({ sections: ['ready'] });
    expect(await api.act(ready!.job_key, 'manual')).toBe('manual');
    const m = (await api.getJob(ready!.job_key))!;
    expect(m.apply_notes).toContain('manual:user');
    expect(await api.act(ready!.job_key, 'ready')).toBe('ready');
    expect(await code(api.act('nope', 'applied'))).toBe('P0002');
    expect(await api.act(ready!.job_key, 'applied')).toBe('applied');
    expect(await code(api.act(ready!.job_key, 'skip'))).toBe('55000');
    expect(await code(api.act(ready!.job_key, 'manual'))).toBe('55000');
  });

  it('refuses back-to-ready for a referral row', async () => {
    const api = new FakeApi();
    const tyrell = (await api.listJobs({ sections: ['manual', 'hot', 'top_fit'] })).find((j) => j.company === 'Tyrell')!;
    expect(await code(api.act(tyrell.job_key, 'ready'))).toBe('55000');
  });

  it('undo restores the prior values, only while the status still matches', async () => {
    const api = new FakeApi();
    const before = (await api.getJob((await api.listJobs({ sections: ['needs'] }))[0]!.job_key))!;
    await api.act(before.job_key, 'skip');
    expect(await api.act(before.job_key, 'undo')).toBe('needs_human');
    const after = (await api.getJob(before.job_key))!;
    expect(after).toMatchObject({ status: before.status, fit_notes: before.fit_notes, section: before.section });
    expect(await code(api.act(before.job_key, 'undo'))).toBe('55000');
  });

  it('notifies subscribers and stops after unsubscribe', async () => {
    const api = new FakeApi();
    const seen = vi.fn();
    const off = api.subscribe(seen);
    const [row] = await api.listJobs({ sections: ['ready'] });
    await api.act(row!.job_key, 'skip');
    expect(seen).toHaveBeenCalledWith('user_jobs', expect.objectContaining({ postingId: row!.posting_id }));
    off();
    await api.act(row!.job_key, 'undo');
    expect(seen).toHaveBeenCalledTimes(1);
  });
});

describe('FakeApi questions and runs', () => {
  it('answers once, validates, and lists open ones', async () => {
    const api = new FakeApi();
    const open = await api.listQuestions({ openOnly: true });
    expect(open.length).toBe(2);
    expect(await code(api.answerQuestion(open[0]!.id, '  '))).toBe('22023');
    expect(await code(api.answerQuestion(999, 'x'))).toBe('P0002');
    const done = await api.answerQuestion(open[0]!.id, ' Yes ');
    expect(done.answer).toBe('Yes');
    expect(done.answered_at).not.toBeNull();
    expect(await code(api.answerQuestion(open[0]!.id, 'again'))).toBe('55000');
    expect((await api.listQuestions({ openOnly: true })).length).toBe(1);
  });

  it('a question answered before phase 1 (answer set, no answered_at) is not open', async () => {
    const api = new FakeApi();
    const before = (await api.listQuestions({ openOnly: true })).length;
    const answered = (await api.listQuestions()).find((q) => q.answer !== '')!;
    answered.answered_at = null;
    (api as unknown as { questions: typeof answered[] }).questions.push({ ...answered, id: 999 });
    expect((await api.listQuestions({ openOnly: true })).length).toBe(before);
  });

  it('lists runs newest first with a limit', async () => {
    const runs = await new FakeApi().listRuns(2);
    expect(runs).toHaveLength(2);
    expect(runs[0]!.run_at >= runs[1]!.run_at).toBe(true);
  });
});

describe('FakeAuth', () => {
  it('password then TOTP challenge reaches aal2', async () => {
    const a = new FakeAuth();
    expect(await a.session()).toBeNull();
    expect(await code(a.signIn('me@x.io', 'bad'))).toBe('invalid_credentials');
    await a.signIn('me@x.io', FAKE_PASSWORD);
    expect(await a.session()).toEqual({ email: 'me@x.io', aal: 'aal1', hasTotp: true });
    expect(await code(a.verifyTotp('', '000000'))).toBe('mfa_verification_failed');
    await a.verifyTotp('', FAKE_TOTP_CODE);
    expect((await a.session())?.aal).toBe('aal2');
    await a.signOut('global');
    expect(await a.session()).toBeNull();
  });

  it('enrolls a new factor', async () => {
    const a = new FakeAuth({ hasTotp: false });
    await a.signIn('me@x.io', FAKE_PASSWORD);
    const e = await a.enrollTotp();
    expect(e.factorId).toBe(FAKE_FACTOR_ID);
    expect(e.qrSvg.startsWith('data:image/svg+xml')).toBe(true);
    await a.verifyTotp(e.factorId, FAKE_TOTP_CODE);
    expect(await a.session()).toEqual({ email: 'me@x.io', aal: 'aal2', hasTotp: true });
  });
});
