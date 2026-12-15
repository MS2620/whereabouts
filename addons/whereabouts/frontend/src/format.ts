/**
 * Formatting helpers. Backend timestamps are UTC Unix seconds; the UI renders
 * them in the Europe/London timezone because every trip is a UK drive.
 */

const LONDON = "Europe/London";

const timeFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: LONDON,
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const dateFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: LONDON,
  weekday: "short",
  day: "numeric",
  month: "short",
});

const longDateFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: LONDON,
  weekday: "long",
  day: "numeric",
  month: "long",
});

const partsFmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: LONDON,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

/** YYYY-MM-DD for a UTC timestamp, interpreted in the UK calendar. */
export function ukDateString(unixSeconds: number): string {
  const parts = partsFmt.formatToParts(new Date(unixSeconds * 1000));
  const y = parts.find((p) => p.type === "year")?.value ?? "1970";
  const m = parts.find((p) => p.type === "month")?.value ?? "01";
  const d = parts.find((p) => p.type === "day")?.value ?? "01";
  return `${y}-${m}-${d}`;
}

export function todayUk(): string {
  return ukDateString(Math.floor(Date.now() / 1000));
}

export function formatTime(unixSeconds: number | null | undefined): string {
  if (!unixSeconds) return "—";
  return timeFmt.format(new Date(unixSeconds * 1000));
}

export function formatDate(unixSeconds: number): string {
  return dateFmt.format(new Date(unixSeconds * 1000));
}

export function formatLongDate(date: string): string {
  const [y, m, d] = date.split("-").map(Number);
  if (!y || !m || !d) return date;
  // Noon UTC avoids DST edge snap-back into the previous day.
  return longDateFmt.format(new Date(Date.UTC(y, m - 1, d, 12)));
}

export function shiftDate(date: string, deltaDays: number): string {
  const [y, m, d] = date.split("-").map(Number);
  if (!y || !m || !d) return date;
  const t = new Date(Date.UTC(y, m - 1, d, 12));
  t.setUTCDate(t.getUTCDate() + deltaDays);
  return t.toISOString().slice(0, 10);
}

export function formatDuration(totalSeconds: number | null | undefined): string {
  if (totalSeconds === null || totalSeconds === undefined || !Number.isFinite(totalSeconds)) return "—";
  const s = Math.max(0, Math.round(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h > 0) return `${h} hr ${m} min`;
  if (m > 0) return `${m} min`;
  return `${s} s`;
}

export function formatDurationShort(totalSeconds: number | null | undefined): string {
  if (totalSeconds === null || totalSeconds === undefined || !Number.isFinite(totalSeconds)) return "—";
  const s = Math.max(0, Math.round(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h > 0) return m ? `${h}h ${m}m` : `${h}h`;
  return `${m}m`;
}

/** Metres -> miles, one decimal place for trips, whole for short hops. */
export function formatMiles(metres: number | null | undefined): string {
  if (metres === null || metres === undefined || !Number.isFinite(metres)) return "—";
  const miles = metres / 1609.344;
  if (miles >= 100) return `${Math.round(miles)} mi`;
  return `${miles.toFixed(1)} mi`;
}

export function formatMilesNumber(metres: number | null | undefined): string {
  if (metres === null || metres === undefined || !Number.isFinite(metres)) return "—";
  const miles = metres / 1609.344;
  if (miles >= 100) return `${Math.round(miles)}`;
  return miles.toFixed(1);
}

export function formatMph(mph: number | null | undefined): string {
  if (mph === null || mph === undefined || !Number.isFinite(mph)) return "—";
  return `${Math.round(mph)} mph`;
}

export function formatPct(value: number): string {
  if (!Number.isFinite(value)) return "—";
  return value >= 10 ? `${Math.round(value)}%` : `${value.toFixed(1)}%`;
}

/** "Home · 7 hr" style dwell pill. */
export function formatDwell(placeEnteredAt: number | null | undefined, now: number): string {
  if (!placeEnteredAt) return "";
  const seconds = Math.max(0, now - placeEnteredAt);
  if (seconds < 60) return "Just arrived";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min`;
  const hours = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  if (hours < 24) return mins ? `${hours} hr ${mins} min` : `${hours} hr`;
  const days = Math.floor(hours / 24);
  return `${days} d ${hours % 24} hr`;
}

export function initials(name: string): string {
  const cleaned = name.trim();
  if (!cleaned) return "?";
  const parts = cleaned.split(/\s+/);
  if (parts.length === 1) return parts[0].slice(0, 1).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

/** Compass bearing -> 8-point cardinal direction. */
export function cardinal(bearingDeg: number | null | undefined): string {
  if (bearingDeg === null || bearingDeg === undefined || !Number.isFinite(bearingDeg)) return "";
  const names = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  const idx = Math.round((((bearingDeg % 360) + 360) % 360) / 45) % 8;
  return names[idx];
}

export function relativeAge(unixSeconds: number | null | undefined, now: number): string {
  if (!unixSeconds) return "No signal";
  const age = Math.max(0, now - unixSeconds);
  if (age < 60) return "Live";
  if (age < 3600) return `${Math.floor(age / 60)} min ago`;
  if (age < 86400) return `${Math.floor(age / 3600)} hr ago`;
  return `${Math.floor(age / 86400)} d ago`;
}
