const CACHE = 'blocker-static-v46';
const ASSETS = ['./', './index.html', './manifest.webmanifest', './icon.svg', './icon-192.png', './icon-512.png', './apple-touch-icon.png'];
self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(ASSETS)).then(() => self.skipWaiting())));
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim())));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || url.pathname.startsWith('/api/')) return;
  if (event.request.mode === 'navigate') {
    event.respondWith(fetch(event.request).catch(async () => (await caches.match('./index.html')) || new Response('<!doctype html><html lang="tr"><meta name="viewport" content="width=device-width"><body style="background:#10152a;color:white;font:18px system-ui;padding:24px">Bağlantı yok. İnterneti kontrol edip <a style="color:#7de4e0" href="./">tekrar dene</a>.</body></html>', {headers:{'Content-Type':'text/html; charset=utf-8'}})));
    return;
  }
  event.respondWith(caches.match(event.request).then(cached => cached || fetch(event.request)));
});


