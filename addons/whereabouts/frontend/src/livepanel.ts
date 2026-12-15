/**
 * Live Circle panel: both people as avatar cards with battery, charging
 * state, current zone or road, speed/limit while driving, and quick focus.
 */
import { safeAvatarUrl, type DeviceLive, type Place } from "./api";
import { el, icon } from "./store";
import { cardinal, formatTime, initials, relativeAge } from "./format";
import { formatSpeed, formatSpeedNumber, getUnits, speedUnitLabel } from "./units";
import { deviceLocation, stationaryLabel } from "./location";
import { TRAVEL, travelMode } from "./travel";

export interface LivePanelCallbacks {
  onFocusDevice(device: DeviceLive): void;
  onAddDevice(): void;
  onManageDevices(): void;
  onShowZones(show: boolean): void;
}

export class LivePanel {
  readonly root: HTMLElement;
  private devices: DeviceLive[] = [];
  private places: Place[] = [];
  private colors: Map<number, string>;
  private callbacks: LivePanelCallbacks;
  private zonesVisible = true;
  private nowTimer: number | null = null;
  private loaded = false;

  constructor(colors: Map<number, string>, callbacks: LivePanelCallbacks) {
    this.colors = colors;
    this.callbacks = callbacks;
    this.root = el("div", { class: "stack" });
    this.render();
    this.nowTimer = window.setInterval(() => {
      if (this.devices.length > 0 && document.visibilityState === "visible") {
        this.renderDevices();
      }
    }, 30_000);
  }

  destroy(): void {
    if (this.nowTimer !== null) window.clearInterval(this.nowTimer);
  }

  update(devices: DeviceLive[], places: Place[], colors: Map<number, string>): void {
    const signature = JSON.stringify({
      units: getUnits(),
      places: places.length,
      placeNames: places.map((p) => p.name).join("|"),
      colors: [...colors],
      // Trails are drawn on the map, not in the panel; leave them out of the
      // signature so thousands of trail points do not force DOM re-renders.
      devices: devices.map((d) => [
        d.id,
        d.name,
        d.state,
        d.travel_mode,
        deviceLocation(d, places),
        d.last_place_name,
        d.place_entered_at,
        d.battery_pct,
        d.is_charging,
        Math.round(d.last_speed_mph ?? -1),
        d.speed_limit_mph,
      ]),
    });
    const first = !this.loaded;
    this.devices = devices;
    this.places = places;
    this.colors = colors;
    this.loaded = true;
    if (first) {
      this.render();
      return;
    }
    if (signature === this.signature) return;
    this.signature = signature;
    this.render();
  }

  private signature = "";

  colorFor(deviceId: number): string {
    return this.colors.get(deviceId) ?? "#257de0";
  }

  private render(): void {
    this.root.innerHTML = "";
    const header = el("div", { class: "section-title" });
    header.append(document.createTextNode("People"));

    const zonesToggleWrap = el("div", { class: "toolbar-row", style: "margin:0" });
    const manageButton = el("button", {
      class: "link-btn",
      type: "button",
      text: "Manage devices",
    });
    manageButton.addEventListener("click", () => this.callbacks.onManageDevices());
    const zonesButton = el("button", {
      class: "link-btn",
      type: "button",
      "aria-pressed": this.zonesVisible ? "true" : "false",
      text: this.zonesVisible ? "Hide zones" : "Show zones",
    });
    zonesButton.addEventListener("click", () => {
      this.zonesVisible = !this.zonesVisible;
      zonesButton.setAttribute("aria-pressed", String(this.zonesVisible));
      zonesButton.textContent = this.zonesVisible ? "Hide zones" : "Show zones";
      this.callbacks.onShowZones(this.zonesVisible);
    });
    zonesToggleWrap.append(manageButton, zonesButton);
    header.append(zonesToggleWrap);
    this.root.append(header);

    if (!this.loaded) {
      this.root.append(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
      return;
    }
    if (this.devices.length === 0) {
      this.root.append(this.emptyState());
      return;
    }
    if (!this.devicesHost) this.devicesHost = el("div", { class: "stack" });
    this.devicesHost.innerHTML = "";
    for (const device of this.devices) this.devicesHost.append(this.deviceCard(device));
    this.root.append(this.devicesHost);
  }

  private devicesHost: HTMLElement | null = null;

  private renderDevices(): void {
    if (!this.devicesHost) return;
    this.devicesHost.innerHTML = "";
    for (const device of this.devices) {
      this.devicesHost.append(this.deviceCard(device));
    }
  }

  private deviceCard(device: DeviceLive): HTMLElement {
    const card = el("button", {
      class: "device-card",
      type: "button",
      "aria-label": `Focus ${device.name} on the map`,
    });
    card.addEventListener("click", () => this.callbacks.onFocusDevice(device));

    const avatar = el("span", { class: "avatar" });
    avatar.style.setProperty("--ring", this.colorFor(device.id));
    const avatarUrl = safeAvatarUrl(device.avatar_url);
    const monogram = document.createTextNode(initials(device.name));
    if (avatarUrl) {
      const img = document.createElement("img");
      img.src = avatarUrl;
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => {
        img.remove();
        avatar.append(monogram);
      });
      avatar.append(img);
    } else {
      avatar.append(monogram);
    }
    if (device.is_charging) {
      const badge = el("span", { class: "avatar-badge", title: "Charging" });
      badge.append(icon("charging", 11));
      avatar.append(badge);
    }

    const main = el("div", { class: "device-main" });
    const nameRow = el("div", { class: "device-name" });
    nameRow.append(el("span", { class: "ellipsis", text: device.name }));
    const state = String(device.state).toUpperCase();
    const moving = state === "MOVING";
    const stopped = state === "DWELL_PENDING";
    const mode = travelMode(device.travel_mode);
    const stateLabel = moving ? TRAVEL[mode].moving : stopped ? "Stopped" : "Not moving";
    const stateBadge = el("span", {
      class: "moving-badge",
      "data-state": moving ? "moving" : "parked",
    });
    stateBadge.append(
      icon(moving ? TRAVEL[mode].icon : "parked", 12),
      document.createTextNode(stateLabel),
    );
    nameRow.append(stateBadge);

    const subRow = el("div", { class: "device-sub" });
    const location = deviceLocation(device, this.places);
    if (moving) {
      const bits: string[] = [];
      if (location) bits.push(location.name);
      if (mode !== "pedestrian" && device.last_speed_mph !== null && device.last_speed_mph !== undefined) {
        bits.push(formatSpeed(device.last_speed_mph));
      }
      subRow.append(el("span", { class: "ellipsis", text: bits.join(" · ") || "On the move" }));
      if (mode === "auto" && device.speed_limit_mph) {
        const limit = el("span", { class: "speed-limit-badge", text: formatSpeedNumber(device.speed_limit_mph) });
        limit.title = `Posted limit ${formatSpeedNumber(device.speed_limit_mph)} ${speedUnitLabel()}`;
        limit.style.height = "26px";
        limit.style.minWidth = "26px";
        limit.style.fontSize = "11px";
        limit.style.borderWidth = "2px";
        subRow.append(limit);
      }
    } else {
      const label = location ? stationaryLabel(device, location) : "Location unknown";
      if (location?.kind === "zone") {
        const pill = el("span", { class: "pill" });
        pill.append(el("span", { class: "dot" }), document.createTextNode(label));
        subRow.append(pill);
      } else {
        subRow.append(el("span", { class: "ellipsis", text: label }));
      }
    }

    main.append(nameRow, subRow);

    const meta = el("div", { class: "device-meta" });
    if (device.battery_pct !== null && device.battery_pct !== undefined) {
      const battery = el("span", { class: "battery", title: `${Math.round(device.battery_pct)}% battery` });
      battery.append(batteryIcon(device.battery_pct, !!device.is_charging), document.createTextNode(`${Math.round(device.battery_pct)}%`));
      meta.append(battery);
    }
    const seen = relativeAge(device.last_seen_ts, Math.floor(Date.now() / 1000));
    meta.append(el("span", { class: "battery", title: device.last_seen_ts ? `Last fix ${formatTime(device.last_seen_ts)}` : "No fix yet", text: seen }));
    if (moving && device.last_bearing !== null && device.last_bearing !== undefined) {
      const dir = cardinal(device.last_bearing);
      if (dir) meta.append(el("span", { class: "battery", text: dir }));
    }

    card.append(avatar, main, meta);
    return card;
  }

