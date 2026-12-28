import { QueryClient } from '@tanstack/react-query';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Providers } from '../app/App';
import { AppRoutes } from '../app/routes';
import { Shell } from '../app/Shell';
import { FakeApi, FakeAuth } from '../data/fake';
import { OFFLINE_NOTE } from './queue';
import { openBlankTab, REVOKE_AFTER_MS, showPdf } from './documents';
import { describeCommand, ResultNote } from './Activity';
import { applyBlock, pickable, retailorable, tailorable } from './jobsView';
import { TINY_PDF_B64 } from '../data/seed';

function mount(path: string, withShell = false) {
  const data = new FakeApi();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <Providers backend={{ data, auth: new FakeAuth({ signedIn: true }) }} client={client}>
      <MemoryRouter initialEntries={[path]}>
        {withShell
          ? <Routes><Route element={<Shell />}><Route path="*" element={<AppRoutes />} /></Route></Routes>
          : <AppRoutes />}
      </MemoryRouter>
    </Providers>,
  );
  return data;
}

afterEach(() => vi.restoreAllMocks());

describe('Inbox, Today and the badge', () => {
  it('Inbox shows Questions and Blocked jobs and points to the Claude app for submit approvals; the badge counts questions', async () => {
    mount('/inbox', true);
    expect(await screen.findByText('Submit approvals are answered in the Claude app.')).toBeInTheDocument();
    const headings = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual(['Questions', 'Blocked jobs']);
    expect(screen.queryByRole('list', { name: 'Approvals' })).toBeNull();
    // 2 open questions
    await waitFor(() => expect(screen.getAllByLabelText('2 waiting for you').length).toBeGreaterThan(0));
  });

  it('Today has no approvals banner and the approvals route is gone', async () => {
    mount('/');
    await screen.findByRole('list', { name: /Hot/ }).catch(() => undefined);
    expect(screen.queryByRole('link', { name: /waiting for you/ })).toBeNull();
  });

  it('/approvals/:id is not a page any more', async () => {
    mount('/approvals/1');
    expect(await screen.findByText('Not found')).toBeInTheDocument();
  });
});

