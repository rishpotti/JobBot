import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { PushContext, PushControl } from '../screens/PushControl';
import { createPushService, toRecord, urlBase64ToBytes, type PushBrowser, type PushRpc } from './push';
import { createFakePush } from './push.fake';

const KEY = 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U';

function buf(...n: number[]) { return new Uint8Array(n).buffer; }

function setup(over: Partial<PushBrowser> = {}, key = KEY) {
  let current: PushSubscription | null = null;
  const unsubscribe = vi.fn(async () => { current = null; return true; });
  const subscribe = vi.fn(async () => {
    current = { endpoint: 'https://push.example/1', getKey: (n: string) => (n === 'p256dh' ? buf(1, 2, 251) : buf(9, 8)), unsubscribe } as unknown as PushSubscription;
    return current;
  });
  const reg = { pushManager: { getSubscription: async () => current, subscribe } } as unknown as ServiceWorkerRegistration;
  let permission: NotificationPermission = 'default';
  const browser: PushBrowser = {
    supported: () => true, iosNeedsInstall: () => false, permission: () => permission,
    requestPermission: vi.fn(async () => permission),
    registration: async () => reg, userAgent: () => 'UA', ...over,
  };
  const rpc: PushRpc = { save: vi.fn(async () => undefined), remove: vi.fn(async () => undefined) };
  return { svc: createPushService({ key, browser, rpc }), browser, rpc, subscribe, unsubscribe, grant: () => { permission = 'granted'; }, deny: () => { permission = 'denied'; } };
}

describe('push service', () => {
  it('decodes base64url and builds the record', () => {
    expect(Array.from(urlBase64ToBytes('AQL7'))).toEqual([1, 2, 251]);
    expect(urlBase64ToBytes(KEY)).toHaveLength(65);
    const sub = { endpoint: 'e', getKey: (n: string) => (n === 'p256dh' ? buf(1, 2, 251) : buf(9, 8)) } as unknown as PushSubscription;
    expect(toRecord(sub, 'UA')).toEqual({ endpoint: 'e', p256dh: 'AQL7', auth: 'CQg', userAgent: 'UA' });
  });

  it('is not-configured without a key and reports unsupported / install-first / blocked', async () => {
    expect(await setup({}, '').svc.state()).toBe('not-configured');
    expect(await setup({ supported: () => false }).svc.state()).toBe('unsupported');
    expect(await setup({ supported: () => false, iosNeedsInstall: () => true }).svc.state()).toBe('install-first');
    const t = setup();
    t.deny();
    expect(await t.svc.state()).toBe('blocked');
    expect(await t.svc.enable()).toBe('blocked');
    expect(t.rpc.save).not.toHaveBeenCalled();
  });

  it('enable asks permission, subscribes with the key and saves; disable removes and unsubscribes', async () => {
    const t = setup();
    expect(await t.svc.state()).toBe('off');
    (t.browser.requestPermission as ReturnType<typeof vi.fn>).mockImplementation(async () => { t.grant(); return 'granted'; });
    expect(await t.svc.enable()).toBe('on');
    expect(t.subscribe).toHaveBeenCalledWith({ userVisibleOnly: true, applicationServerKey: expect.any(Uint8Array) });
    expect(t.rpc.save).toHaveBeenCalledWith({ endpoint: 'https://push.example/1', p256dh: 'AQL7', auth: 'CQg', userAgent: 'UA' });
    expect(await t.svc.state()).toBe('on');
    expect(await t.svc.disable()).toBe('off');
    expect(t.rpc.remove).toHaveBeenCalledWith('https://push.example/1');
    expect(t.unsubscribe).toHaveBeenCalled();
  });

  it('a declined permission prompt stays off and subscribes nothing', async () => {
    const t = setup();
    expect(await t.svc.enable()).toBe('off');
    expect(t.subscribe).not.toHaveBeenCalled();
  });

  it('a failed save undoes the browser subscription and surfaces the error', async () => {
    const t = setup();
    t.grant();
    (t.rpc.save as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('Could not save this device: nope'));
    await expect(t.svc.enable()).rejects.toThrow('Could not save');
    expect(t.unsubscribe).toHaveBeenCalled();
  });
});

describe('Notifications on this device', () => {
  it('turns on and off with the fake push, and shows the iOS hint and the not-set-up note', async () => {
    const user = userEvent.setup();
    const { unmount } = render(<PushContext.Provider value={createFakePush()}><PushControl /></PushContext.Provider>);
    await user.click(await screen.findByRole('button', { name: 'Turn on notifications' }));
    expect(await screen.findByText(/this device gets a notification/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Turn off notifications' }));
    expect(await screen.findByText('Off on this device.')).toBeInTheDocument();
    unmount();

    const second = render(<PushContext.Provider value={createFakePush('install-first')}><PushControl /></PushContext.Provider>);
    expect(await screen.findByText(/add the app to your home screen first/)).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
    second.unmount();

    render(<PushContext.Provider value={createFakePush('not-configured')}><PushControl /></PushContext.Provider>);
    await waitFor(() => expect(screen.getByText('Notifications are not set up yet.')).toBeInTheDocument());
  });

  it('shows an error when enabling fails', async () => {
    const user = userEvent.setup();
    const svc = { state: async () => 'off' as const, enable: async () => { throw new Error('boom'); }, disable: async () => 'off' as const };
    render(<PushContext.Provider value={svc}><PushControl /></PushContext.Provider>);
    await user.click(await screen.findByRole('button', { name: 'Turn on notifications' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('boom');
  });
});
