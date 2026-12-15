/** Shared units preference from the live snapshot. */
export type Units = "imperial" | "metric";

let current: Units = "imperial";

export function setUnits(units: Units | string | undefined): void {
  current = units === "metric" ? "metric" : "imperial";
}

export function getUnits(): Units {
  return current;
}

export const MILE_M = 1609.344;

/** Convert an mph reading into the active display unit. */
export function speedValue(mph: number | null | undefined): number | null {
  if (mph === null || mph === undefined || !Number.isFinite(mph)) return null;
  return current === "metric" ? mph * 1.609344 : mph;
}

export function speedUnitLabel(): string {
  return current === "metric" ? "km/h" : "mph";
}

/** Convert metres into the active display unit's value. */
export function distanceValue(metres: number | null | undefined): number | null {
  if (metres === null || metres === undefined || !Number.isFinite(metres)) return null;
  return current === "metric" ? metres / 1000 : metres / MILE_M;
}

export function distanceUnitLabel(): string {
  return current === "metric" ? "km" : "mi";
}

/** mph value from a raw m/s reading. */
export function mpsToMph(mps: number | null | undefined): number | null {
  if (mps === null || mps === undefined || !Number.isFinite(mps)) return null;
  return mps * 2.2369362920544;
}

export function formatSpeed(mph: number | null | undefined): string {
  const v = speedValue(mph);
  if (v === null) return "—";
  return `${Math.round(v)} ${speedUnitLabel()}`;
}

export function formatSpeedNumber(mph: number | null | undefined): string {
  const v = speedValue(mph);
  if (v === null) return "—";
  return String(Math.round(v));
}

export function formatDistance(metres: number | null | undefined, digits?: number): string {
  const v = distanceValue(metres);
  if (v === null) return "—";
  const d = digits ?? (current === "metric" ? (v >= 10 ? 0 : 1) : v >= 100 ? 0 : 1);
  return `${v.toFixed(d)} ${distanceUnitLabel()}`;
}

export function formatDistanceNumber(metres: number | null | undefined): string {
  const v = distanceValue(metres);
  if (v === null) return "—";
  return (v >= 100 ? v.toFixed(0) : v.toFixed(1));
}

/** Observed mph from a trip point (prefers speed_mph, else Doppler m/s). */
export function pointMph(point: { speed_mph?: number | null; speed_mps?: number | null }): number | null {
  if (point.speed_mph !== null && point.speed_mph !== undefined && Number.isFinite(point.speed_mph)) {
    return point.speed_mph;
  }
  return mpsToMph(point.speed_mps ?? null);
}
