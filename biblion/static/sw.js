/* Biblion service worker.
   - Versioned CSS/JS (?v=hash) are served cache-first; older versions are
     pruned automatically.
   - Pages always go to the network first. A signed-in student's home, module
     and file pages are copied into a private cache as they are opened, so
     they still open with no connection. Files the student saved are copied
     too (the page asks for this; see main.js).
   - That cache belongs to one account. It is emptied when the page reports
     a different account or no account (sign-out), so nothing personal is
     left behind on a shared phone. */
"use strict";

var STATIC_CACHE = "biblion-static-v1";
var OFFLINE_CACHE = "biblion-offline-v2";
var USER_CACHE = "biblion-mine-v1";
var META_CACHE = "biblion-meta-v1";
var OFFLINE_URL = "/offline";
var OWNER_KEY = "/__offline-owner";
var PAGE_RE = /^\/(dashboard|module\/\d+|resource\/\d+)$/;
var FILE_RE = /^\/resource\/\d+\/file$/;
var keepFiles = {};

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(OFFLINE_CACHE)
      .then(function (cache) { return cache.add(new Request(OFFLINE_URL, { credentials: "omit" })); })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  var keep = [STATIC_CACHE, OFFLINE_CACHE, USER_CACHE, META_CACHE];
  event.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.filter(function (key) { return keep.indexOf(key) === -1; })
          .map(function (key) { return caches.delete(key); }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

function readOwner() {
  return caches.open(META_CACHE)
    .then(function (cache) { return cache.match(OWNER_KEY); })
    .then(function (hit) { return hit ? hit.text() : null; });
}

function writeOwner(owner) {
  return caches.open(META_CACHE).then(function (cache) {
    return cache.put(OWNER_KEY, new Response(owner, { headers: { "Content-Type": "text/plain" } }));
  });
}

// A different account (or none) wipes the private cache before anything else.
function setOwner(owner) {
  return readOwner().then(function (current) {
    if (current === owner) return;
    var wipe = (current || owner === "") ? caches.delete(USER_CACHE) : Promise.resolve();
    keepFiles = {};
    return wipe.then(function () { return writeOwner(owner); });
  });
}

function storeCopy(request, response) {
  if (!response || !response.ok || response.redirected || response.type !== "basic") return;
  var copy = response.clone();
  readOwner().then(function (owner) {
    if (!owner) return; // signed out: never store
    caches.open(USER_CACHE).then(function (cache) { cache.put(request.url, copy); });
  });
}

function keepFile(path) {
  keepFiles[path] = true;
  return caches.open(USER_CACHE).then(function (cache) {
    return cache.match(path).then(function (hit) {
      if (hit) return;
      return fetch(path, { credentials: "same-origin" }).then(function (response) {
        if (response.ok && !response.redirected) return cache.put(path, response);
      });
    });
  }).catch(function () { /* offline or refused: try again on the next visit */ });
}

self.addEventListener("message", function (event) {
  var data = event.data || {};
  var work = null;
  if (data.type === "owner" && typeof data.owner === "string") work = setOwner(data.owner);
  else if (data.type === "clear") work = setOwner("");
  else if (data.type === "keep-file" && FILE_RE.test(data.path || "")) {
    work = readOwner().then(function (owner) { if (owner) return keepFile(data.path); });
  }
  if (work && event.waitUntil) event.waitUntil(work);
});

function cacheFirst(request, url) {
  return caches.open(STATIC_CACHE).then(function (cache) {
    return cache.match(request).then(function (hit) {
      if (hit) return hit;
      return fetch(request).then(function (response) {
        if (!response.ok) return response;
        var copy = response.clone();
        cache.keys().then(function (entries) {
          entries.forEach(function (entry) {
            if (new URL(entry.url).pathname === url.pathname) cache.delete(entry);
          });
          cache.put(request, copy);
        });
        return response;
      });
    });
  });
}

function fromMine(request) {
  return caches.open(USER_CACHE).then(function (cache) { return cache.match(request.url); });
}

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;
  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  var isPage = PAGE_RE.test(url.pathname) && !url.search;
  var isFile = FILE_RE.test(url.pathname);
  if (isPage || isFile) {
    event.respondWith(
      fetch(request).then(function (response) {
        if (isPage || keepFiles[url.pathname]) storeCopy(request, response);
        return response;
      }).catch(function () {
        return fromMine(request).then(function (hit) {
          return hit || (request.mode === "navigate" ? caches.match(OFFLINE_URL) : Response.error());
        });
      })
    );
    return;
  }
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(function () { return caches.match(OFFLINE_URL); }));
    return;
  }
  if (url.pathname.indexOf("/static/") === 0 && url.searchParams.has("v")) {
    event.respondWith(cacheFirst(request, url));
  }
});
