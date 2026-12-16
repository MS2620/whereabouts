/**
 * Relative-only API client. Every URL is resolved against the current document
 * so the UI works unchanged behind the Home Assistant Ingress path prefix.
 */

function baseUrl(): URL {
  // Ingress URLs are normally served with a trailing slash; normalise anyway so
  // a missing slash can never make a relative request escape the ingress path.
  const base = new URL(document.baseURI);
  if (!base.pathname.endsWith("/")) {
    const last = base.pathname.slice(base.pathname.lastIndexOf("/") + 1);
    if (last.includes(".")) {
      // index.html / equivalent: drop the file segment.
      base.pathname = base.pathname.slice(0, base.pathname.lastIndexOf("/") + 1);
    } else {
      base.pathname += "/";
    }
  }
  return base;
}

const BASE = baseUrl();

/** Resolve an API-relative path (no leading slash) against the document base. */
export function apiUrl(path: string): string {
  return new URL(path.replace(/^\/+/, ""), BASE).href;
}

/** WebSocket URL derived from window.location, never hard-coded. */
export function wsUrl(path: string): string {
  const url = new URL(path.replace(/^\/+/, ""), BASE);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly data?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const REQUEST_TIMEOUT_MS = 15_000;

/** fetch with a hard timeout plus optional caller cancellation. */
async function request(path: string, init: RequestInit, external?: AbortSignal): Promise<Response> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(new Error("Request timed out")), REQUEST_TIMEOUT_MS);
  const onAbort = () => controller.abort(external?.reason);
  external?.addEventListener("abort", onAbort, { once: true });
  try {
    const res = await fetch(apiUrl(path), { ...init, signal: controller.signal });
    if (!res.ok) {
      let data: unknown;
      try {
        data = await res.json();
      } catch {
        data = undefined;
      }
      const detail =
        data && typeof data === "object" && "detail" in data && typeof (data as { detail?: unknown }).detail === "string"
          ? (data as { detail: string }).detail
          : "";
      throw new ApiError(`${path} -> HTTP ${res.status}${detail ? `: ${detail}` : ""}`, res.status, data);
    }
    return res;
  } finally {
    window.clearTimeout(timer);
    external?.removeEventListener("abort", onAbort);
  }
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await request(
    path,
    {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
    },
    signal,
  );
  return (await res.json()) as T;
}

