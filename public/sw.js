// TRAIN LIVE service worker：讓沒有網路、或網路很慢時也能打開網頁
// - 網頁本身（HTML、CSS、JS）：先抓最新的；抓不到、伺服器出錯、或 3 秒還沒回應，就用存起來的
//   三個檔案要同一版，不能混用新舊：網頁用了存起來的，接著要的 CSS、JS 也用存起來的
// - 字型、圖示：用存起來的，背景再更新
// - /api/：不經過這裡（時刻表資料由網頁自己存在瀏覽器裡）
const CACHE = 'train-live-v3';
const SHELL = ['/style.css', '/stations.js', '/app.js'];
const PRECACHE = ['/', ...SHELL, '/manifest.json', '/icon.png', '/fonts/barlow-sc-500.woff', '/fonts/barlow-sc-600.woff'];
const SLOW_MS = 3000;
let useSavedUntil = 0;

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)).catch(() => {}));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// 只存成功的；錯誤頁存進去的話，之後沒網路打開就會看到錯誤頁
function keep(key, res) {
  if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(key, copy)); }
  return res;
}

async function openPage(req, isHome) {
  const saved = await caches.match('/');
  const res = await Promise.race([
    fetch(req).catch(() => null),
    new Promise((done) => { if (saved) setTimeout(done, SLOW_MS); }),
  ]);
  if (res && res.status < 500) { useSavedUntil = 0; return isHome ? keep('/', res) : res; }
  if (!saved) return res || Response.error();
  useSavedUntil = Date.now() + 10000;
  return saved;
}

async function openShell(req, path) {
  const saved = await caches.match(path);
  if (saved && Date.now() < useSavedUntil) return saved;
  const res = await fetch(req).catch(() => null);
  if (res && (res.ok || !saved)) return keep(path, res);
  return saved || Response.error();
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith('/api/')) return;

  if (req.mode === 'navigate') { event.respondWith(openPage(req, url.pathname === '/')); return; }
  if (SHELL.includes(url.pathname)) { event.respondWith(openShell(req, url.pathname)); return; }

  event.respondWith(
    caches.match(req).then((hit) => {
      const net = fetch(req).then((res) => keep(req, res)).catch(() => hit);
      return hit || net;
    })
  );
});
