import type { PushService, PushState } from './push';

/** In-memory push for the demo backend, tests and Playwright: no service worker, no permission prompt. */
export function createFakePush(initial: PushState = 'off'): PushService {
  let state = initial;
  return {
    state: async () => state,
    enable: async () => {
      if (state === 'off') state = 'on';
      return state;
    },
    disable: async () => {
      if (state === 'on') state = 'off';
      return state;
    },
  };
}
