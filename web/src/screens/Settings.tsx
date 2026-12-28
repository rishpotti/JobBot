import { SignOutButton } from '../auth/AuthLayout';
import { useAuth } from '../auth/AuthProvider';
import { Card, useTheme, type ThemeChoice } from '../ui';
import { PauseControls } from './PauseControls';
import { PushControl } from './PushControl';
import { Page } from './parts';

const THEMES: { id: ThemeChoice; label: string }[] = [
  { id: 'system', label: 'Follow system' },
  { id: 'light', label: 'Light' },
  { id: 'dark', label: 'Dark' },
];

export function Settings() {
  const { theme, setTheme } = useTheme();
  const { state } = useAuth();
  const session = state.status === 'ready' ? state.session : null;
  return (
    <Page title="Settings">
      <Card>
        <fieldset className="flex flex-col gap-1">
          <legend className="mb-1 font-semibold">Theme</legend>
          {THEMES.map((t) => (
            <label key={t.id} className="flex min-h-11 cursor-pointer items-center gap-2 md:min-h-8">
              <input type="radio" name="theme" className="size-4 accent-[var(--acc-solid)]" checked={theme === t.id} onChange={() => setTheme(t.id)} />
              {t.label}
            </label>
          ))}
        </fieldset>
      </Card>
      <Card className="flex flex-col gap-1">
        <h2 className="font-semibold">Laptop: scheduled runs</h2>
        <PauseControls />
      </Card>
      <Card className="flex flex-col gap-1">
        <h2 className="font-semibold">Notifications on this device</h2>
        <PushControl />
      </Card>
      <Card className="flex flex-col gap-1">
        <h2 className="font-semibold">Account</h2>
        <p>Signed in as {session?.email ?? 'unknown'}</p>
        <p>Two-step check (authenticator app): {session?.hasTotp ? 'on' : 'off'}{session ? `, this session is ${session.aal === 'aal2' ? 'verified' : 'not verified'}` : ''}</p>
        <div><SignOutButton scope="global">Sign out everywhere</SignOutButton></div>
      </Card>
    </Page>
  );
}