async function sendJson<T>(path: string, method: string, body?: unknown): Promise<T> {
  const res = await request(path, {
    method,
    headers: {
      Accept: "application/json",
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  // A 202 re-match may return an empty (or non-JSON) body; treat that as success.
  const text = await res.text();
  if (!text) return {} as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    return {} as T;
  }
}

async function postJson<T>(path: string, body?: unknown): Promise<T> {
  return sendJson<T>(path, "POST", body);
}

async function putJson<T>(path: string, body: unknown): Promise<T> {
  return sendJson<T>(path, "PUT", body);
}

async function deleteVoid(path: string): Promise<void> {
  await request(path, {
    method: "DELETE",
    headers: { Accept: "application/json" },
    credentials: "same-origin",
  });
}

/* ------------------------------------------------------------------ */
/* Shared contract types (UTC Unix seconds, integer IDs, JSON decoded) */
/* ------------------------------------------------------------------ */

/** A JSON column the backend already decoded server-side. */
export type DecodedJson<T> = T | string;

export interface RoadSummaryEntry {
  road_name: string;
  length_m: number;
  percentage: number;
}

export interface Place {
  id: number;
  source?: "ha_zone" | "custom";
  ha_entity_id?: string | null;
  name: string;
  lat: number;
  lon: number;
  radius_m?: number;
  icon?: string | null;
}

export interface DeviceLive {
  id: number;
  name: string;
  /** Device dict fields come from page 8; optional keys may be absent. */
  state: "PARKED" | "MOVING" | "DWELL_PENDING" | string;
  travel_mode?: string | null;
  last_lat: number | null;
  last_lon: number | null;
  last_snapped_lat?: number | null;
  last_snapped_lon?: number | null;
  last_bearing?: number | null;
  last_road_name?: string | null;
  last_speed_mph?: number | null;
  speed_limit_mph?: number | null;
  last_place_name?: string | null;
  place_entered_at?: number | null;
  battery_pct?: number | null;
  is_charging?: boolean | null;
  last_seen_ts?: number | null;
  avatar_url?: string | null;
  ha_person_entity?: string | null;
  trail: Array<[number, number]>;
}

export type MapMode = "online" | "offline";
export type ValhallaMode = "local" | "remote" | "off";
export type RemoteApiKeyMode = "query_api_key" | "bearer" | "x_api_key";
export type RegionInstallSource = "auto" | "hosted" | "cloud_build" | "local_build";

export interface MapJob {
  id: string;
  kind: "install_region" | "extract_pmtiles" | "upload_valhalla" | string;
  region_id: string | null;
  stage: string;
  message: string;
  eta_text: string;
  progress_pct: number | null;
  bytes_done: number;
  bytes_total: number;
  status: "running" | "completed" | "failed" | "cancelled" | string;
  error: string | null;
  started_at: number;
  updated_at: number;
}

export interface MapConfig {
  map_mode: MapMode;
  online_style_url: string;
  pmtiles_available: boolean;
  pmtiles_version: number;
  valhalla_mode: ValhallaMode;
  valhalla_ready: boolean;
  valhalla_state: string;
  remote_live_matching: boolean;
  selected_region_id: string | null;
  installed_valhalla_region: string | null;
  installed_pmtiles_region: string | null;
  pending_rematch_count: number;
  active_job: MapJob | null;
  default_center: { center: [number, number]; zoom: number };
}

export interface MapConfigFull {
  installed_region_names?: Record<string, string>;
  settings: {
    map_mode: MapMode | null;
    online_style_url: string;
    valhalla_mode: ValhallaMode | null;
    remote_valhalla_url: string;
    has_remote_api_key: boolean;
    remote_api_key_mode: RemoteApiKeyMode;
    remote_live_matching: boolean;
    selected_region_id: string | null;
    installed_valhalla_region: string | null;
    installed_pmtiles_region: string | null;
    pmtiles_version: number;
    setup_dismissed: boolean;
  };
  effective_map_mode: MapMode;
  effective_valhalla_mode: ValhallaMode;
  valhalla_status: {
    state: string;
    ready: boolean;
    url: string;
    tiles_path: string | null;
    tiles_bytes: number | null;
    error: string;
    pid: number | null;
  };
  host_capabilities: {
    total_ram_gb: number | null;
    available_ram_gb: number | null;
    free_disk_gb: number;
    has_valhalla_builder: boolean;
    has_pmtiles_cli: boolean;
    has_zstd: boolean;
  };
  pmtiles_available: boolean;
  pmtiles_bytes: number | null;
  valhalla_tiles_bytes: number | null;
  pending_rematch_count: number;
  suggested_regions: Array<{ id: string; name: string; continent: string }>;
  catalog_configured: boolean;
  worker_configured: boolean;
  active_job: MapJob | null;
  default_center: { center: [number, number]; zoom: number };
}

export interface RegionItem {
  id: string;
  name: string;
  continent: string;
  parent: string | null;
  bbox: [number, number, number, number];
  est_pbf_mb: number;
  est_ram_gb: number;
  seed_popular: boolean;
  hosted: boolean;
  hosted_bytes: number | null;
  built_at: string | null;
  cloud_status: "ready" | "building" | "queued" | null;
  can_build_locally: boolean;
  local_build_reason: string | null;
  installed_valhalla: boolean;
  installed_pmtiles: boolean;
}

export interface MapsRegionsResponse {
  regions: RegionItem[];
  suggested_region_ids: string[];
  catalog_error: string | null;
}

export interface InstallRegionRequest {
  region_id: string;
  source: RegionInstallSource;
  also_extract_pmtiles: boolean;
  confirm_cloud_request: boolean;
}

export interface MapsConfigUpdate {
  map_mode?: MapMode;
  online_style_url?: string;
  valhalla_mode?: ValhallaMode;
  remote_valhalla_url?: string;
  remote_valhalla_api_key?: string;
  clear_remote_api_key?: boolean;
  remote_api_key_mode?: RemoteApiKeyMode;
  remote_live_matching?: boolean;
  setup_dismissed?: boolean;
}

export interface AppSettingsValues {
  units: "imperial" | "metric";
  speed_tolerance_pct: number;
  speed_tolerance_mph: number;
  trip_dwell_seconds: number;
  zone_dwell_seconds: number;
  harsh_brake_mps2: number;
  rapid_accel_mps2: number;
}

export interface AppSettingsResponse {
  values: AppSettingsValues;
  overrides: { [K in keyof AppSettingsValues]: AppSettingsValues[K] | null };
  defaults: AppSettingsValues;
}

export interface AppSettingsUpdate {
  units?: "imperial" | "metric" | null;
  speed_tolerance_pct?: number | null;
  speed_tolerance_mph?: number | null;
  trip_dwell_seconds?: number | null;
  zone_dwell_seconds?: number | null;
  harsh_brake_mps2?: number | null;
  rapid_accel_mps2?: number | null;
  reset_all?: boolean;
}

export interface LiveSnapshot {
  devices: DeviceLive[];
  places: Place[];
  units: "imperial" | "metric" | string;
  map_config?: MapConfig;
}

export interface TripEdge {
  id: number;
  trip_id: number;
  seq: number;
  way_id: number | null;
  road_name: string | null;
  road_class: string | null;
  length_m: number;
  speed_limit_mph: number | null;
  speed_limit_source: "posted" | "inferred" | string | null;
  avg_observed_mph: number | null;
  max_observed_mph: number | null;
  begin_shape_idx: number | null;
  end_shape_idx: number | null;
}

export interface DrivingEvent {
  id: number;
  trip_id: number;
  ts_utc: number;
  event_type: "speeding" | "harsh_brake" | "rapid_accel" | string;
  lat: number;
  lon: number;
  road_name: string | null;
  observed_mph: number | null;
  limit_mph: number | null;
  accel_mps2: number | null;
  duration_s: number | null;
  severity: string | null;
}

export interface TripPoint {
  id: number;
  device_id?: number;
  ts_utc: number;
  lat: number;
  lon: number;
  accuracy_m: number | null;
  speed_mps: number | null;
  speed_mph?: number | null;
  bearing_deg: number | null;
  altitude_m?: number | null;
  activity?: string | null;
  battery_pct?: number | null;
  is_valid?: number | boolean | null;
  reject_reason?: string | null;
  speed_limit_mph: number | null;
}

export interface TripSummary {
  id: number;
  device_id: number;
  status: string;
  travel_mode?: string | null;
  started_at: number;
  ended_at: number | null;
  start_place: string | null;
  end_place: string | null;
  start_lat: number | null;
  start_lon: number | null;
  end_lat: number | null;
  end_lon: number | null;
  road_distance_m: number | null;
  raw_distance_m: number | null;
  total_duration_s: number | null;
  moving_duration_s: number | null;
  stopped_duration_s: number | null;
  avg_moving_mph: number | null;
  max_speed_mph: number | null;
  speeding_event_count: number | null;
  harsh_brake_count: number | null;
  rapid_accel_count: number | null;
  road_summary_json: DecodedJson<RoadSummaryEntry[]> | null;
  match_confidence: number | null;
  matched_polyline6?: string | null;
}

export interface TripDetail {
  trip: TripSummary & {
    matched_polyline6?: string | null;
    lead_in_geojson?: DecodedJson<GeoJSON.GeoJSON | null>;
    lead_out_geojson?: DecodedJson<GeoJSON.GeoJSON | null>;
  };
  edges: TripEdge[];
  events: DrivingEvent[];
  points: TripPoint[];
}

export interface NewDevice {
  id: number;
  token: string;
}

/* ------------------------------ calls ----------------------------- */

export const api = {
  live: async (signal?: AbortSignal): Promise<LiveSnapshot> => {
    const raw = await getJson<Partial<LiveSnapshot> & { trail?: Array<[number, number]> }>(
      "api/live",
      signal,
    );
    const topLevelTrail = Array.isArray(raw.trail) ? raw.trail : null;
    const devices = (Array.isArray(raw.devices) ? raw.devices : []).map((device) => {
      const trail = Array.isArray(device.trail)
        ? device.trail
        : topLevelTrail && (raw.devices?.length ?? 0) === 1
          ? topLevelTrail
          : [];
      return {
        ...device,
        name: String(device.name ?? `Device ${device.id}`),
        state: String(device.state ?? "PARKED").toUpperCase(),
        last_lat: numberOrNull(device.last_lat),
        last_lon: numberOrNull(device.last_lon),
        last_snapped_lat: numberOrNull(device.last_snapped_lat),
        last_snapped_lon: numberOrNull(device.last_snapped_lon),
        last_bearing: numberOrNull(device.last_bearing),
        last_speed_mph: numberOrNull(device.last_speed_mph),
        speed_limit_mph: numberOrNull(device.speed_limit_mph),
        battery_pct: numberOrNull(device.battery_pct),
        place_entered_at: numberOrNull(device.place_entered_at),
        last_seen_ts: numberOrNull(device.last_seen_ts),
        is_charging:
          device.is_charging === true ||
          (typeof device.is_charging === "number" && device.is_charging !== 0),
        trail: normaliseTrail(trail),
      };
    });
    return {
      devices,
      places: Array.isArray(raw.places) ? raw.places : [],
      units: raw.units === "metric" ? "metric" : "imperial",
      ...(raw.map_config ? { map_config: raw.map_config } : {}),
    };
  },
  tripsForDate: async (
    deviceId: number,
    date: string,
    signal?: AbortSignal,
  ): Promise<TripSummary[]> => {
    const raw = await getJson<unknown>(
      `api/trips?device_id=${encodeURIComponent(String(deviceId))}&date=${encodeURIComponent(date)}`,
      signal,
    );
    if (Array.isArray(raw)) return raw as TripSummary[];
    if (raw && typeof raw === "object" && Array.isArray((raw as { trips?: unknown }).trips)) {
      return (raw as { trips: TripSummary[] }).trips;
    }
    return [];
  },
  trip: async (tripId: number, signal?: AbortSignal): Promise<TripDetail> => {
    const raw = await getJson<Partial<TripDetail>>(`api/trips/${tripId}`, signal);
    if (!raw || typeof raw !== "object" || !raw.trip) {
      throw new ApiError(`api/trips/${tripId} returned no trip`, 500);
    }
    return {
      trip: raw.trip,
      edges: Array.isArray(raw.edges) ? raw.edges : [],
      events: Array.isArray(raw.events) ? raw.events : [],
      points: Array.isArray(raw.points) ? raw.points : [],
    };
  },
  rematch: (tripId: number) => postJson<{ ok?: boolean }>(`api/trips/${tripId}/rematch`),
  settings: () => getJson<AppSettingsResponse>("api/settings"),
  updateSettings: (patch: AppSettingsUpdate) => putJson<AppSettingsResponse>("api/settings", patch),
  mapsConfig: () => getJson<MapConfigFull>("api/maps/config"),
  updateMapsConfig: (patch: MapsConfigUpdate) => putJson<MapConfigFull>("api/maps/config", patch),
  mapsRegions: async (): Promise<MapsRegionsResponse> => {
    const raw = await getJson<Partial<MapsRegionsResponse>>("api/maps/regions");
    return {
      regions: Array.isArray(raw.regions) ? raw.regions : [],
      suggested_region_ids: Array.isArray(raw.suggested_region_ids) ? raw.suggested_region_ids : [],
      catalog_error: raw.catalog_error ?? null,
    };
  },
  installRegion: (body: InstallRegionRequest) => postJson<{ job: MapJob }>("api/maps/install", body),
  extractPmtiles: (regionId: string) =>
    postJson<{ job: MapJob }>("api/maps/extract-pmtiles", { region_id: regionId }),
  uploadValhalla: async (file: File): Promise<{ ok: boolean; bytes: number }> => {
    const res = await fetch(apiUrl("api/maps/upload-valhalla"), {
      method: "POST",
      body: file,
      headers: { "X-Filename": file.name, Accept: "application/json" },
      credentials: "same-origin",
    });
    if (!res.ok) {
      let detail = "";
      try {
        const data = (await res.json()) as { detail?: unknown };
        if (typeof data?.detail === "string") detail = data.detail;
      } catch {
        detail = "";
      }
      throw new ApiError(detail || `upload-valhalla -> HTTP ${res.status}`, res.status);
    }
    return (await res.json()) as { ok: boolean; bytes: number };
  },
  mapsJob: () => getJson<{ job: MapJob | null }>("api/maps/job"),
  cancelMapsJob: () =>
    postJson<{ cancelled: boolean; job: MapJob | null }>("api/maps/job/cancel"),
  rematchPending: () => postJson<{ queued: number }>("api/trips/rematch-pending"),
  addDevice: (name: string) => postJson<NewDevice>("api/devices", { name }),
  rotateToken: (deviceId: number) =>
    postJson<NewDevice>(`api/devices/${encodeURIComponent(String(deviceId))}/rotate-token`),
  deleteDevice: (deviceId: number) =>
    deleteVoid(`api/devices/${encodeURIComponent(String(deviceId))}`),
};

/* ---------------------------- helpers ----------------------------- */

/** Parse a JSON column that may already be decoded by the backend. */
export function decodeJson<T>(value: DecodedJson<T> | null | undefined, fallback: T): T {
  if (value === null || value === undefined) return fallback;
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value) as T;
  } catch {
    return fallback;
  }
}

