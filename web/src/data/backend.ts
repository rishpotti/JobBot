import { createContext, useContext } from 'react';
import { env } from '../env';
import type { AuthApi, DataApi } from './api';
import { FakeApi, FakeAuth } from './fake';
import { createSupabaseClient, SupabaseApi, SupabaseAuth } from './supabase';

export interface Backend { data: DataApi; auth: AuthApi }

/** Fake when VITE_FAKE_BACKEND=1 (demo, tests, Playwright), else Supabase with the publishable key. */
export function createBackend(): Backend {
  // The build flag read directly (not env.fakeBackend) so a real build folds it to false and drops the fake.
  if (import.meta.env.VITE_FAKE_BACKEND === '1') {
    // `?latency=150` makes every fake call take that long (a phone's round trip), and `window.__jobbotFake` exposes the
    // call log: how the Playwright speed test times and counts a drawer open. Both exist only in fake builds.
    const ms = Number(new URLSearchParams(window.location.search).get('latency'));
    const data = new FakeApi({ latencyMs: Number.isFinite(ms) && ms > 0 ? Math.min(ms, 2000) : 0 });
    (window as unknown as { __jobbotFake?: FakeApi }).__jobbotFake = data;
    return { data, auth: new FakeAuth() };
  }
  const sb = createSupabaseClient(env.supabaseUrl, env.publishableKey);
  return { data: new SupabaseApi(sb), auth: new SupabaseAuth(sb) };
}

export const BackendContext = createContext<Backend | null>(null);

export function useBackend(): Backend {
  const b = useContext(BackendContext);
  if (!b) throw new Error('BackendContext missing');
  return b;
}
