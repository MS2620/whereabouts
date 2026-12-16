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
  type MapsConfigUpdate,
  type RegionInstallSource,
  type RegionItem,
  type RemoteApiKeyMode,
} from "./api";
import { clear, el, icon } from "./store";

type Page = "overview" | "regions" | "download" | "remote" | "advanced";
type RegionKind = "map" | "routing";

const CONTINENTS = ["All", "Europe", "North America", "Oceania", "South America", "Asia", "Africa"] as const;

const REMOTE_KEY_MODES: Array<{ value: RemoteApiKeyMode; label: string }> = [
  { value: "query_api_key", label: "Query param (?api_key=)" },
  { value: "bearer", label: "Authorization: Bearer" },
  { value: "x_api_key", label: "X-API-Key" },
];

interface MapsDialogOptions {
  onConfigUpdated: () => void;
  title: HTMLElement;
}

export interface MapsDialogView {
  root: HTMLElement;
  dispose(): void;
  focus(): void;
  updateFromSnapshot(config: MapConfig): void;
}

export function buildMapsDialogView(
  parent: HTMLElement,
  options: MapsDialogOptions,
): MapsDialogView {
  let disposed = false;
  let full: MapConfigFull | null = null;
  let page: Page = "overview";
  let kind: RegionKind = "routing";
  let busy = false;
  let job: MapJob | null = null;
  let cancelBusy = false;
  let jobPollTimer: number | null = null;
  let pollInFlight = false;

  // Browsing a region never changes the current map or matching service.
  let regions: RegionItem[] | null = null;
  let suggestedIds: string[] = [];
  let catalogError: string | null = null;
  let regionsLoading = false;
  let chosen: RegionItem | null = null;
  let searchQuery = "";
  let continent = "All";
  let listScroll = 0;

  const root = el("div", { class: "dialog-view maps-manager" });
  const feedbackHost = el("div", { hidden: true });
  const jobHost = el("div", { hidden: true });
  const content = el("div", { class: "maps-content" });
  const pendingHost = el("div", { hidden: true });
  root.append(feedbackHost, jobHost, content);

  function setMessage(kind: "success" | "error", text: string): void {
    const banner = el("div", {
      class: "maps-banner is-" + kind,
      role: kind === "error" ? "alert" : "status",
    });
    const dismiss = el("button", { class: "maps-banner-close", type: "button", "aria-label": "Dismiss message" });
    dismiss.append(icon("close", 16));
    dismiss.onclick = clearMessage;
    banner.append(icon(kind === "error" ? "warning" : "check", 16),
      el("span", { text }), dismiss);
    feedbackHost.replaceChildren(banner);
    feedbackHost.hidden = false;
    parent.scrollTop = 0;
  }

  function clearMessage(): void {
    feedbackHost.replaceChildren();
    feedbackHost.hidden = true;
  }

  function regionName(id: string | null): string {
    if (!id || id === "custom") return "Custom region";
    return full?.installed_region_names?.[id] ??
      regions?.find((region) => region.id === id)?.name ??
      full?.suggested_regions.find((region) => region.id === id)?.name ??
      id.slice(id.lastIndexOf("/") + 1).replaceAll("-", " ").replace(/\b\w/g, c => c.toUpperCase());
  }

  // A restored backup may contain the region preferences without the archives.
  function installedRegion(config: MapConfigFull, target: RegionKind): string | null {
    if (target === "map") return config.pmtiles_available ? config.settings.installed_pmtiles_region : null;
    return config.valhalla_status.state === "no_tiles" ? null : config.settings.installed_valhalla_region;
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
      return "No region";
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

  function hint(text: string, warn = false): HTMLElement {
    return el("p", { class: warn ? "maps-hint maps-warn-text" : "maps-hint", text });
  }

  function heading(symbol: Parameters<typeof icon>[0], text: string): HTMLElement {
    return el("h3", { class: "maps-heading" }, icon(symbol, 18), text);
  }

  function action(label: string, run: () => void, className = "btn primary"): HTMLButtonElement {
    const button = el("button", { type: "button", class: className, text: label, disabled: busy });
    button.onclick = run;
    return button;
  }

  function navigate(next: Page): void {
    page = next;
    clearMessage();
    const titles: Record<Page, string> = {
      overview: "Maps & Routing",
      regions: kind === "map" ? "Offline maps" : "Local road matching",
      download: chosen?.name ?? "Region",
      remote: "Remote server",
      advanced: "Advanced settings",
    };
    options.title.replaceChildren();
    if (page !== "overview") {
      const back = action("", () => navigate(next === "download" ? "regions" : "overview"), "maps-back");
      back.setAttribute("aria-label", next === "download" ? "Back to regions" : "Back to Maps & Routing");
      back.append(icon("chevron-left", 21));
      options.title.append(back);
    }
    options.title.append(el("span", { text: titles[page] }));
    renderContent();
    if (page === "regions" && !regions && !regionsLoading) void loadRegions();
    parent.scrollTop = page === "regions" ? listScroll : 0;
    options.title.focus({ preventScroll: true });
  }

  function renderContent(): void {
    if (!full || disposed) return;
    clear(content);
    switch (page) {
      case "overview": renderOverview(full); break;
      case "regions": renderPicker(full); break;
      case "download": if (chosen) renderDownload(full, chosen); break;
      case "advanced": renderAdvanced(full); break;
      case "remote": renderRemote(full); break;
    }
  }

  async function loadInitial(): Promise<void> {
    clearMessage();
    content.replaceChildren(el("div", { class: "skeleton" }), el("div", { class: "skeleton" }));
    try {
      const config = await api.mapsConfig();
      if (disposed) return;
      full = config;
      job = config.active_job;
      renderJob();
      syncJobPolling();
      renderContent();
    } catch (error) {
      if (disposed) return;
      setMessage("error", describeError(error, "Could not load map settings."));
      content.replaceChildren(action("Retry", () => void loadInitial()));
    }
  }

  // Disable the current controls without recreating a form or discarding typed values.
  function setBusy(value: boolean): void {
    busy = value;
    for (const host of [content, options.title]) {
      host.querySelectorAll<HTMLButtonElement | HTMLInputElement | HTMLSelectElement>(
        value ? "button:enabled, input:enabled, select:enabled" : "[data-map-busy]",
      ).forEach(control => {
        control.disabled = value;
        control.toggleAttribute("data-map-busy", value);
      });
    }
    content.setAttribute("aria-busy", String(value));
  }

  async function runAction(operation: () => Promise<void>, fallback: string): Promise<void> {
    if (busy || disposed) return;
    clearMessage();
    setBusy(true);
    try {
      await operation();
    } catch (error) {
      if (!disposed) setMessage("error", describeError(error, fallback));
    } finally {
      setBusy(false);
    }
  }

  function save(update: MapsConfigUpdate, message?: string): void {
    void runAction(async () => {
      const config = await api.updateMapsConfig(update);
      if (disposed) return;
      full = config;
      setBusy(false);
      navigate("overview");
      if (message) setMessage("success", message);
      options.onConfigUpdated();
    }, "Could not save map settings.");
  }

  function modes(label: string, current: string, items: [string, string, () => void][]): HTMLElement {
    const group = el("div", { class: "maps-tabs", role: "group", "aria-label": label });
    for (const [value, name, select] of items) {
      const button = action(name, () => { if (value !== current) select(); }, "maps-tab");
      button.setAttribute("aria-pressed", String(value === current));
      group.append(button);
    }
    return group;
  }

  function regionRow(target: RegionKind, installed: boolean, id: string | null, bytes: number | null): HTMLElement {
    const isMap = target === "map";
    const title = isMap ? "offline map" : "road matching";
    const button = action("", () => openPicker(target), "maps-region-row");
    button.append(
      icon(installed ? (isMap ? "map" : "route") : "download", 17),
      el("span", { class: "maps-row-name", text: installed ? regionName(id) : "Choose a region" }),
    );
    if (installed && bytes) button.append(el("span", { class: "maps-hint", text: formatBytes(bytes) }));
    button.append(el("span", { class: "sr-only", text: " for " + title }), icon("chevron-right", 17));
    button.disabled = job?.status === "running";
    return button;
  }

  function renderOverview(config: MapConfigFull): void {
    const { settings, valhalla_status: status } = config;
    const offline = config.effective_map_mode === "offline";
    const routing = config.effective_valhalla_mode;
    const localRegion = installedRegion(config, "routing");
    const hasTiles = !!(status.ready || localRegion || config.valhalla_tiles_bytes);
    const serviceError = status.state !== "no_tiles" && status.error;

    const map = el("section", { class: "maps-section", "aria-label": "Map display" });
    map.append(heading("globe", "Map display"),
      modes("Map display", config.effective_map_mode, [
        ["online", "Online", () => save({ map_mode: "online" })],
        ["offline", "Offline", () => config.pmtiles_available ? save({ map_mode: "offline" }) : openPicker("map")],
      ]),
    );
    if (offline) {
      map.append(
        hint(config.pmtiles_available
          ? "Street detail is limited to this region. Use Online for worldwide coverage."
          : "Download a region to see the map without internet."),
        regionRow("map", config.pmtiles_available, settings.installed_pmtiles_region, config.pmtiles_bytes),
      );
    } else {
      map.append(hint(settings.online_style_url
        ? "Using your custom map style. Internet required."
        : "Worldwide maps from OpenFreeMap. Internet required."));
    }

    const matching = el("section", { class: "maps-section", "aria-label": "Road matching" });
    const title = heading("route", "Road matching");
    if (routing === "local" && (hasTiles || serviceError)) {
      title.append(statusPill(valhallaStatusLabel(status.ready, status.state), valhallaStatusClass(status.ready, status.state)));
    }
    matching.append(title, modes("Road matching", routing, [
      ["local", "Local", () => hasTiles ? save({ valhalla_mode: "local" }) : openPicker("routing")],
      ["remote", "Remote", () => navigate("remote")],
      ["off", "GPS only", () => save({ valhalla_mode: "off" })],
    ]));
    if (routing === "local") {
      matching.append(
        hint(hasTiles
          ? "Home Assistant finds roads and speed limits locally."
          : "Download a region for road names and speed limits. Trips keep recording with GPS."),
        regionRow("routing", hasTiles, localRegion, config.valhalla_tiles_bytes),
      );
      if (serviceError) matching.append(hint(serviceError, true));
    } else if (routing === "remote") {
      matching.append(
        hint(settings.remote_live_matching
          ? "Your server receives live positions and completed trips."
          : "Your server receives GPS points when each trip ends."),
        action("Edit server settings", () => navigate("remote"), "maps-text-button"),
      );
    } else {
      matching.append(hint("Trips use GPS points only. Choose Local for road names and speed limits on this device."));
    }
    renderPendingRematch();
    matching.append(pendingHost);

    const advanced = action("", () => navigate("advanced"), "maps-advanced");
    advanced.append(icon("sliders", 17), "Advanced settings", icon("chevron-right", 17));
    content.append(map, matching, advanced);
  }

  /* ---------------------------- region picker ---------------------------- */

  function openPicker(target: RegionKind): void {
    kind = target;
    searchQuery = "";
    continent = "All";
    listScroll = 0;
    chosen = null;
    navigate("regions");
  }

  // Load the catalogue only on demand. Opening the overview needs no catalogue request.
  async function loadRegions(): Promise<void> {
    if (regionsLoading) return;
    regionsLoading = true;
    catalogError = null;
    renderResults();
    try {
      const response = await api.mapsRegions();
      if (disposed) return;
      regions = response.regions;
      suggestedIds = response.suggested_region_ids;
      catalogError = response.catalog_error;
    } catch (error) {
      if (disposed) return;
      catalogError = describeError(error, "Could not load regions.");
    } finally {
      regionsLoading = false;
      if (!disposed) renderResults();
    }
  }

  function renderPicker(config: MapConfigFull): void {
    const search = el("input", {
      class: "maps-input", type: "search", placeholder: "Search regions",
      "aria-label": "Search regions", value: searchQuery, autocomplete: "off",
    });
    search.oninput = () => {
      searchQuery = search.value;
      parent.scrollTop = 0;
      renderResults();
    };
    const filter = el("select", { class: "maps-select", "aria-label": "Continent" });
    for (const name of CONTINENTS) {
      filter.append(el("option", { value: name, text: name === "All" ? "All continents" : name }));
    }
    filter.value = continent;
    filter.onchange = () => {
      continent = filter.value;
      parent.scrollTop = 0;
      renderResults();
    };
    content.append(
      hint(kind === "map"
        ? "Choose where to see streets offline. Road matching stays the same."
        : "Choose a region for road names and speed limits on this device."),
      el("div", { class: "maps-filters" }, search, filter),
    );
    if (kind === "routing" && !config.host_capabilities.has_valhalla_builder && !config.worker_configured) {
      content.append(hint("Only pre-built regions and manual uploads are available."));
    }
    content.append(el("div", { class: "maps-results" }));
    renderResults();
  }

  function renderResults(): void {
    const list = content.querySelector<HTMLElement>(".maps-results");
    if (!list || !full) return;
    clear(list);
    if (regionsLoading || (!regions && !catalogError)) {
      list.append(el("p", { class: "maps-hint", role: "status", text: "Loading regions…" }));
      return;
    }
    if (catalogError && (kind === "routing" || !regions?.length)) {
      list.append(el("div", { class: "maps-status-row" }, hint(catalogError, true),
        action("Retry", () => void loadRegions(), "maps-text-button")));
      if (!regions?.length) return;
    }

    const config = full;
    const query = searchQuery.trim().toLowerCase();
    const relevant = (regions ?? []).filter(region =>
      (continent === "All" || region.continent === continent) &&
      [region.name, region.id, region.continent, region.parent].some(s => s?.toLowerCase().includes(query)));
    if (!relevant.length) {
      list.append(el("p", { class: "maps-hint", role: "status", text: "No regions found. Try another name or continent." }));
      return;
    }

    const installed = installedRegion(config, kind);
    const suggested = new Set([...suggestedIds, ...config.suggested_regions.map(s => s.id)]);
    const preferred = !query && continent === "All";
    const rank = (region: RegionItem) => region.id === installed ? 0 : suggested.has(region.id) ? 1 : 2;
    relevant.sort((a, b) => (preferred ? rank(a) - rank(b) : 0) || a.name.localeCompare(b.name));
    let prevGroup = "";
    for (const region of relevant) {
      const group = preferred ? ["Installed", "Suggested", "All regions"][rank(region)] : "";
      if (group && group !== prevGroup) {
        list.append(el("h4", { class: "maps-list-label", text: group }));
        prevGroup = group;
      }
      const item = action("", () => {
        listScroll = parent.scrollTop;
        chosen = region;
        navigate("download");
      }, "maps-region-item");
      item.append(el("span", { class: "maps-region-text" },
        el("strong", { text: region.name }),
        el("span", { class: "maps-region-sub", text: [region.parent, region.continent].filter(Boolean).join(" · ") }),
      ));
      if (region.id === installed) item.append(icon("check", 17));
      else if (kind === "routing") {
        let label = region.can_build_locally ? "Local build" : "Unavailable";
        if (region.hosted) label = region.hosted_bytes ? formatBytes(region.hosted_bytes) : "Download";
        else if (region.cloud_status === "building" || region.cloud_status === "queued") label = "Building";
        else if (config.worker_configured) label = "Cloud build";
        item.append(el("span", { class: "maps-hint", text: label }));
      }
      item.append(icon("chevron-right", 16));
      list.append(item);
    }
  }

  function renderDownload(config: MapConfigFull, region: RegionItem): void {
    const mapOnly = kind === "map";
    const existing = installedRegion(config, kind);
    const same = existing === region.id;
    const locked = job?.status === "running";
    const summary = el("section", { class: "maps-section" });
    const title = heading(mapOnly ? "map" : "route", mapOnly ? "Offline map" : "Local road matching");
    if (same) title.append(statusPill("Installed", "is-good"));
    summary.append(title);
    content.append(summary);

    if (mapOnly) {
      summary.append(hint("The offline map will cover " + region.name + " only. Road matching stays the same."));
      if (config.pmtiles_available && !same) {
        summary.append(hint("This replaces the current offline map.", true));
      }
      const download = labeledButton("btn primary", "download", same ? "Update offline map" : "Download offline map");
      download.disabled = locked;
      download.onclick = () => startDownload(region, "auto", false);
      summary.append(download);
      return;
    }

    if (existing && !same) {
      summary.append(hint("This replaces local road data for " + regionName(existing) + ". Recorded trips are kept."));
    } else if (!same && config.valhalla_tiles_bytes) {
      summary.append(hint("This replaces the current local road data. Recorded trips are kept."));
    }
    if (config.effective_valhalla_mode !== "local") {
      summary.append(hint("Matching switches to Local after installation."));
    }
    const includeMap = el("input", { type: "checkbox" });
    // Keep the current map choice unless the user requests a new offline map.
    const canDownload = region.hosted || config.worker_configured;
    if ((canDownload || region.can_build_locally) && installedRegion(config, "map") !== region.id) {
      summary.append(el("label", { class: "maps-checkbox" }, includeMap,
        config.pmtiles_available ? "Also replace the offline map and use it for this region" : "Also download and use the offline map"));
    }
    function installButton(source: RegionInstallSource, label: string): HTMLButtonElement {
      const button = labeledButton("btn primary", source === "cloud_build" ? "cloud" : "download", label);
      button.disabled = locked;
      button.onclick = () => startDownload(region, source, includeMap.checked);
      return button;
    }

    if (region.hosted) {
      const size = region.hosted_bytes ? " · " + formatBytes(region.hosted_bytes) : "";
      summary.append(installButton("hosted", (same ? "Update road data" : "Download road data") + size));
    } else if (config.worker_configured) {
      summary.append(el("div", { class: "maps-consent", role: "note" },
        el("strong", { text: "Cloud build · about 5–15 minutes" }),
        el("p", {
          class: "maps-consent-text",
          text: "The build service receives only the region ID. Your GPS points stay private. The download starts automatically when ready.",
        }),
        installButton("cloud_build", "Request cloud build"),
      ));
    } else if (!region.can_build_locally) {
      summary.append(hint("No download is available. You can upload a Valhalla archive in Advanced settings.", true));
    }
    const local = el("div", { class: "maps-section" });
    if (region.can_build_locally) {
      local.append(
        hint("Building on this device uses about " + region.est_ram_gb + " GB of RAM and downloads about " +
          formatMb(region.est_pbf_mb) + " of source data. It may slow down Home Assistant."),
        installButton("local_build", "Build on this device"),
      );
    } else {
      local.append(hint(region.local_build_reason || "This device cannot build the region locally."));
    }
    if (canDownload) {
      const details = el("details", { class: "maps-local-details" });
      details.append(el("summary", { text: "Local build options" }), local);
      content.append(details);
    } else {
      content.append(local);
    }
  }

  function startDownload(region: RegionItem, source: RegionInstallSource, includeMap: boolean): void {
    if (job?.status === "running") return;
    void runAction(async () => {
      const response = kind === "map"
        ? await api.extractPmtiles(region.id)
        : await api.installRegion({
            region_id: region.id,
            source,
            also_extract_pmtiles: includeMap,
            confirm_cloud_request: source === "cloud_build",
          });
      if (disposed) return;
      job = response.job;
      setBusy(false);
      navigate("overview");
      renderJob();
      syncJobPolling();
      options.onConfigUpdated();
    }, "Could not start the download.");
  }

  /* ------------------------- optional settings ------------------------- */

  function urlField(id: string, label: string, value: string, placeholder: string): HTMLInputElement {
    return el("input", {
      id, type: "url", class: "maps-input", inputmode: "url", placeholder, value,
      "aria-label": label, autocomplete: "off", spellcheck: "false",
    });
  }

  function renderAdvanced(config: MapConfigFull): void {
    const style = urlField("maps-online-style", "Custom map style URL", config.settings.online_style_url,
      "https://tiles.openfreemap.org/styles/liberty");
    const saveStyle = action("Save map style", () => {
      if (style.reportValidity()) save({ online_style_url: style.value.trim() }, "Online map style saved.");
    });
    content.append(el("section", { class: "maps-section" },
      heading("globe", "Online map style"),
      hint("Enter a MapLibre style URL or leave it blank to use OpenFreeMap."),
      style, saveStyle,
    ));

    const input = el("input", {
      class: "maps-file-input", type: "file", accept: ".tar,.zst,.tar.zst",
      "aria-label": "Valhalla routing archive", disabled: job?.status === "running",
    });
    const upload = action("Upload and install", () => {
      const file = input.files?.[0];
      if (!file || job?.status === "running") return;
      void runAction(async () => {
        upload.textContent = "Uploading…";
        try {
          await api.uploadValhalla(file);
          if (disposed) return;
          setBusy(false);
          navigate("overview");
          setMessage("success", "Routing archive installed.");
          await reloadAfterChange();
        } finally {
          upload.textContent = "Upload and install";
        }
      }, "Could not upload the routing archive.");
    });
    upload.disabled = true;
    input.onchange = () => { upload.disabled = !input.files?.length || job?.status === "running"; };
    content.append(el("section", { class: "maps-section maps-upload" },
      heading("route", "Manual upload"),
      hint("Install a Valhalla archive (.tar, .zst or .tar.zst). This replaces local road data and enables local matching."),
      input, upload,
    ));
    const status = config.valhalla_status;
    const details = el("section", { class: "maps-section" }, heading("sliders", "Storage & service"));
    if (config.pmtiles_available) {
      details.append(hint("Offline map · " + regionName(config.settings.installed_pmtiles_region) +
        (config.pmtiles_bytes ? " · " + formatBytes(config.pmtiles_bytes) : "")));
    }
    if (config.valhalla_tiles_bytes) details.append(hint("Road data · " + formatBytes(config.valhalla_tiles_bytes)));
    if (status.url) details.append(hint("Local Valhalla · " + status.url));
    details.append(hint(config.host_capabilities.free_disk_gb.toFixed(1) + " GB available"));
    content.append(details);
  }

  function renderRemote(config: MapConfigFull): void {
    const settings = config.settings;
    const server = urlField("maps-remote-url", "Valhalla server URL", settings.remote_valhalla_url,
      "https://valhalla.example.com");
    server.required = true;
    const key = el("input", {
      id: "maps-remote-key", type: "password", class: "maps-input", autocomplete: "new-password",
      placeholder: settings.has_remote_api_key ? "Leave blank to keep the saved key" : "Optional",
    });
    const auth = el("select", { id: "maps-remote-auth", class: "maps-select" });
    for (const method of REMOTE_KEY_MODES) {
      auth.append(el("option", { value: method.value, text: method.label }));
    }
    auth.value = settings.remote_api_key_mode;
    const live = el("input", { type: "checkbox" });
    live.checked = settings.remote_live_matching;
    const form = el("form", { class: "maps-section" },
      el("div", { class: "maps-field" }, el("label", { for: server.id, text: "Valhalla server URL" }), server),
      el("div", { class: "maps-field" }, el("label", { for: key.id, text: "API key" }), key),
      el("div", { class: "maps-field" }, el("label", { for: auth.id, text: "Send key using" }), auth),
      el("label", { class: "maps-checkbox" }, live, "Also send live positions (more API requests)"),
      el("button", { type: "submit", class: "btn primary", text: config.effective_valhalla_mode === "remote"
        ? "Save settings" : "Use remote server" }),
    );
    form.onsubmit = event => {
      event.preventDefault();
      save({
        valhalla_mode: "remote",
        remote_valhalla_url: server.value.trim(),
        remote_api_key_mode: auth.value as RemoteApiKeyMode,
        remote_live_matching: live.checked,
        ...(key.value.trim() ? { remote_valhalla_api_key: key.value.trim() } : {}),
      }, "Remote settings saved.");
    };
    if (settings.has_remote_api_key) {
      form.append(action("Clear saved key", () => save({ clear_remote_api_key: true }, "Remote key cleared."), "btn danger"));
    }
    content.append(hint("This server receives GPS points when each trip ends. Use a trusted HTTPS server."), form);
  }

  function renderPendingRematch(): void {
    clear(pendingHost);
    const count = full?.pending_rematch_count ?? 0;
    const canMatch = full?.effective_valhalla_mode === "remote" ||
      (full?.effective_valhalla_mode === "local" && full.valhalla_status.ready);
    pendingHost.hidden = !count || !canMatch;
    if (pendingHost.hidden) return;
    const label = "Match " + count + (count === 1 ? " GPS trip" : " GPS trips") + " to roads";
    pendingHost.append(action(label, () => {
      void runAction(async () => {
        const result = await api.rematchPending();
        if (disposed) return;
        if (full) full.pending_rematch_count = 0;
        renderPendingRematch();
        setMessage("success", result.queued ? "Road matching queued for " + result.queued +
          (result.queued === 1 ? " trip." : " trips.") : "No pending trips.");
        options.onConfigUpdated();
      }, "Could not queue road matching.");
    }, "btn"));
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
    if (current.status === "running" && current.message && current.message !== stageLabel(current.stage)) {
      titleWrap.append(hint(current.message));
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
        "aria-label": stageLabel(current.stage),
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
          text: "You can close this panel. Trips keep recording.",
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

  function syncJobPolling(): void {
    if (!disposed && job?.status === "running") {
      if (jobPollTimer === null) jobPollTimer = window.setInterval(() => void pollJob(), 3000);
    } else if (jobPollTimer !== null) {
      window.clearInterval(jobPollTimer);
      jobPollTimer = null;
    }
  }

  async function reloadAfterChange(): Promise<void> {
    regions = null;
    try {
      const config = await api.mapsConfig();
      if (disposed) return;
      full = config;
      if (page === "overview" || page === "download") renderContent();
      if (page === "regions") void loadRegions();
      options.onConfigUpdated();
    } catch {
      if (!disposed) setMessage("error", "Could not refresh map settings. Reopen this panel to retry.");
    }
  }

  function applyJob(next: MapJob | null): void {
    const wasRunning = job?.status === "running";
    job = next;
    renderJob();
    syncJobPolling();
    const running = job?.status === "running";
    if (wasRunning === running) return;
    // Another viewer may start or finish a download while this form is open.
    // Keep any unsaved map style intact.
    if (page === "advanced" && !busy) {
      const input = content.querySelector<HTMLInputElement>(".maps-upload input");
      const upload = content.querySelector<HTMLButtonElement>(".maps-upload button");
      if (input && upload) {
        input.disabled = running;
        upload.disabled = running || !input.files?.length;
      }
    }
    if (!running) {
      void reloadAfterChange();
    } else if (!busy && (page === "overview" || page === "download")) {
      renderContent();
    }
  }

  async function pollJob(): Promise<void> {
    if (disposed || pollInFlight || job?.status !== "running") return;
    const id = job.id;
    pollInFlight = true;
    try {
      const response = await api.mapsJob();
      if (!disposed && job?.id === id && job.status === "running") applyJob(response.job);
    } catch {
      /* The next poll will retry. */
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
      applyJob(response.job);
      if (!response.cancelled) setMessage("error", "The map job could not be cancelled.");
    } catch (error) {
      if (disposed) return;
      cancelBusy = false;
      setMessage("error", describeError(error, "Could not cancel the map job."));
      renderJob();
    }
  }

  function updateFromSnapshot(next: MapConfig): void {
    if (disposed || !full) return;
    // Snapshots only include running jobs. Fetch the result once, then leave it
    // visible until dismissed, especially if a background download failed.
    if (next.active_job) applyJob(next.active_job);
    else if (job?.status === "running") void pollJob();

    const changed = full.effective_map_mode !== next.map_mode ||
      full.effective_valhalla_mode !== next.valhalla_mode ||
      full.settings.online_style_url !== next.online_style_url ||
      full.settings.remote_live_matching !== next.remote_live_matching ||
      full.settings.installed_pmtiles_region !== next.installed_pmtiles_region ||
      full.settings.installed_valhalla_region !== next.installed_valhalla_region ||
      full.pmtiles_available !== next.pmtiles_available ||
      full.valhalla_status.ready !== next.valhalla_ready ||
      full.valhalla_status.state !== next.valhalla_state;
    const countChanged = full.pending_rematch_count !== next.pending_rematch_count;
    full.pending_rematch_count = next.pending_rematch_count;
    full.effective_map_mode = next.map_mode;
    full.effective_valhalla_mode = next.valhalla_mode;
    full.settings.online_style_url = next.online_style_url;
    full.settings.remote_live_matching = next.remote_live_matching;
    full.pmtiles_available = next.pmtiles_available;
    full.settings.installed_pmtiles_region = next.installed_pmtiles_region;
    full.settings.installed_valhalla_region = next.installed_valhalla_region;
    full.valhalla_status.ready = next.valhalla_ready;
    full.valhalla_status.state = next.valhalla_state;
    if (page === "overview" && !busy) {
      if (changed) renderContent();
      else if (countChanged) renderPendingRematch();
    }
  }

  options.title.classList.add("maps-title");
  options.title.tabIndex = -1;
  parent.append(root);
  void loadInitial();
  return {
    root,
    dispose(): void {
      disposed = true;
      syncJobPolling();
      root.remove();
    },
    focus: () => options.title.focus({ preventScroll: true }),
    updateFromSnapshot,
  };
}
