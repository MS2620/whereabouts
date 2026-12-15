/**
 * MapLibre wrapper: online style or local PMTiles basemap plus every Whereabouts
 * overlay (live trails, zone rings, trip route with speed colouring, dashed
 * driveway connectors, event markers and vehicle markers).
 */
import * as maplibregl from "maplibre-gl";
// MapLibre 6 derives the worker URL from import.meta.url at runtime, which
// bundlers cannot see. Import it as a static asset URL instead so the add-on
// ships a self-contained worker next to the app (no CDN, no missing file).
import maplibreWorkerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url";
import {
  LngLatBounds,
  Map as MapLibreMap,
  Marker,
  type GeoJSONSource,
} from "maplibre-gl";
import { PMTiles, Protocol } from "pmtiles";
import type { MapConfig, DrivingEvent, Place, TripDetail, TripPoint } from "./api";
import { apiUrl } from "./api";
import { type TravelMode, TRAVEL } from "./travel";
import { buildMapStyle, themeColors, type Theme } from "./style";
import { formatSpeed, formatSpeedNumber, getUnits, pointMph } from "./units";
import { decodePolyline6 } from "./polyline";
import { cardinal, initials } from "./format";
import { generateIcon } from "./sprite";

/** Relative path of the active offline PMTiles archive (Ingress-safe). */
export function pmtilesUrlFor(version: number): string {
  return apiUrl(`maps/region.pmtiles?v=${version}`);
}

let protocolInstalled = false;
let workerConfigured = false;
let pmtilesProtocol: Protocol | null = null;

function installPmtilesProtocol(): void {
  if (protocolInstalled) return;
  protocolInstalled = true;
  if (!workerConfigured) {
    workerConfigured = true;
    maplibregl.setWorkerUrl(maplibreWorkerUrl);
  }
  pmtilesProtocol = new Protocol();
  maplibregl.addProtocol("pmtiles", pmtilesProtocol.tile);
}

/** Register (or reuse) the PMTiles source for the given archive URL. */
function ensurePmtilesArchive(pmtilesUrl: string): void {
  installPmtilesProtocol();
  if (!pmtilesProtocol || pmtilesProtocol.tiles.has(pmtilesUrl)) return;
  pmtilesProtocol.add(new PMTiles(pmtilesUrl));
}

export type RouteMode = "solid" | "speed";

interface VehicleEntry {
  marker: Marker;
  element: HTMLButtonElement;
  bubble: HTMLElement;
  speedEl: HTMLElement;
  roadEl: HTMLElement;
  limitEl: HTMLElement;
  avatar: HTMLElement;
  battery: HTMLElement;
  place: HTMLElement;
}

export interface VehicleView {
  id: number;
  name: string;
  color: string;
  lat: number;
  lon: number;
  bearing: number | null;
  moving: boolean;
  mode: TravelMode;
  speedMph: number | null;
  limitMph: number | null;
  batteryPct: number | null;
  charging: boolean;
  /** Current zone ("Home", or "Home · 7 hr" when stationary), otherwise the road. */
  locationLabel: string | null;
}

const EMPTY_FC: GeoJSON.FeatureCollection = { type: "FeatureCollection", features: [] };

export class RoadMap {
  readonly map: MapLibreMap;
  private theme: Theme;
  private vehicles = new Map<number, VehicleEntry>();
  private vehicleViews = new Map<number, VehicleView>();
  private lastPlaces: Place[] = [];
  private lastPlacesVisible = true;
  private lastTrails: Array<{ deviceId: number; color: string; points: Array<[number, number]> }> = [];
  private liveVisible = true;
  private eventMarkers: Marker[] = [];
  private placeMarkers = new Map<number, Marker>();
  private ready = false;
  private readyWaiters: Array<() => void> = [];
  private onVehicleClick?: (deviceId: number) => void;
  private onEventClick?: (eventId: number) => void;
  private mapMode: "online" | "offline" = "offline";
  private onlineStyleUrl = "";
  private pmtilesVersion = 0;
  private defaultCenter: { center: [number, number]; zoom: number } = {
    center: [-4.0, 55.3],
    zoom: 4.9,
  };