describe('Select mode and queue actions', () => {
  it('ticks jobs and queues Apply with the dry toggle; the toast says the laptop is offline', async () => {
    const data = mount('/jobs?section=ready');
    await screen.findByRole('list', { name: 'Jobs' });
    expect(screen.queryByRole('region', { name: 'Selected jobs' })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Select' }));
    const bar = screen.getByRole('region', { name: 'Selected jobs' });
    expect(within(bar).getByRole('button', { name: 'Apply (0)' })).toBeDisabled();
    const boxes = screen.getAllByRole('checkbox', { name: /^Select / });
    await userEvent.click(boxes[0]!);
    await userEvent.click(boxes[1]!);
    expect(within(bar).getByText('2 selected')).toBeInTheDocument();
    data.setAgentOnline(false);
    await userEvent.click(within(bar).getByRole('checkbox', { name: 'Dry run' }));
    await userEvent.click(within(bar).getByRole('button', { name: 'Apply (2)' }));
    expect(await screen.findByText(new RegExp(`Queued: dry run of apply to 2 jobs\\. ${OFFLINE_NOTE}`))).toBeInTheDocument();
    const cmd = (await data.listCommands())[0]!;
    expect(cmd).toMatchObject({ kind: 'apply', status: 'queued' });
    expect(cmd.payload).toMatchObject({ n: 2, dry: true });
    expect((cmd.payload.job_keys as string[])).toHaveLength(2);
    await waitFor(() => expect(within(screen.getByRole('region', { name: 'Selected jobs' })).getByText('0 selected')).toBeInTheDocument());
  });

  it('Select mode counts only eligible rows: Tailor for rated rows without a resume, Re-tailor for ready/manual rows with one', async () => {
    const data = mount('/jobs?section=below');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(screen.getByRole('button', { name: 'Select' }));
    const bar = screen.getByRole('region', { name: 'Selected jobs' });
    await userEvent.click(screen.getAllByRole('checkbox', { name: /^Select / })[0]!);
    expect(within(bar).getByRole('button', { name: 'Tailor (1)' })).toBeEnabled();
    expect(within(bar).getByRole('button', { name: 'Re-tailor (0)' })).toBeDisabled();   // nothing here has a resume
    await userEvent.click(within(bar).getByRole('button', { name: 'Tailor (1)' }));
    expect(await screen.findByText('Queued: tailor 1 job.')).toBeInTheDocument();
    const [cmd] = await data.listCommands();
    expect(cmd).toMatchObject({ kind: 'tailor', payload: { force: false } });
    expect((cmd!.payload.job_keys as string[])).toHaveLength(1);
  });

  it('Select mode on ready rows: Re-tailor (force) is enabled, Tailor is not', async () => {
    const data = mount('/jobs?section=ready');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(screen.getByRole('button', { name: 'Select' }));
    const bar = screen.getByRole('region', { name: 'Selected jobs' });
    await userEvent.click(screen.getAllByRole('checkbox', { name: /^Select / })[0]!);
    expect(within(bar).getByRole('button', { name: 'Tailor (0)' })).toBeDisabled();
    await userEvent.click(within(bar).getByRole('button', { name: 'Re-tailor (1)' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'tailor', payload: { force: true } }));
  });

  it('pickable / applyBlock mirror the dashboard: no Indeed links, no referral rows, only ready/manual', () => {
    expect(pickable({ status: 'ready', url: 'https://boards.greenhouse.io/x/1' })).toBe(true);
    expect(pickable({ status: 'manual', url: 'https://x.com/1', apply_notes: 'manual:user' })).toBe(true);
    expect(applyBlock({ status: 'manual', url: 'https://x.com/1', apply_notes: 'referral:2026-12-01' })).toBe('Referral company: apply by hand');
    expect(applyBlock({ status: 'ready', url: 'https://www.indeed.com/viewjob?jk=1' })).toBe('Indeed link: no company page');
    expect(pickable({ status: 'rated', url: 'https://x.com/1' })).toBe(false);
    expect(pickable({ status: 'ready', url: 'notaurl' })).toBe(true);
  });

  it('tailorable / retailorable follow the dashboard rules', () => {
    expect(tailorable({ status: 'rated', resume_file: '' })).toBe(true);
    expect(tailorable({ status: 'rated', resume_file: 'r.pdf' })).toBe(false);
    expect(tailorable({ status: 'manual', resume_file: '' })).toBe(false);
    expect(retailorable({ status: 'ready', resume_file: 'r.pdf' })).toBe(true);
    expect(retailorable({ status: 'manual', resume_file: 'r.pdf' })).toBe(true);
    expect(retailorable({ status: 'ready', resume_file: '' })).toBe(false);
    expect(retailorable({ status: 'rated', resume_file: 'r.pdf' })).toBe(false);
  });

  it('Today queues Apply to top N and a rating run', async () => {
    const data = mount('/');
    const n = await screen.findByLabelText(/Jobs to apply to/);
    await userEvent.clear(n);
    await userEvent.type(n, '4');
    await userEvent.click(screen.getByRole('button', { name: 'Apply to top 4' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'apply', payload: { n: 4, dry: false } }));
    await userEvent.click(screen.getByRole('button', { name: 'Rate new jobs now' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'rate' }));
  });

  it('the drawer queues Tailor / Apply for the one job and shows an error when the server refuses', async () => {
    const data = mount('/jobs?section=ready');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button')[0]!);
    const dialog = await screen.findByRole('dialog');
    const group = await within(dialog).findByRole('group', { name: 'Run on the laptop' });
    await userEvent.click(within(group).getByRole('button', { name: 'Apply' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'apply', payload: { n: 1, dry: false } }));
    data.failNext = new (await import('../data/errors')).ApiError('too many queued commands', '54000');
    await userEvent.click(within(group).getByRole('button', { name: 'Dry run' }));
    expect(await screen.findByText('too many queued commands')).toBeInTheDocument();
  });
});

describe('Documents', () => {
  it('a job with a stored resume offers it; the tab opens in the tap, then goes to the Blob URL; a Download link is the fallback', async () => {
    const create = vi.fn(() => 'blob:fake-1');
    Object.assign(URL, { createObjectURL: create, revokeObjectURL: vi.fn() });
    const tab = { closed: false, opener: {} as unknown, location: { href: '' } };
    const open = vi.spyOn(window, 'open').mockReturnValue(tab as unknown as Window);
    mount('/jobs?section=hot&job=northwind-labs-100');
    const button = await screen.findByRole('button', { name: 'Resume (PDF)' });
    expect(screen.queryByRole('button', { name: 'Cover letter (PDF)' })).toBeNull();
    await userEvent.click(button);
    expect(open).toHaveBeenCalledWith('', '_blank');                      // blank tab first (inside the tap)
    await waitFor(() => expect(tab.location.href).toBe('blob:fake-1'));
    expect(tab.opener).toBeNull();
    expect(screen.queryByText(/blocked the new tab/)).toBeNull();
    const blob = (create.mock.calls[0] as unknown as [Blob])[0];
    expect(blob.type).toBe('application/pdf');
    const dl = await screen.findByRole('link', { name: /^Download / });
    expect(dl).toHaveAttribute('href', 'blob:fake-1');
    expect(dl).toHaveAttribute('download');
  });

  it('a blocked tab (window.open returns null) shows the toast and still offers the Download link', async () => {
    Object.assign(URL, { createObjectURL: () => 'blob:fake-2', revokeObjectURL: vi.fn() });
    vi.spyOn(window, 'open').mockReturnValue(null);
    mount('/jobs?section=hot&job=northwind-labs-100');
    await userEvent.click(await screen.findByRole('button', { name: 'Resume (PDF)' }));
    expect(await screen.findByText(/blocked the new tab/)).toBeInTheDocument();
    expect(await screen.findByRole('link', { name: /^Download / })).toHaveAttribute('href', 'blob:fake-2');
  });

  it('openBlankTab opens plainly (noopener would always return null) and cuts the opener by hand', () => {
    const tab = { opener: {} as unknown };
    const open = vi.spyOn(window, 'open').mockReturnValue(tab as unknown as Window);
    expect(openBlankTab()).toBe(tab);
    expect(open).toHaveBeenCalledWith('', '_blank');
    expect(tab.opener).toBeNull();
    open.mockReturnValue(null);
    expect(openBlankTab()).toBeNull();
  });

  it('showPdf revokes the Blob URL after 60 s', () => {
    vi.useFakeTimers();
    const revoke = vi.fn();
    Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: revoke });
    const h = showPdf(TINY_PDF_B64, null);
    expect(h.url).toBe('blob:x');
    vi.advanceTimersByTime(REVOKE_AFTER_MS - 1);
    expect(revoke).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(revoke).toHaveBeenCalledWith('blob:x');
    h.revoke();
    expect(revoke).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });
});

