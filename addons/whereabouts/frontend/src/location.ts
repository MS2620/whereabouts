/**
 * Where a person is, shared by the Live cards and the map markers: the zone
 * they are in, otherwise the last matched road.
 */
import type { DeviceLive, Place } from "./api";
import { formatDwell } from "./format";

export interface DeviceLocation {
  kind: "zone" | "road";
  name: string;
}

export function deviceLocation(device: DeviceLive, places: Place[]): DeviceLocation | null {
  const zone = device.last_place_name?.trim() || nearestPlaceName(device, places);
  if (zone) return { kind: "zone", name: zone };
  const road = device.last_road_name?.trim();
  return road ? { kind: "road", name: road } : null;
}

/** "Home · 7 hr" in a zone, or just the road name (dwell only applies to zones). */
export function stationaryLabel(device: DeviceLive, location: DeviceLocation): string {
  // The backend times the place it reported, not one inferred from coordinates.
  if (location.kind !== "zone" || !device.last_place_name?.trim()) return location.name;
  const dwell = formatDwell(device.place_entered_at, Math.floor(Date.now() / 1000));
  return dwell ? `${location.name} · ${dwell}` : location.name;
}

/**
 * Uses the raw fix, as the backend does: the snapped position is only refreshed
 * while driving, so it can be out of date for someone who is parked.
 */
function nearestPlaceName(device: DeviceLive, places: Place[]): string | null {
  const lat = device.last_lat;
  const lon = device.last_lon;
  if (lat === null || lat === undefined || lon === null || lon === undefined) return null;
  let best: { name: string; d: number } | null = null;
  for (const place of places) {
    const radius = place.radius_m ?? 150;
    const d = haversineM(lat, lon, place.lat, place.lon);
    if (d <= radius && (!best || d < best.d)) best = { name: place.name, d };
  }
  return best?.name ?? null;
}

function haversineM(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const R = 6_371_000;
  const toRad = (deg: number) => (deg * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}
