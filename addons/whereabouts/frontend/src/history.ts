/**
 * Trip History tab: per-person device chips, UK date picker, and trip cards
 * carrying route, road mileage, duration and event badges.
 */
import {
  api,
  roadSummaryOf,
  type DeviceLive,
  type TripSummary,
} from "./api";
import { el, icon, clear } from "./store";
import {
  formatDate,
  formatDurationShort,
  formatLongDate,
  formatTime,
  shiftDate,
  todayUk,
  initials,
  formatPct,
} from "./format";
import { formatDistanceNumber, formatSpeed, getUnits } from "./units";
import { TRAVEL, travelMode } from "./travel";

export interface HistoryState {
  devices: DeviceLive[];
  deviceId: number | null;
  date: string;
  trips: TripSummary[] | null;
  loading: boolean;
  error: string | null;
  selectedTripId: number | null;
}

export interface HistoryCallbacks {
  onSelectDevice(deviceId: number): void;
  onSelectDate(date: string): void;
  onOpenTrip(tripId: number, summary: TripSummary): void;
  onNeedDevices(): void;
  onRefresh?(): void;
}

export class HistoryView {
  readonly root: HTMLElement;
  private state: HistoryState;
  private callbacks: HistoryCallbacks;
  private deviceColors: Map<number, string>;
  private abort: AbortController | null = null;
  private requestSeq = 0;

  constructor(
    devices: DeviceLive[],
    deviceColors: Map<number, string>,
    callbacks: HistoryCallbacks,
  ) {
    this.callbacks = callbacks;
    this.deviceColors = deviceColors;
    this.state = {
      devices,
      deviceId: devices[0]?.id ?? null,
      date: todayUk(),
      trips: null,
      loading: false,
      error: null,
      selectedTripId: null,
    };
    this.root = el("div", { class: "stack" });
    this.render();
  }

  setDevices(devices: DeviceLive[], colors: Map<number, string>): void {
    this.deviceColors = colors;
    const signature = devices.map((d) => `${d.id}:${d.name}`).join("|");
    const units = getUnits();
    if (signature === this.deviceSignature && units === this.unitsSignature) return;
    this.deviceSignature = signature;
    this.unitsSignature = units;
    const previousId = this.state.deviceId;
    const changedDevice =
      previousId === null || !devices.some((d) => d.id === previousId);
    this.state.devices = devices;
    if (changedDevice) {
      this.state.deviceId = devices[0]?.id ?? null;
      this.state.trips = null;
    }
    this.render();
    if (changedDevice) void this.load();
  }

  private deviceSignature = "";
  private unitsSignature = "";

  get selectedDeviceId(): number | null {
    return this.state.deviceId;
  }


  setSelectedTrip(tripId: number | null): void {
    this.state.selectedTripId = tripId;
    this.renderTrips();
  }

  /** Load trips for the current device + date. */
  async load(): Promise<void> {
    const { deviceId, date } = this.state;
    if (deviceId === null) {
      this.state.trips = null;
      this.renderTrips();
      return;
    }
    this.abort?.abort();
    const controller = new AbortController();
    this.abort = controller;
    const requestId = ++this.requestSeq;
    this.state.loading = true;
    this.state.error = null;
    this.renderTrips();
    try {
      const trips = await api.tripsForDate(deviceId, date, controller.signal);
      if (this.state.deviceId !== deviceId || this.state.date !== date) return;
      this.state.trips = trips;
    } catch (error) {
      if ((error as Error).name === "AbortError") return;
      this.state.trips = null;
      this.state.error = describe(error);
    } finally {
      if (requestId === this.requestSeq && this.state.deviceId === deviceId && this.state.date === date) {
        this.state.loading = false;
        this.renderTrips();
      }
    }
  }

