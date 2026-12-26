import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { BackendContext } from '../data/backend';
import { ToastProvider } from '../ui/Toast';
import { FAKE_PASSWORD, FAKE_TOTP_CODE, FakeApi, FakeAuth, type FakeAuthOptions } from '../data/fake';
import { AuthGate } from './AuthGate';
import { AuthProvider, useAuth } from './AuthProvider';

function mount(opts: FakeAuthOptions = {}, auth: FakeAuth = new FakeAuth(opts)) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <BackendContext.Provider value={{ data: new FakeApi(), auth }}>
      <QueryClientProvider client={client}>
        <ToastProvider><AuthProvider><AuthGate><p>SECRET APP</p></AuthGate></AuthProvider></ToastProvider>
      </QueryClientProvider>
    </BackendContext.Provider>,
  );
  return auth;
}

describe('AuthGate', () => {
  it('shows only the sign-in form when signed out, and rejects a bad password', async () => {
    mount();
    await screen.findByRole('heading', { name: /sign in/i });
    expect(screen.queryByText('SECRET APP')).toBeNull();
    await userEvent.type(screen.getByLabelText('Email'), 'me@x.io');
    await userEvent.type(screen.getByLabelText('Password'), 'wrong');
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid login credentials');
    expect(screen.queryByText('SECRET APP')).toBeNull();
  });

  it('password, then TOTP challenge, then the app (never before aal2)', async () => {
    mount();
    await userEvent.type(await screen.findByLabelText('Email'), 'me@x.io');
    await userEvent.type(screen.getByLabelText('Password'), FAKE_PASSWORD);
    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    await screen.findByRole('heading', { name: /two-step check/i });
    expect(screen.queryByText('SECRET APP')).toBeNull();
    await userEvent.type(screen.getByLabelText('6-digit code'), '000000');
    await userEvent.click(screen.getByRole('button', { name: 'Verify' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/invalid/i);
    await userEvent.type(screen.getByLabelText('6-digit code'), FAKE_TOTP_CODE);
    await userEvent.click(screen.getByRole('button', { name: 'Verify' }));
    expect(await screen.findByText('SECRET APP')).toBeInTheDocument();
  });

  it('enrolls TOTP with a QR code when none exists', async () => {
    mount({ hasTotp: false, signedIn: true, aal: 'aal1' });
    await screen.findByRole('heading', { name: /set up two-step/i });
    expect(await screen.findByAltText(/QR code/i)).toHaveAttribute('src', expect.stringMatching(/^data:image\/svg\+xml/));
    expect(screen.queryByText('SECRET APP')).toBeNull();
    await userEvent.type(screen.getByLabelText('6-digit code'), FAKE_TOTP_CODE);
    await userEvent.click(screen.getByRole('button', { name: /confirm/i }));
    expect(await screen.findByText('SECRET APP')).toBeInTheDocument();
  });

  it('lets a verified session through and returns to sign-in after sign out', async () => {
    const auth = mount({ signedIn: true });
    expect(await screen.findByText('SECRET APP')).toBeInTheDocument();
    await auth.signOut('local');
    await waitFor(() => expect(screen.queryByText('SECRET APP')).toBeNull());
    await screen.findByRole('heading', { name: /sign in/i });
  });

  it('shows an error with retry when the session check fails', async () => {
    const auth = new FakeAuth({ signedIn: true });
    auth.sessionError = new Error('network down');
    const client = new QueryClient();
    render(
      <BackendContext.Provider value={{ data: new FakeApi(), auth }}>
        <QueryClientProvider client={client}><ToastProvider><AuthProvider><AuthGate><p>SECRET APP</p></AuthGate></AuthProvider></ToastProvider></QueryClientProvider>
      </BackendContext.Provider>,
    );
    expect(await screen.findByRole('alert')).toHaveTextContent('network down');
    expect(screen.queryByText('SECRET APP')).toBeNull();
    auth.sessionError = null;
    await userEvent.click(screen.getByRole('button', { name: /try again/i }));
    expect(await screen.findByText('SECRET APP')).toBeInTheDocument();
  });
});

class FlakyAuth extends FakeAuth {
  async signOut(scope: 'local' | 'global'): Promise<void> {
    if (scope === 'global') throw new Error('network down');
    return super.signOut(scope);
  }
}

function SignOutEverywhere() {
  const { signOut } = useAuth();
  return <button onClick={() => void signOut('global')}>everywhere</button>;
}

describe('sign out failures', () => {
  it('a failed global sign-out still ends this session and says other devices may not be signed out', async () => {
    const auth = new FlakyAuth({ signedIn: true });
    const client = new QueryClient();
    render(
      <BackendContext.Provider value={{ data: new FakeApi(), auth }}>
        <QueryClientProvider client={client}>
          <ToastProvider><AuthProvider><AuthGate><SignOutEverywhere /></AuthGate></AuthProvider></ToastProvider>
        </QueryClientProvider>
      </BackendContext.Provider>,
    );
    await userEvent.click(await screen.findByText('everywhere'));
    expect(await screen.findByText(/may not have reached your other devices/)).toBeInTheDocument();
    await screen.findByRole('heading', { name: /sign in/i });
    expect(await auth.session()).toBeNull();
  });
});
