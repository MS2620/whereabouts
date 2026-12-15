/* Whereabouts service worker.
 * Deliberately network-only: it exists so the Ingress UI qualifies as an
 * installable PWA while never serving a stale shell after an add-on update.
 * Nothing is cached, and API / WebSocket / PMTiles traffic is untouched.
 */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {
  // No respondWith(): the browser performs the request exactly as normal.
});
