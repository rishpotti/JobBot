// Web push handlers, pulled into the generated service worker by workbox (importScripts: ['push-sw.js']).
// The payload is JSON {title, body, url}: nothing else is ever sent.
self.addEventListener('push', (event) => {
  let data;
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { body: event.data ? event.data.text() : '' };
  }
  const title = typeof data.title === 'string' && data.title ? data.title : 'JobBot';
  // A visible notification is mandatory (userVisibleOnly), so even an empty payload shows one.
  event.waitUntil(
    self.registration.showNotification(title, {
      body: typeof data.body === 'string' ? data.body : '',
      icon: '/icon-192.png',
      badge: '/icon-192.png',
      data: { url: typeof data.url === 'string' ? data.url : '/' },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  let target;
  try {
    target = new URL((event.notification.data && event.notification.data.url) || '/', self.location.origin);
  } catch {
    target = new URL('/', self.location.origin);
  }
  if (target.protocol !== 'https:' && target.protocol !== 'http:') target = new URL('/', self.location.origin);
  event.waitUntil(
    (async () => {
      if (target.origin === self.location.origin) {
        const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        for (const w of windows) {
          if (new URL(w.url).origin === target.origin && 'focus' in w) {
            await w.focus();
            if ('navigate' in w) {
              try {
                await w.navigate(target.href);
              } catch {
                /* a client that cannot navigate stays where it is */
              }
            }
            return;
          }
        }
      }
      await self.clients.openWindow(target.href);
    })(),
  );
});
