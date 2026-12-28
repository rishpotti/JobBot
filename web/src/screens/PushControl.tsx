import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { defaultPush, type PushService, type PushState } from '../data/push';
import { Button } from '../ui';

export const PushContext = createContext<PushService | null>(null);

const NOTE: Record<PushState, string> = {
  unsupported: 'This browser cannot show notifications.',
  'install-first': 'On iPhone and iPad, add the app to your home screen first (Share, then Add to Home Screen), then open it from there and come back here.',
  'not-configured': 'Notifications are not set up yet.',
  blocked: 'Notifications are blocked for this app. Allow them in the browser or phone settings, then reload.',
  off: 'Off on this device.',
  on: 'On: this device gets a notification for a new hot job.',
};

/** "Notifications on this device": permission, subscribe and unsubscribe for web push. */
export function PushControl() {
  const injected = useContext(PushContext);
  const svc = useMemo(() => injected ?? defaultPush(), [injected]);
  const [state, setState] = useState<PushState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let live = true;
    svc.state().then((s) => live && setState(s), () => live && setState('unsupported'));
    return () => { live = false; };
  }, [svc]);

  const run = (fn: () => Promise<PushState>) => {
    setBusy(true);
    setError('');
    fn().then(setState, (e: unknown) => setError(e instanceof Error ? e.message : 'Something went wrong.')).finally(() => setBusy(false));
  };

  return (
    <div className="flex flex-col gap-2">
      <p>{state === null ? 'Checking...' : NOTE[state]}</p>
      {error && <p role="alert" className="text-err">{error}</p>}
      {state === 'off' && <div><Button variant="primary" disabled={busy} onClick={() => run(() => svc.enable())}>Turn on notifications</Button></div>}
      {state === 'on' && <div><Button disabled={busy} onClick={() => run(() => svc.disable())}>Turn off notifications</Button></div>}
    </div>
  );
}
