// Whereabouts region relay.
//
// A tiny, public, rate-limited Worker that lets the Whereabouts app ask for a
// region it does not ship yet. It brokers that request to GitHub Actions,
// deduplicates in-flight builds and serves the region catalog.
//
// Privacy: there is zero PII logging. CF-Connecting-IP is never stored or
// written to a log; it is SHA-256 hashed together with an hourly bucket salt
// (in memory only) and just that hash keys the rate-limit counters.

import allowedRegions from "./allowed_regions.json";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
  "Access-Control-Max-Age": "86400",
};

const CATALOG_TTL_SECONDS = 60;
const RATE_LIMIT_TTL_SECONDS = 3600;
const DEFAULT_ETA_MINUTES = 30;
const BUILD_ETA_MINUTES = { queued: 35, building: 20 };

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function json(body, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...CORS_HEADERS,
      ...extraHeaders,
    },
  });
}

function optionsResponse() {
  return new Response(null, { status: 204, headers: { ...CORS_HEADERS } });
}

// Only structured, non-identifying fields are ever logged.
function logEvent(fields) {
  console.log(JSON.stringify({ ts: new Date().toISOString(), ...fields }));
}

function allowedRegionSet() {
  const source =
    allowedRegions && typeof allowedRegions === "object" && allowedRegions.regions
      ? allowedRegions.regions
      : allowedRegions;
  const ids = new Set();
  if (Array.isArray(source)) {
    for (const entry of source) {
      if (typeof entry === "string") ids.add(entry);
      else if (entry && typeof entry.id === "string") ids.add(entry.id);
    }
  } else if (source && typeof source === "object") {
    for (const key of Object.keys(source)) ids.add(key);
  }
  return ids;
}

const ALLOWED_REGIONS = allowedRegionSet();

function isAllowed(regionId) {
  return typeof regionId === "string" && ALLOWED_REGIONS.has(regionId);
}

function regionInfo(regionId, catalog) {
  const entry = catalog && catalog.regions ? catalog.regions[regionId] : undefined;
  if (entry && typeof entry === "object") {
    return { id: regionId, ...entry };
  }
  return { id: regionId, name: regionId };
}

function githubHeaders(env) {
  const headers = {
    Accept: "application/vnd.github+json",
    "User-Agent": "whereabouts-region-relay",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (env.GITHUB_TOKEN) headers.Authorization = `Bearer ${env.GITHUB_TOKEN}`;
  return headers;
}

async function sha256Hex(value) {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(value),
  );
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

function hourlyBucket(now = Date.now()) {
  return Math.floor(now / 3600000);
}

// ---------------------------------------------------------------------------
// Catalog + in-flight builds
// ---------------------------------------------------------------------------

async function loadCatalog(env) {
  const catalogUrl =
    env.CATALOG_URL ||
    (env.GITHUB_REPO
      ? `https://github.com/${env.GITHUB_REPO}/releases/download/catalog/regions.json`
      : "");
  if (!catalogUrl) return { regions: {} };
  const cache = caches.default;
  const cacheKey = new Request(catalogUrl, { method: "GET" });
  try {
    let response = await cache.match(cacheKey);
    if (!response) {
      const fetched = await fetch(catalogUrl, {
        headers: { "User-Agent": "whereabouts-region-relay" },
      });
      if (!fetched.ok) return { regions: {} };
      response = new Response(await fetched.text(), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": `max-age=${CATALOG_TTL_SECONDS}`,
        },
      });
      await cache.put(cacheKey, response.clone());
    }
    const data = await response.json();
    if (!data || typeof data !== "object" || !data.regions) {
      return { regions: {} };
    }
    return data;
  } catch (err) {
    logEvent({ event: "catalog_error", message: String(err) });
    return { regions: {} };
  }
}

function extractRegion(run) {
  const title = run.display_title || run.name || "";
  const match = title.match(/build[-_ ]region\s+([A-Za-z0-9._/-]+)/i);
  if (!match) return null;
  const regionId = match[1];
  return isAllowed(regionId) ? regionId : null;
}

// Returns a Map of region_id -> "queued" | "building" for active dispatches.
async function loadActiveRegions(env) {
  const active = new Map();
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) return active;
  const url =
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/build-region.yml/runs` +
    "?per_page=20";
  try {
    const response = await fetch(url, { headers: githubHeaders(env) });
    if (!response.ok) {
      logEvent({ event: "actions_query_failed", status: response.status });
      return active;
    }
    const data = await response.json();
    for (const run of data.workflow_runs || []) {
      if (run.status !== "queued" && run.status !== "in_progress") continue;
      const regionId = extractRegion(run);
      if (!regionId) continue;
      active.set(regionId, run.status === "in_progress" ? "building" : "queued");
    }
  } catch (err) {
    logEvent({ event: "actions_query_error", message: String(err) });
  }
  return active;
}

// ---------------------------------------------------------------------------
// Rate limiting
// ---------------------------------------------------------------------------

async function bumpCounter(env, key, ttlSeconds) {
  if (env.RATE_LIMIT_KV) {
    const current = Number.parseInt((await env.RATE_LIMIT_KV.get(key)) || "0", 10);
    const next = (Number.isFinite(current) ? current : 0) + 1;
    await env.RATE_LIMIT_KV.put(key, String(next), { expirationTtl: ttlSeconds });
    return next;
  }
  // Cache API fallback: read-modify-write is not atomic across isolates, so
  // this is an approximate, per-colo limiter. Bind RATE_LIMIT_KV for exact
  // counters.
  const cache = caches.default;
  const cacheKey = new Request(
    `https://rate-limit.whereabouts.internal/${encodeURIComponent(key)}`,
  );
  let current = 0;
  const hit = await cache.match(cacheKey);
  if (hit) {
    try {
      current = Number((await hit.json()).count) || 0;
    } catch {
      current = 0;
    }
  }
  const next = current + 1;
  await cache.put(
    cacheKey,
    new Response(JSON.stringify({ count: next }), {
      headers: {
        "Content-Type": "application/json",
        "Cache-Control": `max-age=${ttlSeconds}`,
      },
    }),
  );
  return next;
}

