// Keeps a copy of the page on the iPad. It is reloaded the moment the iPad wakes, often before the Wi-Fi is back,
// and without a copy that leaves a white screen. The hub's own version always wins when it answers in time.
const CACHE = 'hub-1', PAGE = './';
const save = async (key, r) => { if (r.ok && r.type === 'basic') await (await caches.open(CACHE)).put(key, r.clone()); return r; };

self.addEventListener('install', e => { self.skipWaiting(); e.waitUntil(caches.open(CACHE).then(c => c.addAll([PAGE, 'inter.woff2', 'icon.png']))); });
self.addEventListener('activate', e => e.waitUntil((async () => { for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k); await clients.claim(); })()));

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url), page = e.request.mode === 'navigate';
  if (e.request.method !== 'GET' || url.origin !== location.origin || url.pathname.includes('/api/') || !page && !/\.(woff2|png)$/.test(url.pathname)) return;
  const key = page ? PAGE : e.request;
  e.respondWith((async () => {
    const saved = await caches.match(key);
    if (!page && saved) return saved;
    const before = saved && saved.clone().text(), live = fetch(e.request).then(r => save(key, r));
    if (!saved) return live;
    const quick = await Promise.race([live.catch(() => null), new Promise(f => setTimeout(f, 2500))]);
    if (quick?.ok) return quick;
    // The copy goes on screen now. If the hub turns out to have something newer, the page is told to reload.
    e.waitUntil(live.then(async r => { if (r.ok && await (await caches.match(PAGE)).text() !== await before) for (const c of await clients.matchAll()) c.postMessage('newer'); }).catch(() => {}));
    return saved;
  })());
});
