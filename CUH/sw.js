// CUH Wayfinder: network first, so a new version always wins; the last good copy is kept for when there is no signal.
const CACHE = 'cuh-wayfinder-v1';
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(
  caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener('fetch', e => {
  const r = e.request;
  if (r.method !== 'GET' || new URL(r.url).origin !== location.origin) return;
  const key = r.mode === 'navigate' ? './' : r;          // one copy of the page, whatever the ?from=&to= link
  e.respondWith(
    fetch(r).then(res => { if (res.ok){ const c = res.clone(); caches.open(CACHE).then(cache => cache.put(key, c)); } return res; })
      .catch(() => caches.match(key, {ignoreSearch: true}).then(m => m || Response.error())));
});
