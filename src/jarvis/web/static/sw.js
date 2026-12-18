// Service worker: make the shell installable and survive a dropped link.
//
// ## What is cached and what is deliberately not
//
// The shell — the page, its script, its stylesheet, its icons — is cached, so
// the app opens on a phone that has wandered out of Wi-Fi range and tells the
// user it cannot reach the desktop, rather than showing a browser error page.
//
// **No API response is ever cached.** Not status, not chat, not the audit
// log. A cached `/api/status` would show a stale kill-switch state, and a
// cached chat reply would show an answer to a question asked somewhere else.
// For an app whose whole job is acting on a real machine, a stale view is
// worse than no view, so API requests are network-only and fail loudly.

const SHELL = "jarvis-shell-v1";
const ASSETS = [
  "/",
  "/static/app.js",
  "/static/style.css",
  "/static/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL).then((cache) => cache.addAll(ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((n) => n !== SHELL).map((n) => caches.delete(n))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);

  // Never cache the API, and never serve it from cache. See the note above.
  if (url.pathname.startsWith("/api/")) return;

  // Same-origin GETs only; anything else goes straight to the network.
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;

  event.respondWith(
    caches.match(event.request).then((hit) => {
      if (hit) return hit;
      return fetch(event.request).catch(() => caches.match("/"));
    })
  );
});
