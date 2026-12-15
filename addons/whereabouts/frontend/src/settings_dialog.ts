/**
 * In-app Settings dialog: live display units, trip detection dwell timers,
 * and driving-analytics thresholds — saved in /data without restarting HA.
 */
import {
  api,
  ApiError,
  type AppSettingsResponse,
  type AppSettingsValues,
} from "./api";
import { clear, el, icon } from "./store";

interface SettingsDialogOptions {
  onSettingsUpdated: (settings: AppSettingsResponse) => void;
  onOpenMaps: () => void;
  onClose: () => void;
}

export interface SettingsDialogView {
  root: HTMLElement;
  dispose(): void;
  focus(): void;
}

interface FeedbackMessage {
  text: string;
  kind: "info" | "success" | "error";
}

interface NumericFieldSpec {
  key: Exclude<keyof AppSettingsValues, "units">;
  id: string;
  label: string;
  hint: string;
  min: number;
  max: number;
  step: number;
  integer: boolean;
}

const TRIP_FIELDS: NumericFieldSpec[] = [
  {
    key: "trip_dwell_seconds",
    id: "setting-trip-dwell",
    label: "Trip end delay (s)",
    hint: "Stationary seconds outside an HA zone before ending a trip (60–600 s).",
    min: 60,
    max: 600,
    step: 10,
    integer: true,
  },
  {
    key: "zone_dwell_seconds",
    id: "setting-zone-dwell",
    label: "Zone arrival delay (s)",
    hint: "Shorter stationary seconds inside a known HA zone before ending a trip (30–300 s).",
    min: 30,
    max: 300,
    step: 10,
    integer: true,
  },
];

const DRIVING_FIELDS: NumericFieldSpec[] = [
  {
    key: "speed_tolerance_pct",
    id: "setting-speed-pct",
    label: "Speeding tolerance (%)",
    hint: "Percentage above the posted limit before logging a speeding event (0–25%).",
    min: 0,
    max: 25,
    step: 1,
    integer: false,
  },
  {
    key: "speed_tolerance_mph",
    id: "setting-speed-mph",
    label: "Speeding flat buffer (mph)",
    hint: "Extra mph buffer added on top of the percentage allowance (0–10 mph).",
    min: 0,
    max: 10,
    step: 0.5,
    integer: false,
  },
  {
    key: "harsh_brake_mps2",
    id: "setting-harsh-brake",
    label: "Harsh braking (m/s²)",
    hint: "Deceleration threshold for harsh braking events (-8.0 to -1.5 m/s²).",
    min: -8.0,
    max: -1.5,
    step: 0.1,
    integer: false,
  },
  {
    key: "rapid_accel_mps2",
    id: "setting-rapid-accel",
    label: "Rapid acceleration (m/s²)",
    hint: "Acceleration threshold for rapid acceleration events (1.5 to 8.0 m/s²).",
    min: 1.5,
    max: 8.0,
    step: 0.1,
    integer: false,
  },
];

const ALL_NUMERIC_FIELDS: NumericFieldSpec[] = [...TRIP_FIELDS, ...DRIVING_FIELDS];

