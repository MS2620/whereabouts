/**
 * Trip Inspector: full-width detail sheet with headline stats, speed-vs-limit
 * chart (with table twin), moving/stopped breakdown, road percentage breakdown,
 * solid/speed route toggle and the Re-match Trip action.
 */
import {
  api,
  roadSummaryOf,
  type DrivingEvent,
  type TripDetail,
  type TripSummary,
} from "./api";
import { el, icon, clear } from "./store";
import { SpeedChart } from "./chart";
import { formatDuration, formatLongDate, formatPct, formatTime } from "./format";
import {
  formatDistanceNumber,
  formatSpeed,
  formatSpeedNumber,
  distanceUnitLabel,
  speedUnitLabel,
} from "./units";
import type { RouteMode } from "./map";
import { STATUS, type Theme } from "./style";
import { TRAVEL, travelMode } from "./travel";
import { trapFocus } from "./focus";

export interface TripInspectorCallbacks {
  onClose(): void;
  onRouteMode(mode: RouteMode): void;
  onRematched(detail: TripDetail): void;
}

export class TripInspector {
  private overlay: HTMLElement | null = null;
  private chart: SpeedChart | null = null;
  private detail: TripDetail | null = null;
  private theme: Theme;
  private routeMode: RouteMode = "solid";
  private callbacks: TripInspectorCallbacks;
  private rematching = false;
  private releaseFocusTrap: (() => void) | null = null;

  constructor(theme: Theme, callbacks: TripInspectorCallbacks) {
    this.theme = theme;
    this.callbacks = callbacks;
  }

  setTheme(theme: Theme): void {
    this.theme = theme;
    if (this.overlay && this.detail) this.renderOverlay();
    else this.chart?.setTheme(theme);
  }

  refreshUnits(): void {
    if (this.overlay && this.detail) this.renderOverlay();
  }

  get isOpen(): boolean {
    return this.overlay !== null;
  }

  get currentDetail(): TripDetail | null {
    return this.detail;
  }

  get routeModeChoice(): RouteMode {
    return this.detail && travelMode(this.detail.trip.travel_mode) !== "auto" ? "solid" : this.routeMode;
  }

  showLoading(summary: TripSummary | null): void {
    this.dispose();
    this.detail = null;
    const overlay = this.buildOverlay();
    const sheet = overlay.querySelector<HTMLElement>(".detail-sheet");
    if (!sheet) return;
    clear(sheet);
    const head = el("div", { class: "detail-head" });
    const title = el("div", { class: "detail-title", text: summary ? routeTitle(summary) : "Trip" });
    const sub = el("div", { class: "detail-sub", text: "Loading matched route…" });
    head.append(title, sub, this.closeButton());
    const body = el("div", { class: "detail-body" });
    body.append(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
    sheet.append(head, body);
    this.mount(overlay);
  }

  showError(message: string): void {
    if (!this.overlay) return;
    const sheet = this.overlay.querySelector<HTMLElement>(".detail-sheet");
    const body = sheet?.querySelector<HTMLElement>(".detail-body");
    if (!body) return;
    clear(body);
    const banner = el("div", { class: "error-banner", role: "alert" });
    banner.append(icon("warning", 18), el("span", { text: message }));
    const close = el("button", { class: "btn", type: "button", text: "Close" });
    close.addEventListener("click", () => this.close());
    body.append(banner, close);
  }

  show(detail: TripDetail): void {
    this.close(false);
    this.detail = detail;
    this.renderOverlay();
  }

  close(notify = true): void {
    this.dispose();
    this.detail = null;
    if (notify) this.callbacks.onClose();
  }

  setRouteMode(mode: RouteMode): void {
    this.routeMode = mode;
    const toggle = this.overlay?.querySelector<HTMLElement>(".segmented");
    if (toggle) {
      for (const button of toggle.querySelectorAll("button")) {
        const value = (button as HTMLElement).dataset.mode;
        button.setAttribute("aria-pressed", value === mode ? "true" : "false");
      }
    }
    const legend = this.overlay?.querySelector<HTMLElement>(".route-legend");
    if (legend) legend.hidden = mode !== "speed";
    this.callbacks.onRouteMode(mode);
  }

  /** Highlight / scroll to a driving event chosen on the map. */
  focusEvent(eventId: number): void {
    if (!this.overlay) return;
    const card = this.overlay.querySelector<HTMLElement>(`[data-event-id="${eventId}"]`);
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      card.classList.add("is-highlight");
      window.setTimeout(() => card.classList.remove("is-highlight"), 1600);
    }
  }