  private render(): void {
    clear(this.root);
    if (this.state.devices.length === 0) {
      const empty = el("div", { class: "empty" });
      const iconBox = el("div", { class: "empty-icon" });
      iconBox.append(icon("history", 24));
      empty.append(
        iconBox,
        el("h3", { text: "No phones yet" }),
        el("p", { text: "Add a device to start recording trips." }),
      );
      const button = el("button", { class: "btn primary", type: "button" });
      button.append(icon("plus", 18), document.createTextNode("Add a phone"));
      button.addEventListener("click", () => this.callbacks.onNeedDevices());
      empty.append(button);
      this.root.append(empty);
      return;
    }

    // Device chips.
    const chips = el("div", { class: "device-tabs", role: "tablist", "aria-label": "Person" });
    for (const device of this.state.devices) {
      const chip = el("button", {
        class: "chip",
        type: "button",
        role: "tab",
        "aria-pressed": device.id === this.state.deviceId ? "true" : "false",
      });
      const avatar = el("span", { class: "chip-avatar", text: initials(device.name) });
      avatar.style.background = this.deviceColors.get(device.id) ?? "#257de0";
      chip.append(avatar, document.createTextNode(device.name));
      chip.addEventListener("click", () => {
        if (device.id === this.state.deviceId) return;
        this.state.deviceId = device.id;
        this.state.trips = null;
        this.callbacks.onSelectDevice(device.id);
        this.render();
        void this.load();
      });
      chips.append(chip);
    }

    // Date picker row.
    const dateBar = el("div", { class: "date-bar" });
    const prev = navButton("chevron-left", "Previous day", () => this.changeDate(-1));
    const next = navButton("chevron-right", "Next day", () => this.changeDate(1));
    const today = todayUk();
    next.disabled = this.state.date >= today;

    const dateDisplay = el("div", { class: "date-display" });
    dateDisplay.append(icon("clock", 16), document.createTextNode(formatLongDate(this.state.date)));
    const dateInput = el("input", {
      type: "date",
      "aria-label": "Choose trip date",
      max: today,
      value: this.state.date,
    }) as HTMLInputElement;
    dateInput.addEventListener("change", () => {
      const value = dateInput.value;
      if (!value) return;
      if (value > todayUk()) {
        dateInput.value = this.state.date;
        return;
      }
      this.state.date = value;
      this.state.trips = null;
      this.callbacks.onSelectDate(value);
      this.render();
      void this.load();
    });
    dateDisplay.append(dateInput);
    dateBar.append(prev, dateDisplay, next);

    const tripsHost = el("div", { class: "stack" });
    this.tripsHost = tripsHost;

    const listHead = el("div", { class: "section-title" });
    listHead.append(document.createTextNode("Trips"));
    const refresh = el("button", { class: "link-btn", type: "button" });
    refresh.append(icon("refresh", 13), document.createTextNode("Refresh"));
    refresh.addEventListener("click", () => {
      this.callbacks.onRefresh?.();
      void this.load();
    });
    listHead.append(refresh);

    this.root.append(chips, dateBar, listHead, tripsHost);
    this.renderTrips();
  }

  private tripsHost: HTMLElement | null = null;

  private changeDate(delta: number): void {
    const next = shiftDate(this.state.date, delta);
    if (next > todayUk()) return;
    this.state.date = next;
    this.state.trips = null;
    this.callbacks.onSelectDate(next);
    this.render();
    void this.load();
  }

