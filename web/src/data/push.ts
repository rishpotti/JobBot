import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import { env } from '../env';
import { VAPID_PUBLIC_KEY } from '../push-key';
import { createFakePush } from './push.fake';

/**
 * Web push for this device. The page subscribes with the VAPID public key and stores the subscription through two RPCs
 * (migration 20261229000400_push.sql); the laptop sends. Nothing but title, short message and a URL is ever pushed.
 *
 *  - unsupported     this browser has no service worker / push / notifications
 *  - install-first   iPhone/iPad in Safari: push only works once the app is added to the home screen
 *  - not-configured  no VAPID public key in the build yet (`python -m scripts.webpush keygen`, then release)
 *  - blocked         the user denied the permission in the browser (only the browser's own settings can undo it)
 *  - off / on        permission possible / this device is subscribed
 */
export type PushState = 'unsupported' | 'install-first' | 'not-configured' | 'blocked' | 'off' | 'on';

export interface PushService {
  state(): Promise<PushState>;
  /** Asks for permission (call it from a click), subscribes and registers the subscription. Resolves to the new state. */
  enable(): Promise<PushState>;
  /** Unregisters the subscription and unsubscribes this browser. */
  disable(): Promise<PushState>;
}

export interface PushSubscriptionRecord { endpoint: string; p256dh: string; auth: string; userAgent: string }

export interface PushRpc {
  save(sub: PushSubscriptionRecord): Promise<void>;
  remove(endpoint: string): Promise<void>;
}

/** The browser surface the service needs; a test passes a fake. */
export interface PushBrowser {
  supported(): boolean;
  iosNeedsInstall(): boolean;
  permission(): NotificationPermission;
  requestPermission(): Promise<NotificationPermission>;
  registration(): Promise<ServiceWorkerRegistration>;
  userAgent(): string;
}

const READY_TIMEOUT_MS = 8000;

/** Base64url (the VAPID public key) to the bytes `subscribe` wants. */
export function urlBase64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const pad = '='.repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

function toBase64Url(buf: ArrayBuffer | null): string {
  if (!buf) return '';
  let s = '';
  for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function toRecord(sub: PushSubscription, userAgent: string): PushSubscriptionRecord {
  return { endpoint: sub.endpoint, p256dh: toBase64Url(sub.getKey('p256dh')), auth: toBase64Url(sub.getKey('auth')), userAgent };
}

export function createPushService({ key, browser, rpc }: { key: string; browser: PushBrowser; rpc: PushRpc }): PushService {
  const existing = async () => (await browser.registration()).pushManager.getSubscription();
  const base = (): PushState | null => {
    if (!key) return 'not-configured';
    if (!browser.supported()) return browser.iosNeedsInstall() ? 'install-first' : 'unsupported';
    if (browser.permission() === 'denied') return 'blocked';
    return null;
  };
  const state = async (): Promise<PushState> => {
    const early = base();
    if (early) return early;
    if (browser.permission() !== 'granted') return 'off';
    return (await existing()) ? 'on' : 'off';
  };
  return {
    state,
    async enable() {
      const early = base();
      if (early) return early;
      // permission first, straight from the click: browsers (iOS especially) require the user gesture
      if ((await browser.requestPermission()) !== 'granted') return state();
      const reg = await browser.registration();
      let sub = await reg.pushManager.getSubscription();
      if (!sub) {
        sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlBase64ToBytes(key) });
      }
      try {
        await rpc.save(toRecord(sub, browser.userAgent()));
      } catch (e) {
        await sub.unsubscribe().catch(() => undefined); // never keep a browser subscription the server does not know
        throw e;
      }
      return 'on';
    },
    async disable() {
      if (base() === 'not-configured' || !browser.supported()) return state();
      const sub = await existing();
      if (sub) {
        await rpc.remove(sub.endpoint);
        await sub.unsubscribe();
      }
      return state();
    },
  };
}

// ── the real browser and database ────────────────────────────────────────────────────────────────────────────────

function isIos(): boolean {
  const ua = navigator.userAgent;
  return /iPad|iPhone|iPod/.test(ua) || (ua.includes('Macintosh') && navigator.maxTouchPoints > 1);
}

function isStandalone(): boolean {
  return (navigator as Navigator & { standalone?: boolean }).standalone === true || window.matchMedia('(display-mode: standalone)').matches;
}

export const realBrowser: PushBrowser = {
  supported: () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window && (!isIos() || isStandalone()),
  iosNeedsInstall: () => isIos() && !isStandalone(),
  permission: () => ('Notification' in window ? Notification.permission : 'denied'),
  requestPermission: () => Notification.requestPermission(),
  registration: () =>
    Promise.race([
      navigator.serviceWorker.ready,
      new Promise<never>((_, reject) => setTimeout(() => reject(new Error('The app is still starting up. Try again in a moment.')), READY_TIMEOUT_MS)),
    ]),
  userAgent: () => navigator.userAgent.slice(0, 200),
};

let client: SupabaseClient | undefined;

/** Reads the session the app already stored (same storage key) and never refreshes tokens in the background. */
function supabase() {
  client ??= createClient(env.supabaseUrl, env.publishableKey, {
    auth: { persistSession: true, autoRefreshToken: false, detectSessionInUrl: false },
  });
  return client;
}

export const realRpc: PushRpc = {
  async save(sub) {
    const { error } = await supabase().rpc('save_push_subscription', {
      p_endpoint: sub.endpoint, p_p256dh: sub.p256dh, p_auth: sub.auth, p_user_agent: sub.userAgent,
    });
    if (error) throw new Error(`Could not save this device: ${error.message}`);
  },
  async remove(endpoint) {
    const { error } = await supabase().rpc('delete_push_subscription', { p_endpoint: endpoint });
    if (error) throw new Error(`Could not remove this device: ${error.message}`);
  },
};

/** The fake in the demo/tests/Playwright (same switch as the data backend); the real browser + database otherwise. */
export function defaultPush(): PushService {
  // read directly (not env.fakeBackend) so a real build folds it to false and drops the fake
  if (import.meta.env.VITE_FAKE_BACKEND === '1') return createFakePush();
  return createPushService({ key: VAPID_PUBLIC_KEY, browser: realBrowser, rpc: realRpc });
}
