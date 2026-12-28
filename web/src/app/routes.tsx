import { lazy as reactLazy, Suspense, type ComponentType } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import { EmptyState, Spinner } from '../ui';
import { Jobs } from '../screens/Jobs';
import { Today } from '../screens/Today';

/** After a release an open tab asks for a hashed chunk that no longer exists: reload once (a sessionStorage flag stops a loop). */
export function lazy(load: () => Promise<{ default: ComponentType<any> }>) { // eslint-disable-line @typescript-eslint/no-explicit-any
  return reactLazy(async () => {
    try {
      const m = await load();
      sessionStorage.removeItem('chunk-reload');
      return m;
    } catch (e) {
      if (sessionStorage.getItem('chunk-reload') !== '1') {
        sessionStorage.setItem('chunk-reload', '1');
        window.location.reload();
        return new Promise<never>(() => undefined);
      }
      throw e;
    }
  });
}

// Jobs and Today (the landing page) are in the entry bundle; the other screens load on first visit (the service worker
// precaches every chunk, so a repeat visit does not wait for the network).
const Applied = lazy(() => import('../screens/Applied').then((m) => ({ default: m.Applied })));
const Activity = lazy(() => import('../screens/Activity').then((m) => ({ default: m.Activity })));
const Inbox = lazy(() => import('../screens/Inbox').then((m) => ({ default: m.Inbox })));
const Settings = lazy(() => import('../screens/Settings').then((m) => ({ default: m.Settings })));

export function AppRoutes() {
  return (
    <Suspense fallback={<div className="p-6"><Spinner /></div>}>
      <Routes>
        <Route path="/" element={<Today />} />
        <Route path="/jobs" element={<Jobs />} />
        <Route path="/inbox" element={<Inbox />} />
        <Route path="/applied" element={<Applied />} />
        <Route path="/activity" element={<Activity />} />
        <Route path="/health" element={<Navigate to="/activity" replace />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="*" element={<EmptyState title="Not found">There is nothing at this address.</EmptyState>} />
      </Routes>
    </Suspense>
  );
}
