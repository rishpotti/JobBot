import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useState, type ReactNode } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { AuthGate } from '../auth/AuthGate';
import { AuthProvider } from '../auth/AuthProvider';
import { BackendContext, createBackend, type Backend } from '../data/backend';
import { ThemeProvider, ToastProvider } from '../ui';
import { ErrorBoundary } from './ErrorBoundary';
import { AppRoutes } from './routes';
import { Shell } from './Shell';

export function makeQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { staleTime: 60_000, retry: 1, refetchOnWindowFocus: true } },
  });
}

/** Providers shared by the app and the tests (tests pass their own backend and client). */
export function Providers({ backend, client, children }: { backend: Backend; client: QueryClient; children: ReactNode }) {
  return (
    <ThemeProvider>
      <BackendContext.Provider value={backend}>
        <QueryClientProvider client={client}>
          <ToastProvider>
            <AuthProvider>{children}</AuthProvider>
          </ToastProvider>
        </QueryClientProvider>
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
  const client = useState(makeQueryClient)[0];
  return (
    <Providers backend={backend} client={client}>
      <BrowserRouter><AppBody /></BrowserRouter>
    </Providers>
  );
}
