/* CampusPrint Service Worker — public static assets & offline fallback only. */
const CACHE_VERSION = 'campusprint-static-v10';

const PRECACHE_ASSETS = [
  '/offline',
  '/manifest.webmanifest',
  '/static/style.css',
  '/static/pwa.js',
  '/static/icons/icon.svg',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/apple-touch-icon.png',
];

const ALLOWED_STATIC_PATHS = new Set([
  '/offline',
  '/manifest.webmanifest',
  '/static/style.css',
  '/static/pwa.js',
  '/static/confirm.js',
  '/static/copy_code.js',
  '/static/location_picker.js',
  '/static/nearby.js',
  '/static/notifications.js',
  '/static/payment.js',
  '/static/print3d.js',
  '/static/qr_scanner.js',
  '/static/queue.js',
  '/static/receipt.js',
  '/static/upload.js',
  '/static/vendor/html5-qrcode.min.js',
  '/static/vendor/leaflet/leaflet.css',
  '/static/vendor/leaflet/leaflet.js',
  '/static/icons/icon.svg',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-192-maskable.png',
  '/static/icons/icon-512-maskable.png',
  '/static/icons/apple-touch-icon.png',
]);

function isCacheablePublicResponse(response) {
  if (!response || !response.ok || response.type !== 'basic') {
    return false;
  }
  const cacheControl = (response.headers.get('Cache-Control') || '').toLowerCase();
  if (cacheControl.includes('no-store') || cacheControl.includes('private')) {
    return false;
  }
  return true;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_VERSION).then(async (cache) => {
      for (const assetUrl of PRECACHE_ASSETS) {
        try {
          const req = new Request(assetUrl, { credentials: 'omit', cache: 'reload' });
          const res = await fetch(req);
          if (isCacheablePublicResponse(res)) {
            await cache.put(assetUrl, res);
          }
        } catch (_) {
          // Ignore single-asset precache failures during offline installs
        }
      }
    }),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key !== CACHE_VERSION).map((oldKey) => caches.delete(oldKey)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  // Never intercept or queue state-changing methods (orders, payments, cash, pickup confirm, auth).
  if (request.method !== 'GET') {
    return;
  }

  const url = new URL(request.url);
  // Never intercept third-party hosts such as Razorpay Checkout / APIs.
  if (url.origin !== self.location.origin) {
    return;
  }

  // Strictly allowlist public static assets & offline shell. Never cache authenticated HTML, PDFs, pickup codes, or JSON APIs.
  if (ALLOWED_STATIC_PATHS.has(url.pathname)) {
    event.respondWith(
      caches.open(CACHE_VERSION).then(async (cache) => {
        const cached = await cache.match(url.pathname);
        const networkPromise = fetch(new Request(request, { credentials: 'omit' }))
          .then((response) => {
            if (isCacheablePublicResponse(response)) {
              cache.put(url.pathname, response.clone());
            }
            return response;
          })
          .catch(() => null);

        if (cached) {
          event.waitUntil(networkPromise);
          return cached;
        }
        const live = await networkPromise;
        return live || caches.match('/offline');
      }),
    );
    return;
  }

  // HTML page navigations always hit the network so RBAC, session expiry, and live data stay authoritative.
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(async () => {
        const offline = await caches.match('/offline');
        return offline || new Response('Offline. Please reconnect to CampusPrint.', {
          status: 503,
          headers: { 'Content-Type': 'text/plain; charset=utf-8' },
        });
      }),
    );
  }
});

self.addEventListener('push', (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_) {
    payload = {};
  }
  const title = (typeof payload.title === 'string' && payload.title.trim()) || 'CampusPrint Update';
  const body = (typeof payload.body === 'string' && payload.body.trim()) || 'Open CampusPrint to view your order status.';
  const tag = (typeof payload.tag === 'string' && payload.tag.trim()) || 'campusprint-order-update';
  const rawUrl = (typeof payload.url === 'string') ? payload.url.trim() : '/';
  const targetUrl = (rawUrl.startsWith('/') && !rawUrl.startsWith('//')) ? rawUrl : '/';

  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      icon: '/static/icons/icon-192.png',
      badge: '/static/icons/icon-192.png',
      tag,
      renotify: false,
      data: { url: targetUrl },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const rawUrl = event.notification && event.notification.data && typeof event.notification.data.url === 'string'
    ? event.notification.data.url.trim()
    : '/';
  const targetUrl = (rawUrl.startsWith('/') && !rawUrl.startsWith('//')) ? rawUrl : '/';

  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        try {
          if (new URL(client.url).origin === self.location.origin) {
            if ('navigate' in client) client.navigate(targetUrl);
            if ('focus' in client) return client.focus();
          }
        } catch (_) {
          // Fallback to opening a new window
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
      return undefined;
    }),
  );
});