  private renderTrips(): void {
    const host = this.tripsHost;
    if (!host) return;
    clear(host);
    if (this.state.loading) {
      host.append(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
      return;
    }
    if (this.state.error) {
      const banner = el("div", { class: "error-banner", role: "alert" });
      banner.append(icon("warning", 18), el("span", { text: this.state.error }));
      const retry = el("button", { class: "btn", type: "button" });
      retry.append(icon("refresh", 18), document.createTextNode("Retry"));
      retry.addEventListener("click", () => void this.load());
      host.append(banner, retry);
      return;
    }
    const trips = this.state.trips;
    if (!trips) return;
    if (trips.length === 0) {
      const empty = el("div", { class: "empty" });
      const iconBox = el("div", { class: "empty-icon" });
      iconBox.append(icon("car", 24));
      empty.append(
        iconBox,
        el("h3", { text: "No trips on this day" }),
        el("p", { text: `${formatLongDate(this.state.date)} has no recorded trips for this phone.` }),
      );
      host.append(empty);
      return;
    }

    const sorted = [...trips].sort((a, b) => (b.started_at ?? 0) - (a.started_at ?? 0));
    const totalTrips = sorted.length;
    const totalDistance = sorted.reduce(
      (sum, trip) => sum + (trip.road_distance_m ?? trip.raw_distance_m ?? 0),
      0,
    );
    const totalDuration = sorted.reduce((sum, trip) => sum + (trip.total_duration_s ?? 0), 0);
    const summary = el("div", { class: "trip-stats", style: "padding:0 2px" });
    summary.append(
      el("span", {
        class: "stat",
        text: `${totalTrips} trip${totalTrips === 1 ? "" : "s"} · ${formatDistanceNumber(totalDistance)} ${distanceUnit()} · ${formatDurationShort(totalDuration)}`,
      }),
    );
    const list = el("div", { class: "stack" });
    for (const trip of sorted) list.append(this.tripCard(trip));
    host.append(summary, list);
  }

  private tripCard(trip: TripSummary): HTMLElement {
    const card = el("button", {
      class: "trip-card",
      type: "button",
      "aria-current": trip.id === this.state.selectedTripId ? "true" : "false",
    });

    const mode = travelMode(trip.travel_mode);
    const route = el("div", { class: "trip-route-line" });
    route.append(
      el("span", { class: "place", text: trip.start_place ?? "Origin" }),
      el("span", { class: "arrow", text: "→" }),
      el("span", { class: "place", text: trip.end_place ?? "Destination" }),
    );

    const distance = trip.road_distance_m ?? trip.raw_distance_m;
    const speedLabel = trip.avg_moving_mph !== null ? "avg" : trip.max_speed_mph !== null ? "max" : undefined;
    const stats = el("div", { class: "trip-stats" });
    stats.append(
      statItem("route", `${formatDistanceNumber(distance)} ${distanceUnit()}`),
      statItem("clock", formatDurationShort(trip.total_duration_s)),
      ...(mode === "pedestrian" ? [] : [statItem("speed", formatSpeed(trip.avg_moving_mph ?? trip.max_speed_mph), speedLabel)]),
    );

    const badges = el("div", { class: "event-badges" });
    const speeding = trip.speeding_event_count ?? 0;
    const brake = trip.harsh_brake_count ?? 0;
    const accel = trip.rapid_accel_count ?? 0;
    if (mode === "auto" && speeding > 0) badges.append(badge("speed", `warning`, `${speeding} speeding`));
    if (mode === "auto" && brake > 0) badges.append(badge("brake", `brake`, `${brake} harsh brake${brake === 1 ? "" : "s"}`));
    if (mode === "auto" && accel > 0) badges.append(badge("accel", `accel`, `${accel} rapid accel`));
    const status = String(trip.status ?? "").toLowerCase();
    if (status === "match_failed") {
      badges.append(badge("speed", "warning", "Not matched"));
    } else if (status === "unmatched") {
      badges.append(el("span", { class: "pill", text: "GPS only" }));
    } else if (status === "active" || status === "finalising") {
      badges.append(badge("speed", "clock", "In progress"));
    }
    if (
      trip.match_confidence !== null &&
      trip.match_confidence < 0.6 &&
      status !== "match_failed" &&
      status !== "unmatched"
    ) {
      badges.append(badge("speed", "warning", `${formatPct(trip.match_confidence * 100)} matched`));
    }
    if (badges.childElementCount === 0 && mode === "auto") {
      badges.append(el("span", { class: "pill", text: "No events" }));
    }

    const summary = roadSummaryOf(trip);
    if (summary.length > 0) {
      const top = [...summary].sort((a, b) => b.length_m - a.length_m).slice(0, 2);
      const text = top
        .map((entry) => `${entry.road_name || "Unnamed road"} (${formatPct(entry.percentage)})`)
        .join(" and ");
      const note = el("div", { class: "device-sub" });
      note.append(el("span", { class: "ellipsis", text: `via ${text}` }));
      card.append(route, stats, badges, note);
    } else {
      card.append(route, stats, badges);
    }

    const time = el("div", { class: "device-sub" });
    const endLabel = trip.ended_at
      ? formatTime(trip.ended_at)
      : String(trip.status).toLowerCase() === "active"
        ? "now"
        : "—";
    time.append(
      icon(TRAVEL[mode].icon, 14),
      el("span", {
        text: `${TRAVEL[mode].trip} · ${formatTime(trip.started_at)} – ${endLabel} · ${formatDate(trip.started_at)}`,
      }),
    );
    card.prepend(time);

    card.addEventListener("click", () => this.callbacks.onOpenTrip(trip.id, trip));
    return card;
  }
}

function distanceUnit(): string {
  return getUnits() === "metric" ? "km" : "mi";
}

function statItem(iconName: Parameters<typeof icon>[0], value: string, suffix?: string): HTMLElement {
  const span = el("span", { class: "stat" });
  span.append(icon(iconName, 14), document.createTextNode(suffix ? `${suffix} ${value}` : value));
  return span;
}

function badge(kind: "speed" | "brake" | "accel", iconName: Parameters<typeof icon>[0], text: string): HTMLElement {
  const span = el("span", { class: `event-badge ${kind}` });
  span.append(icon(iconName, 13), document.createTextNode(text));
  return span;
}

function navButton(iconName: "chevron-left" | "chevron-right", label: string, onClick: () => void): HTMLButtonElement {
  const button = el("button", { class: "date-nav", type: "button", "aria-label": label });
  button.append(icon(iconName, 18));
  button.addEventListener("click", onClick);
  return button;
}

function describe(error: unknown): string {
  if (error instanceof Error) {
    if (/HTTP 404/.test(error.message)) return "No trips endpoint on the backend yet.";
    return error.message;
  }
  return String(error);
}
