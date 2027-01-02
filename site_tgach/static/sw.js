const CACHE_VERSION = 'tgach-v4';
const STATIC_CACHE = `static-${CACHE_VERSION}`;
const DYNAMIC_CACHE = `dynamic-${CACHE_VERSION}`;
const IMAGE_CACHE = `images-${CACHE_VERSION}`;

// Лимит кэша картинок (чтобы телефон не лопнул)
const MAX_IMAGES = 50;

const STATIC_ASSETS = [
    '/',
    '/static/offline.html',
    '/static/css/style.min.css',
    '/static/js/main.min.js',
    '/static/favicon.ico',
    '/static/logo.png',
    '/static/sounds/not.mp3',
    '/static/fonts/Roboto.woff2',
    '/static/fonts/RobotoSlab.woff2'
];

// --- INSTALL (Безопасная версия с логами) ---
self.addEventListener('install', (event) => {
    self.skipWaiting(); 
    event.waitUntil(
        caches.open(STATIC_CACHE).then(async (cache) => {
            // Пытаемся добавить всё разом
            try {
                return await cache.addAll(STATIC_ASSETS);
            } catch (e) {
                console.error('SW: Ошибка при кэшировании статики. Ищу битый файл...');
                // Если ошибка - перебираем по одному, чтобы найти виновника
                for (const url of STATIC_ASSETS) {
                    try {
                        const res = await fetch(url);
                        if (!res.ok) throw new Error(res.statusText);
                        await cache.put(url, res);
                    } catch (err) {
                        console.error(`❌ SW: Не найден файл: ${url} (${err})`);
                    }
                }
            }
        })
    );
});

// --- ACTIVATE (Cleanup) ---
self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((keys) => {
            return Promise.all(
                keys.map((key) => {
                    if (key !== STATIC_CACHE && key !== DYNAMIC_CACHE && key !== IMAGE_CACHE) {
                        return caches.delete(key);
                    }
                })
            );
        })
    );
    return self.clients.claim();
});

// --- FETCH STRATEGIES ---
self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.method !== 'GET') {
        return;
    }
    let url;
    try {
        url = new URL(req.url);
    } catch (_) {
        return;
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
        return;
    }

    // 1. Игнорируем API, WS, Auth, Login и Админку (всегда сеть)
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname.startsWith('/ws/') ||
        url.pathname.startsWith('/admin') ||
        url.pathname.startsWith('/auth/') ||
        url.pathname === '/login' ||
        url.pathname === '/static/sw.js'
    ) {
        return;
    }

    // 2a. JS/CSS статика -> Network First (свежие фиксы применяются сразу без Ctrl+Shift+R)
    if (url.pathname.startsWith('/static/') && (url.pathname.endsWith('.js') || url.pathname.endsWith('.css'))) {
        event.respondWith(
            fetch(req)
                .then((networkResp) => {
                    if (networkResp && networkResp.ok) {
                        const copy = networkResp.clone();
                        caches.open(STATIC_CACHE).then((cache) => cache.put(req, copy));
                    }
                    return networkResp;
                })
                .catch(() => caches.match(req))
        );
        return;
    }

    // 2b. Остальная статика (Fonts, Icons, Sounds) -> Cache First (Скорость!)
    if (url.pathname.startsWith('/static/')) {
        event.respondWith(
            caches.match(req).then((cached) => {
                return cached || fetch(req).then((networkResp) => {
                    if (networkResp && networkResp.ok) {
                        const copy = networkResp.clone();
                        caches.open(STATIC_CACHE).then((cache) => cache.put(req, copy));
                    }
                    return networkResp;
                });
            })
        );
        return;
    }

    // 3. КАРТИНКИ/ФАЙЛЫ (/files/...) -> Cache First + Limit
    if (url.pathname.startsWith('/files/')) {
        event.respondWith(
            caches.match(req).then((cached) => {
                if (cached) return cached;

                return fetch(req).then((networkResp) => {
                    if (networkResp && networkResp.ok) {
                        const copy = networkResp.clone();
                        caches.open(IMAGE_CACHE).then((cache) => {
                            cache.put(req, copy);
                            trimCache(IMAGE_CACHE, MAX_IMAGES); // Чистим старое
                        });
                    }
                    return networkResp;
                });
            })
        );
        return;
    }

    // 4. СТРАНИЦЫ (HTML) -> Network First -> Cache -> Offline Page
    const acceptHeader = req.headers.get('accept') || '';
    if (acceptHeader.includes('text/html')) {
        event.respondWith(
            fetch(req)
                .then((networkResp) => {
                    if (networkResp && networkResp.ok) {
                        const copy = networkResp.clone();
                        caches.open(DYNAMIC_CACHE).then((cache) => {
                            cache.put(req, copy);
                        });
                    }
                    return networkResp;
                })
                .catch(() => {
                    return caches.match(req).then((cached) => {
                        if (cached) return cached;
                        return caches.match('/static/offline.html');
                    });
                })
        );
    }
});

// Хелпер: Удаление старых записей из кэша
function trimCache(cacheName, maxItems) {
    caches.open(cacheName).then((cache) => {
        cache.keys().then((keys) => {
            if (keys.length > maxItems) {
                // Удаляем самый старый (первый) и рекурсивно вызываем снова
                cache.delete(keys[0]).then(() => trimCache(cacheName, maxItems));
            }
        });
    });
}