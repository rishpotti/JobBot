import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client';
import { useState, type ReactNode } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { AuthGate } from '../auth/AuthGate';
import { AuthProvider } from '../auth/AuthProvider';
import { BackendContext, createBackend, type Backend } from '../data/backend';
import { makePersistOptions, PERSIST_MAX_AGE_MS } from '../data/persist';
import { ThemeProvider, ToastProvider } from '../ui';
import { ErrorBoundary } from './ErrorBoundary';
import { AppRoutes } from './routes';
import { Shell } from './Shell';

/** `persisted`: the cache is kept on the device (data/persist.ts), so entries must outlive the 5-minute default. */
export function makeQueryClient(persisted = false) {
  return new QueryClient({
    defaultOptions: { queries: { staleTime: 60_000, retry: 1, refetchOnWindowFocus: true, ...(persisted ? { gcTime: PERSIST_MAX_AGE_MS } : {}) } },
  });
}

type PersistOptions = ReturnType<typeof makePersistOptions>;

/** Providers shared by the app and the tests (tests pass their own backend and client). */
export function Providers({ backend, client, persist, children }: { backend: Backend; client: QueryClient; persist?: PersistOptions; children: ReactNode }) {
  const inner = (
    <ToastProvider>
      <AuthProvider>{children}</AuthProvider>
    </ToastProvider>
  );
  return (
    <ThemeProvider>
      <BackendContext.Provider value={backend}>
        {persist
          ? <PersistQueryClientProvider client={client} persistOptions={persist}>{inner}</PersistQueryClientProvider>
          : <QueryClientProvider client={client}>{inner}</QueryClientProvider>}
      </BackendContext.Provider>
    </ThemeProvider>
  );
}

export function AppBody() {
  return (
    <ErrorBoundary>
      <AuthGate>
        <Routes>
          <Route element={<Shell />}>
            <Route path="*" element={<AppRoutes />} />
          </Route>
        </Routes>
      </AuthGate>
    </ErrorBoundary>
  );
}

export function App() {
  const backend = useState(createBackend)[0];
  const client = useState(() => makeQueryClient(true))[0];
  const persist = useState(() => makePersistOptions())[0];
  return (
    <Providers backend={backend} client={client} persist={persist}>
      <BrowserRouter><AppBody /></BrowserRouter>
    </Providers>
  );
}