  private buildOverlay(): HTMLElement {
    const overlay = el("div", { class: "overlay", role: "dialog", "aria-modal": "true" });
    const sheet = el("div", { class: "detail-sheet", tabindex: "-1" });
    overlay.append(sheet);
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) this.close();
    });
    overlay.addEventListener("keydown", (event) => {
      if ((event as KeyboardEvent).key === "Escape") this.close();
    });
    return overlay;
  }

  private mount(overlay: HTMLElement): void {
    this.overlay = overlay;
    document.body.append(overlay);
    this.releaseFocusTrap = trapFocus(overlay);
    const sheet = overlay.querySelector<HTMLElement>(".detail-sheet");
    sheet?.focus({ preventScroll: true });
  }

  /** Tear down the current sheet and chart before re-rendering. */
  private dispose(): void {
    this.chart?.destroy();
    this.chart = null;
    this.releaseFocusTrap?.();
    this.releaseFocusTrap = null;
    if (this.overlay) this.overlay.remove();
    this.overlay = null;
  }

  private closeButton(): HTMLButtonElement {
    const button = el("button", {
      class: "icon-btn close-btn",
      type: "button",
      "aria-label": "Close trip details",
    });
    button.append(icon("close", 20));
    button.addEventListener("click", () => this.close());
    return button;
  }

  private renderOverlay(): void {
    const detail = this.detail;
    if (!detail) return;
    this.dispose();
    const overlay = this.buildOverlay();
    const sheet = overlay.querySelector<HTMLElement>(".detail-sheet");
    if (!sheet) return;
    const { trip, events } = detail;

    const head = el("div", { class: "detail-head" });
    const title = el("div", { class: "detail-title", text: routeTitle(trip) });
    const tripStatus = String(trip.status).toLowerCase();
    const statusNote =
      tripStatus === "unmatched"
        ? " · GPS only (no road match)"
        : tripStatus === "match_failed"
          ? " · not matched (raw path)"
          : trip.match_confidence !== null && trip.match_confidence < 0.6
            ? " · low match confidence"
            : "";
    const mode = travelMode(trip.travel_mode);
    const sub = el("div", {
      class: "detail-sub",
      text: `${TRAVEL[mode].trip} · ${formatLongDate(tripDateString(trip))} · ${formatTime(trip.started_at)} – ${trip.ended_at ? formatTime(trip.ended_at) : "now"}${statusNote}`,
    });
    head.append(title, sub, this.closeButton());

    const body = el("div", { class: "detail-body" });

    // Headline stats.
    const grid = el("div", { class: "stat-grid" });
    const roadDistance = trip.road_distance_m ?? trip.raw_distance_m;
    grid.append(
      statTile(
        trip.road_distance_m === null ? "Raw distance" : "Road distance",
        formatDistanceNumber(roadDistance),
        distanceUnitLabel(),
      ),
      statTile("Duration", formatDuration(trip.total_duration_s)),
      ...(mode === "pedestrian" ? [] : [statTile("Avg moving", formatSpeedNumber(trip.avg_moving_mph), speedUnitLabel())]),
      ...(mode === "pedestrian" ? [] : [statTile("Max speed", formatSpeedNumber(trip.max_speed_mph), speedUnitLabel())]),
    );
    body.append(grid);

    // Speed-over-time chart with posted limit reference.
    if (mode === "auto") {
      const chartSection = el("div", { class: "stack" });
      const chartHead = el("div", { class: "toolbar-row" });
      const chartTitle = el("div", { class: "section-title", style: "margin:0" });
      chartTitle.append(document.createTextNode("Speed vs posted limit"));
      const tableToggle = el("button", { class: "link-btn", type: "button", text: "Table view" });
      chartHead.append(chartTitle, tableToggle);
      const chartHost = el("div");
      chartSection.append(chartHead, chartHost);
      body.append(chartSection);

      this.chart = new SpeedChart({ points: detail.points, theme: this.theme });
      this.chart.mount(chartHost);
      tableToggle.setAttribute("aria-pressed", "false");
      tableToggle.addEventListener("click", () => {
        const shown = this.chart?.toggleTable() ?? false;
        tableToggle.textContent = shown ? "Hide table" : "Table view";
        tableToggle.setAttribute("aria-pressed", shown ? "true" : "false");
      });
      if (!this.chart.hasData) {
        chartHost.append(el("p", { class: "device-sub", text: "No speed samples were recorded for this trip." }));
      }
    }

    // Moving vs stopped breakdown (segmented bar + legend).
    body.append(this.movingStoppedSection(trip));

    // Road percentage breakdown.
    body.append(this.roadBreakdown(trip));

    if (mode === "auto") {
      body.append(this.eventsSection(events));
      // Route colouring toggle.
      const routeRow = el("div", { class: "toolbar-row" });
      const routeLabel = el("div", { class: "section-title", style: "margin:0" });
      routeLabel.append(document.createTextNode("Route colouring"));
      const segmented = el("div", { class: "segmented", role: "group", "aria-label": "Route colouring" });
      for (const [mode, label] of [
        ["solid", "Solid"],
        ["speed", "Speed vs limit"],
      ] as const) {
        const button = el("button", {
          type: "button",
          "aria-pressed": this.routeMode === mode ? "true" : "false",
          "data-mode": mode,
          text: label,
        });
        button.addEventListener("click", () => this.setRouteMode(mode));
        segmented.append(button);
      }
      routeRow.append(routeLabel, segmented);
      body.append(routeRow);

      // Legend for the speed colouring (status is never colour-only elsewhere).
      const routeLegend = el("div", { class: "trip-stats route-legend" });
      routeLegend.append(
        legendKey(STATUS.good, "Within limit"),
        legendKey(STATUS.warning, "Slight excess"),
        legendKey(STATUS.critical, "Speeding"),
      );
      routeLegend.hidden = this.routeMode !== "speed";
      body.append(routeLegend);
    }

    // Re-match / match action.
    const unmatched = tripStatus === "unmatched";
    const actions = el("div", { class: "toolbar-row" });
    const rematch = el("button", { class: "btn primary", type: "button" });
    rematch.append(icon("refresh", 18), document.createTextNode(unmatched ? "Match Trip" : "Re-match Trip"));
    rematch.addEventListener("click", () => void this.rematch(rematch));
    const note = el("span", {
      class: "device-sub",
      text: unmatched
        ? "GPS-only trip. Matches to roads using Valhalla when routing is available."
        : "Re-runs Valhalla after tuning or map updates.",
    });
    actions.append(rematch, note);
    body.append(actions);

    sheet.append(head, body);
    this.mount(overlay);
    // The chart is created before the sheet is in the DOM; measure now.
    this.chart?.refresh();
  }

  private movingStoppedSection(trip: TripSummary): HTMLElement {
    const section = el("div", { class: "stack" });
    const title = el("div", { class: "section-title" });
    title.append(document.createTextNode("Moving vs stopped"));
    const total = Math.max(1, (trip.moving_duration_s ?? 0) + (trip.stopped_duration_s ?? 0));
    const movingPct = ((trip.moving_duration_s ?? 0) / total) * 100;
    const stoppedPct = 100 - movingPct;

    const bar = el("div", { style: "display:flex;height:10px;border-radius:5px;overflow:hidden;gap:2px;background:var(--surface-2)" });
    const moving = el("div", {
      style: `width:${movingPct.toFixed(2)}%;background:var(--accent);border-radius:5px 0 0 5px`,
      title: `Moving ${Math.round(movingPct)}%`,
    });
    const stopped = el("div", {
      style: `width:${stoppedPct.toFixed(2)}%;background:var(--border-strong);border-radius:0 5px 5px 0`,
      title: `Stopped ${Math.round(stoppedPct)}%`,
    });
    bar.append(moving, stopped);

    const legend = el("div", { class: "trip-stats" });
    legend.append(
      legendItem("var(--accent)", "Moving", formatDuration(trip.moving_duration_s), movingPct),
      legendItem("var(--border-strong)", "Stopped", formatDuration(trip.stopped_duration_s), stoppedPct),
    );
    section.append(title, bar, legend);
    return section;
  }

  private roadBreakdown(trip: TripSummary): HTMLElement {
    const section = el("div", { class: "stack" });
    const title = el("div", { class: "section-title" });
    title.append(document.createTextNode("Road breakdown"));
    section.append(title);
    const summary = roadSummaryOf(trip);
    if (summary.length === 0) {
      section.append(el("p", { class: "device-sub", text: "No road breakdown recorded for this trip." }));
      return section;
    }
    const list = el("div", { class: "breakdown" });
    const sorted = [...summary].sort((a, b) => b.length_m - a.length_m).slice(0, 6);
    for (const entry of sorted) {
      const row = el("div", { class: "bar-row" });
      const headRow = el("div", { class: "bar-head" });
      const name = el("strong", { text: entry.road_name || "Unnamed road" });
      const value = el("span", {
        text: `${formatPct(entry.percentage)} · ${formatDistanceNumber(entry.length_m)} ${distanceUnitLabel()}`,
      });
      headRow.append(name, value);
      const track = el("div", { class: "bar-track" });
      const fill = el("div", { class: "bar-fill" });
      fill.style.width = `${Math.min(100, Math.max(1, entry.percentage))}%`;
      track.append(fill);
      row.append(headRow, track);
      list.append(row);
    }
    section.append(list);
    return section;
  }

  private eventsSection(events: DrivingEvent[]): HTMLElement {
    const section = el("div", { class: "stack" });
    const title = el("div", { class: "section-title" });
    title.append(document.createTextNode("Driving events"));
    section.append(title);
    if (events.length === 0) {
      section.append(el("p", { class: "device-sub", text: "No harsh braking, rapid acceleration or speeding recorded." }));
      return section;
    }
    const list = el("div", { class: "stack" });
    for (const event of [...events].sort((a, b) => a.ts_utc - b.ts_utc)) {
      const row = el("div", { class: "card", style: "display:flex;gap:10px;align-items:center", "data-event-id": String(event.id) });
      const kind = event.event_type;
      const badgeKind = kind === "harsh_brake" ? "brake" : kind === "rapid_accel" ? "accel" : "speed";
      const badge = el("span", { class: `event-badge ${badgeKind}` });
      badge.append(
        icon(kind === "harsh_brake" ? "brake" : kind === "rapid_accel" ? "accel" : "warning", 13),
        document.createTextNode(eventLabel(kind)),
      );
      const main = el("div", { style: "display:grid;gap:1px;min-width:0;flex:1" });
      main.append(
        el("strong", { style: "font-size:13.5px", text: event.road_name ?? "Unknown road" }),
        el("span", {
          class: "device-sub",
          text: eventDetail(event),
        }),
      );
      const time = el("span", { class: "device-sub", text: formatTime(event.ts_utc) });
      row.append(badge, main, time);
      list.append(row);
    }
    section.append(list);
    return section;
  }

  private async rematch(button: HTMLButtonElement): Promise<void> {
    const detail = this.detail;
    if (!detail || this.rematching) return;
    this.rematching = true;
    button.disabled = true;
    button.innerHTML = "";
    button.append(el("span", { class: "status-dot" }), document.createTextNode("Re-matching…"));
    button.setAttribute("aria-busy", "true");
    try {
      await api.rematch(detail.trip.id);
      const fresh = await this.pollForCompletion(detail);
      if (fresh) {
        this.detail = fresh;
        this.renderOverlay();
        this.callbacks.onRematched(fresh);
      }
    } catch (error) {
      const body = this.overlay?.querySelector<HTMLElement>(".detail-body");
      if (body) {
        const banner = el("div", { class: "error-banner", role: "alert" });
        banner.append(icon("warning", 18), el("span", { text: error instanceof Error ? error.message : String(error) }));
        body.prepend(banner);
      }
    } finally {
      this.rematching = false;
      if (button.isConnected) {
        const label =
          String(this.detail?.trip.status ?? "").toLowerCase() === "unmatched"
            ? "Match Trip"
            : "Re-match Trip";
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.innerHTML = "";
        button.append(icon("refresh", 18), document.createTextNode(label));
      }
    }
  }

  /**
   * Re-match is asynchronous: poll until the trip leaves a transient status
   * and, when it was already "completed", until the matched shape changes
   * (or a short grace window expires and we accept the latest snapshot).
   */
  private async pollForCompletion(initial: TripDetail): Promise<TripDetail | null> {
    const tripId = initial.trip.id;
    const initialStatus = String(initial.trip.status).toLowerCase();
    const initialShape = initial.trip.matched_polyline6 ?? "";
    const settleBy = Date.now() + 20_000;
    const graceBy = Date.now() + 6_000;
    let last: TripDetail | null = null;
    while (Date.now() < settleBy) {
      await delay(1500);
      try {
        last = await api.trip(tripId);
      } catch {
        continue;
      }
      const status = String(last.trip.status).toLowerCase();
      if (status === "finalising" || status === "rematching" || status === "active") continue;
      if (status === "match_failed") return last;
      if (status !== initialStatus) return last;
      if ((last.trip.matched_polyline6 ?? "") !== initialShape) return last;
      if (Date.now() > graceBy) return last;
    }
    return last;
  }
}

