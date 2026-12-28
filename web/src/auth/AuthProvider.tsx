import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { AuthApi } from '../data/api';
import { useBackend } from '../data/backend';
import { allowPersist, wipeCache } from '../data/persist';
import { ApiError, errorMessage } from '../data/errors';
import { useToast } from '../ui/Toast';

export type SessionInfo = { email: string; aal: 'aal1' | 'aal2'; hasTotp: boolean } | null;
export type AuthState =
  | { status: 'loading' }
  | { status: 'error'; message: string; code?: string }
  | { status: 'offline'; message: string }
  | { status: 'ready'; session: SessionInfo };

interface AuthCtx { state: AuthState; auth: AuthApi; refresh: () => Promise<void>; signOut: (scope: 'local' | 'global') => Promise<void> }
const Ctx = createContext<AuthCtx | null>(null);

export function useAuth(): AuthCtx {
  const c = useContext(Ctx);
  if (!c) throw new Error('AuthProvider missing');
  return c;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const { auth } = useBackend();
  const qc = useQueryClient();
  const [state, setState] = useState<AuthState>({ status: 'loading' });
  const last = useRef('');
  const toast = useToast();

  const refresh = useCallback(async () => {
    let next: AuthState;
    try {
      next = { status: 'ready', session: await auth.session() };
    } catch (e) {
      next = e instanceof ApiError && e.code === 'network'
        ? { status: 'offline', message: 'You are offline and your sign-in has expired. Sign in again when online.' }
        : { status: 'error', message: e instanceof Error ? e.message : 'Could not check your session', code: e instanceof ApiError ? e.code : undefined };
    }
    // A session that is definitively gone (refresh token rejected or expired): nothing of it stays, in memory or on the device.
    // A transient failure (network, 5xx) keeps the cache: the refresh token still exists.
    const gone = next.status === 'error' && next.code === 'auth_expired';
    if (gone) await wipeCache(qc);
    else if (next.status === 'ready' && next.session) allowPersist();
    const sig = JSON.stringify(next);
    if (sig === last.current) return; // token refreshes must not re-render the app
    last.current = sig;
    if (next.status === 'ready' && !next.session) await wipeCache(qc); // nothing from a signed-out user stays, in memory or on the device
    setState(next);
  }, [auth, qc]);

  useEffect(() => {
    void refresh();
    return auth.onChange(() => void refresh());
  }, [auth, refresh]);

  const signOut = useCallback(async (scope: 'local' | 'global') => {
    try {
      await auth.signOut(scope);
    } catch (e) {
      if (scope === 'global') {
        // The server could not be reached: still end this device's session.
        try {
          await auth.signOut('local');
          toast.show({ tone: 'error', durationMs: 12_000,
            message: `Signed out here, but signing out everywhere may not have reached your other devices (${errorMessage(e)}). Try again when online.` });
        } catch (e2) {
          toast.show({ tone: 'error', message: `Sign out failed: ${errorMessage(e2)}` });
        }
      } else {
        toast.show({ tone: 'error', message: `Sign out failed: ${errorMessage(e)}` });
      }
    }
    await wipeCache(qc); // block the throttled persister write, empty memory, then remove the stored copy
    await refresh();
  }, [auth, qc, refresh, toast]);

  const value = useMemo(() => ({ state, auth, refresh, signOut }), [state, auth, refresh, signOut]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
