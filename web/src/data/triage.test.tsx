import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it } from 'vitest';
import { ToastProvider } from '../ui/Toast';
import { BackendContext } from './backend';
import { FakeApi, FakeAuth } from './fake';
import { resetUndoState, useTriage } from './triage';

function Harness({ jobKey }: { jobKey: string }) {
  const { run, canUndo } = useTriage();
  return <><output aria-label="undoable">{[jobKey, 'other-job'].filter(canUndo).join(',')}</output><button onClick={() => void run(jobKey, 'skip', 'Acme')}>skip</button><button onClick={() => void run(jobKey, 'applied')}>apply</button></>;
}

describe('useTriage', () => {
  beforeEach(() => resetUndoState());
  it('toasts with Undo that restores the row, and toasts the error when refused', async () => {
    const data = new FakeApi();
    const key = (await data.listJobs({ sections: ['ready'] }))[0]!.job_key;
    render(
      <BackendContext.Provider value={{ data, auth: new FakeAuth() }}>
        <QueryClientProvider client={new QueryClient()}><ToastProvider><Harness jobKey={key} /></ToastProvider></QueryClientProvider>
      </BackendContext.Provider>,
    );
    await userEvent.click(screen.getByText('skip'));
    expect(await screen.findByText('Acme: Marked not interested')).toBeInTheDocument();
    expect(screen.getByLabelText('undoable')).toHaveTextContent(key); // only the job acted on, not any other
    expect(screen.getByLabelText('undoable')).not.toHaveTextContent('other-job');
    await userEvent.click(screen.getByText('apply')); // skip -> applied is not allowed
    expect(await screen.findByRole('alert')).toHaveTextContent(/only ready, manual/);
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(async () => expect((await data.listJobs()).find((j) => j.job_key === key)!.status).toBe('ready'));
  });
});