  constructor(container: HTMLElement, theme: Theme, mapConfig?: MapConfig) {
    installPmtilesProtocol();
    this.theme = theme;
    this.applyConfigValues(mapConfig);
    const style = this.styleSpec();
    const [centerLng, centerLat] = this.defaultCenter.center;
    this.map = new maplibregl.Map({
      container,
      style,
      center: [centerLng, centerLat],
      zoom: this.defaultCenter.zoom,
      minZoom: 2,
      maxZoom: 19,
      attributionControl: { compact: true },
      localIdeographFontFamily: "system-ui, sans-serif",
      fadeDuration: 120,
      dragRotate: false,
      pitchWithRotate: false,
      touchPitch: false,
    });
    this.map.touchZoomRotate.disableRotation();
    // No sprite sheet is shipped or fetched; every referenced icon is drawn
    // locally on demand (shields, one-way arrows, town dots, POI dots). The
    // resolver runs before MapLibre treats an image as missing, so it also
    // avoids the "Image could not be loaded" warning that `styleimagemissing`
    // (fired only afterwards) produces.
    this.map.setMissingStyleImageResolver((id) => {
      if (!id || this.map.hasImage(id)) return;
      const image = generateIcon(id, this.theme);
      if (image) this.map.addImage(id, image, { pixelRatio: id.includes("shield") ? 1 : 2 });
    });
    this.map.on("load", () => this.markReady());
    // MapLibre markers only re-project on camera events (move/idle). A container
    // resize (phone rotation, sheet docking) changes the projection without one,
    // leaving every marker at its old pixel position until the next pan.
    this.map.on("resize", () => this.repositionMarkers());
  }

  private applyConfigValues(config?: MapConfig): void {
    if (!config) return;
    this.mapMode = config.map_mode === "online" ? "online" : "offline";
    this.onlineStyleUrl = config.online_style_url ?? "";
    this.pmtilesVersion = Number.isFinite(config.pmtiles_version) ? config.pmtiles_version : 0;
    if (config.default_center) this.defaultCenter = config.default_center;
  }

  private styleSpec(): ReturnType<typeof buildMapStyle> {
    const pmtilesUrl = pmtilesUrlFor(this.pmtilesVersion);
    if (this.mapMode === "offline") ensurePmtilesArchive(pmtilesUrl);
    return buildMapStyle({
      mapMode: this.mapMode,
      pmtilesUrl,
      onlineStyleUrl: this.onlineStyleUrl,
      theme: this.theme,
    });
  }

  /** Rebuild the style and reinstall overlays once the new sources are ready. */
  private reloadStyle(): void {
    this.ready = false;
    this.map.setStyle(this.styleSpec(), { diff: false });
    this.map.once("style.load", () => this.markReady());
    // Some MapLibre versions emit style.load before the new sources exist;
    // styledata is the belt-and-braces fallback.
    this.map.once("styledata", () => {
      if (!this.ready && this.map.isStyleLoaded()) this.markReady();
    });
  }

  /** Apply a live map configuration (mode, style URL, PMTiles version). */
  setMapConfig(config?: MapConfig): void {
    if (!config) return;
    const nextMode = config.map_mode === "online" ? "online" : "offline";
    const nextStyleUrl = config.online_style_url ?? "";
    const nextVersion = Number.isFinite(config.pmtiles_version) ? config.pmtiles_version : 0;
    const styleChanged =
      nextMode !== this.mapMode ||
      nextStyleUrl !== this.onlineStyleUrl ||
      (nextMode === "offline" && nextVersion !== this.pmtilesVersion);
    this.mapMode = nextMode;
    this.onlineStyleUrl = nextStyleUrl;
    this.pmtilesVersion = nextVersion;
    this.defaultCenter = config.default_center ?? this.defaultCenter;
    if (styleChanged) this.reloadStyle();
  }

  /** Force every HTML marker to re-project against the current camera. */
  private repositionMarkers(): void {
    for (const entry of this.vehicles.values()) entry.marker.setLngLat(entry.marker.getLngLat());
    for (const marker of this.placeMarkers.values()) marker.setLngLat(marker.getLngLat());
    for (const marker of this.eventMarkers) marker.setLngLat(marker.getLngLat());
  }

