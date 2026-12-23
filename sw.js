self.addEventListener('install',e=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(clients.claim()));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(u.pathname.includes('/x-checker-age/'))return;
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});
