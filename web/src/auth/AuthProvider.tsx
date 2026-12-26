import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { AuthApi } from '../data/api';
import { useBackend } from '../data/backend';

export type SessionInfo = { email: string; aal: 'aal1' | 'aal2'; hasTotp: boolean } | null;
export type AuthState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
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

  const refresh = useCallback(async () => {
    let next: AuthState;
    try {
      next = { status: 'ready', session: await auth.session() };
    } catch (e) {
      next = { status: 'error', message: e instanceof Error ? e.message : 'Could not check your session' };
    }
    const sig = JSON.stringify(next);
    if (sig === last.current) return; // token refreshes must not re-render the app
    last.current = sig;
    if (next.status === 'ready' && !next.session) qc.clear(); // nothing from a signed-out user stays in memory
    setState(next);
  }, [auth, qc]);

  useEffect(() => {
    void refresh();
    return auth.onChange(() => void refresh());
  }, [auth, refresh]);

  const signOut = useCallback(async (scope: 'local' | 'global') => {
    await auth.signOut(scope);
    await refresh();
  }, [auth, refresh]);

  const value = useMemo(() => ({ state, auth, refresh, signOut }), [state, auth, refresh, signOut]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