  /** Compact zoom control positioned clear of the floating top bar. */
  addZoomControl(): void {
    this.map.addControl(
      new maplibregl.NavigationControl({ showCompass: false, visualizePitch: false }),
      "top-right",
    );
  }

  private markReady(): void {
    if (this.ready) return;
    this.ready = true;
    this.installOverlayLayers();
    for (const waiter of this.readyWaiters.splice(0)) waiter();
  }

  /** Run `fn` once the style is fully loaded (immediately when already loaded). */
  whenReady(fn: () => void): void {
    if (this.ready) fn();
    else this.readyWaiters.push(fn);
  }

  onOpenVehicle(fn: (deviceId: number) => void): void {
    this.onVehicleClick = fn;
  }

  onOpenEvent(fn: (eventId: number) => void): void {
    this.onEventClick = fn;
  }

  /** Fired once if the local offline archive cannot be read. */
  onTileError(fn: (message: string) => void): void {
    this.map.on("error", (event) => {
      // Online styles fetch their own tiles; an online error is not a missing
      // offline archive, so never show the "offline map missing" warning there.
      if (this.mapMode === "online") return;
      const message = event.error?.message ?? "";
      if (!/pmtiles|region\.pmtiles|gb\.pmtiles|Bad response|Wrong magic/i.test(message)) return;
      fn(message);
    });
  }

  setTheme(theme: Theme): void {
    if (theme === this.theme) return;
    this.theme = theme;
    this.reloadStyle();
  }

  private installOverlayLayers(): void {
    const colors = themeColors(this.theme);
    const map = this.map;
    if (map.getSource("zones")) return;
    // Add route/trail/zone layers underneath the basemap's text labels so
    // place and road names stay readable on top of the overlays.
    const beforeLabels = this.firstSymbolLayerId();

    map.addSource("zones", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "zones-fill",
      type: "fill",
      source: "zones",
      paint: { "fill-color": colors.accent, "fill-opacity": 0.05 },
    }, beforeLabels);
    map.addLayer({
      id: "zones-ring",
      type: "line",
      source: "zones",
      paint: {
        "line-color": colors.accent,
        "line-width": 1.5,
        "line-dasharray": [2, 2],
        "line-opacity": 0.7,
      },
    }, beforeLabels);