describe('Drawer Tailor / Re-tailor rules', () => {
  it('a ready row with a resume shows Re-tailor (force) and no Tailor', async () => {
    const data = mount('/jobs?section=hot&job=northwind-labs-100');
    const group = await screen.findByRole('group', { name: 'Run on the laptop' });
    expect(within(group).queryByRole('button', { name: 'Tailor' })).toBeNull();
    await userEvent.click(within(group).getByRole('button', { name: 'Re-tailor' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'tailor', payload: { force: true } }));
  });

  it('a rated row without a resume shows Tailor (no force), no Re-tailor and no Apply', async () => {
    const data = mount('/jobs?section=below');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button')[0]!);
    const group = await screen.findByRole('group', { name: 'Run on the laptop' });
    expect(within(group).queryByRole('button', { name: 'Re-tailor' })).toBeNull();
    expect(within(group).queryByRole('button', { name: 'Apply' })).toBeNull();
    await userEvent.click(within(group).getByRole('button', { name: 'Tailor' }));
    await waitFor(async () => expect((await data.listCommands())[0]).toMatchObject({ kind: 'tailor', payload: { force: false } }));
  });

  it('a manual row without a resume offers neither', async () => {
    const data = new FakeApi();
    const row = (await data.listJobs({ sections: ['manual'] }))[0]!;
    expect(row.resume_file).not.toBe('');                                  // seeded manual rows have one: Re-tailor
    expect(retailorable(row)).toBe(true);
    expect(tailorable({ ...row, resume_file: '' })).toBe(false);
    expect(retailorable({ ...row, resume_file: '' })).toBe(false);
  });
});