/**
 * Only same-origin *relative* avatar URLs are rendered. Anything absolute or
 * scheme-bearing falls back to initials, keeping the UI external-call free and
 * Ingress-path safe.
 */
export function safeAvatarUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  if (url.startsWith("data:image/")) return url;
  // Same-origin absolute paths are fine (HA's own person pictures); protocol
  // relative and scheme-bearing URLs are rejected so nothing third-party loads.
  if (url.startsWith("//")) return null;
  if (/^(?:[a-z][a-z0-9+.-]*:)/i.test(url)) return null;
  return url;
}

function numberOrNull(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Keep only finite [lon, lat] pairs from a live trail payload. */
function normaliseTrail(trail: Array<[number, number]>): Array<[number, number]> {
  if (!Array.isArray(trail)) return [];
  return trail.filter(
    (point): point is [number, number] =>
      Array.isArray(point) &&
      point.length === 2 &&
      Number.isFinite(point[0]) &&
      Number.isFinite(point[1]),
  );
}

export function roadSummaryOf(trip: TripSummary): RoadSummaryEntry[] {
  const rows = decodeJson<RoadSummaryEntry[]>(trip.road_summary_json, []);
  if (!Array.isArray(rows)) return [];
  const normalised = rows
    .filter((row) => row && typeof row === "object")
    .map((row) => ({
      road_name: String(row.road_name ?? ""),
      length_m: Number(row.length_m) || 0,
      percentage: Number(row.percentage) || 0,
    }));
  for (const row of normalised) row.percentage = Math.max(0, Math.min(100, row.percentage));
  return normalised;
}
