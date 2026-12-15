/**
 * Maps & Routing manager: visual basemap (online/offline PMTiles), local or
 * remote Valhalla road matching, region downloads/builds and live job progress.
 * Every request is relative so the dialog works behind the HA Ingress prefix.
 */
import {
  api,
  ApiError,
  type MapConfig,
  type MapConfigFull,
  type MapJob,
  type MapMode,
  type RegionInstallSource,
  type RegionItem,
  type RemoteApiKeyMode,
  type ValhallaMode,
} from "./api";
import { clear, el, icon } from "./store";

type ValhallaTab = ValhallaMode;

const CONTINENTS = ["All", "Europe", "North America", "Oceania", "South America", "Asia", "Africa"] as const;

const REMOTE_KEY_MODES: Array<{ value: RemoteApiKeyMode; label: string }> = [
  { value: "query_api_key", label: "Query param (?api_key=)" },
  { value: "bearer", label: "Authorization: Bearer" },
  { value: "x_api_key", label: "X-API-Key" },
];

interface MapsDialogOptions {
  onConfigUpdated: () => void;
  onClose: () => void;
}

export interface MapsDialogView {
  root: HTMLElement;
  dispose(): void;
  focus(): void;
  updateFromSnapshot(config: MapConfig): void;
}

interface FeedbackMessage {
  text: string;
  kind: "info" | "success" | "error";
}

