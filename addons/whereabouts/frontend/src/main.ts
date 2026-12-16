/**
 * Whereabouts UI bootstrap.
 *
 * - Strict relative paths: every fetch, WebSocket and tile URL is resolved
 *   from the document base, so the app works under any HA Ingress prefix.
 * - First run (no devices) opens the add-device flow; afterwards the Live
 *   Circle map is the default tab and Trip History/Inspector sit alongside it.
 */
import "maplibre-gl/dist/maplibre-gl.css";
import "./styles.css";

import type { DeviceLive, LiveSnapshot, NewDevice, TripSummary } from "./api";
import { api, ApiError, apiUrl } from "./api";
import { LiveFeed, type LiveStatus } from "./live";
import { RoadMap, type RouteMode } from "./map";
import { LivePanel } from "./livepanel";
import { HistoryView } from "./history";
import { TripInspector } from "./tripdetail";
import { renderOnboarding, renderBoot, renderBootError } from "./onboarding";
import { applyTheme, currentTheme, readThemePreference, saveTheme, watchSystemTheme, type Theme } from "./theme";
import { el, icon, clear } from "./store";
import { distanceUnitLabel, formatDistanceNumber, getUnits, setUnits } from "./units";
import { formatTime } from "./format";
import { deviceLocation, stationaryLabel } from "./location";
import { travelMode } from "./travel";
import { trapFocus } from "./focus";
import { renderTokenView, type TokenViewHandle } from "./token";
import { trackFrameInsets } from "./frame";
import { buildMapsDialogView, type MapsDialogView } from "./maps_dialog";
import { buildSettingsDialogView, type SettingsDialogView } from "./settings_dialog";

type Tab = "live" | "history" | "trip";

/** Stable per-device accent colours (categorical slots 1-8, assigned by id). */
const DEVICE_COLORS = [
  "#257de0",
  "#f47230",
  "#00b894",
  "#f2a600",
  "#ee7fac",
  "#008a17",
  "#6a4ce2",
  "#ec4647",
];

const app = document.getElementById("app");
if (!app) throw new Error("Missing #app root");

let theme: Theme = currentTheme();
applyTheme(theme);
trackFrameInsets();
setUnits("imperial");

let snapshot: LiveSnapshot | null = null;
let deviceColors = new Map<number, string>();
let feed: LiveFeed | null = null;
let roadMap: RoadMap | null = null;
let livePanel: LivePanel | null = null;
let history: HistoryView | null = null;
let inspector: TripInspector | null = null;
let activeTab: Tab = "live";
let shell: Shell | null = null;
let currentlyOpenTripId: number | null = null;
/** Trip id whose route is currently drawn (survives closing the sheet). */
let lastTripId: number | null = null;
/** Set once the user has created a phone or dismissed the first-run sheet. */
let onboardingResolved = false;
let onboardingVisible = false;
let initialView: "pending" | "zones" | "settled" = "pending";
let refreshTimer: number | null = null;
let mapsDialogView: MapsDialogView | null = null;
let settingsDialogView: SettingsDialogView | null = null;

/* ------------------------------- shell ------------------------------ */

interface Shell {
  root: HTMLElement;
  mapHost: HTMLElement;
  statusPill: HTMLElement;
  statusText: HTMLElement;
  sheetBody: HTMLElement;
  tabs: Map<Tab, HTMLButtonElement>;
  themeButton: HTMLButtonElement;
  addButton: HTMLButtonElement | null;
  jobPill: HTMLButtonElement;
  jobPillText: HTMLElement;
}

