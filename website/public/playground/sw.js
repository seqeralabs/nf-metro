"use strict";

// Keep in sync with PYODIDE_VERSION in worker.js. Bumping this constant
// changes the cache name, which causes the activate handler to evict all
// assets from the previous version.
const PYODIDE_VERSION = "v0.27.2";
const PYODIDE_BASE = `https://cdn.jsdelivr.net/pyodide/${PYODIDE_VERSION}/full/`;
// Caches belong to the origin, but each docs version (/dev/, /latest/,
// /x.y.z/) registers its own worker with its own Pyodide and wheel, so every
// cache name carries this worker's scope and cleanup touches only its own.
const SCOPE = new URL(self.registration.scope).pathname;
const CACHE_PREFIX = "nfm-playground-";
const CACHE_NAME = `${CACHE_PREFIX}${PYODIDE_VERSION}@${SCOPE}`;

// The deploy stamps a content hash into each dev wheel's build tag, so a
// wheel URL names one immutable build and is safe to cache indefinitely.
const WHEEL_URL = /\/wheels\/[^/]+\.whl$/;

// A wheel file name starts with its distribution name, up to the first "-".
function wheelProject(url) {
  return url.split("/").pop().split("-")[0].toLowerCase();
}

function shouldCache(url) {
  // wheels/index.json is fetched with cache: "no-store" by app.js for wheel
  // discovery, so it is excluded by WHEEL_URL requiring the .whl suffix.
  if (url.startsWith(PYODIDE_BASE)) return true;
  return WHEEL_URL.test(url);
}

self.addEventListener("install", (event) => {
  self.skipWaiting();
  // WASM and other large assets are lazily cached on first fetch once the SW
  // controls the page; only the entry script is precached here.
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE_NAME);
      try {
        await cache.add(`${PYODIDE_BASE}pyodide.js`);
      } catch (_) {
        // Don't fail install when the CDN is unreachable.
      }
    })(),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      // A name with no scope belongs to no current worker.
      const stale = (k) =>
        k.startsWith(CACHE_PREFIX) &&
        k !== CACHE_NAME &&
        (k.endsWith(`@${SCOPE}`) || !k.includes("@"));
      await Promise.all(keys.filter(stale).map((k) => caches.delete(k)));
      await self.clients.claim();
    })(),
  );
});

self.addEventListener("fetch", (event) => {
  const url = event.request.url;
  if (!shouldCache(url)) return;

  event.respondWith(
    (async () => {
      const cache = await caches.open(CACHE_NAME);
      const cached = await cache.match(url);
      if (cached) return cached;
      const response = await fetch(event.request);
      if (response.ok) {
        await cache.put(url, response.clone());
        // A new build of a distribution (a fresh hash or version in its
        // file name) supersedes its earlier ones in this scope; drop those so
        // the cache holds one wheel per distribution rather than one per
        // deploy.
        if (WHEEL_URL.test(url)) {
          const project = wheelProject(url);
          for (const req of await cache.keys()) {
            if (
              req.url !== url &&
              WHEEL_URL.test(req.url) &&
              wheelProject(req.url) === project
            ) {
              await cache.delete(req);
            }
          }
        }
      }
      return response;
    })(),
  );
});