    map.addSource("live-trails", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "live-trails-line",
      type: "line",
      source: "live-trails",
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": ["get", "color"],
        "line-width": 4,
        "line-opacity": 0.9,
      },
    }, beforeLabels);

    map.addSource("trip-connectors", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "trip-connectors-line",
      type: "line",
      source: "trip-connectors",
      layout: { "line-cap": "butt", "line-join": "round" },
      paint: {
        "line-color": colors.muted,
        "line-width": 2,
        "line-dasharray": [1.5, 1.5],
        "line-opacity": 0.8,
      },
    }, beforeLabels);

    map.addSource("trip-route", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "trip-route-line",
      type: "line",
      source: "trip-route",
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": ["coalesce", ["get", "color"], colors.accent],
        "line-width": 5,
        "line-opacity": 0.95,
      },
    }, beforeLabels);

    map.addSource("trip-ends", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "trip-ends-circle",
      type: "circle",
      source: "trip-ends",
      paint: {
        "circle-radius": 6,
        "circle-color": ["get", "color"],
        "circle-stroke-color": colors.surface,
        "circle-stroke-width": 2,
      },
    }, beforeLabels);

    this.restoreState();
  }

  private firstSymbolLayerId(): string | undefined {
    const layers = this.map.getStyle()?.layers ?? [];
    return layers.find((layer) => layer.type === "symbol")?.id;
  }

  /** Reapply overlays and markers after a style swap or first load. */
  private restoreState(): void {
    this.setPlaces(this.lastPlaces, this.lastPlacesVisible);
    this.setLiveTrails(this.lastTrails);
    for (const view of this.vehicleViews.values()) this.upsertVehicle(view, false);
    this.setLiveVisible(this.liveVisible);
    if (this.currentTrip) this.renderTripLayers(this.currentTrip, this._routeMode);
  }

  /* --------------------------- places/zones -------------------------- */

  setPlaces(places: Place[], visible: boolean): void {
    this.lastPlaces = places;
    this.lastPlacesVisible = visible;
    const source = this.map.getSource("zones") as GeoJSONSource | undefined;
    source?.setData({
      type: "FeatureCollection",
      features: visible
        ? places.map((place) =>
            circlePolygon(place.lon, place.lat, place.radius_m ?? 150, {
              name: place.name,
              place_id: place.id,
            }),
          )
        : [],
    });

    const keep = new Set(visible ? places.map((p) => p.id) : []);
    for (const [id, marker] of this.placeMarkers) {
      if (!keep.has(id)) {
        marker.remove();
        this.placeMarkers.delete(id);
      }
    }
    if (!visible) return;
    for (const place of places) {
      const existing = this.placeMarkers.get(place.id);
      if (existing) {
        const label = existing.getElement();
        if (label.textContent !== place.name) label.textContent = place.name;
        const { lng, lat } = existing.getLngLat();
        if (lng !== place.lon || lat !== place.lat) existing.setLngLat([place.lon, place.lat]);
        continue;
      }
      const label = document.createElement("div");
      label.className = "zone-label";
      label.textContent = place.name;
      const marker = new maplibregl.Marker({ element: label, anchor: "center" })
        .setLngLat([place.lon, place.lat])
        .addTo(this.map);
      this.placeMarkers.set(place.id, marker);
    }
  }

  /* ----------------------------- live trails ------------------------- */

  setLiveTrails(
    trails: Array<{ deviceId: number; color: string; points: Array<[number, number]> }>,
  ): void {
    this.lastTrails = trails;
    const source = this.map.getSource("live-trails") as GeoJSONSource | undefined;
    if (!source || !this.liveVisible) return;
    const features: GeoJSON.Feature[] = [];
    for (const trail of trails) {
      const points = trail.points.filter(
        (point): point is [number, number] =>
          Array.isArray(point) &&
          point.length === 2 &&
          Number.isFinite(point[0]) &&
          Number.isFinite(point[1]),
      );
      if (points.length < 2) continue;
      features.push({
        type: "Feature",
        properties: { device_id: trail.deviceId, color: trail.color },
        geometry: { type: "LineString", coordinates: points },
      });
    }
    source.setData({ type: "FeatureCollection", features });
  }

  /* --------------------------- vehicle markers ----------------------- */

  private recreateVehicleMarkers(): void {
    for (const entry of this.vehicles.values()) entry.marker.remove();
    this.vehicles.clear();
  }

  upsertVehicle(view: VehicleView, reposition = true): void {
    this.vehicleViews.set(view.id, view);
    let entry = this.vehicles.get(view.id);
    if (!entry) {
      const root = document.createElement("button");
      root.type = "button";
      root.className = "vehicle-marker";
      root.setAttribute("aria-label", `${view.name} live position`);
      root.innerHTML = `
        <span class="vehicle-halo"></span>
        <span class="vehicle-avatar"></span>
        <span class="vehicle-arrow-wrap" aria-hidden="true">
          <svg viewBox="0 0 24 24" class="vehicle-arrow"><path d="M12 2 4.5 21 12 17l7.5 4L12 2Z" /></svg>
        </span>
        <span class="vehicle-battery" hidden></span>
        <span class="vehicle-place" hidden></span>
        <span class="vehicle-bubble" hidden>
          <span class="vehicle-speed"></span>
          <span class="vehicle-road"></span>
          <span class="vehicle-limit"></span>
        </span>`;
      const marker = new maplibregl.Marker({ element: root, anchor: "center" })
        .setLngLat([view.lon, view.lat])
        .addTo(this.map);
      root.addEventListener("click", (event) => {
        event.stopPropagation();
        this.onVehicleClick?.(view.id);
      });
      entry = {
        marker,
        element: root,
        bubble: root.querySelector(".vehicle-bubble") as HTMLElement,
        speedEl: root.querySelector(".vehicle-speed") as HTMLElement,
        roadEl: root.querySelector(".vehicle-road") as HTMLElement,
        limitEl: root.querySelector(".vehicle-limit") as HTMLElement,
        avatar: root.querySelector(".vehicle-avatar") as HTMLElement,
        battery: root.querySelector(".vehicle-battery") as HTMLElement,
        place: root.querySelector(".vehicle-place") as HTMLElement,
      };
      this.vehicles.set(view.id, entry);
    }

    if (reposition) entry.marker.setLngLat([view.lon, view.lat]);
    entry.element.style.setProperty("--ring", view.color);
    entry.avatar.textContent = initials(view.name);
    entry.avatar.style.background = view.color;
    entry.element.dataset.name = view.name;

    const arrowWrap = entry.element.querySelector(".vehicle-arrow-wrap") as HTMLElement;
    if (view.moving && view.bearing !== null) {
      arrowWrap.style.display = "";
      arrowWrap.style.transform = `rotate(${view.bearing}deg)`;
      const dir = cardinal(view.bearing);
      arrowWrap.setAttribute("title", dir ? `Heading ${dir}` : "Heading");
    } else {
      arrowWrap.style.display = "none";
    }

    entry.element.classList.toggle("is-moving", view.moving);
    entry.element.classList.toggle("is-parked", !view.moving);
    entry.element.hidden = !this.liveVisible;

    // Battery % (and charging bolt) on the avatar ring.
    if (view.batteryPct !== null && Number.isFinite(view.batteryPct)) {
      entry.battery.hidden = false;
      entry.battery.textContent = `${Math.round(view.batteryPct)}%${view.charging ? " ⚡" : ""}`;
      entry.battery.classList.toggle("is-low", view.batteryPct <= 20);
    } else {
      entry.battery.hidden = true;
    }

    // Location pill while parked or stopped ("Home · 7 hr", or the road name).
    if (!view.moving && view.locationLabel) {
      entry.place.hidden = false;
      entry.place.textContent = view.locationLabel;
    } else {
      entry.place.hidden = true;
    }

    if (view.moving) {
      entry.bubble.hidden = false;
      entry.speedEl.textContent =
        view.mode === "pedestrian" ? TRAVEL.pedestrian.moving : view.speedMph === null ? "—" : formatSpeedNumber(view.speedMph);
      const unit = document.createElement("span");
      unit.className = "unit";
      unit.textContent = getUnits() === "metric" ? "km/h" : "mph";
      if (view.mode !== "pedestrian") entry.speedEl.append(unit);
      entry.roadEl.textContent = view.locationLabel ?? "";
      entry.roadEl.hidden = !view.locationLabel;
      if (view.mode === "auto" && view.limitMph) {
        entry.limitEl.hidden = false;
        entry.limitEl.textContent = formatSpeedNumber(view.limitMph);
        entry.limitEl.classList.toggle(
          "is-over",
          (view.speedMph ?? 0) > view.limitMph * 1.1 + 2,
        );
      } else {
        entry.limitEl.hidden = true;
      }
    } else {
      entry.bubble.hidden = true;
    }
  }

  removeVehicle(deviceId: number): void {
    this.vehicleViews.delete(deviceId);
    const entry = this.vehicles.get(deviceId);
    if (entry) {
      entry.marker.remove();
      this.vehicles.delete(deviceId);
    }
  }

  clearVehicles(): void {
    this.vehicleViews.clear();
    this.recreateVehicleMarkers();
  }

  /** Currently rendered live marker count (used for empty-state copy). */
  get liveMarkerCount(): number {
    return this.vehicles.size;
  }

  /** True while a matched route is displayed (Live overlays stay hidden). */
  get hasTrip(): boolean {
    return this.currentTrip !== null;
  }

  /** Show/hide live positions and trails (hidden while inspecting a trip). */
  setLiveVisible(visible: boolean): void {
    this.liveVisible = visible;
    for (const entry of this.vehicles.values()) entry.element.hidden = !visible;
    const source = this.map.getSource("live-trails") as GeoJSONSource | undefined;
    if (!source) return;
    source.setData(
      visible
        ? {
            type: "FeatureCollection",
            features: this.lastTrails
              .filter((t) => t.points.length > 1)
              .map((t) => ({
                type: "Feature" as const,
                properties: { color: t.color },
                geometry: { type: "LineString" as const, coordinates: t.points },
              })),
          }
        : EMPTY_FC,
    );
  }

  /** Ease to a device without ripping the user out of a sensible zoom. */
  focusDevice(lat: number, lon: number, zoom?: number): void {
    this.map.flyTo({
      center: [lon, lat],
      zoom: zoom ?? Math.max(this.map.getZoom(), 14),
      duration: prefersReducedMotion() ? 0 : 600,
    });
  }

  /* ----------------------------- trip rendering ---------------------- */

  showTrip(detail: TripDetail, fit: boolean): void {
    this.renderTripLayers(detail, this.routeMode);
    if (!fit) return;
    this.fitCurrentTrip();
  }

  /** Fit the camera to the route currently drawn (no-op without a trip). */
  fitCurrentTrip(): void {
    const detail = this.currentTrip;
    if (!detail) return;
    const coords = tripCoordinates(detail);
    const bounds = new LngLatBounds();
    const fitCoords =
      coords.length > 1 ? coords : detail.points.map((p) => [p.lon, p.lat] as [number, number]);
    for (const [lon, lat] of fitCoords) bounds.extend([lon, lat]);
    if (!bounds.isEmpty()) {
      this.map.fitBounds(bounds, {
        padding: this.fitPadding(16),
        maxZoom: 16,
        duration: prefersReducedMotion() ? 0 : 600,
      });
    }
  }

  setRouteMode(mode: RouteMode, detail: TripDetail): void {
    this._routeMode = mode;
    this.renderTripLayers(detail, mode);
  }

  get routeMode(): RouteMode {
    return this._routeMode;
  }

  private _routeMode: RouteMode = "solid";
  private currentTrip: TripDetail | null = null;

  private renderTripLayers(detail: TripDetail, mode: RouteMode): void {
    this.currentTrip = detail;
    const colors = themeColors(this.theme);
    const { trip, events, points } = detail;

    const coords = tripCoordinates(detail);
    const routeSource = this.map.getSource("trip-route") as GeoJSONSource | undefined;
    routeSource?.setData(routeFeature(coords, points, mode, colors));

    // Dashed lead-in / lead-out connectors (car parks, private driveways).
    const connectors: GeoJSON.Feature[] = [];
    for (const raw of [trip.lead_in_geojson, trip.lead_out_geojson]) {
      const geo = decodeGeoJsonValue(raw);
      if (!geo) continue;
      for (const feature of flattenGeoJson(geo)) {
        if (
          feature.geometry.type === "LineString" ||
          feature.geometry.type === "MultiLineString"
        ) {
          connectors.push({ type: "Feature", properties: {}, geometry: feature.geometry });
        }
      }
    }
    (this.map.getSource("trip-connectors") as GeoJSONSource | undefined)?.setData({
      type: "FeatureCollection",
      features: connectors,
    });

    // Start and end dots.
    const ends: GeoJSON.Feature[] = [];
    if (coords.length > 0) {
      ends.push(
        {
          type: "Feature",
          properties: { role: "start", color: colors.ok },
          geometry: { type: "Point", coordinates: coords[0] },
        },
        {
          type: "Feature",
          properties: { role: "end", color: colors.over },
          geometry: { type: "Point", coordinates: coords[coords.length - 1] },
        },
      );
    }
    (this.map.getSource("trip-ends") as GeoJSONSource | undefined)?.setData({
      type: "FeatureCollection",
      features: ends,
    });

    this.setEventMarkers(events);
  }

  private setEventMarkers(events: DrivingEvent[]): void {
    for (const marker of this.eventMarkers) marker.remove();
    this.eventMarkers = [];
    const colors = themeColors(this.theme);
    for (const event of events) {
      if (!Number.isFinite(event.lat) || !Number.isFinite(event.lon)) continue;
      const root = document.createElement("button");
      root.type = "button";
      root.className = `event-marker event-${eventKind(event.event_type)}`;
      root.style.setProperty("--event-color", eventColor(event.event_type, colors));
      root.title = eventTitle(event);
      root.setAttribute("aria-label", eventTitle(event));
      root.innerHTML = `<span></span>`;
      root.addEventListener("click", (e) => {
        e.stopPropagation();
        this.onEventClick?.(event.id);
      });
      this.eventMarkers.push(
        new maplibregl.Marker({ element: root, anchor: "center" })
          .setLngLat([event.lon, event.lat])
          .addTo(this.map),
      );
    }
  }

  clearTrip(): void {
    this.currentTrip = null;
    for (const id of ["trip-route", "trip-connectors", "trip-ends"]) {
      (this.map.getSource(id) as GeoJSONSource | undefined)?.setData(EMPTY_FC);
    }
    for (const marker of this.eventMarkers) marker.remove();
    this.eventMarkers = [];
  }

  /** Fit the camera around every known live position. */
  fitDevices(positions: Array<[number, number]>): void {
    if (positions.length === 1) {
      this.focusDevice(positions[0][1], positions[0][0], 13);
      return;
    }
    const bounds = new LngLatBounds();
    for (const [lon, lat] of positions) bounds.extend([lon, lat]);
    this.fitLiveBounds(bounds);
  }

  fitZones(places: Place[]): void {
    const bounds = new LngLatBounds();
    for (const place of places) {
      const center = new maplibregl.LngLat(place.lon, place.lat);
      bounds.extend(LngLatBounds.fromLngLat(center, place.radius_m ?? 150));
    }
    this.fitLiveBounds(bounds);
  }

  private fitLiveBounds(bounds: LngLatBounds): void {
    if (bounds.isEmpty()) return;
    this.map.fitBounds(bounds, {
      padding: this.fitPadding(13),
      maxZoom: 13,
      duration: prefersReducedMotion() ? 0 : 700,
    });
  }

  /** Camera padding that keeps the route visible around the UI panels. */
  private fitPadding(maxZoom: number): { top: number; bottom: number; left: number; right: number } {
    void maxZoom;
    if (window.innerWidth >= 900) {
      return { top: 90, bottom: 60, left: 60, right: 470 };
    }
    // Keep the matched route visible in the map peek above the inspector sheet.
    const bottom = Math.min(480, Math.round(window.innerHeight * 0.56));
    return { top: 96, bottom, left: 32, right: 32 };
  }

  /** Move the camera back to the configured default centre. */
  resetView(): void {
    const [lng, lat] = this.defaultCenter.center;
    this.map.flyTo({
      center: [lng, lat],
      zoom: this.defaultCenter.zoom,
      duration: prefersReducedMotion() ? 0 : 600,
    });
  }
}