function buildShell(): Shell {
  clear(app!);
  const root = el("div", { class: "app-shell" });
  const mapHost = el("div", { class: "map-canvas", "aria-label": "Whereabouts map" });

  const topbar = el("div", { class: "topbar" });
  const brand = el("div", { class: "brand" });
  const mark = el("img", { class: "brand-mark", src: apiUrl("icon.svg"), alt: "" });
  const brandText = el("div", { style: "display:grid;line-height:1.15;min-width:0" });
  brandText.append(
    el("span", { class: "brand-name", text: "Whereabouts" }),
  );
  const statusPill = el("span", {
    class: "status-pill",
    "data-state": "connecting",
    role: "status",
    "aria-live": "polite",
  });

  const statusText = el("span", { text: "Connecting" });
  statusPill.append(el("span", { class: "status-dot" }), statusText);
  brandText.append(statusPill);
  brand.append(mark, brandText);

  const spacer = el("span", { class: "topbar-spacer" });
  const locateButton = el("button", {
    class: "icon-btn",
    type: "button",
    "aria-label": "Centre the map",
    title: "Centre the map",
  });
  locateButton.append(icon("parked", 20));
  locateButton.addEventListener("click", () => {
    if (activeTab === "live") {
      fitLiveView(true);
    } else if (roadMap?.hasTrip) {
      roadMap.fitCurrentTrip();
    } else {
      roadMap?.resetView();
    }
  });
  const themeButton = el("button", {
    class: "icon-btn",
    type: "button",
    "aria-label": "Switch map theme",
    title: "Toggle light / dark map",
  });
  themeButton.append(icon(theme === "dark" ? "sun" : "moon", 20));
  themeButton.addEventListener("click", toggleTheme);

  const jobPill = el("button", {
    class: "job-pill",
    type: "button",
    hidden: true,
    "aria-label": "Map update in progress — open Maps & Routing",
    title: "Open Maps & Routing",
  });
  const jobPillText = el("span", { text: "Updating map…" });
  jobPill.append(icon("download", 14), jobPillText);
  jobPill.addEventListener("click", () => openMapsDialog());

  const mapsButton = el("button", {
    class: "icon-btn",
    type: "button",
    "aria-label": "Maps & Routing",
    title: "Maps & Routing",
  });
  mapsButton.append(icon("globe", 20));
  mapsButton.addEventListener("click", () => openMapsDialog());

  const settingsButton = el("button", {
    class: "icon-btn",
    type: "button",
    "aria-label": "Settings",
    title: "Settings",
  });
  settingsButton.append(icon("settings", 20));
  settingsButton.addEventListener("click", () => openSettingsDialog());

  topbar.append(brand, jobPill, spacer, locateButton, mapsButton, settingsButton, themeButton);

  const sheet = el("div", { class: "sheet" });
  sheet.setAttribute("aria-label", "Whereabouts panel");
  const grip = el("button", {
    class: "sheet-grip",
    type: "button",
    "aria-label": "Expand or collapse panel",
    "aria-expanded": "false",
  });
  grip.append(el("span", { class: "sheet-grip-bar" }));
  grip.addEventListener("click", () => {
    const expanded = sheet.classList.toggle("is-expanded");
    grip.setAttribute("aria-expanded", expanded ? "true" : "false");
  });
  const tabs = new Map<Tab, HTMLButtonElement>();
  const tabBar = el("div", { class: "sheet-tabs", role: "tablist", "aria-label": "Whereabouts views" });
  for (const [tab, label, iconName] of [
    ["live", "Live", "map"],
    ["history", "History", "history"],
    ["trip", "Inspector", "route"],
  ] as const) {
    const button = el("button", {
      class: "tab-btn",
      type: "button",
      role: "tab",
      "aria-selected": activeTab === tab ? "true" : "false",
    });
    button.append(icon(iconName, 18), document.createTextNode(label));
    button.addEventListener("click", () => setTab(tab));
    tabs.set(tab, button);
    tabBar.append(button);
  }
  const sheetBody = el("div", { class: "sheet-body" });

  // An add-device affordance also lives in the top bar beside the theme toggle.
  const addButton = el("button", {
    class: "icon-btn",
    type: "button",
    "aria-label": "Add another phone",
    title: "Add another phone",
  });
  addButton.append(icon("plus", 20));
  addButton.addEventListener("click", () => openAddDevice());
  topbar.append(addButton);

  sheet.dataset.view = activeTab;
  sheet.append(grip, tabBar, sheetBody);

  // Report the live sheet height so map controls and attribution can sit above
  // it on mobile without guessing the content height.
  const measure = () => {
    document.documentElement.style.setProperty("--sheet-height", `${sheet.offsetHeight}px`);
  };
  window.addEventListener("beforeunload", () => {
    document.documentElement.style.removeProperty("--sheet-height");
  });
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(measure).observe(sheet);
  }
  window.addEventListener("resize", measure);
  requestAnimationFrame(measure);

  root.append(mapHost, topbar, sheet);
  app!.append(root);

  return {
    root,
    mapHost,
    statusPill,
    statusText,
    sheetBody,
    tabs,
    themeButton,
    addButton,
    jobPill,
    jobPillText,
  };
}

function setTab(tab: Tab): void {
  // While the inspector overlay is open, its tab only re-frames the route; the
  // sheet underneath is left alone (the overlay covers it).
  if (tab === "trip" && inspector?.isOpen) {
    activeTab = "trip";
    updateTabState(tab);
    roadMap?.fitCurrentTrip();
    return;
  }
  // Any other view switch leaves the trip inspector (and its overlays).
  if (inspector?.isOpen && tab !== "trip") clearTripView();
  // Going back to Live drops the route drawn for the last inspected trip and
  // re-frames the camera on the people, since it was fitted to the trip.
  if (tab === "live" && roadMap?.hasTrip) {
    clearTripView();
    fitLiveView(true);
  }
  activeTab = tab;
  if (!shell) return;
  const sheet = shell.root.querySelector<HTMLElement>(".sheet");
  if (sheet) {
    sheet.dataset.view = tab;
    sheet.classList.remove("is-expanded");
    const grip = sheet.querySelector<HTMLElement>(".sheet-grip");
    grip?.setAttribute("aria-expanded", "false");
  }
  updateTabState(tab);
  renderTab();
}

function updateTabState(tab: Tab): void {
  if (!shell) return;
  for (const [key, button] of shell.tabs) {
    button.setAttribute("aria-selected", key === tab ? "true" : "false");
  }
}

/** Forget accent colours for devices that no longer exist (after markers drop). */
function pruneColors(devices: DeviceLive[]): void {
  const live = new Set(devices.map((d) => d.id));
  for (const id of Array.from(deviceColors.keys())) {
    if (!live.has(id)) deviceColors.delete(id);
  }
}

/**
 * Drop a device from local state immediately (after a successful DELETE) and
 * resync with the backend so live cards, map markers and History all converge.
 */
function forgetDevice(deviceId: number): void {
  if (snapshot) {
    applySnapshot({ ...snapshot, devices: snapshot.devices.filter((d) => d.id !== deviceId) });
  }
  if (lastTripId !== null && activeTab === "trip") clearTripView();
  void feed?.refreshNow();
}

/** Current live positions as [lon, lat] pairs, snapped coordinate preferred. */
function livePositions(): Array<[number, number]> {
  const positions: Array<[number, number]> = [];
  for (const device of snapshot?.devices ?? []) {
    const lat = device.last_snapped_lat ?? device.last_lat;
    const lon = device.last_snapped_lon ?? device.last_lon;
    if (lat !== null && lat !== undefined && lon !== null && lon !== undefined) {
      positions.push([lon, lat]);
    }
  }
  return positions;
}