/* ------------------------------ helpers ----------------------------- */

function statTile(label: string, value: string, unit?: string): HTMLElement {
  const tile = el("div", { class: "stat-tile" });
  const valueEl = el("div", { class: "stat-value", text: value });
  if (unit) valueEl.append(el("small", { text: unit }));
  tile.append(el("div", { class: "stat-label", text: label }), valueEl);
  return tile;
}

function legendItem(color: string, label: string, value: string, pct: number): HTMLElement {
  const span = el("span", { class: "stat" });
  const dot = el("span", { class: "dot" });
  dot.style.background = color;
  dot.style.width = "8px";
  dot.style.height = "8px";
  dot.style.borderRadius = "50%";
  span.append(dot, document.createTextNode(`${label} ${value} · ${formatPct(pct)}`));
  return span;
}

function legendKey(color: string, label: string): HTMLElement {
  const span = el("span", { class: "stat" });
  const swatch = el("span", {
    style: `display:inline-block;width:12px;height:3px;border-radius:2px;background:${color}`,
  });
  span.append(swatch, document.createTextNode(label));
  return span;
}

function routeTitle(trip: TripSummary): string {
  return `${trip.start_place ?? "Origin"} → ${trip.end_place ?? "Destination"}`;
}

function tripDateString(trip: TripSummary): string {
  const fmt = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/London",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
  const parts = fmt.formatToParts(new Date(trip.started_at * 1000));
  const y = parts.find((p) => p.type === "year")?.value ?? "1970";
  const m = parts.find((p) => p.type === "month")?.value ?? "01";
  const d = parts.find((p) => p.type === "day")?.value ?? "01";
  return `${y}-${m}-${d}`;
}

function eventLabel(kind: string): string {
  if (kind === "harsh_brake") return "Harsh brake";
  if (kind === "rapid_accel") return "Rapid accel";
  return "Speeding";
}

function eventDetail(event: DrivingEvent): string {
  if (event.event_type === "speeding") {
    return `${formatSpeed(event.observed_mph)} in a ${formatSpeed(event.limit_mph)} limit`;
  }
  if (event.accel_mps2 !== null && event.accel_mps2 !== undefined) {
    return `${event.accel_mps2.toFixed(1)} m/s²${event.duration_s ? ` for ${event.duration_s.toFixed(0)} s` : ""}`;
  }
  return "Longitudinal acceleration";
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}