// ---------------------------------------------------------------------------
// Route handlers
// ---------------------------------------------------------------------------

async function handleCatalog(env) {
  const catalog = await loadCatalog(env);
  const body = {
    schema_version: catalog.schema_version ?? 1,
    updated_at: catalog.updated_at ?? null,
    regions: catalog.regions ?? {},
  };
  if (env.GITHUB_TOKEN) {
    const active = await loadActiveRegions(env);
    body.in_progress_regions = [...active.keys()];
  }
  return json(body, 200, {
    "Cache-Control": `public, max-age=${CATALOG_TTL_SECONDS}`,
  });
}

async function handleRequest(env, request) {
  let payload;
  try {
    payload = await request.json();
  } catch {
    return json({ error: "invalid_json" }, 400);
  }
  const regionId = payload && payload.region_id;
  if (!isAllowed(regionId)) {
    return json({ error: "unknown_region", region_id: regionId ?? null }, 400);
  }

  const catalog = await loadCatalog(env);
  if (catalog.regions && catalog.regions[regionId]) {
    logEvent({ event: "request", region_id: regionId, status: "ready" });
    return json({ status: "ready", region: regionInfo(regionId, catalog) }, 200);
  }

  const active = await loadActiveRegions(env);
  if (active.has(regionId)) {
    logEvent({ event: "request", region_id: regionId, status: "building" });
    return json({ status: "building", deduplicated: true }, 202, {
      "Retry-After": "60",
    });
  }

  const bucket = hourlyBucket();
  const rawIp = request.headers.get("CF-Connecting-IP") || "unknown";
  const ipHash = await sha256Hex(`${bucket}:${rawIp}`);
  const ipLimit = Number.parseInt(env.MAX_IP_PER_HOUR || "3", 10);
  const globalLimit = Number.parseInt(env.MAX_GLOBAL_PER_HOUR || "10", 10);

  const ipCount = await bumpCounter(env, `rl:ip:${ipHash}:${bucket}`, RATE_LIMIT_TTL_SECONDS);
  const ipHashPrefix = ipHash.slice(0, 12);
  if (ipCount > ipLimit) {
    logEvent({ event: "rate_limited", scope: "ip", ip_hash: ipHashPrefix });
    return json({ error: "rate_limited", scope: "ip", retry_after_seconds: RATE_LIMIT_TTL_SECONDS }, 429);
  }
  const globalCount = await bumpCounter(env, `rl:global:${bucket}`, RATE_LIMIT_TTL_SECONDS);
  if (globalCount > globalLimit) {
    logEvent({ event: "rate_limited", scope: "global", ip_hash: ipHashPrefix });
    return json({ error: "rate_limited", scope: "global", retry_after_seconds: RATE_LIMIT_TTL_SECONDS }, 429);
  }

  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) {
    return json({ error: "dispatch_unavailable" }, 503);
  }
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/dispatches`;
  const response = await fetch(url, {
    method: "POST",
    headers: { ...githubHeaders(env), "Content-Type": "application/json" },
    body: JSON.stringify({
      event_type: "build_region",
      client_payload: { region_id: regionId },
    }),
  });
  if (!response.ok) {
    logEvent({ event: "dispatch_failed", region_id: regionId, status: response.status });
    return json({ error: "dispatch_failed", status: response.status }, 502);
  }
  logEvent({ event: "request", region_id: regionId, status: "queued", ip_hash: ipHashPrefix });
  return json(
    { status: "queued", region_id: regionId, eta_minutes: DEFAULT_ETA_MINUTES },
    202,
    { "Retry-After": "60" },
  );
}

async function handleStatus(env, regionId) {
  if (!isAllowed(regionId)) {
    return json({ error: "unknown_region", region_id: regionId ?? null }, 400);
  }
  const catalog = await loadCatalog(env);
  if (catalog.regions && catalog.regions[regionId]) {
    return json({
      status: "ready",
      region: regionInfo(regionId, catalog),
      eta_minutes: 0,
    });
  }
  const active = await loadActiveRegions(env);
  const phase = active.get(regionId);
  if (phase) {
    return json({
      status: phase,
      region: regionInfo(regionId, catalog),
      eta_minutes: BUILD_ETA_MINUTES[phase] ?? DEFAULT_ETA_MINUTES,
    });
  }
  return json({ status: "not_built", region: regionInfo(regionId, catalog), eta_minutes: null });
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { pathname } = url;

    if (request.method === "OPTIONS") return optionsResponse();

    try {
      if (pathname === "/catalog" && request.method === "GET") {
        return await handleCatalog(env);
      }
      if (pathname === "/request" && request.method === "POST") {
        return await handleRequest(env, request);
      }
      if (pathname.startsWith("/status/") && request.method === "GET") {
        const raw = pathname.slice("/status/".length);
        let regionId = raw;
        try {
          regionId = decodeURIComponent(raw);
        } catch {
          return json({ error: "invalid_region" }, 400);
        }
        return await handleStatus(env, regionId);
      }
      if (pathname === "/" || pathname === "/health") {
        return json({ service: "whereabouts-region-relay", status: "ok" });
      }
      return json({ error: "not_found" }, 404);
    } catch (err) {
      logEvent({ event: "unhandled_error", message: String(err) });
      return json({ error: "internal_error" }, 500);
    }
  },
};