/** Frame zones while waiting for the first fix, then leave the camera alone. */
function fitLiveView(force = false): void {
  if (!roadMap || !snapshot || roadMap.hasTrip) return;
  if (!force && (activeTab !== "live" || initialView === "settled")) return;
  const positions = livePositions();
  if (positions.length > 0) {
    initialView = "settled";
    roadMap.fitDevices(positions);
  } else if (zonesVisible && snapshot.places.length > 0) {
    if (!force && initialView === "zones") return;
    initialView = "zones";
    roadMap.fitZones(snapshot.places);
  } else if (force) {
    initialView = "pending";
    roadMap.resetView();
  }
}

function renderTab(): void {
  if (!shell || !snapshot) return;
  if (activeTab === "trip") {
    clear(shell.sheetBody);
    const host = el("div", { class: "stack" });
    const summary = lastTripId !== null ? tripCache.get(lastTripId) : undefined;
    if (lastTripId !== null && summary) {
      const card = el("button", { class: "trip-card", type: "button" });
      const route = el("div", { class: "trip-route-line" });
      route.append(
        el("span", { class: "place", text: summary.start_place ?? "Origin" }),
        el("span", { class: "arrow", text: "→" }),
        el("span", { class: "place", text: summary.end_place ?? "Destination" }),
      );
      const stats = el("div", { class: "trip-stats" });
      const distance = summary.road_distance_m ?? summary.raw_distance_m;
      stats.append(
        el("span", {
          class: "stat",
          text: `${formatDistanceNumber(distance)} ${distanceUnitLabel()} · ${Math.round((summary.total_duration_s ?? 0) / 60)} min`,
        }),
      );
      card.append(route, stats);
      card.addEventListener("click", () => void openTrip(lastTripId!, { refit: true }));
      const title = el("div", { class: "section-title" });
      title.append(document.createTextNode("Last inspected trip"));
      host.append(title, card);
      const hint = el("p", {
        class: "device-sub",
        text: "Tap the card to reopen the full inspector: speed chart, road breakdown, events and Re-match Trip.",
      });
      host.append(hint);
      shell.sheetBody.append(host);
      if (roadMap?.hasTrip) return;
      void openTrip(lastTripId, { refit: false });
      return;
    }
    const empty = el("div", { class: "empty" });
    const iconBox = el("div", { class: "empty-icon" });
    iconBox.append(icon("route", 24));
    empty.append(
      iconBox,
      el("h3", { text: "No trip selected" }),
      el("p", { text: "Open a trip from History to see the route, speed chart and events here." }),
    );
    const button = el("button", { class: "btn primary", type: "button", text: "Go to History" });
    button.addEventListener("click", () => setTab("history"));
    empty.append(button);
    host.append(empty);
    shell.sheetBody.append(host);
    return;
  }
  if (activeTab === "live") {
    clear(shell.sheetBody);
    if (livePanel) shell.sheetBody.append(livePanel.root);
    if (history) history.setSelectedTrip(null);
    roadMap?.clearTrip();
    roadMap?.setLiveVisible(true);
    roadMap?.setPlaces(snapshot?.places ?? [], zonesVisible);
    fitLiveView();
    currentlyOpenTripId = null;
    inspector?.close(false);
  } else {
    clear(shell.sheetBody);
    const devices = snapshot.devices;
    if (!history) {
      history = new HistoryView(devices, deviceColors, {
        onSelectDevice: () => clearTripView(),
        onSelectDate: () => clearTripView(),
        onOpenTrip: (tripId, summary) => {
          tripCache.set(tripId, summary);
          void openTrip(tripId);
        },
        onNeedDevices: () => openAddDevice(),
        onRefresh: () => void feed?.refreshNow(),
      });
      void history.load();
    } else {
      history.setDevices(devices, deviceColors);
    }
    shell.sheetBody.append(history.root);
  }
}

function toggleTheme(): void {
  theme = theme === "dark" ? "light" : "dark";
  saveTheme(theme);
  applyTheme(theme);
  shell?.themeButton.replaceChildren(icon(theme === "dark" ? "sun" : "moon", 20));
  roadMap?.setTheme(theme);
  inspector?.setTheme(theme);
  livePanel?.update(snapshot?.devices ?? [], snapshot?.places ?? [], deviceColors);
  mapWarningShown = false;
  const warning = shell?.root.querySelector(".map-warning");
  warning?.remove();
}

let mapWarningShown = false;

function showMapWarning(message: string): void {
  if (mapWarningShown || !shell) return;
  mapWarningShown = true;
  const banner = el("div", { class: "map-warning", role: "alert" });
  banner.append(
    icon("warning", 18),
    el("span", {
      text:
        "The offline map archive could not be loaded. Live positions and trips still work; " +
        "open Maps & Routing to switch to online maps or download an offline region.",
    }),
  );
  const actions = el("div", { class: "map-warning-actions" });
  const openMaps = el("button", { class: "link-btn", type: "button", text: "Open Maps & Routing" });
  openMaps.addEventListener("click", () => {
    banner.remove();
    openMapsDialog();
  });
  const dismiss = el("button", { class: "link-btn", type: "button", text: "Dismiss" });
  dismiss.addEventListener("click", () => banner.remove());
  actions.append(openMaps, dismiss);
  banner.append(actions);
  banner.title = message;
  shell.root.append(banner);
}

/** Compact top-bar progress pill while a map job is running. */
function updateJobPill(): void {
  if (!shell) return;
  const job = snapshot?.map_config?.active_job ?? null;
  const running = job?.status === "running";
  shell.jobPill.hidden = !running;
  if (!running || !job) return;
  const pct =
    typeof job.progress_pct === "number" && Number.isFinite(job.progress_pct)
      ? ` ${Math.round(job.progress_pct)}%`
      : "";
  shell.jobPillText.textContent = `Updating map…${pct}`;
}