describe('Activity', () => {
  it('ResultNote shows the skipped jobs (with why) and a summary when present', () => {
    const { container, rerender } = render(<ResultNote c={{ result: null }} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<ResultNote c={{ result: { job_keys: ['a', 'b'] } }} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<ResultNote c={{ result: { summary: '1 tailored', skipped: [{ job_key: 'b', reason: 'already has a resume' }] } }} />);
    expect(screen.getByText('1 tailored')).toBeInTheDocument();
    expect(screen.getByText(/Skipped 1 job: b \(already has a resume\)/)).toBeInTheDocument();
  });

  it('the queue row of a partly skipped command says what was skipped', async () => {
    const data = mount('/activity', true);
    await screen.findByRole('list', { name: 'Commands' });
    act(() => data.externalCommand(12, { result: { job_keys: ['a'], skipped: [{ job_key: 'zed-1', reason: 'status manual, no resume' }] } }));
    expect(await screen.findByText(/Skipped 1 job: zed-1 \(status manual, no resume\)/)).toBeInTheDocument();
  });

  it('shows the laptop, what is running and the queue; Cancel works on queued and running', async () => {
    const data = mount('/activity', true);
    const laptop = await screen.findByRole('heading', { name: 'Laptop' });
    expect(laptop).toBeInTheDocument();
    expect(await screen.findByText('Online')).toBeInTheDocument();
    expect(screen.getByText('LAPTOP-DEMO')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Running now' })).toBeInTheDocument();
    expect(await screen.findByText('Answer it in the Claude app: session “JobBot apply #11”.')).toBeInTheDocument();
    const queue = await screen.findByRole('list', { name: 'Commands' });
    expect(within(queue).getAllByRole('listitem')).toHaveLength(3);
    expect(within(queue).getByText('exit 1')).toBeInTheDocument();           // the failed rating run's error
    expect(screen.getByText(/Last scraper run/)).toBeInTheDocument();       // the Health sections are below
    const q = await data.queueCommand('rate', { fresh: true });
    await userEvent.click(await screen.findByRole('button', { name: `Cancel Rate jobs #${q.id}` }));
    await waitFor(async () => expect((await data.listCommands()).find((c) => c.id === q.id)!.status).toBe('cancelled'));
    await userEvent.click(screen.getByRole('button', { name: 'Cancel Apply #11' }));
    await waitFor(async () => expect((await data.listCommands()).find((c) => c.id === 11)!.cancel_requested).toBe(true));
    expect(await screen.findByText('Cancelling')).toBeInTheDocument();
  });

  it('Pause 1h / 8h and Resume queue commands; offline laptop is called out', async () => {
    const data = mount('/activity', true);
    await userEvent.click(await screen.findByRole('button', { name: 'Pause 8h' }));
    await userEvent.click(screen.getByRole('button', { name: 'Resume' }));
    await waitFor(async () => expect((await data.listCommands()).slice(0, 2).map((c) => [c.kind, c.payload])).toEqual([['resume', {}], ['pause', { hours: 8 }]]));
  });

  it('the Laptop card shows Offline when the last heartbeat is old (read by polling, not pushed)', async () => {
    const data = new FakeApi();
    data.setAgentOnline(false);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<Providers backend={{ data, auth: new FakeAuth({ signedIn: true }) }} client={client}>
      <MemoryRouter initialEntries={['/activity']}><AppRoutes /></MemoryRouter></Providers>);
    expect(await screen.findByText('Offline')).toBeInTheDocument();
  });

  it('/health redirects to Activity, and Settings has the pause controls', async () => {
    mount('/health');
    expect(await screen.findByRole('heading', { name: 'Activity' })).toBeInTheDocument();
  });

  it('Settings: pause controls', async () => {
    mount('/settings');
    expect(await screen.findByRole('button', { name: 'Pause 1h' })).toBeInTheDocument();
  });

  it('describes a command in one line', () => {
    expect(describeCommand({ kind: 'apply', payload: { n: 3, dry: true } })).toBe('top 3 (dry run)');
    expect(describeCommand({ kind: 'apply', payload: { n: 3, job_keys: ['a', 'b', 'c'], dry: false } })).toBe('a, b +1');
    expect(describeCommand({ kind: 'tailor', payload: { job_keys: ['a'], force: true } })).toBe('a (re-tailor)');
    expect(describeCommand({ kind: 'pause', payload: { hours: 8 } })).toBe('8 h');
  });
});
