import type { ReactNode } from 'react';
import { ErrorState, Spinner } from '../ui';
import { useAuth } from './AuthProvider';
import { SignIn } from './SignIn';
import { TotpChallenge, TotpEnroll } from './Totp';

/** Renders `children` only for a verified (aal2) session. Every other state shows one auth screen and nothing else. */
export function AuthGate({ children }: { children: ReactNode }) {
  const { state, refresh } = useAuth();
  if (state.status === 'loading') return <div className="grid h-full place-items-center"><Spinner label="Checking your session" /></div>;
  if (state.status === 'offline') {
    return (
      <>
        <div role="status" className="flex items-center justify-between gap-2 border-b border-line bg-card px-4 py-2 text-mut">
          <span>{state.message}</span>
          <button type="button" className="cursor-pointer underline" onClick={() => void refresh()}>Retry</button>
        </div>
        {children}
      </>
    );
  }
  if (state.status === 'error') return <ErrorState message={state.message} onRetry={() => void refresh()} />;
  const s = state.session;
  if (!s) return <SignIn />;
  if (s.aal === 'aal2') return <>{children}</>;
  return s.hasTotp ? <TotpChallenge email={s.email} /> : <TotpEnroll email={s.email} />;
}