function setStatus(status: LiveStatus): void {
  if (!shell) return;
  shell.statusPill.dataset.state = status;
  shell.statusText.textContent =
    status === "open"
      ? "Live"
      : status === "polling"
        ? "Polling"
        : status === "connecting"
          ? "Connecting"
          : status === "offline"
            ? "Offline"
            : "Error";
}

function colorFor(deviceId: number): string {
  return deviceColors.get(deviceId) ?? DEVICE_COLORS[0];
}

function assignColors(devices: DeviceLive[]): void {
  for (const device of devices) {
    if (deviceColors.has(device.id)) continue;
    const used = new Set(deviceColors.values());
    const free =
      DEVICE_COLORS.find((color) => !used.has(color)) ??
      DEVICE_COLORS[deviceColors.size % DEVICE_COLORS.length];
    deviceColors.set(device.id, free);
  }
}

/* ------------------------------ live data --------------------------- */

function applySnapshot(next: LiveSnapshot): void {
  const firstLoad = snapshot === null;
  const prevUnits = getUnits();
  snapshot = next;
  setUnits(next.units);
  const unitsChanged = prevUnits !== getUnits();
  if (shell) {
    shell.statusPill.title = `Updated ${new Date().toLocaleTimeString("en-GB", {
      timeZone: "Europe/London",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    })}`;
  }
  assignColors(next.devices);
  updateJobPill();
  if (next.map_config) mapsDialogView?.updateFromSnapshot(next.map_config);

  // No phones registered and onboarding has not been completed/dismissed:
  // show the guided add-device flow instead of the map shell.
  if (next.devices.length === 0 && !onboardingResolved && !shell) {
    if (!onboardingVisible) openOnboarding();
    return;
  }

  // Never tear down the first-run sheet underneath the user: hold incoming
  // snapshots until they finish (or dismiss) the flow, then start the shell.
  if (onboardingVisible && !onboardingResolved) {
    snapshot = next;
    return;
  }

  if (!shell) startShell();
  if (!roadMap || !livePanel) return;

  roadMap.setMapConfig(next.map_config);
  roadMap.setPlaces(next.places, zonesVisible && !roadMap.hasTrip);
  updateVehicleMarkers(next.devices, next.places);
  pruneColors(next.devices);
  livePanel.update(next.devices, next.places, deviceColors);
  history?.setDevices(next.devices, deviceColors);
  if (unitsChanged) {
    inspector?.refreshUnits();
    if (activeTab === "trip") renderTab();
  }
  // Devices can be added/renamed while History is open; keep its chips in sync
  // and refetch when the selected phone list changes.
  if (firstLoad) {
    // The shell was built before the first snapshot landed.
    renderTab();
  } else if (activeTab === "history" && history) {
    const selected = history.selectedDeviceId;
    if (selected === null || !next.devices.some((d) => d.id === selected)) {
      void history.load();
    }
  }
}

let zonesVisible = true;

function updateVehicleMarkers(devices: DeviceLive[], places: LiveSnapshot["places"]): void {
  if (!roadMap) return;
  const trails: Array<{ deviceId: number; color: string; points: Array<[number, number]> }> = [];
  const seen = new Set<number>();
  for (const device of devices) {
    const lat = device.last_snapped_lat ?? device.last_lat;
    const lon = device.last_snapped_lon ?? device.last_lon;
    if (lat === null || lat === undefined || lon === null || lon === undefined) {
      roadMap.removeVehicle(device.id);
      continue;
    }
    seen.add(device.id);
    const moving = String(device.state).toUpperCase() === "MOVING";
    const markerLat = moving ? device.last_snapped_lat ?? lat : lat;
    const markerLon = moving ? device.last_snapped_lon ?? lon : lon;
    const location = deviceLocation(device, places);
    roadMap.upsertVehicle({
      id: device.id,
      name: device.name,
      color: colorFor(device.id),
      lat: markerLat,
      lon: markerLon,
      bearing: device.last_bearing ?? null,
      moving,
      mode: travelMode(device.travel_mode),
      speedMph: device.last_speed_mph ?? null,
      limitMph: device.speed_limit_mph ?? null,
      batteryPct: device.battery_pct ?? null,
      charging: device.is_charging === true,
      locationLabel: location && (moving ? location.name : stationaryLabel(device, location)),
    });
    trails.push({
      deviceId: device.id,
      color: colorFor(device.id),
      points: Array.isArray(device.trail) ? device.trail : [],
    });
  }
  for (const id of Array.from(deviceColorKeys())) {
    if (!seen.has(id)) roadMap.removeVehicle(id);
  }
  roadMap.setLiveTrails(trails);
  fitLiveView();
}

function deviceColorKeys(): number[] {
  return Array.from(deviceColors.keys());
}

