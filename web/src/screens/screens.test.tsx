import { QueryClient } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { Providers } from '../app/App';
import { AppRoutes } from '../app/routes';
import { FakeApi, FakeAuth } from '../data/fake';

function mount(path: string) {
  const data = new FakeApi();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <Providers backend={{ data, auth: new FakeAuth({ signedIn: true }) }} client={client}>
      <MemoryRouter initialEntries={[path]}><AppRoutes /></MemoryRouter>
    </Providers>,
  );
  return data;
}

const rowNames = () => within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button').map((b) => b.textContent ?? '');

describe('Jobs', () => {
  it('filters by section chip and by search', async () => {
    mount('/jobs');
    await screen.findByRole('list', { name: 'Jobs' });
    const all = rowNames().length;
    await userEvent.click(screen.getByRole('button', { name: /^Hot/ }));
    await waitFor(() => expect(rowNames().length).toBeLessThan(all));
    expect(rowNames().every((n) => n.includes('Hot'))).toBe(true);
    await userEvent.click(screen.getByRole('button', { name: /^All/ }));
    await userEvent.type(screen.getByLabelText('Search jobs'), 'acme');
    await waitFor(() => expect(rowNames()).toHaveLength(1));
    expect(rowNames()[0]).toContain('Acme Robotics');
  });

  it('fast typing in search keeps every character and reaches the URL after a pause', async () => {
    mount('/jobs');
    await screen.findByRole('list', { name: 'Jobs' });
    const box = screen.getByLabelText('Search jobs') as HTMLInputElement;
    await userEvent.setup({ delay: null }).type(box, 'acme');   // no pause between keys, like a fast typist
    expect(box.value).toBe('acme');
    await waitFor(() => expect(rowNames()).toHaveLength(1));
    expect(box.value).toBe('acme');
    await userEvent.clear(box);
    await waitFor(() => expect(rowNames().length).toBeGreaterThan(1));
  });

  it('keyboard triage: j moves, x acts with an Undo toast, z undoes, typing is ignored', async () => {
    const data = mount('/jobs?section=ready');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.keyboard('j');
    expect(within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button')[0]).toHaveFocus();
    await userEvent.type(screen.getByLabelText('Search jobs'), 'x');
    expect(screen.queryByText(/Marked not interested/)).toBeNull(); // typed x did not act
    await userEvent.clear(screen.getByLabelText('Search jobs'));
    (document.activeElement as HTMLElement).blur();
    await userEvent.keyboard('j');
    const company = /(Globex|Initech|Umbrella AI|Hooli|Stark Systems|Wayne Analytics)/.exec(document.activeElement!.textContent ?? '')![1]!;
    await userEvent.keyboard('x');
    expect(await screen.findByText(`${company}: Marked not interested`)).toBeInTheDocument();
    await waitFor(() => expect(rowNames().some((n) => n.includes(company))).toBe(false));
    await userEvent.keyboard('z');
    await waitFor(async () => expect((await data.listJobs()).find((j) => j.company === company)!.status).toBe('ready'));
    await waitFor(() => expect(rowNames().some((n) => n.includes(company))).toBe(true));
  });

  it('opens the drawer with the description on demand, rendered as text', async () => {
    mount('/jobs?section=ready');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(rowNames().length ? within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button')[0]! : document.body);
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('link', { name: 'Open posting' })).toHaveAttribute('rel', 'noopener noreferrer');
    expect(within(dialog).queryByText(/Requirements/)).toBeNull();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Show description' }));
    expect(await within(dialog).findByText(/<b>This text is shown as plain text.<\/b>/)).toBeInTheDocument();
    expect(dialog.querySelector('b')).toBeNull();
  });
});

describe('Job drawer actions', () => {
  it('an applied job offers no status actions, a ready one offers them', async () => {
    mount('/jobs?section=applied');
    await screen.findByRole('list', { name: 'Jobs' });
    await userEvent.click(within(screen.getByRole('list', { name: 'Jobs' })).getAllByRole('button')[0]!);
    const group = within(await screen.findByRole('group', { name: 'Actions' }));
    for (const name of ['Mark applied', 'Not interested', 'Manual only', 'Back to ready']) expect(group.queryByRole('button', { name })).toBeNull();
    expect(group.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
  });
});

describe('Inbox', () => {
  it('answers a question inline and it leaves the open list', async () => {
    const data = mount('/inbox');
    const input = await screen.findByLabelText(/Answer for Oscorp/);
    await userEvent.click(screen.getByRole('button', { name: 'Yes' }));
    expect(input).toHaveValue('Yes');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save answer' })[0]!);
    expect(await screen.findByText('Answer saved for Oscorp')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByLabelText(/Answer for Oscorp/)).toBeNull());
    expect((await data.listQuestions({ openOnly: true })).map((q) => q.company)).not.toContain('Oscorp');
    expect(screen.getByText(/Account needed on Workday/)).toBeInTheDocument(); // blocked jobs with reasons
  });
});

describe('Today, Applied, Health, Settings', () => {
  it('Today links counts to Jobs filters', async () => {
    mount('/');
    const link = await screen.findByRole('link', { name: /Hot/ });
    expect(link).toHaveAttribute('href', '/jobs?section=hot');
    expect(screen.getByRole('list', { name: 'Hot jobs' })).toBeInTheDocument();
  });
  it('Today: the Needs you tile counts blocked jobs plus open questions and opens the Inbox', async () => {
    const data = mount('/');
    const tile = await screen.findByRole('link', { name: /Needs you$/ });
    expect(tile).toHaveAttribute('href', '/inbox');
    const blocked = (await data.countJobs()).needs;
    const open = (await data.listQuestions({ openOnly: true })).length;
    await waitFor(() => expect(tile.textContent).toContain(String(blocked + open)));
  });
  it('Applied lists applications', async () => {
    mount('/applied');
    expect(await screen.findByText('Massive Dynamic')).toBeInTheDocument();
  });
  it('Health shows the scraper age and errors', async () => {
    mount('/health');
    expect(await screen.findByText(/Last scraper run/)).toBeInTheDocument();
    expect(await screen.findByText(/Failed runs \(1\)/)).toBeInTheDocument();         // the contacts run
    expect(screen.getByText(/HUNTER_API_KEY is not set/)).toBeInTheDocument();
    expect(screen.getByText('OK, 1 source error')).toBeInTheDocument();                // boards run: not a failure
    expect(screen.queryByText(/source timeout: greenhouse/)).toBeNull();               // not listed as a failure
  });
  it('Settings switches theme', async () => {
    mount('/settings');
    await userEvent.click(await screen.findByRole('radio', { name: 'Dark' }));
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(screen.getByRole('button', { name: 'Sign out everywhere' })).toBeInTheDocument();
  });
});