/* ------------------------------ helpers ----------------------------- */

function prefersReducedMotion(): boolean {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

function eventKind(type: string): string {
  if (type === "harsh_brake") return "brake";
  if (type === "rapid_accel") return "accel";
  return "speed";
}

function eventColor(type: string, colors: ReturnType<typeof themeColors>): string {
  if (type === "harsh_brake") return colors.serious;
  if (type === "rapid_accel") return colors.slight;
  return colors.over;
}

function eventTitle(event: DrivingEvent): string {
  const accel =
    event.accel_mps2 !== null && event.accel_mps2 !== undefined
      ? ` at ${event.accel_mps2.toFixed(1)} m/s²`
      : "";
  if (event.event_type === "harsh_brake") return `Harsh braking${accel}`;
  if (event.event_type === "rapid_accel") return `Rapid acceleration${accel}`;
  return `Speeding: ${formatSpeed(event.observed_mph)} in a ${formatSpeed(event.limit_mph)} limit`;
}

function circlePolygon(
  lon: number,
  lat: number,
  radiusM: number,
  properties: Record<string, unknown>,
): GeoJSON.Feature<GeoJSON.Polygon> {
  const steps = 48;
  const dLat = radiusM / 111_320;
  const dLon = radiusM / (111_320 * (Math.cos((lat * Math.PI) / 180) || 1));
  const ring: Array<[number, number]> = [];
  for (let i = 0; i <= steps; i++) {
    const angle = (i / steps) * Math.PI * 2;
    ring.push([lon + Math.cos(angle) * dLon, lat + Math.sin(angle) * dLat]);
  }
  return { type: "Feature", properties, geometry: { type: "Polygon", coordinates: [ring] } };
}

interface SpeedSample {
  coord: [number, number];
  mph: number | null;
  limitMph: number | null;
}

type SpeedClass = "ok" | "slight" | "over" | "unknown";

/**
 * Build the route feature collection. Solid mode draws one accent line;
 * speed mode slices the matched polyline into within-limit (green),
 * slight-excess (amber) and speeding (red) segments.
 */
function routeFeature(
  coords: Array<[number, number]>,
  points: TripPoint[],
  mode: RouteMode,
  colors: ReturnType<typeof themeColors>,
): GeoJSON.FeatureCollection {
  if (coords.length < 2) return EMPTY_FC;
  if (mode === "solid" || points.length === 0) {
    return {
      type: "FeatureCollection",
      features: [
        { type: "Feature", properties: { color: colors.accent }, geometry: { type: "LineString", coordinates: coords } },
      ],
    };
  }

  const samples = speedSamples(coords, points);
  const features: GeoJSON.Feature[] = [];
  let segment: Array<[number, number]> = [samples[0].coord];
  let cls = classify(samples[0].mph, samples[0].limitMph);

  for (let i = 1; i < samples.length; i++) {
    const sample = samples[i];
    segment.push(sample.coord);
    const nextCls = classify(sample.mph, sample.limitMph);
    if (nextCls !== cls) {
      // Draw the boundary vertex in both segments so colour runs are gapless.
      features.push(lineFeature(segment, colorForClass(cls, colors)));
      segment = [sample.coord];
      cls = nextCls;
    }
  }
  if (segment.length > 1) features.push(lineFeature(segment, colorForClass(cls, colors)));
  return { type: "FeatureCollection", features };
}

function lineFeature(
  coordinates: Array<[number, number]>,
  color: string,
): GeoJSON.Feature<GeoJSON.LineString> {
  return { type: "Feature", properties: { color }, geometry: { type: "LineString", coordinates } };
}

function speedSamples(coords: Array<[number, number]>, points: TripPoint[]): SpeedSample[] {
  const valid = points.filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon));
  if (valid.length === 0) return coords.map((coord) => ({ coord, mph: null, limitMph: null }));
  // Walk both ordered sequences with a monotonic pointer: O(n + m).
  const out: SpeedSample[] = [];
  let cursor = 0;
  const dist = (coord: [number, number], p: TripPoint) =>
    (p.lon - coord[0]) ** 2 + (p.lat - coord[1]) ** 2;
  for (const coord of coords) {
    while (cursor + 1 < valid.length && dist(coord, valid[cursor + 1]) <= dist(coord, valid[cursor])) {
      cursor += 1;
    }
    const p = valid[cursor];
    out.push({ coord, mph: pointMph(p), limitMph: p.speed_limit_mph });
  }
  return out;
}