function startShell(): void {
  if (shell) return;
  shell = buildShell();
  roadMap = new RoadMap(shell.mapHost, theme, snapshot?.map_config);
  roadMap.map.on("movestart", (event) => {
    // A delayed import or first fix must not undo a manual pan or zoom.
    if (event.originalEvent) initialView = "settled";
  });
  livePanel = new LivePanel(deviceColors, {
    onFocusDevice: (device) => {
      const lat = device.last_snapped_lat ?? device.last_lat;
      const lon = device.last_snapped_lon ?? device.last_lon;
      if (lat !== null && lat !== undefined && lon !== null && lon !== undefined) {
        roadMap?.focusDevice(lat, lon);
      }
      setTab("live");
    },
    onAddDevice: () => openAddDevice(),
    onManageDevices: () => openManageDevices(),
    onShowZones: (show) => {
      zonesVisible = show;
      roadMap?.setPlaces(snapshot?.places ?? [], show);
      if (show) fitLiveView();
    },
  });
  inspector = new TripInspector(theme, {
    onClose: () => {
      // Closing the sheet keeps the matched route on the map so the user can
      // pan around it; switching to Live (or changing filters) clears it.
      currentlyOpenTripId = null;
      history?.setSelectedTrip(null);
      if (activeTab === "trip") setTab("history");
    },
    onRouteMode: (mode: RouteMode) => {
      if (inspector?.currentDetail) {
        roadMap?.setRouteMode(mode, inspector.currentDetail);
      }
    },
    onRematched: (detail) => {
      roadMap?.setRouteMode(inspector?.routeModeChoice ?? "solid", detail);
      void history?.load();
      void feed?.refreshNow();
    },
  });
  roadMap.onOpenVehicle((deviceId) => {
    const device = snapshot?.devices.find((d) => d.id === deviceId);
    if (!device) return;
    if (roadMap?.hasTrip) clearTripView();
    setTab("live");
    livePanel?.update(snapshot?.devices ?? [], snapshot?.places ?? [], deviceColors);
    const lat = device.last_snapped_lat ?? device.last_lat;
    const lon = device.last_snapped_lon ?? device.last_lon;
    if (lat !== null && lat !== undefined && lon !== null && lon !== undefined) {
      roadMap?.focusDevice(lat, lon);
    }
  });
  roadMap.onOpenEvent((eventId) => {
    if (inspector?.isOpen) {
      inspector.focusEvent(eventId);
    } else if (lastTripId !== null) {
      void openTrip(lastTripId, { refit: false }).then(() => inspector?.focusEvent(eventId));
    }
  });
  roadMap.onTileError((message) => showMapWarning(message));
  roadMap.addZoomControl();

  setStatus(feed?.currentStatus ?? "connecting");
  updateJobPill();
  if (activeTab === "history" && snapshot) {
    // Keep the user's tab when the shell is rebuilt.
    setTab("history");
  } else {
    setTab("live");
  }
  roadMap.whenReady(() => {
    if (!snapshot) return;
    updateVehicleMarkers(snapshot.devices, snapshot.places);
    roadMap?.setPlaces(snapshot.places, zonesVisible && !roadMap.hasTrip);
    livePanel?.update(snapshot.devices, snapshot.places, deviceColors);
  });
}

/** Drop any inspected route and restore the live overlays. */
function clearTripView(): void {
  inspector?.close(false);
  roadMap?.clearTrip();
  roadMap?.setLiveVisible(true);
  roadMap?.setPlaces(snapshot?.places ?? [], zonesVisible);
  history?.setSelectedTrip(null);
  currentlyOpenTripId = null;
  lastTripId = null;
}

/* ---------------------------- trip inspector ------------------------ */

const tripCache = new Map<number, TripSummary>();

async function openTrip(tripId: number, options: { refit?: boolean } = {}): Promise<void> {
  if (!inspector) return;
  currentlyOpenTripId = tripId;
  history?.setSelectedTrip(tripId);
  const summary = tripCache.get(tripId) ?? null;
  inspector.showLoading(summary);
  try {
    const detail = await api.trip(tripId);
    if (currentlyOpenTripId !== tripId) return;
    lastTripId = tripId;
    tripCache.set(tripId, detail.trip);
    inspector.show(detail);
    if (activeTab === "trip") {
      // Keep the tab in sync while the overlay is open.
      updateTabState("trip");
    }
    roadMap?.setLiveVisible(false);
    roadMap?.setPlaces(snapshot?.places ?? [], false);
    roadMap?.setRouteMode(inspector.routeModeChoice, detail);
    roadMap?.showTrip(detail, options.refit ?? true);
  } catch (error) {
    inspector.showError(error instanceof ApiError && error.status === 404
      ? "This trip is no longer available."
      : error instanceof Error
        ? error.message
        : String(error));
  }
}


/* --------------------------- maps & routing ------------------------- */

function openMapsDialog(): void {
  if (mapsDialogView) return;
  const overlay = createDialog(
    "Maps & Routing",
    "",
    () => {
      mapsDialogView?.dispose();
      mapsDialogView = null;
    },
  );
  overlay.root.classList.add("maps-overlay");
  const view = buildMapsDialogView(overlay.body, {
    title: overlay.title,
    onConfigUpdated: () => {
      void feed?.refreshNow();
    },
  });
  mapsDialogView = view;
  overlay.open();
  if (snapshot?.map_config) view.updateFromSnapshot(snapshot.map_config);
  window.requestAnimationFrame(() => view.focus());
}

/* ------------------------------ settings ---------------------------- */

function openSettingsDialog(): void {
  if (settingsDialogView) return;
  const overlay = createDialog(
    "Settings",
    "Units, trip detection and driving analytics — applied live without restarting.",
    () => {
      settingsDialogView?.dispose();
      settingsDialogView = null;
    },
  );
  const view = buildSettingsDialogView(overlay.body, {
    onSettingsUpdated: (res) => {
      setUnits(res.values.units);
      void feed?.refreshNow();
    },
    onOpenMaps: () => openMapsDialog(),
    onClose: () => overlay.close(),
  });
  settingsDialogView = view;
  overlay.open();
  window.requestAnimationFrame(() => view.focus());
}

/* ---------------------------- add device flow ----------------------- */

function openAddDevice(): void {
  let view: DialogView | null = null;
  const overlay = createDialog("Add a phone", "Creates a device and a one-time ingestion token.", () => {
    view?.dispose();
    view = null;
  });
  view = buildAddDeviceView(
    overlay.body,
    () => {
      onboardingResolved = true;
      if (!shell && snapshot) startShell();
      void feed?.refreshNow();
    },
    () => {
      overlay.close();
      openManageDevices();
    },
    () => overlay.close(),
  );
  overlay.body.append(view.root);
  overlay.open();
  view.focus();
}

