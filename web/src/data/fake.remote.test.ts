import { describe, expect, it } from 'vitest';
import type { ApiError } from './errors';
import { FakeApi } from './fake';
import { makeSeed } from './seed';

const code = async (p: Promise<unknown>) => p.then(() => 'ok', (e: ApiError) => e.code);

describe('FakeApi: queue', () => {
  it('queues commands with the SQL validation and de-duplicates identical queued ones', async () => {
    const api = new FakeApi();
    const [a, b] = await api.listJobs({ sections: ['ready'] });
    const row = await api.queueCommand('apply', { n: 1, job_keys: [a!.job_key], dry: true });
    expect(row).toMatchObject({ kind: 'apply', status: 'queued', error: '', cancel_requested: false });
    expect((await api.queueCommand('apply', { n: 1, job_keys: [a!.job_key], dry: true })).id).toBe(row.id);
    expect((await api.listCommands())[0]!.id).toBe(row.id);
    expect(await code(api.queueCommand('apply', { n: 11 }))).toBe('22023');
    expect(await code(api.queueCommand('apply', { n: 1, job_keys: [a!.job_key, b!.job_key] }))).toBe('22023');
    expect(await code(api.queueCommand('tailor', { job_keys: [] }))).toBe('22023');
    expect(await code(api.queueCommand('tailor', { job_keys: ['nope'], force: false }))).toBe('P0002');
    expect(await code(api.queueCommand('pause', { hours: 0.1 }))).toBe('22023');
    expect(await code(api.queueCommand('pause', { hours: null }))).toBe('ok');
    expect(await code(api.queueCommand('bogus' as 'rate', {}))).toBe('22023');
  });

  it('refuses a 21st queued command', async () => {
    const api = new FakeApi();
    for (let i = 0; i < 20; i++) await api.queueCommand('pause', { hours: 1 + i });
    expect(await code(api.queueCommand('pause', { hours: 99 }))).toBe('54000');
  });

  it('cancels queued (now) and running (requested) commands, nothing else', async () => {
    const api = new FakeApi();
    const q = await api.queueCommand('rate', { fresh: true });
    expect((await api.cancelCommand(q.id)).status).toBe('cancelled');
    expect(await code(api.cancelCommand(q.id))).toBe('55000');
    const running = (await api.listCommands()).find((c) => c.status === 'running')!;
    const r = await api.cancelCommand(running.id);
    expect(r).toMatchObject({ status: 'running', cancel_requested: true });
    expect(await code(api.cancelCommand(9999))).toBe('P0002');
  });

  it('caps the list at 30, newest first, and reports the agent online only within 90 s', async () => {
    const api = new FakeApi();
    for (let i = 0; i < 35; i++) api.externalCommand((await api.queueCommand('pause', { hours: 1 + i })).id, { status: 'done' });
    const list = await api.listCommands(100);
    expect(list).toHaveLength(30);
    expect(list.map((c) => c.id)).toEqual([...list.map((c) => c.id)].sort((x, y) => y - x));
    expect((await api.agentStatus()).online).toBe(true);
    api.setAgentOnline(false);
    expect(await api.agentStatus()).toMatchObject({ online: false, host: 'LAPTOP-DEMO' });
  });
});

describe('FakeApi: approvals and documents', () => {
  it('lists pending approvals without bytes; the screenshot is separate', async () => {
    const api = new FakeApi();
    const all = await api.listApprovals();
    expect(all.map((a) => a.kind).sort()).toEqual(['question', 'submit']);
    expect(JSON.stringify(all)).not.toContain('data:image');
    const submit = all.find((a) => a.kind === 'submit')!;
    expect(submit.has_screenshot).toBe(true);
    expect(await api.approvalScreenshot(submit.id)).toMatch(/^data:image\/png;base64,/);
    expect(await api.approvalScreenshot(all.find((a) => a.kind === 'question')!.id)).toBeNull();
  });

  it('answers by kind: verdict allow-list, fix/answer need text, one answer only', async () => {
    const api = new FakeApi();
    const [submit, question] = [(await api.listApprovals()).find((a) => a.kind === 'submit')!, (await api.listApprovals()).find((a) => a.kind === 'question')!];
    expect(await code(api.answerApproval(submit.id, 'yes'))).toBe('22023');
    expect(await code(api.answerApproval(submit.id, 'fix', '  '))).toBe('22023');
    expect(await code(api.answerApproval(question.id, 'go'))).toBe('22023');
    expect(await code(api.answerApproval(question.id, 'answer', ''))).toBe('22023');
    const done = await api.answerApproval(submit.id, 'go');
    expect(done).toMatchObject({ status: 'answered', verdict: 'go' });
    expect(done.answered_at).toBeTruthy();
    expect(await code(api.answerApproval(submit.id, 'go'))).toBe('55000');
    expect((await api.listApprovals({ pendingOnly: true })).map((a) => a.id)).toEqual([question.id]);
    expect((await api.answerApproval(question.id, 'answer', ' $150,000 ')).answer).toBe('$150,000');
    expect(await code(api.answerApproval(404, 'go'))).toBe('P0002');
  });

  it('an approval past its expiry becomes expired and cannot be answered', async () => {
    const seed = makeSeed();
    seed.approvals[0]!.expires_at = new Date(Date.now() - 1000).toISOString();
    const api = new FakeApi({ seed });
    expect(await code(api.answerApproval(seed.approvals[0]!.id, 'go'))).toBe('55000');
    expect((await api.listApprovals()).find((a) => a.id === seed.approvals[0]!.id)!.status).toBe('expired');
  });

  it('lists a job\'s documents (no content) and returns base64 on demand', async () => {
    const api = new FakeApi();
    const [job] = await api.listJobs({ sections: ['hot'] });
    const key = (await api.getJob('northwind-labs-100'))?.job_key ?? job!.job_key;
    const docs = await api.listDocuments(key);
    expect(docs).toHaveLength(1);
    expect(docs[0]).not.toHaveProperty('content');
    expect(atob(await api.documentContent(docs[0]!.id)).startsWith('%PDF')).toBe(true);
    expect(await api.listDocuments('other')).toEqual([]);
  });
});
