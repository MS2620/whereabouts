/**
 * Live data feed. Primary transport is the WebSocket full-snapshot stream at
 * `ws`; if the socket cannot be established, falls back to polling
 * `api/live` so the map still updates behind a flaky Ingress proxy.
 */
import type { LiveSnapshot } from "./api";
import { api, wsUrl } from "./api";

export type LiveStatus = "connecting" | "open" | "polling" | "offline" | "error";

interface SnapshotWithTrail extends LiveSnapshot {
  trail?: Array<[number, number]>;
}

export interface LiveFeedHandlers {
  onSnapshot(snapshot: LiveSnapshot): void;
  onStatus(status: LiveStatus): void;
  onError(message: string): void;
}

const POLL_INTERVAL_MS = 15_000;
const RECONNECT_BASE_MS = 1_000;
const RECONNECT_MAX_MS = 15_000;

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

export class LiveFeed {
  private socket: WebSocket | null = null;
  private pollTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private attempts = 0;
  private stopped = false;
  private status: LiveStatus = "connecting";

  constructor(private handlers: LiveFeedHandlers) {}

  get currentStatus(): LiveStatus {
    return this.status;
  }

  start(): void {
    this.stopped = false;
    document.addEventListener("visibilitychange", this.onVisibility);
    window.addEventListener("online", this.onOnline);
    this.connect();
  }

  stop(): void {
    this.stopped = true;
    document.removeEventListener("visibilitychange", this.onVisibility);
    window.removeEventListener("online", this.onOnline);
    this.clearPoll();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.socket) {
      this.socket.onclose = null;
      this.socket.onerror = null;
      this.socket.onmessage = null;
      this.socket.close();
      this.socket = null;
    }
    this.setStatus("offline");
  }

  /** Ask for a one-shot refresh (used after re-match or add-device). */
  async refreshNow(): Promise<void> {
    try {
      const snapshot = await api.live();
      this.handlers.onSnapshot(snapshot);
    } catch (error) {
      this.handlers.onError(error instanceof Error ? error.message : String(error));
    }
  }

  private onVisibility = (): void => {
    if (document.visibilityState !== "visible") return;
    if (!this.socket && this.reconnectTimer === null) this.connect();
    void this.refreshNow();
  };

  private onOnline = (): void => {
    if (!this.socket && this.reconnectTimer === null) this.connect();
  };

  private connect(): void {
    if (this.stopped) return;
    this.setStatus(this.attempts === 0 ? "connecting" : "offline");
    let socket: WebSocket;
    try {
      socket = new WebSocket(wsUrl("ws"));
    } catch (error) {
      this.handlers.onError(error instanceof Error ? error.message : String(error));
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;

    socket.onopen = () => {
      this.attempts = 0;
      this.clearPoll();
      this.setStatus("open");
    };

    socket.onmessage = (event) => {
      if (typeof event.data !== "string") return;
      try {
        const parsed = JSON.parse(event.data) as SnapshotWithTrail;
        if (!parsed || !Array.isArray(parsed.devices)) return;
        const topLevelTrail = Array.isArray(parsed.trail) ? parsed.trail : null;
        this.handlers.onSnapshot({
          devices: parsed.devices.map((device) => ({
            ...device,
            state: String(device.state ?? "PARKED").toUpperCase(),
            is_charging: device.is_charging === true,
            trail: normaliseTrail(
              Array.isArray(device.trail)
                ? device.trail
                : topLevelTrail && parsed.devices.length === 1
                  ? topLevelTrail
                  : [],
            ),
          })),
          places: Array.isArray(parsed.places) ? parsed.places : [],
          units: parsed.units === "metric" ? "metric" : "imperial",
          map_config: parsed.map_config,
        });
        this.setStatus("open");
      } catch {
        /* Ignore non-JSON frames; the stream only carries full snapshots. */
      }
    };

    socket.onerror = () => {
      // onclose follows; status is handled there.
    };

    socket.onclose = () => {
      if (this.stopped) return;
      this.socket = null;
      this.setStatus("offline");
      this.startPolling();
      this.scheduleReconnect();
    };
  }

  private scheduleReconnect(): void {
    if (this.stopped || this.reconnectTimer !== null) return;
    this.attempts += 1;
    const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** Math.min(this.attempts, 4));
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  private startPolling(): void {
    if (this.pollTimer !== null || this.stopped) return;
    const tick = async () => {
      if (this.stopped) return;
      try {
        const snapshot = await api.live();
        this.handlers.onSnapshot(snapshot);
        if (!this.socket) this.setStatus("polling");
      } catch {
        /* keep polling; transient failures are expected */
      }
    };
    void tick();
    this.pollTimer = window.setInterval(tick, POLL_INTERVAL_MS);
  }

  private clearPoll(): void {
    if (this.pollTimer !== null) {
      window.clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private setStatus(status: LiveStatus): void {
    if (status === this.status) return;
    this.status = status;
    this.handlers.onStatus(status);
  }
}