function openManageDevices(): void {
  let view: DialogView | null = null;
  const overlay = createDialog(
    "Manage devices",
    "Replace a lost token or remove a device that has never been used.",
    () => {
      view?.dispose();
      view = null;
    },
  );
  view = buildManageDevicesView(overlay.body, () => overlay.close());
  overlay.body.append(view.root);
  overlay.open();
  view.focus();
}

function openOnboarding(): void {
  onboardingVisible = true;
  renderOnboarding(app!, {
    onDone: () => {
      onboardingResolved = true;
      onboardingVisible = false;
      initialView = "pending";
      // The new device may not have a fix yet; show the shell immediately so
      // the map is usable while the first position arrives.
      if (!shell && snapshot) startShell();
      void feed?.refreshNow();
    },
    onSkip: () => {
      onboardingResolved = true;
      onboardingVisible = false;
      if (!shell && snapshot) startShell();
      void feed?.refreshNow();
    },
  });
}

/* ---------------------- shared dialog + device views ---------------- */

interface DialogView {
  root: HTMLElement;
  dispose(): void;
  focus(): void;
}

interface DialogShell {
  root: HTMLElement;
  body: HTMLElement;
  title: HTMLElement;
  close(): void;
  open(): void;
}

/**
 * Bottom-sheet dialog with focus trap. Closing always runs the callback so the
 * caller can wipe any one-time token from the DOM.
 */
function createDialog(title: string, subtitle: string, onClose: () => void): DialogShell {
  const overlay = el("div", {
    class: "overlay",
    role: "dialog",
    "aria-modal": "true",
    "aria-label": title,
  });
  const sheet = el("div", { class: "detail-sheet" });
  const head = el("div", { class: "detail-head" });
  const heading = el("div", { class: "detail-title", text: title });
  head.append(heading);
  if (subtitle) head.append(el("div", { class: "detail-sub", text: subtitle }));
  const closeBtn = el("button", { class: "icon-btn close-btn", type: "button", "aria-label": "Close" });
  closeBtn.append(icon("close", 20));
  head.append(closeBtn);
  const body = el("div", { class: "detail-body" });
  sheet.append(head, body);
  overlay.append(sheet);

  let closed = false;
  let releaseTrap: (() => void) | null = null;
  function onDocumentKeydown(event: KeyboardEvent): void {
    if (event.key === "Escape") close();
  }
  function close(): void {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onDocumentKeydown, true);
    releaseTrap?.();
    releaseTrap = null;
    onClose();
    overlay.remove();
  }
  closeBtn.addEventListener("click", close);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) close();
  });
  return {
    root: overlay,
    body,
    title: heading,
    close,
    open() {
      document.body.append(overlay);
      document.addEventListener("keydown", onDocumentKeydown, true);
      releaseTrap = trapFocus(overlay);
    },
  };
}

function errorBanner(message: string): HTMLElement {
  const banner = el("div", { class: "error-banner", role: "alert" });
  banner.append(icon("warning", 18), el("span", { text: message }));
  return banner;
}

function setButtonBusy(
  button: HTMLButtonElement,
  busy: boolean,
  busyText: string,
  normalIcon: Parameters<typeof icon>[0],
  normalText: string,
): void {
  button.disabled = busy;
  if (busy) {
    button.replaceChildren(el("span", { class: "status-dot" }), document.createTextNode(busyText));
  } else {
    button.replaceChildren(icon(normalIcon, 18), document.createTextNode(normalText));
  }
}

function apiErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return fallback;
  return error instanceof Error && error.message ? error.message : fallback;
}

/** Add-phone form + shared one-time token view. */
function buildAddDeviceView(
  body: HTMLElement,
  onCreated: () => void,
  onManageDevices: () => void,
  onTokenDone: () => void,
): DialogView {
  const root = el("div", { class: "dialog-view" });
  const field = el("div", { class: "field" });
  const label = el("label", { for: "add-device-name", text: "Person's name" });
  const input = el("input", {
    id: "add-device-name",
    type: "text",
    placeholder: "e.g. Sam",
    maxlength: "60",
  }) as HTMLInputElement;
  field.append(label, input);
  const errorSlot = el("div");
  const actions = el("div", { class: "toolbar-row" });
  const submit = el("button", { class: "btn primary", type: "button" });
  setButtonBusy(submit, false, "Creating…", "plus", "Create device");
  actions.append(submit);
  root.append(field, errorSlot, actions);
  if ((snapshot?.devices.length ?? 0) > 0) {
    const manageRow = el("div", { class: "toolbar-row" });
    const manage = el("button", { class: "btn ghost", type: "button", text: "Manage devices" });
    manage.addEventListener("click", () => onManageDevices());
    manageRow.append(manage);
    root.append(manageRow);
  }

  let busy = false;
  let tokenView: TokenViewHandle | null = null;

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      submit.click();
    }
  });

  submit.addEventListener("click", async () => {
    if (busy) return;
    const name = input.value.trim();
    if (!name) {
      errorSlot.replaceChildren(errorBanner("Enter a name first."));
      input.focus();
      return;
    }
    busy = true;
    setButtonBusy(submit, true, "Creating…", "plus", "Create device");
    errorSlot.replaceChildren();
    try {
      const device = await api.addDevice(name);
      onCreated();
      body.replaceChildren();
      tokenView = renderTokenView({
        device,
        intro: `Shown once for ${name}. Paste it into the logging app on that iPhone as a Bearer token.`,
        doneLabel: "Done",
        onDone: () => {
          tokenView?.dispose();
          tokenView = null;
          onTokenDone();
        },
      });
      body.append(tokenView.root);
      body.scrollTop = 0;
      body.querySelector<HTMLElement>(".token-view .btn.primary")?.focus();
    } catch (error) {
      errorSlot.replaceChildren(
        errorBanner(
          apiErrorMessage(error, "The Whereabouts backend could not create the device. Try again in a moment."),
        ),
      );
      busy = false;
      setButtonBusy(submit, false, "Creating…", "plus", "Create device");
    }
  });

  return {
    root,
    dispose() {
      tokenView?.dispose();
      tokenView = null;
      input.value = "";
    },
    focus() {
      input.focus();
    },
  };
}