function classify(mph: number | null, limitMph: number | null): SpeedClass {
  if (mph === null || limitMph === null || limitMph <= 0) return "unknown";
  if (mph <= limitMph * 1.1 + 2) return "ok";
  if (mph <= limitMph * 1.25 + 5) return "slight";
  return "over";
}

function colorForClass(cls: SpeedClass, colors: ReturnType<typeof themeColors>): string {
  if (cls === "ok") return colors.ok;
  if (cls === "slight") return colors.slight;
  if (cls === "over") return colors.over;
  return colors.accent;
}

/** Matched Polyline6 when present, otherwise the raw point path. */
function tripCoordinates(detail: TripDetail): Array<[number, number]> {
  const decoded = decodePolyline6(detail.trip.matched_polyline6 ?? "");
  if (decoded.length > 1) return decoded;
  return detail.points
    .filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon))
    .map((p) => [p.lon, p.lat] as [number, number]);
}

/** Decode a connector column that may arrive as an object or JSON string. */
function decodeGeoJsonValue(raw: unknown): GeoJSON.GeoJSON | null {
  if (!raw) return null;
  if (typeof raw === "string") {
    try {
      return JSON.parse(raw) as GeoJSON.GeoJSON;
    } catch {
      return null;
    }
  }
  if (typeof raw === "object") return raw as GeoJSON.GeoJSON;
  return null;
}

function flattenGeoJson(geo: GeoJSON.GeoJSON): GeoJSON.Feature[] {
  if (geo.type === "FeatureCollection") return geo.features;
  if (geo.type === "Feature") return [geo];
  return [{ type: "Feature", properties: {}, geometry: geo }];
}