export function buildSettingsDialogView(
  parent: HTMLElement,
  options: SettingsDialogOptions,
): SettingsDialogView {
  let disposed = false;
  let loading = true;
  let loadError: string | null = null;
  let data: AppSettingsResponse | null = null;
  let busy = false;
  let message: FeedbackMessage | null = null;

  let draftUnits: "imperial" | "metric" = "imperial";
  const draftNumbers: Record<Exclude<keyof AppSettingsValues, "units">, string> = {
    trip_dwell_seconds: "180",
    zone_dwell_seconds: "90",
    speed_tolerance_pct: "10",
    speed_tolerance_mph: "2",
    harsh_brake_mps2: "-3.5",
    rapid_accel_mps2: "3",
  };

  const root = el("div", { class: "dialog-view maps-dialog" });
  const feedbackHost = el("div");

  function describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
      const errData = error.data;
      if (errData && typeof errData === "object" && "detail" in errData) {
        const detail = (errData as { detail?: unknown }).detail;
        if (typeof detail === "string" && detail.trim()) return detail;
      }
      return fallback;
    }
    if (error instanceof Error && error.message) return error.message;
    return fallback;
  }

  function applyResponse(next: AppSettingsResponse): void {
    data = next;
    draftUnits = next.values.units === "metric" ? "metric" : "imperial";
    for (const spec of ALL_NUMERIC_FIELDS) {
      draftNumbers[spec.key] = String(next.values[spec.key]);
    }
  }

  function hasAnyOverride(): boolean {
    if (!data) return false;
    return Object.values(data.overrides).some((v) => v !== null && v !== undefined);
  }

  async function loadInitial(): Promise<void> {
    loading = true;
    loadError = null;
    render();
    try {
      const res = await api.settings();
      if (disposed) return;
      applyResponse(res);
      loading = false;
      render();
    } catch (error) {
      if (disposed) return;
      loading = false;
      loadError = describeError(error, "Could not load settings from Whereabouts.");
      render();
    }
  }

  function renderFeedback(): void {
    clear(feedbackHost);
    if (!message) {
      feedbackHost.hidden = true;
      return;
    }
    feedbackHost.hidden = false;
    const kindClass =
      message.kind === "error" ? "is-error" : message.kind === "success" ? "is-success" : "is-info";
    const banner = el("div", {
      class: `maps-banner ${kindClass}`,
      role: message.kind === "error" ? "alert" : "status",
    });
    banner.append(
      icon(message.kind === "error" ? "warning" : message.kind === "success" ? "check" : "settings", 16),
      el("span", { text: message.text }),
    );
    const close = el("button", {
      class: "maps-banner-close",
      type: "button",
      "aria-label": "Dismiss message",
    });
    close.append(icon("close", 14));
    close.addEventListener("click", () => {
      message = null;
      renderFeedback();
    });
    banner.append(close);
    feedbackHost.append(banner);
  }

  function buildNumericGrid(specs: NumericFieldSpec[]): HTMLElement {
    const grid = el("div", { class: "settings-grid" });
    for (const spec of specs) {
      const field = el("div", { class: "maps-field" });
      field.append(el("label", { for: spec.id, text: spec.label }));
      const input = el("input", {
        id: spec.id,
        class: "maps-input",
        type: "number",
        inputmode: spec.integer ? "numeric" : "decimal",
        min: spec.min,
        max: spec.max,
        step: spec.step,
        value: draftNumbers[spec.key],
        disabled: busy,
      }) as HTMLInputElement;
      input.addEventListener("input", () => {
        draftNumbers[spec.key] = input.value;
      });
      field.append(input, el("span", { class: "maps-hint", text: spec.hint }));
      grid.append(field);
    }
    return grid;
  }

  async function saveSettings(): Promise<void> {
    if (busy) return;
    const parsed: Partial<AppSettingsValues> = { units: draftUnits };
    for (const spec of ALL_NUMERIC_FIELDS) {
      const raw = draftNumbers[spec.key].trim();
      const num = Number(raw);
      if (!raw || !Number.isFinite(num)) {
        message = { kind: "error", text: `${spec.label} must be a valid number.` };
        renderFeedback();
        root.querySelector<HTMLInputElement>(`#${spec.id}`)?.focus();
        return;
      }
      if (spec.integer && !Number.isInteger(num)) {
        message = { kind: "error", text: `${spec.label} must be a whole number.` };
        renderFeedback();
        root.querySelector<HTMLInputElement>(`#${spec.id}`)?.focus();
        return;
      }
      if (num < spec.min || num > spec.max) {
        message = {
          kind: "error",
          text: `${spec.label} must be between ${spec.min} and ${spec.max}.`,
        };
        renderFeedback();
        root.querySelector<HTMLInputElement>(`#${spec.id}`)?.focus();
        return;
      }
      parsed[spec.key] = spec.integer ? Math.round(num) : Math.round(num * 100) / 100;
    }

    busy = true;
    render();
    try {
      const res = await api.updateSettings(parsed);
      if (disposed) return;
      applyResponse(res);
      busy = false;
      message = {
        kind: "success",
        text: "Settings saved and applied live without restarting the add-on.",
      };
      render();
      options.onSettingsUpdated(res);
    } catch (error) {
      if (disposed) return;
      busy = false;
      message = {
        kind: "error",
        text: describeError(error, "Could not save settings. Check your values and try again."),
      };
      render();
    }
  }

  async function resetSettings(): Promise<void> {
    if (busy || !hasAnyOverride()) return;
    busy = true;
    render();
    try {
      const res = await api.updateSettings({ reset_all: true });
      if (disposed) return;
      applyResponse(res);
      busy = false;
      message = {
        kind: "info",
        text: "Reverted to add-on Configuration defaults.",
      };
      render();
      options.onSettingsUpdated(res);
    } catch (error) {
      if (disposed) return;
      busy = false;
      message = {
        kind: "error",
        text: describeError(error, "Could not reset settings to defaults."),
      };
      render();
    }
  }

  function render(): void {
    clear(root);
    if (loading && !data) {
      root.append(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
      return;
    }
    if (!data) {
      const card = el("div", { class: "maps-card maps-load-error" });
      card.append(
        icon("warning", 20),
        el("p", { class: "maps-hint", text: loadError ?? "Could not load settings." }),
      );
      const retry = el("button", { class: "btn", type: "button" });
      retry.append(icon("refresh", 18), document.createTextNode("Retry"));
      retry.addEventListener("click", () => void loadInitial());
      card.append(retry);
      root.append(card);
      return;
    }

    root.append(feedbackHost);
    renderFeedback();

    // Display units
    const unitsSection = el("section", { class: "maps-section", "aria-label": "Display units" });
    const unitsTitle = el("div", { class: "section-title" });
    unitsTitle.append(document.createTextNode("Display units"));
    unitsSection.append(unitsTitle);

    const unitsToggle = el("div", {
      class: "maps-mode-toggle",
      role: "group",
      "aria-label": "Display units",
    });
    const unitChoices: Array<{ value: "imperial" | "metric"; label: string; sub: string }> = [
      { value: "imperial", label: "Imperial", sub: "mph & miles" },
      { value: "metric", label: "Metric", sub: "km/h & kilometres" },
    ];
    for (const choice of unitChoices) {
      const btn = el("button", {
        class: "maps-mode-btn",
        type: "button",
        "aria-pressed": draftUnits === choice.value ? "true" : "false",
        disabled: busy,
      });
      btn.append(
        icon("speed", 18),
        el("span", { class: "maps-mode-name", text: choice.label }),
        el("span", { class: "maps-mode-sub", text: choice.sub }),
      );
      btn.addEventListener("click", () => {
        draftUnits = choice.value;
        render();
      });
      unitsToggle.append(btn);
    }
    unitsSection.append(unitsToggle);

    // Trip detection
    const tripSection = el("section", { class: "maps-section", "aria-label": "Trip detection" });
    const tripTitle = el("div", { class: "section-title" });
    tripTitle.append(document.createTextNode("Trip detection"));
    const tripCard = el("div", { class: "maps-card" });
    tripCard.append(buildNumericGrid(TRIP_FIELDS));
    tripSection.append(tripTitle, tripCard);

    // Driving analytics
    const drivingSection = el("section", { class: "maps-section", "aria-label": "Driving analytics" });
    const drivingTitle = el("div", { class: "section-title" });
    drivingTitle.append(document.createTextNode("Driving analytics"));
    const drivingCard = el("div", { class: "maps-card" });
    drivingCard.append(
      buildNumericGrid(DRIVING_FIELDS),
      el("p", {
        class: "maps-hint",
        text: "Changes apply immediately without restarting the add-on. Open an existing trip in History and tap Re-match Trip to re-score past journeys with updated thresholds.",
      }),
    );
    drivingSection.append(drivingTitle, drivingCard);

    // Save / Reset actions
    const actions = el("div", { class: "settings-actions" });
    const saveBtn = el("button", { class: "btn primary", type: "button", disabled: busy });
    if (busy) {
      saveBtn.append(el("span", { class: "status-dot" }), document.createTextNode("Saving…"));
    } else {
      saveBtn.append(icon("check", 18), document.createTextNode("Save settings"));
    }
    saveBtn.addEventListener("click", () => void saveSettings());

    const resetBtn = el("button", {
      class: "btn ghost",
      type: "button",
      text: "Reset to defaults",
      disabled: busy || !hasAnyOverride(),
    });
    resetBtn.addEventListener("click", () => void resetSettings());
    actions.append(saveBtn, resetBtn);

    // Footer card linking to Maps & Routing
    const footerCard = el("div", { class: "maps-card maps-card-compact" });
    footerCard.append(
      el("p", {
        class: "maps-hint",
        text: "Looking for online/offline map styles, country tile downloads, or Valhalla server settings? Manage those in Maps & Routing. Host-level Valhalla CPU threads and RAM cache stay in Home Assistant's Add-on Configuration tab.",
      }),
    );
    const openMapsBtn = el("button", { class: "btn", type: "button", disabled: busy });
    openMapsBtn.append(icon("globe", 18), document.createTextNode("Open Maps & Routing"));
    openMapsBtn.addEventListener("click", () => {
      options.onClose();
      options.onOpenMaps();
    });
    footerCard.append(openMapsBtn);

    root.append(unitsSection, tripSection, drivingSection, actions, footerCard);
  }

  parent.append(root);
  void loadInitial();

  return {
    root,
    dispose(): void {
      disposed = true;
      root.remove();
    },
    focus(): void {
      const target = root.querySelector<HTMLElement>(
        "button:not([disabled]), input:not([disabled])",
      );
      target?.focus();
    },
  };
}