  private emptyState(): HTMLElement {
    const empty = el("div", { class: "empty" });
    const iconBox = el("div", { class: "empty-icon" });
    iconBox.append(icon("car", 24));
    empty.append(
      iconBox,
      el("h3", { text: "No phones yet" }),
      el("p", { text: "Add the first phone to start seeing live positions on the map." }),
    );
    const button = el("button", { class: "btn primary", type: "button" });
    button.append(icon("plus", 18), document.createTextNode("Add a phone"));
    button.addEventListener("click", () => this.callbacks.onAddDevice());
    empty.append(button);
    return empty;
  }
}

/** Battery glyph whose fill reflects charge level; bolt overlay when charging. */
function batteryIcon(pct: number, charging: boolean): SVGSVGElement {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 26 14");
  svg.setAttribute("width", "20");
  svg.setAttribute("height", "12");
  svg.setAttribute("aria-hidden", "true");
  const outline = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  outline.setAttribute("x", "0.75");
  outline.setAttribute("y", "0.75");
  outline.setAttribute("width", "21");
  outline.setAttribute("height", "12.5");
  outline.setAttribute("rx", "3");
  outline.setAttribute("fill", "none");
  outline.setAttribute("stroke", "currentColor");
  outline.setAttribute("stroke-opacity", "0.5");
  outline.setAttribute("stroke-width", "1.2");
  const cap = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  cap.setAttribute("x", "23");
  cap.setAttribute("y", "4");
  cap.setAttribute("width", "2.5");
  cap.setAttribute("height", "6");
  cap.setAttribute("rx", "1");
  cap.setAttribute("fill", "currentColor");
  cap.setAttribute("fill-opacity", "0.5");
  svg.append(outline, cap);

  const level = Math.max(0.06, Math.min(1, pct / 100));
  const fill = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  fill.setAttribute("x", "2.25");
  fill.setAttribute("y", "2.25");
  fill.setAttribute("width", String(18.4 * level));
  fill.setAttribute("height", "9.5");
  fill.setAttribute("rx", "1.6");
  // Concrete status colours: SVG presentation attributes do not resolve var().
  fill.setAttribute("fill", charging ? "#0aac23" : pct <= 20 ? "#dc3c3d" : "currentColor");
  svg.append(fill);

  if (charging) {
    const bolt = document.createElementNS("http://www.w3.org/2000/svg", "path");
    bolt.setAttribute("d", "m13.5 1.5-4 6h3l-1 5 4.5-6.5h-3.2l.7-4.5Z");
    bolt.setAttribute("fill", "#ffffff");
    bolt.setAttribute("stroke", "#0aac23");
    bolt.setAttribute("stroke-width", "0.6");
    svg.append(bolt);
  }
  return svg;
}