function deviceSubtitle(device: DeviceLive): string {
  const parts = [device.last_seen_ts ? `Last seen ${formatTime(device.last_seen_ts)}` : "Never used"];
  const place = device.last_place_name ?? device.last_road_name;
  if (place) parts.push(place);
  return parts.join(" · ");
}

/** Existing-device management: replace a lost token or remove an unused device. */
function buildManageDevicesView(body: HTMLElement, onClose: () => void): DialogView {
  const root = el("div", { class: "dialog-view" });
  let busyId: number | null = null;
  let tokenView: TokenViewHandle | null = null;
  let disposed = false;

  const showList = (errorMessage?: string) => {
    tokenView?.dispose();
    tokenView = null;
    root.replaceChildren();
    const devices = snapshot?.devices ?? [];
    if (devices.length === 0) {
      const empty = el("div", { class: "empty" });
      empty.append(
        el("h3", { text: "No phones left" }),
        el("p", { text: "Add a phone to start tracking again." }),
      );
      root.append(empty);
      return;
    }
    if (errorMessage) root.append(errorBanner(errorMessage));
    const list = el("div", { class: "stack manage-list" });
    for (const device of devices) {
      const card = el("div", { class: "card manage-card", "data-device-id": device.id });
      const info = el("div", { class: "manage-info" });
      const title = el("div", { class: "device-name" });
      title.append(el("span", { class: "ellipsis", text: device.name }));
      info.append(title, el("div", { class: "device-sub", text: deviceSubtitle(device) }));
      const actions = el("div", { class: "manage-actions" });
      const rotate = el("button", { class: "btn", type: "button" });
      rotate.append(icon("refresh", 18), document.createTextNode("Replace token"));
      rotate.disabled = busyId !== null;
      rotate.addEventListener("click", () => {
        if (busyId !== null) return;
        showRotateConfirm(device);
      });
      actions.append(rotate);
      const unused = device.last_seen_ts === null || device.last_seen_ts === undefined;
      if (unused) {
        const remove = el("button", { class: "btn danger", type: "button" });
        remove.append(icon("close", 18), document.createTextNode("Remove unused device"));
        remove.disabled = busyId !== null;
        remove.addEventListener("click", () => {
          if (busyId !== null) return;
          showRemoveConfirm(device);
        });
        actions.append(remove);
      }
      card.append(info, actions);
      list.append(card);
    }
    root.append(list);
    if (root.isConnected) root.querySelector<HTMLElement>("button:not([disabled])")?.focus();
  };

  const showRotateConfirm = (device: DeviceLive) => {
    tokenView?.dispose();
    tokenView = null;
    const back = el("div", { class: "toolbar-row" });
    const backBtn = el("button", { class: "btn ghost", type: "button" });
    backBtn.append(icon("chevron-left", 18), document.createTextNode("Back"));
    backBtn.addEventListener("click", () => {
      if (busyId !== null) return;
      showList();
    });
    back.append(backBtn);
    const card = el("div", { class: "card confirm-card" });
    card.append(
      el("div", { class: "detail-title", text: `Replace token for ${device.name}?` }),
      el("p", {
        class: "detail-sub",
        text:
          "The current token stops working immediately. Paste the new token into the logging app on that phone. Your trip history stays.",
      }),
    );
    const errorSlot = el("div");
    const actions = el("div", { class: "toolbar-row" });
    const confirm = el("button", { class: "btn primary", type: "button" });
    setButtonBusy(confirm, false, "Replacing…", "refresh", "Replace token");
    const cancel = el("button", { class: "btn ghost", type: "button", text: "Cancel" });
    cancel.addEventListener("click", () => {
      if (busyId !== null) return;
      showList();
    });
    actions.append(confirm, cancel);

    confirm.addEventListener("click", async () => {
      if (busyId !== null) return;
      busyId = device.id;
      setButtonBusy(confirm, true, "Replacing…", "refresh", "Replace token");
      cancel.disabled = true;
      backBtn.disabled = true;
      errorSlot.replaceChildren();
      try {
        const updated = await api.rotateToken(device.id);
        busyId = null;
        if (disposed) {
          void feed?.refreshNow();
          return;
        }
        showToken(device, updated);
        void feed?.refreshNow();
      } catch (error) {
        busyId = null;
        if (disposed) return;
        setButtonBusy(confirm, false, "Replacing…", "refresh", "Replace token");
        cancel.disabled = false;
        backBtn.disabled = false;
        errorSlot.replaceChildren(
          errorBanner(
            error instanceof ApiError && error.status === 404
              ? "This device no longer exists. Go back and refresh the list."
              : apiErrorMessage(error, "The token could not be replaced. Check the connection and try again."),
          ),
        );
      }
    });
    card.append(errorSlot, actions);
    root.append(back, card);
    body.scrollTop = 0;
    backBtn.focus();
  };

  const showToken = (device: DeviceLive, updated: NewDevice) => {
    root.replaceChildren();
    const view = renderTokenView({
      device: updated,
      heading: `New token for ${device.name}`,
      intro:
        "The old token no longer works. Paste this token into the logging app on that phone. It is shown only once — Whereabouts stores just a hash of it.",
      warning: "Trip history is kept. If you close this without copying it, you will need to replace the token again.",
      doneLabel: "Done",
      onDone: () => {
        view.dispose();
        tokenView = null;
        onClose();
      },
    });
    tokenView = view;
    root.append(view.root);
    body.scrollTop = 0;
    view.root.querySelector<HTMLElement>(".btn.primary")?.focus();
  };

  const showRemoveConfirm = (device: DeviceLive) => {
    tokenView?.dispose();
    tokenView = null;
    const back = el("div", { class: "toolbar-row" });
    const backBtn = el("button", { class: "btn ghost", type: "button" });
    backBtn.append(icon("chevron-left", 18), document.createTextNode("Back"));
    backBtn.addEventListener("click", () => {
      if (busyId !== null) return;
      showList();
    });
    back.append(backBtn);
    const card = el("div", { class: "card confirm-card" });
    card.append(
      el("div", { class: "detail-title", text: `Remove ${device.name}?` }),
      el("p", {
        class: "detail-sub",
        text:
          "This device has never sent a fix, so it has no trip history. Removing it deletes the device and its token immediately and cannot be undone.",
      }),
    );
    const errorSlot = el("div");
    const actions = el("div", { class: "toolbar-row" });
    const confirm = el("button", { class: "btn danger", type: "button" });
    confirm.append(icon("close", 18), document.createTextNode("Remove unused device"));
    const cancel = el("button", { class: "btn ghost", type: "button", text: "Cancel" });
    cancel.addEventListener("click", () => {
      if (busyId !== null) return;
      showList();
    });
    actions.append(confirm, cancel);

    confirm.addEventListener("click", async () => {
      if (busyId !== null) return;
      busyId = device.id;
      confirm.disabled = true;
      confirm.replaceChildren(el("span", { class: "status-dot" }), document.createTextNode("Removing…"));
      cancel.disabled = true;
      backBtn.disabled = true;
      errorSlot.replaceChildren();
      try {
        await api.deleteDevice(device.id);
        busyId = null;
        forgetDevice(device.id);
        if (disposed) return;
        if ((snapshot?.devices.length ?? 0) === 0) {
          onClose();
          return;
        }
        showList();
        void feed?.refreshNow();
      } catch (error) {
        const status = error instanceof ApiError ? error.status : 0;
        busyId = null;
        if (disposed) {
          if (status === 404) forgetDevice(device.id);
          return;
        }
        if (status === 404) {
          forgetDevice(device.id);
          if ((snapshot?.devices.length ?? 0) === 0) {
            onClose();
            return;
          }
          showList();
          return;
        }
        if (status === 409) {
          void feed?.refreshNow();
          showList(
            `${device.name} has recorded data, so it cannot be removed. Replace its token instead.`,
          );
          return;
        }
        showList(
          apiErrorMessage(error, "The device could not be removed. Check the connection and try again."),
        );
      }
    });
    card.append(errorSlot, actions);
    root.append(back, card);
    body.scrollTop = 0;
    backBtn.focus();
  };

  showList();

  return {
    root,
    dispose() {
      disposed = true;
      tokenView?.dispose();
      tokenView = null;
    },
    focus() {
      const first = root.querySelector<HTMLElement>("button:not([disabled])");
      first?.focus();
    },
  };
}

