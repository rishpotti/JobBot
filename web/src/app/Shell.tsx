import { useState } from 'react';
import { NavLink, Outlet } from 'react-router-dom';
import { SignOutButton } from '../auth/AuthLayout';
import { useAuth } from '../auth/AuthProvider';
import { useApprovals, useQuestions, useRealtimeSync } from '../data/queries';
import { Button, cn, Count, Dialog } from '../ui';
import { ErrorBoundary } from './ErrorBoundary';
import { NAV } from './nav';
import { useOnline } from './useOnline';

const LINK = 'inline-flex items-center gap-1 rounded-md px-3 min-h-9 text-mut hover:text-fg';

export function Shell() {
  const { state } = useAuth();
  const online = useOnline();
  const [account, setAccount] = useState(false);
  const open = useQuestions({ openOnly: true });
  const pendingApprovals = useApprovals({ pendingOnly: true });
  useRealtimeSync();
  const email = state.status === 'ready' ? state.session?.email ?? '' : '';
  // Inbox badge = open questions + approvals waiting for a go.
  const inbox = (open.data?.length ?? 0) + (pendingApprovals.data?.length ?? 0);

  return (
    <div className="flex h-full flex-col">
      <header className="flex items-center gap-4 border-b border-line bg-bg px-4 py-2">
        <span className="text-lg font-semibold tracking-wide text-acc">JobBot</span>
        <nav aria-label="Main" className="hidden flex-1 items-center gap-1 md:flex">
          {NAV.map(({ path, label }) => (
            <NavLink key={path} to={path} end={path === '/'}
              className={({ isActive }) => cn(LINK, isActive && 'bg-card text-fg')}>
              {label}{path === '/inbox' && <Count n={inbox} label="waiting for you" />}
            </NavLink>
          ))}
        </nav>
        <span className="flex-1 md:hidden" />
        <Button variant="ghost" onClick={() => setAccount(true)} aria-label="Account">{email || 'Account'}</Button>
      </header>
      {!online && (
        <div role="status" className="border-b border-hot bg-card px-4 py-1 text-center text-hot">
          You are offline. Showing what was loaded; changes will not save until you reconnect.
        </div>
      )}
      <main className="min-h-0 flex-1 overflow-y-auto">
        <ErrorBoundary><Outlet /></ErrorBoundary>
      </main>
      <nav aria-label="Main (phone)" className="safe-bottom grid grid-cols-6 border-t border-line bg-bg md:hidden">
        {NAV.map(({ path, label, Icon }) => (
          <NavLink key={path} to={path} end={path === '/'}
            className={({ isActive }) => cn('relative flex min-h-14 flex-col items-center justify-center gap-0.5 text-[11px]', isActive ? 'text-link' : 'text-mut')}>
            <Icon />{label}
            {path === '/inbox' && inbox > 0 && <span className="absolute right-2 top-1"><Count n={inbox} label="waiting for you" /></span>}
          </NavLink>
        ))}
      </nav>
      <Dialog open={account} onOpenChange={setAccount} title="Account" description={email}>
        <div className="flex flex-col items-start gap-2">
          <SignOutButton>Sign out</SignOutButton>
          <SignOutButton scope="global">Sign out everywhere</SignOutButton>
        </div>
      </Dialog>
    </div>
  );
}