export function buildMapsDialogView(
  parent: HTMLElement,
  options: MapsDialogOptions,
): MapsDialogView {
  let disposed = false;
  let loading = true;
  let loadError: string | null = null;
  let full: MapConfigFull | null = null;
  let regions: RegionItem[] = [];
  let suggestedIds: string[] = [];
  let catalogError: string | null = null;

  let selectedMapMode: MapMode = "offline";
  let selectedTab: ValhallaTab = "local";
  let selectedRegionId: string | null = null;
  let searchQuery = "";
  let continent: (typeof CONTINENTS)[number] = "All";
  let alsoExtract = true;

  let onlineStyleValue = "";
  let remoteUrlValue = "";
  let remoteKeyValue = "";
  let remoteKeyMode: RemoteApiKeyMode = "query_api_key";
  let remoteLiveValue = false;

  let message: FeedbackMessage | null = null;
  let modeBusy = false;
  let onlineSaving = false;
  let tabBusy = false;
  let remoteSaving = false;
  let installBusy = false;
  let extractBusy = false;
  let cancelBusy = false;
  let rematchBusy = false;
  let uploadBusy = false;
  let uploadStatus: string | null = null;

  let job: MapJob | null = null;
  let jobPollTimer: number | null = null;
  let pollInFlight = false;

  let chipsHost: HTMLElement | null = null;
  let regionListHost: HTMLElement | null = null;
  let selectedRegionHost: HTMLElement | null = null;
  let suggestedHost: HTMLElement | null = null;
  let uploadStatusHost: HTMLElement | null = null;

  const root = el("div", { class: "dialog-view maps-dialog" });
  const feedbackHost = el("div");
  const jobHost = el("div", { hidden: true });
  const basemapHost = el("section", { class: "maps-section", "aria-label": "Visual basemap" });
  const pendingHost = el("div", { hidden: true });
  const routingHost = el("section", {
    class: "maps-section",
    "aria-label": "Road matching and speed limits",
  });

  /* ------------------------------ helpers ---------------------------- */

  function setMessage(kind: FeedbackMessage["kind"], text: string): void {
    message = { kind, text };
    renderFeedback();
  }

  function describeError(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
      const data = error.data;
      if (data && typeof data === "object" && "detail" in data) {
        const detail = (data as { detail?: unknown }).detail;
        if (typeof detail === "string" && detail.trim()) return detail;
      }
      return fallback;
    }
    if (error instanceof Error && error.message) return error.message;
    return fallback;
  }

  function regionName(id: string | null | undefined): string | null {
    if (!id) return null;
    return regions.find((region) => region.id === id)?.name ?? id;
  }

  function formatMb(mb: number): string {
    if (!Number.isFinite(mb) || mb <= 0) return "0 MB";
    if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
    return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`;
  }

  function formatBytes(bytes: number | null | undefined): string {
    if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes <= 0) return "0 MB";
    if (bytes < 1024) return `${bytes} B`;
    const kb = bytes / 1024;
    if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
    const mb = kb / 1024;
    if (mb < 1024) return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`;
    return `${(mb / 1024).toFixed(2)} GB`;
  }

  function valhallaStatusLabel(ready: boolean, state: string): string {
    if (ready) return "Ready";
    const value = state.toLowerCase();
    if (!value) return "Not running";
    if (value.includes("start")) return "Starting…";
    if (
      value.includes("missing") ||
      value.includes("no_tiles") ||
      value.includes("not_installed") ||
      value.includes("no tiles")
    ) {
      return "No tiles installed";
    }
    if (value.includes("error") || value.includes("fail")) return "Error";
    if (value.includes("stop") || value === "off") return "Stopped";
    return value.replace(/[_-]+/g, " ").replace(/^./, (char) => char.toUpperCase());
  }

  function valhallaStatusClass(ready: boolean, state: string): string {
    if (ready) return "is-good";
    const value = state.toLowerCase();
    if (value.includes("error") || value.includes("fail")) return "is-bad";
    if (value.includes("missing") || value.includes("no_tiles") || value.includes("not_installed")) {
      return "is-neutral";
    }
    return "is-warn";
  }

  function stageLabel(stage: string): string {
    const labels: Record<string, string> = {
      queued: "Queued",
      resolving: "Checking region",
      downloading: "Downloading routing tiles",
      downloading_pmtiles: "Downloading offline map",
      extracting: "Extracting routing tiles",
      extracting_pmtiles: "Extracting offline map",
      installing: "Installing",
      installing_pmtiles: "Installing offline map",
      starting_valhalla: "Starting Valhalla",
      cloud_build: "Building in cloud",
      waiting_cloud: "Building in cloud",
      uploading: "Uploading archive",
      completed: "Completed",
      failed: "Failed",
      cancelled: "Cancelled",
    };
    if (labels[stage]) return labels[stage];
    if (!stage) return "Updating map";
    return stage.replace(/[_-]+/g, " ").replace(/^./, (char) => char.toUpperCase());
  }

  function labeledButton(
    className: string,
    iconName: Parameters<typeof icon>[0],
    label: string,
  ): HTMLButtonElement {
    const button = el("button", { class: className, type: "button" });
    button.append(icon(iconName, 18), document.createTextNode(label));
    return button;
  }

  function statusPill(label: string, cls: string): HTMLElement {
    const pill = el("span", { class: `maps-pill ${cls}` });
    pill.append(el("span", { class: "maps-pill-dot" }), document.createTextNode(label));
    return pill;
  }

  function regionStatus(region: RegionItem): { label: string; cls: string } {
    if (region.installed_valhalla) return { label: "Installed", cls: "is-good" };
    if (region.cloud_status === "building" || region.cloud_status === "queued") {
      return { label: "Building in cloud", cls: "is-warn" };
    }
    if (region.hosted) return { label: "Ready to download", cls: "is-info" };
    if (full?.worker_configured) return { label: "Cloud build (~5–15 min)", cls: "is-neutral" };
    if (region.can_build_locally) return { label: "Local build", cls: "is-neutral" };
    return { label: "Unavailable", cls: "is-bad" };
  }

  function regionStatusPill(region: RegionItem): HTMLElement {
    const status = regionStatus(region);
    return statusPill(status.label, status.cls);
  }

  function ensureSelectedRegion(): void {
    if (selectedRegionId && regions.some((region) => region.id === selectedRegionId)) return;
    const settingsId = full?.settings.selected_region_id ?? null;
    if (settingsId && regions.some((region) => region.id === settingsId)) {
      selectedRegionId = settingsId;
      return;
    }
    const suggested =
      suggestedIds.find((id) => regions.some((region) => region.id === id)) ??
      full?.suggested_regions.find((item) => regions.some((region) => region.id === item.id))?.id ??
      null;
    if (suggested) {
      selectedRegionId = suggested;
      return;
    }
    selectedRegionId =
      regions.find((region) => region.installed_valhalla)?.id ??
      regions[0]?.id ??
      settingsId ??
      null;
  }

  /* ------------------------------- data ------------------------------ */

  async function loadInitial(): Promise<void> {
    loading = true;
    loadError = null;
    renderAll();
    try {
      const config = await api.mapsConfig();
      if (disposed) return;
      full = config;
      applyInitialState(config);
      loading = false;
      renderAll();
      syncJobPolling();
    } catch (error) {
      if (disposed) return;
      loading = false;
      loadError = describeError(error, "Could not load map settings from Whereabouts.");
      renderAll();
      return;
    }
    await loadRegions();
  }

  async function loadRegions(): Promise<void> {
    try {
      const response = await api.mapsRegions();
      if (disposed) return;
      regions = Array.isArray(response.regions) ? response.regions : [];
      suggestedIds = Array.isArray(response.suggested_region_ids)
        ? response.suggested_region_ids
        : [];
      catalogError = response.catalog_error ?? null;
    } catch (error) {
      if (disposed) return;
      catalogError = describeError(error, "Could not load the region catalog.");
    }
    ensureSelectedRegion();
    renderAll();
  }

  async function reloadAfterChange(): Promise<void> {
    try {
      const config = await api.mapsConfig();
      if (disposed) return;
      full = config;
    } catch {
      /* keep the previous config; the next snapshot will catch up */
    }
    try {
      const response = await api.mapsRegions();
      if (disposed) return;
      regions = Array.isArray(response.regions) ? response.regions : [];
      suggestedIds = Array.isArray(response.suggested_region_ids)
        ? response.suggested_region_ids
        : [];
      catalogError = response.catalog_error ?? null;
    } catch {
      /* keep the previous catalog */
    }
    if (disposed) return;
    job = full?.active_job ?? job;
    ensureSelectedRegion();
    renderAll();
    syncJobPolling();
  }

  function applyInitialState(config: MapConfigFull): void {
    selectedMapMode = config.effective_map_mode ?? config.settings.map_mode ?? "online";
    selectedTab =
      config.effective_valhalla_mode === "remote"
        ? "remote"
        : config.effective_valhalla_mode === "off"
          ? "off"
          : "local";
    onlineStyleValue = config.settings.online_style_url ?? "";
    remoteUrlValue = config.settings.remote_valhalla_url ?? "";
    remoteKeyMode = config.settings.remote_api_key_mode ?? "query_api_key";
    remoteLiveValue = config.settings.remote_live_matching === true;
    remoteKeyValue = "";
    job = config.active_job ?? null;
    if (config.settings.selected_region_id) selectedRegionId = config.settings.selected_region_id;
  }

  /* ----------------------------- rendering --------------------------- */

  function renderAll(): void {
    clear(root);
    if (loading && !full) {
      root.append(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
      return;
    }
    if (!full) {
      const card = el("div", { class: "maps-card maps-load-error" });
      card.append(
        icon("warning", 20),
        el("p", { class: "maps-hint", text: loadError ?? "Could not load map settings." }),
      );
      const retry = labeledButton("btn", "refresh", "Retry");
      retry.addEventListener("click", () => void loadInitial());
      card.append(retry);
      root.append(card);
      return;
    }
    root.append(feedbackHost, jobHost, basemapHost, routingHost);
    renderFeedback();
    renderJob();
    renderBasemap();
    renderRouting();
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
      icon(message.kind === "error" ? "warning" : message.kind === "success" ? "check" : "sliders", 16),
      el("span", { text: message.text }),
    );
    const close = el("button", { class: "maps-banner-close", type: "button", "aria-label": "Dismiss message" });
    close.append(icon("close", 14));
    close.addEventListener("click", () => {
      message = null;
      renderFeedback();
    });
    banner.append(close);
    feedbackHost.append(banner);
  }

  /* ---------------------------- basemap ------------------------------ */

  function renderBasemap(): void {
    clear(basemapHost);
    if (!full) return;
    const config = full;
    const title = el("div", { class: "section-title" });
    title.append(document.createTextNode("Visual basemap"));
    basemapHost.append(title);

    const toggle = el("div", { class: "maps-mode-toggle", role: "group", "aria-label": "Visual basemap mode" });
    const options: Array<{ mode: MapMode; label: string; sub: string; icon: Parameters<typeof icon>[0] }> = [
      {
        mode: "online",
        label: "Online map",
        sub: "Worldwide · instant · 0 MB storage",
        icon: "globe",
      },
      {
        mode: "offline",
        label: "Offline map (PMTiles)",
        sub: config.pmtiles_available
          ? `Installed${config.pmtiles_bytes ? ` · ${formatBytes(config.pmtiles_bytes)}` : ""}`
          : "No archive installed yet",
        icon: "download",
      },
    ];
    for (const option of options) {
      const button = el("button", {
        class: "maps-mode-btn",
        type: "button",
        "aria-pressed": selectedMapMode === option.mode ? "true" : "false",
        disabled: modeBusy,
      });
      button.append(
        icon(option.icon, 18),
        el("span", { class: "maps-mode-name", text: option.label }),
        el("span", { class: "maps-mode-sub", text: option.sub }),
      );
      button.addEventListener("click", () => void changeMapMode(option.mode));
      toggle.append(button);
    }
    basemapHost.append(toggle);

    if (selectedMapMode === "online") {
      basemapHost.append(
        el("p", {
          class: "maps-hint",
          text: "Online maps need an internet connection but use no device storage. OpenFreeMap is used by default; any MapLibre-compatible style URL works.",
        }),
      );
      const field = el("div", { class: "maps-field" });
      field.append(el("label", { for: "maps-online-style", text: "Custom MapLibre style JSON URL" }));
      const input = el("input", {
        id: "maps-online-style",
        class: "maps-input",
        type: "url",
        inputmode: "url",
        placeholder: "https://tiles.openfreemap.org/styles/liberty",
        value: onlineStyleValue,
        autocomplete: "off",
        spellcheck: "false",
      }) as HTMLInputElement;
      input.addEventListener("input", () => {
        onlineStyleValue = input.value;
      });
      field.append(
        input,
        el("span", {
          class: "maps-hint",
          text: "Leave blank to use OpenFreeMap (light in day mode, dark in dark mode).",
        }),
      );
      basemapHost.append(field);
      const row = el("div", { class: "maps-inline-actions" });
      const save = el("button", { class: "btn primary", type: "button", disabled: onlineSaving });
      if (onlineSaving) save.append(el("span", { class: "status-dot" }), document.createTextNode("Saving…"));
      else save.append(icon("check", 18), document.createTextNode("Save style URL"));
      save.addEventListener("click", () => void saveOnlineStyle());
      row.append(save);
      basemapHost.append(row);
      return;
    }

    const card = el("div", { class: "maps-card maps-card-compact" });
    const row = el("div", { class: "maps-status-row" });
    row.append(
      statusPill(
        config.pmtiles_available ? "Offline map installed" : "No offline map installed",
        config.pmtiles_available ? "is-good" : "is-neutral",
      ),
    );
    card.append(row);
    if (config.pmtiles_available) {
      card.append(
        el("div", {
          class: "maps-region-name",
          text: regionName(config.settings.installed_pmtiles_region) ?? "Offline region",
        }),
        el("div", {
          class: "maps-hint",
          text: `Archive size: ${formatBytes(config.pmtiles_bytes)} · version ${config.settings.pmtiles_version}`,
        }),
      );
    } else {
      card.append(
        el("p", {
          class: "maps-hint",
          text: "No offline archive is installed yet. Download a region under Road matching → Local with “Also download offline visual map” ticked, or extract one for your selected region below.",
        }),
      );
    }
    basemapHost.append(card);

    const selected = regionName(selectedRegionId);
    if (selected) {
      basemapHost.append(el("p", { class: "maps-hint", text: `Selected region: ${selected}` }));
    }
    const extractRow = el("div", { class: "maps-inline-actions" });
    const extract = labeledButton(
      "btn",
      "download",
      extractBusy ? "Starting…" : "Extract offline map for selected region",
    );
    extract.disabled = extractBusy || !selectedRegionId || job?.status === "running";
    extract.title = selected ? `Extract PMTiles for ${selected}` : "Select a region under Road matching first";
    extract.addEventListener("click", () => void extractOfflineMap());
    extractRow.append(extract);
    basemapHost.append(extractRow);
  }

  async function changeMapMode(mode: MapMode): Promise<void> {
    if (modeBusy || selectedMapMode === mode) return;
    const previous = selectedMapMode;
    modeBusy = true;
    selectedMapMode = mode;
    renderBasemap();
    try {
      const config = await api.updateMapsConfig({ map_mode: mode });
      if (disposed) return;
      full = config;
      job = config.active_job ?? job;
      onlineStyleValue = config.settings.online_style_url ?? onlineStyleValue;
      modeBusy = false;
      setMessage("success", mode === "online" ? "Online basemap enabled." : "Offline basemap enabled.");
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      modeBusy = false;
      selectedMapMode = previous;
      setMessage("error", describeError(error, "Could not change the map mode."));
      renderAll();
    }
  }

  async function saveOnlineStyle(): Promise<void> {
    if (onlineSaving) return;
    onlineSaving = true;
    renderBasemap();
    const value = onlineStyleValue.trim();
    try {
      const config = await api.updateMapsConfig({ online_style_url: value });
      if (disposed) return;
      full = config;
      onlineStyleValue = config.settings.online_style_url ?? value;
      onlineSaving = false;
      setMessage(
        "success",
        onlineStyleValue ? "Custom online map style saved." : "Reset to the default OpenFreeMap style.",
      );
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      onlineSaving = false;
      setMessage("error", describeError(error, "Could not save the online map style."));
      renderAll();
    }
  }

  async function extractOfflineMap(): Promise<void> {
    if (extractBusy || !selectedRegionId) return;
    extractBusy = true;
    renderBasemap();
    try {
      const response = await api.extractPmtiles(selectedRegionId);
      if (disposed) return;
      extractBusy = false;
      adoptJob(response.job);
      setMessage(
        "info",
        "Extracting the offline visual map. You can close this panel — it continues in the background.",
      );
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      extractBusy = false;
      setMessage("error", describeError(error, "Could not start the offline map extraction."));
      renderAll();
    }
  }

  /* --------------------------- road matching ------------------------- */

  function renderRouting(): void {
    clear(routingHost);
    chipsHost = null;
    regionListHost = null;
    selectedRegionHost = null;
    suggestedHost = null;
    uploadStatusHost = null;
    if (!full) return;

    const title = el("div", { class: "section-title" });
    title.append(document.createTextNode("Road matching & speed limits"));
    routingHost.append(title);
    routingHost.append(
      el("p", {
        class: "maps-hint",
        text: "Valhalla matches GPS trips to roads and supplies speed limits. Run it on this device, use your own remote server, or record GPS only.",
      }),
    );

    routingHost.append(pendingHost);
    renderPendingRematch();

    const tabs = el("div", { class: "maps-tabs", role: "tablist", "aria-label": "Road matching mode" });
    const tabOptions: Array<{ tab: ValhallaTab; label: string }> = [
      { tab: "local", label: "Local (Private)" },
      { tab: "remote", label: "Remote (BYO API)" },
      { tab: "off", label: "GPS Only" },
    ];
    for (const option of tabOptions) {
      const button = el("button", {
        class: "maps-tab",
        type: "button",
        role: "tab",
        "aria-selected": selectedTab === option.tab ? "true" : "false",
        text: option.label,
        disabled: tabBusy,
      });
      button.addEventListener("click", () => void selectValhallaTab(option.tab));
      tabs.append(button);
    }
    routingHost.append(tabs);

    if (selectedTab === "local") renderLocalTab();
    else if (selectedTab === "remote") renderRemoteTab();
    else renderOffTab();
  }

  async function selectValhallaTab(tab: ValhallaTab): Promise<void> {
    if (tabBusy || selectedTab === tab) return;
    selectedTab = tab;
    renderRouting();
    if (!full) return;
    if (tab === "remote" && !(full.settings.remote_valhalla_url || "").trim()) return;
    if (full.settings.valhalla_mode === tab) return;
    tabBusy = true;
    try {
      const config = await api.updateMapsConfig({ valhalla_mode: tab });
      if (disposed) return;
      full = config;
      job = config.active_job ?? job;
      tabBusy = false;
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      tabBusy = false;
      setMessage("error", describeError(error, "Could not switch the road-matching mode."));
      selectedTab =
        full.settings.valhalla_mode === "remote"
          ? "remote"
          : full.settings.valhalla_mode === "off"
            ? "off"
            : full.effective_valhalla_mode === "remote"
              ? "remote"
              : full.effective_valhalla_mode === "off"
                ? "off"
                : "local";
      renderAll();
    }
  }

  function renderLocalTab(): void {
    if (!full) return;
    const config = full;
    const status = config.valhalla_status;

    const statusCard = el("div", { class: "maps-card" });
    const row = el("div", { class: "maps-status-row" });
    row.append(
      statusPill(
        valhallaStatusLabel(status.ready, status.state),
        valhallaStatusClass(status.ready, status.state),
      ),
    );
    const installedName = regionName(config.settings.installed_valhalla_region);
    if (installedName) row.append(statusPill(installedName, "is-neutral"));
    statusCard.append(row);
    if (config.settings.installed_valhalla_region || config.valhalla_tiles_bytes) {
      statusCard.append(
        el("div", {
          class: "maps-hint",
          text: `Installed routing tiles: ${installedName ?? config.settings.installed_valhalla_region ?? "—"} · ${formatBytes(config.valhalla_tiles_bytes)}`,
        }),
      );
    } else {
      statusCard.append(
        el("p", {
          class: "maps-hint",
          text: "No routing tiles are installed yet. Choose a region below to download or build routing data.",
        }),
      );
    }
    if (status.error) {
      statusCard.append(el("p", { class: "maps-hint maps-warn-text", text: status.error }));
    }
    if (status.url) {
      statusCard.append(el("div", { class: "maps-hint", text: `Valhalla endpoint: ${status.url}` }));
    }
    routingHost.append(statusCard);

    suggestedHost = el("div");
    routingHost.append(suggestedHost);
    renderSuggested();

    const picker = el("div", { class: "maps-card maps-picker" });
    picker.append(el("div", { class: "maps-subtitle", text: "Choose a region" }));
    if (catalogError) {
      picker.append(el("p", { class: "maps-hint maps-warn-text", text: catalogError }));
    }
    const search = el("input", {
      class: "maps-input maps-search",
      type: "search",
      placeholder: "Search regions (e.g. United Kingdom, California, Kenya)",
      "aria-label": "Search regions",
      value: searchQuery,
      autocomplete: "off",
    }) as HTMLInputElement;
    search.addEventListener("input", () => {
      searchQuery = search.value;
      renderRegionList();
    });
    picker.append(search);

    chipsHost = el("div", { class: "maps-chips", role: "group", "aria-label": "Continent filter" });
    picker.append(chipsHost);
    renderContinentChips();

    regionListHost = el("div", { class: "maps-region-list" });
    picker.append(regionListHost);
    renderRegionList();
    routingHost.append(picker);

    selectedRegionHost = el("div");
    routingHost.append(selectedRegionHost);
    renderSelectedRegion();

    const uploadCard = el("div", { class: "maps-card" });
    uploadCard.append(
      el("div", { class: "maps-subtitle", text: "Manual upload" }),
      el("p", {
        class: "maps-hint",
        text: "Already have a Valhalla tile archive? Upload a .tar, .zst, or .tar.zst file to install it directly.",
      }),
    );
    const fileInput = el("input", {
      class: "maps-file-input",
      type: "file",
      accept: ".tar,.zst,.tar.zst",
      "aria-label": "Upload Valhalla tile archive",
      disabled: uploadBusy,
    }) as HTMLInputElement;
    fileInput.addEventListener("change", () => {
      const file = fileInput.files?.[0];
      if (file) void uploadValhallaFile(file, fileInput);
    });
    uploadCard.append(fileInput);
    uploadStatusHost = el("div");
    uploadCard.append(uploadStatusHost);
    renderUploadStatus();
    routingHost.append(uploadCard);
  }

  function renderContinentChips(): void {
    if (!chipsHost) return;
    clear(chipsHost);
    for (const value of CONTINENTS) {
      const chip = el("button", {
        class: "maps-chip",
        type: "button",
        "aria-pressed": continent === value ? "true" : "false",
        text: value,
      });
      chip.addEventListener("click", () => {
        continent = value;
        renderContinentChips();
        renderRegionList();
      });
      chipsHost.append(chip);
    }
  }

  function renderSuggested(): void {
    if (!suggestedHost) return;
    clear(suggestedHost);
    if (!full) return;
    const items: Array<{ id: string; name: string; continent: string }> = [];
    for (const item of full.suggested_regions) {
      if (regions.length === 0 || regions.some((region) => region.id === item.id)) items.push(item);
    }
    if (items.length === 0) {
      for (const id of suggestedIds) {
        const region = regions.find((entry) => entry.id === id);
        if (region) items.push({ id: region.id, name: region.name, continent: region.continent });
      }
    }
    if (items.length === 0) return;

    const card = el("div", { class: "maps-card maps-suggested" });
    const head = el("div", { class: "maps-suggested-head" });
    head.append(icon("map", 16), el("strong", { text: "Suggested for your location" }));
    card.append(head);
    const list = el("div", { class: "maps-suggested-chips" });
    for (const item of items) {
      const button = el("button", {
        class: "maps-suggest-chip",
        type: "button",
        "aria-pressed": selectedRegionId === item.id ? "true" : "false",
      });
      button.append(
        el("span", { text: item.name }),
        el("span", { class: "maps-suggest-cont", text: item.continent }),
      );
      button.addEventListener("click", () => {
        selectedRegionId = item.id;
        renderBasemap();
        renderSuggested();
        renderRegionList();
        renderSelectedRegion();
      });
      list.append(button);
    }
    card.append(list);
    suggestedHost.append(card);
  }

  function renderRegionList(): void {
    if (!regionListHost) return;
    clear(regionListHost);
    if (regions.length === 0) {
      regionListHost.append(
        el("p", {
          class: "maps-hint",
          text: catalogError ? "Region catalog unavailable." : "Loading regions…",
        }),
      );
      return;
    }
    const query = searchQuery.trim().toLowerCase();
    const filtered = regions.filter((region) => {
      if (continent !== "All" && region.continent.toLowerCase() !== continent.toLowerCase()) return false;
      if (!query) return true;
      return `${region.name} ${region.id} ${region.parent ?? ""} ${region.continent}`
        .toLowerCase()
        .includes(query);
    });
    if (filtered.length === 0) {
      regionListHost.append(el("p", { class: "maps-hint", text: "No regions match your search." }));
      return;
    }
    for (const region of filtered) {
      const item = el("button", {
        class: "maps-region-item",
        type: "button",
        "aria-pressed": selectedRegionId === region.id ? "true" : "false",
      });
      const top = el("div", { class: "maps-region-top" });
      const text = el("div", { class: "maps-region-text" });
      text.append(el("div", { class: "maps-region-name", text: region.name }));
      const subParts = [region.parent, region.continent].filter(
        (part): part is string => Boolean(part),
      );
      text.append(el("div", { class: "maps-region-sub", text: subParts.join(" · ") }));
      top.append(text, regionStatusPill(region));
      const meta = el("div", { class: "maps-region-meta" });
      meta.append(
        el("span", {
          text:
            region.hosted && region.hosted_bytes
              ? `${formatBytes(region.hosted_bytes)} download`
              : `~${formatMb(region.est_pbf_mb)} map data`,
        }),
      );
      item.append(top, meta);
      item.addEventListener("click", () => {
        selectedRegionId = region.id;
        renderBasemap();
        renderSuggested();
        renderRegionList();
        renderSelectedRegion();
      });
      regionListHost.append(item);
    }
  }

  function renderSelectedRegion(): void {
    if (!selectedRegionHost) return;
    clear(selectedRegionHost);
    if (!selectedRegionId) {
      selectedRegionHost.append(
        el("p", { class: "maps-hint", text: "Select a region to see download and build options." }),
      );
      return;
    }
    const region = regions.find((entry) => entry.id === selectedRegionId);
    if (!region) {
      const card = el("div", { class: "maps-card" });
      card.append(
        el("div", { class: "maps-subtitle", text: `Selected region: ${selectedRegionId}` }),
        el("p", { class: "maps-hint", text: "Region details are unavailable because the catalog did not load." }),
      );
      selectedRegionHost.append(card);
      return;
    }

    const card = el("div", { class: "maps-card maps-selected" });
    const head = el("div", { class: "maps-status-row" });
    head.append(el("div", { class: "maps-region-name", text: region.name }), regionStatusPill(region));
    card.append(head);

    const meta = el("div", { class: "maps-region-meta" });
    const subParts = [region.parent, region.continent].filter(
      (part): part is string => Boolean(part),
    );
    if (subParts.length > 0) meta.append(el("span", { text: subParts.join(" · ") }));
    meta.append(
      el("span", {
        text:
          region.hosted && region.hosted_bytes
            ? `${formatBytes(region.hosted_bytes)} pre-built download`
            : `~${formatMb(region.est_pbf_mb)} OSM source`,
      }),
    );
    card.append(meta);

    if (region.installed_valhalla) {
      const installed = el("div", { class: "maps-installed-row" });
      installed.append(icon("check", 16), el("span", { text: "Routing tiles are installed for this region." }));
      card.append(installed);
    }
    if (region.installed_pmtiles) {
      const installed = el("div", { class: "maps-installed-row" });
      installed.append(icon("check", 16), el("span", { text: "Offline visual map is installed for this region." }));
      card.append(installed);
    }

    const checkboxLabel = el("label", { class: "maps-checkbox" });
    const checkbox = el("input", { type: "checkbox" }) as HTMLInputElement;
    checkbox.checked = alsoExtract;
    checkbox.addEventListener("change", () => {
      alsoExtract = checkbox.checked;
    });
    checkboxLabel.append(
      checkbox,
      el("span", { text: "Also download offline visual map for this region" }),
    );
    card.append(checkboxLabel);

    const jobRunning = job?.status === "running";
    const hasPrebuiltOption = Boolean(region.hosted || full?.worker_configured);

    if (region.hosted) {
      const button = labeledButton(
        "btn primary",
        "download",
        installBusy ? "Starting…" : "Download & Install Region",
      );
      button.disabled = installBusy || jobRunning;
      button.addEventListener("click", () => void startInstall(region, "auto", false));
      card.append(
        button,
        el("p", {
          class: "maps-hint",
          text: "Downloads pre-built tiles directly — runs within your Valhalla tile cache (default 512 MB RAM) with no extra build RAM needed.",
        }),
      );
    } else if (full?.worker_configured) {
      const consent = el("div", { class: "maps-consent", role: "note" });
      const consentTitle = el("div", { class: "maps-consent-title" });
      consentTitle.append(icon("cloud", 16), el("strong", { text: "Cloud build consent" }));
      const body = el("p", { class: "maps-consent-text" });
      body.append(
        document.createTextNode("Not pre-built yet. Requesting a cloud build sends "),
        el("strong", { text: "only the region ID" }),
        document.createTextNode(
          " (never GPS coordinates or personal data) to build the routing tiles in the cloud (~",
        ),
        el("strong", { text: "5–15 minutes" }),
        document.createTextNode(
          "). Once finished, Whereabouts downloads it automatically and runs using only your Valhalla tile cache (default 512 MB RAM).",
        ),
      );
      const button = labeledButton(
        "btn primary",
        "cloud",
        installBusy ? "Requesting…" : "Request Cloud Build & Download",
      );
      button.disabled = installBusy || jobRunning;
      button.addEventListener("click", () => void startInstall(region, "cloud_build", true));
      consent.append(consentTitle, body, button);
      card.append(consent);
    } else if (!region.can_build_locally) {
      card.append(
        el("p", {
          class: "maps-hint maps-warn-text",
          text: "This region is not pre-built yet and cloud builds are not configured on this server. Upload a pre-built tiles archive manually below.",
        }),
      );
    } else {
      card.append(
        el("p", {
          class: "maps-hint",
          text: "This region is not pre-built yet and cloud builds are not configured on this server. Build it locally or upload tiles manually.",
        }),
      );
    }

    const localRow = el("div", { class: "maps-local-build" });
    const localButton = labeledButton(
      "btn",
      "download",
      installBusy ? "Starting…" : "Build locally on this device",
    );
    localButton.disabled = installBusy || jobRunning || !region.can_build_locally;
    localButton.addEventListener("click", () => void startInstall(region, "local_build", false));
    localRow.append(localButton);
    localRow.append(
      el("p", {
        class: !region.can_build_locally && !hasPrebuiltOption ? "maps-hint maps-warn-text" : "maps-hint",
        text: region.can_build_locally
          ? `Compiles routing tiles on this device (peaks at ~${region.est_ram_gb} GB build RAM, ~5–15 minutes); running pre-built tiles only uses ~512 MB cache. The device may feel slower while building.`
          : `Unavailable here: ${region.local_build_reason || "local build is not supported on this device"}. Compiling tiles locally peaks at ~${region.est_ram_gb} GB RAM; running pre-built tiles only uses ~512 MB cache.`,
      }),
    );
    if (hasPrebuiltOption) {
      const details = el("details", { class: "maps-local-details" });
      details.append(
        el("summary", { text: "Advanced: build locally on this device" }),
        localRow,
      );
      card.append(details);
    } else {
      card.append(localRow);
    }

    selectedRegionHost.append(card);
  }

  async function startInstall(
    region: RegionItem,
    source: RegionInstallSource,
    confirmCloud: boolean,
  ): Promise<void> {
    if (installBusy) return;
    installBusy = true;
    renderSelectedRegion();
    try {
      const response = await api.installRegion({
        region_id: region.id,
        source,
        also_extract_pmtiles: alsoExtract,
        confirm_cloud_request: confirmCloud,
      });
      if (disposed) return;
      installBusy = false;
      adoptJob(response.job);
      setMessage(
        "info",
        `${region.name}: installation started. You can close this panel — it continues in the background.`,
      );
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      installBusy = false;
      if (error instanceof ApiError && error.status === 409) {
        const detail = describeError(error, "");
        setMessage(
          "info",
          detail || "Cloud build confirmation required. Use “Request Cloud Build & Download” to confirm.",
        );
        void reloadAfterChange();
        return;
      }
      setMessage("error", describeError(error, "Could not start the region installation."));
      renderAll();
    }
  }

  function renderPendingRematch(): void {
    clear(pendingHost);
    if (!full) {
      pendingHost.hidden = true;
      return;
    }
    const count = full.pending_rematch_count ?? 0;
    const canMatch =
      full.valhalla_status.ready ||
      (full.effective_valhalla_mode === "remote" && Boolean(full.settings.remote_valhalla_url));
    if (count <= 0 || !canMatch) {
      pendingHost.hidden = true;
      return;
    }
    pendingHost.hidden = false;
    const banner = el("div", { class: "maps-card maps-rematch-banner" });
    const text = el("div", { class: "maps-rematch-text" });
    text.append(
      icon("route", 18),
      el("span", {
        text: `${count} GPS-only trip${count === 1 ? "" : "s"} can now be matched to roads with Valhalla.`,
      }),
    );
    const button = el("button", { class: "btn primary", type: "button", disabled: rematchBusy });
    if (rematchBusy) button.append(el("span", { class: "status-dot" }), document.createTextNode("Queuing…"));
    else button.append(icon("refresh", 18), document.createTextNode(`Re-match ${count} pending trips`));
    button.addEventListener("click", () => void rematchPending());
    banner.append(text, button);
    pendingHost.append(banner);
  }

  async function rematchPending(): Promise<void> {
    if (rematchBusy) return;
    rematchBusy = true;
    renderPendingRematch();
    try {
      const response = await api.rematchPending();
      if (disposed) return;
      rematchBusy = false;
      if (full) full.pending_rematch_count = 0;
      setMessage(
        "success",
        response.queued > 0
          ? `Queued ${response.queued} trip${response.queued === 1 ? "" : "s"} for road matching.`
          : "No pending trips were queued.",
      );
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      rematchBusy = false;
      setMessage("error", describeError(error, "Could not queue the pending trips for matching."));
      renderAll();
    }
  }

  /* ------------------------------ remote ----------------------------- */

  function renderRemoteTab(): void {
    if (!full) return;
    const config = full;

    const callout = el("div", { class: "maps-callout maps-callout-info", role: "note" });
    callout.append(
      el("h4", { text: "Defaults to Trip-End Matching Only" }),
      el("p", {
        text: "When bringing your own remote Valhalla URL or API key, Whereabouts automatically defaults to trip-end matching only: live view uses raw GPS while driving and only sends 1–2 requests to Valhalla when each trip ends. This cuts API calls by ~99% to protect free-tier quotas, avoid rate limits, and prevent surprise bills.",
      }),
    );
    routingHost.append(callout);

    const card = el("div", { class: "maps-card" });

    const urlField = el("div", { class: "maps-field" });
    urlField.append(el("label", { for: "maps-remote-url", text: "Remote Valhalla URL" }));
    const urlInput = el("input", {
      id: "maps-remote-url",
      class: "maps-input",
      type: "url",
      inputmode: "url",
      placeholder: "https://valhalla.example.com",
      value: remoteUrlValue,
      autocomplete: "off",
      spellcheck: "false",
    }) as HTMLInputElement;
    urlInput.addEventListener("input", () => {
      remoteUrlValue = urlInput.value;
    });
    urlField.append(
      urlInput,
      el("span", {
        class: "maps-hint",
        text: "The base URL of your Valhalla server. HTTPS is recommended.",
      }),
    );
    card.append(urlField);

    const keyField = el("div", { class: "maps-field" });
    const keyHead = el("div", { class: "maps-field-head" });
    keyHead.append(el("label", { for: "maps-remote-key", text: "API key" }));
    if (config.settings.has_remote_api_key) {
      keyHead.append(statusPill("Saved (leave blank to keep)", "is-good"));
    }
    keyField.append(keyHead);
    const keyInput = el("input", {
      id: "maps-remote-key",
      class: "maps-input",
      type: "password",
      placeholder: config.settings.has_remote_api_key ? "Leave blank to keep the saved key" : "Optional API key",
      value: remoteKeyValue,
      autocomplete: "new-password",
    }) as HTMLInputElement;
    keyInput.addEventListener("input", () => {
      remoteKeyValue = keyInput.value;
    });
    keyField.append(keyInput);
    if (config.settings.has_remote_api_key) {
      const clearRow = el("div", { class: "maps-inline-actions" });
      const clearButton = labeledButton("btn ghost", "close", "Clear key");
      clearButton.disabled = remoteSaving;
      clearButton.addEventListener("click", () => void clearRemoteKey());
      clearRow.append(clearButton);
      keyField.append(clearRow);
    }
    card.append(keyField);

    const authField = el("div", { class: "maps-field" });
    authField.append(el("label", { for: "maps-remote-auth", text: "Auth header" }));
    const select = el("select", { id: "maps-remote-auth", class: "maps-select" }) as HTMLSelectElement;
    for (const option of REMOTE_KEY_MODES) {
      const item = el("option", { value: option.value, text: option.label }) as HTMLOptionElement;
      if (option.value === remoteKeyMode) item.selected = true;
      select.append(item);
    }
    select.addEventListener("change", () => {
      remoteKeyMode = select.value as RemoteApiKeyMode;
    });
    authField.append(select);
    card.append(authField);

    const liveLabel = el("label", { class: "maps-checkbox" });
    const liveCheckbox = el("input", { type: "checkbox" }) as HTMLInputElement;
    liveCheckbox.checked = remoteLiveValue;
    liveCheckbox.addEventListener("change", () => {
      remoteLiveValue = liveCheckbox.checked;
    });
    liveLabel.append(
      liveCheckbox,
      el("span", {
        text: "Also match live driving positions remotely (uses ~100× more API requests — only recommended for your own server)",
      }),
    );
    card.append(liveLabel);

    const row = el("div", { class: "maps-inline-actions" });
    const save = el("button", { class: "btn primary", type: "button", disabled: remoteSaving });
    if (remoteSaving) save.append(el("span", { class: "status-dot" }), document.createTextNode("Saving…"));
    else save.append(icon("check", 18), document.createTextNode("Save Remote Settings"));
    save.addEventListener("click", () => void saveRemoteSettings());
    row.append(save);
    card.append(row);

    routingHost.append(card);
  }

  async function saveRemoteSettings(): Promise<void> {
    if (remoteSaving) return;
    remoteSaving = true;
    renderRouting();
    const key = remoteKeyValue.trim();
    try {
      const config = await api.updateMapsConfig({
        valhalla_mode: "remote",
        remote_valhalla_url: remoteUrlValue.trim(),
        remote_api_key_mode: remoteKeyMode,
        remote_live_matching: remoteLiveValue,
        ...(key ? { remote_valhalla_api_key: key } : {}),
      });
      if (disposed) return;
      full = config;
      remoteUrlValue = config.settings.remote_valhalla_url ?? remoteUrlValue;
      remoteKeyMode = config.settings.remote_api_key_mode ?? remoteKeyMode;
      remoteLiveValue = config.settings.remote_live_matching === true;
      remoteKeyValue = "";
      remoteSaving = false;
      setMessage("success", "Remote Valhalla settings saved.");
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      remoteSaving = false;
      setMessage("error", describeError(error, "Could not save the remote Valhalla settings."));
      renderAll();
    }
  }

  async function clearRemoteKey(): Promise<void> {
    if (remoteSaving) return;
    remoteSaving = true;
    renderRouting();
    try {
      const config = await api.updateMapsConfig({ clear_remote_api_key: true });
      if (disposed) return;
      full = config;
      remoteKeyValue = "";
      remoteSaving = false;
      setMessage("success", "Remote API key cleared.");
      renderAll();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      remoteSaving = false;
      setMessage("error", describeError(error, "Could not clear the remote API key."));
      renderAll();
    }
  }

  /* ----------------------------- GPS only ---------------------------- */

  function renderOffTab(): void {
    const card = el("div", { class: "maps-card" });
    card.append(
      el("div", { class: "maps-subtitle", text: "Record trips as GPS only" }),
      el("p", {
        class: "maps-hint",
        text: "Live tracking, places, and trip history work immediately without Valhalla. Trips are saved as GPS only — no road names, speed limits, or driving events are calculated until you match them.",
      }),
      el("p", {
        class: "maps-hint",
        text: "You can match any GPS-only trip later from the trip inspector, or automatically after installing routing tiles. Your recorded GPS points are kept intact.",
      }),
    );
    const row = el("div", { class: "maps-status-row" });
    row.append(statusPill("GPS only — no road matching", "is-neutral"));
    card.append(row);
    routingHost.append(card);
  }

  /* ------------------------------- jobs ------------------------------ */

  function buildJobCard(): HTMLElement | null {
    const current = job;
    if (!current) return null;
    const card = el("div", {
      class: `maps-card maps-job${current.status === "failed" ? " is-error" : ""}`,
    });
    const head = el("div", { class: "maps-job-head" });
    const titleWrap = el("div", { class: "maps-job-title-wrap" });
    const title = el("div", { class: "maps-job-title" });
    title.append(icon("download", 16), el("strong", { text: stageLabel(current.stage) }));
    titleWrap.append(title);
    const subText =
      current.status === "failed"
        ? current.error && current.message && current.message !== current.error
          ? current.message
          : ""
        : current.message || (current.status === "running" ? "Working…" : stageLabel(current.status));
    if (subText) {
      titleWrap.append(el("div", { class: "maps-hint", text: subText }));
    }
    head.append(titleWrap);

    if (current.status === "running") {
      const cancel = el("button", { class: "btn danger", type: "button", disabled: cancelBusy });
      if (cancelBusy) cancel.append(el("span", { class: "status-dot" }), document.createTextNode("Cancelling…"));
      else cancel.append(document.createTextNode("Cancel"));
      cancel.addEventListener("click", () => void cancelJob());
      head.append(cancel);
    } else {
      const dismiss = el("button", { class: "btn ghost", type: "button", text: "Dismiss" });
      dismiss.addEventListener("click", () => {
        job = null;
        renderJob();
        renderBasemap();
      });
      head.append(dismiss);
    }
    card.append(head);

    if (current.status === "running") {
      const pct =
        typeof current.progress_pct === "number" && Number.isFinite(current.progress_pct)
          ? Math.max(0, Math.min(100, current.progress_pct))
          : null;
      const attrs: Record<string, string> = {
        class: "maps-progress",
        role: "progressbar",
        "aria-valuemin": "0",
        "aria-valuemax": "100",
      };
      if (pct !== null) attrs["aria-valuenow"] = String(Math.round(pct));
      const track = el("div", attrs);
      const bar = el("div", { class: `maps-progress-bar${pct === null ? " is-indeterminate" : ""}` });
      if (pct !== null) bar.style.width = `${pct}%`;
      track.append(bar);
      card.append(track);

      const meta = el("div", { class: "maps-job-meta" });
      const bytesText =
        current.bytes_total > 0
          ? `${formatBytes(current.bytes_done)} / ${formatBytes(current.bytes_total)}${
              pct !== null ? ` · ${Math.round(pct)}%` : ""
            }`
          : pct !== null
            ? `${Math.round(pct)}%`
            : "Working…";
      meta.append(el("span", { text: bytesText }));
      if (current.eta_text) meta.append(el("span", { text: current.eta_text }));
      card.append(meta);
      card.append(
        el("p", {
          class: "maps-job-eta",
          text: "This may take 5–15 minutes — you can close this panel and trips will keep recording in the background.",
        }),
      );
    } else if (current.status === "failed") {
      card.append(
        el("p", {
          class: "maps-hint maps-warn-text",
          text: current.error || current.message || "The map job failed.",
        }),
      );
    } else if (current.status === "cancelled") {
      card.append(el("p", { class: "maps-hint", text: current.message || "The map job was cancelled." }));
    } else if (current.status === "completed") {
      card.append(el("p", { class: "maps-hint", text: current.message || "Finished." }));
    }
    return card;
  }

  function renderJob(): void {
    clear(jobHost);
    const card = buildJobCard();
    jobHost.hidden = !card;
    if (card) jobHost.append(card);
  }

  function adoptJob(next: MapJob | null): void {
    const wasRunning = job?.status === "running";
    job = next;
    renderJob();
    syncJobPolling();
    if (wasRunning && job?.status !== "running") void reloadAfterChange();
  }

  function syncJobPolling(): void {
    const shouldPoll = !disposed && job?.status === "running";
    if (shouldPoll && jobPollTimer === null) {
      jobPollTimer = window.setInterval(() => {
        void pollJob();
      }, 3000);
    } else if (!shouldPoll && jobPollTimer !== null) {
      window.clearInterval(jobPollTimer);
      jobPollTimer = null;
    }
  }

  async function pollJob(): Promise<void> {
    if (disposed || pollInFlight) return;
    pollInFlight = true;
    try {
      const response = await api.mapsJob();
      if (disposed) return;
      const wasRunning = job?.status === "running";
      job = response.job ?? null;
      renderJob();
      syncJobPolling();
      if (wasRunning && job?.status !== "running") await reloadAfterChange();
    } catch {
      /* transient polling error; keep the timer running */
    } finally {
      pollInFlight = false;
    }
  }

  async function cancelJob(): Promise<void> {
    if (cancelBusy) return;
    cancelBusy = true;
    renderJob();
    try {
      const response = await api.cancelMapsJob();
      if (disposed) return;
      cancelBusy = false;
      job = response.job ?? job;
      setMessage(
        response.cancelled ? "info" : "error",
        response.cancelled ? "Map job cancelled." : "The map job could not be cancelled.",
      );
      renderAll();
      syncJobPolling();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      cancelBusy = false;
      setMessage("error", describeError(error, "Could not cancel the map job."));
      renderAll();
    }
  }

  /* ----------------------------- upload ------------------------------ */

  function renderUploadStatus(): void {
    if (!uploadStatusHost) return;
    clear(uploadStatusHost);
    if (!uploadStatus) return;
    uploadStatusHost.append(el("p", { class: "maps-hint", text: uploadStatus }));
  }

  async function uploadValhallaFile(file: File, input: HTMLInputElement): Promise<void> {
    if (uploadBusy) return;
    uploadBusy = true;
    uploadStatus = `Uploading ${file.name} (${formatBytes(file.size)})…`;
    renderUploadStatus();
    try {
      const response = await api.uploadValhalla(file);
      if (disposed) return;
      uploadBusy = false;
      uploadStatus = `Uploaded ${file.name} (${formatBytes(response.bytes)}).`;
      input.value = "";
      renderUploadStatus();
      setMessage("success", `Uploaded ${file.name}.`);
      await reloadAfterChange();
      options.onConfigUpdated();
    } catch (error) {
      if (disposed) return;
      uploadBusy = false;
      uploadStatus = describeError(error, "Could not upload the tile archive.");
      input.value = "";
      renderUploadStatus();
    }
  }

  /* --------------------------- live snapshot ------------------------- */

  function updateFromSnapshot(next: MapConfig): void {
    if (disposed) return;
    const wasRunning = job?.status === "running";
    job = next.active_job ?? null;
    if (full) {
      full.pending_rematch_count = next.pending_rematch_count;
      full.pmtiles_available = next.pmtiles_available;
      full.pmtiles_bytes = next.pmtiles_available ? full.pmtiles_bytes : null;
      full.settings.pmtiles_version = next.pmtiles_version;
      full.settings.installed_pmtiles_region = next.installed_pmtiles_region;
      full.settings.installed_valhalla_region = next.installed_valhalla_region;
      full.valhalla_status.ready = next.valhalla_ready;
      full.valhalla_status.state = next.valhalla_state;
    }
    renderJob();
    renderPendingRematch();
    syncJobPolling();
    if (wasRunning && job?.status !== "running") void reloadAfterChange();
  }

  /* ------------------------------- boot ------------------------------ */

  parent.append(root);
  void loadInitial();

  return {
    root,
    dispose(): void {
      disposed = true;
      if (jobPollTimer !== null) {
        window.clearInterval(jobPollTimer);
        jobPollTimer = null;
      }
      root.remove();
    },
    focus(): void {
      const target = root.querySelector<HTMLElement>(
        ".maps-tab[aria-selected='true'], button:not([disabled]), input:not([disabled]), select:not([disabled])",
      );
      target?.focus();
    },
    updateFromSnapshot,
  };
}