/* -------------------------------- boot ------------------------------ */

async function boot(): Promise<void> {
  shell = null;
  roadMap = null;
  livePanel = null;
  history = null;
  inspector = null;
  initialView = "pending";
  onboardingVisible = false;
  renderBoot(app!, "Loading Whereabouts…");
  try {
    const initial = await api.live();
    setUnits(initial.units);
    startFeed();
    if (initial.devices.length === 0) {
      snapshot = initial;
      openOnboarding();
      return;
    }
    applySnapshot(initial);
  } catch (error) {
    const message =
      error instanceof Error ? error.message : "The Whereabouts backend did not respond.";
    renderBootError(app!, message, () => void boot());
  }
}

function startFeed(): void {
  if (feed) return;
  feed = new LiveFeed({
    onSnapshot: (snap) => applySnapshot(snap),
    onStatus: (status) => setStatus(status),
    onError: (message) => {
      if (!roadMap) setStatus("error");
      void message;
    },
  });
  feed.start();
  // Safety net: even with a healthy socket, refresh once a minute so dwell
  // labels and markers reconverge after missed frames on iOS.
  if (refreshTimer === null) {
    refreshTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") void feed?.refreshNow();
    }, 60_000);
  }
}

watchSystemTheme((nextTheme) => {
  // Only follow the OS while the user has not chosen a theme explicitly.
  if (readThemePreference()) return;
  if (nextTheme !== theme) {
    theme = nextTheme;
    applyTheme(theme);
    roadMap?.setTheme(theme);
    inspector?.setTheme(theme);
    shell?.themeButton.replaceChildren(icon(theme === "dark" ? "sun" : "moon", 20));
  }
});

window.addEventListener("beforeunload", () => {
  feed?.stop();
  livePanel?.destroy();
  if (refreshTimer !== null) window.clearInterval(refreshTimer);
});

// Register the network-only service worker (needed for PWA installability).
if ("serviceWorker" in navigator && window.isSecureContext) {
  window.addEventListener("load", () => {
    navigator.serviceWorker
      .register(new URL("sw.js", document.baseURI).href, { scope: "./" })
      .catch(() => {
        /* PWA installability is optional; the map works without it. */
      });
  });
}

void boot();
