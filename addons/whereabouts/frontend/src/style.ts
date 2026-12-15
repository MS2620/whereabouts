/**
 * Basemap styles. Online mode returns a MapLibre style URL (OpenFreeMap unless
 * the user supplies their own). Offline mode builds layers from
 * @protomaps/basemaps over the active local PMTiles archive. No glyphs URL is
 * set: MapLibre rasterises labels in-browser, so offline maps make zero font,
 * sprite or tile requests to third parties.
 */
import { layers, namedFlavor } from "@protomaps/basemaps";
import type { LayerSpecification, StyleSpecification } from "maplibre-gl";

export type Theme = "light" | "dark";

export const THEME_TEXT: Record<Theme, { primary: string; secondary: string; surface: string }> = {
  light: { primary: "#191919", secondary: "#666666", surface: "#ffffff" },
  dark: { primary: "#efefef", secondary: "#9c9c9c", surface: "#191919" },
};

export const ACCENT: Record<Theme, string> = {
  light: "#257de0",
  dark: "#338ced",
};

/** Status palette (fixed in both modes, per the dataviz reference). */
export const STATUS = {
  good: "#0aac23",
  warning: "#fbb315",
  serious: "#f18a59",
  critical: "#dc3c3d",
} as const;

export type MapMode = "online" | "offline";

export interface StyleOptions {
  mapMode: MapMode;
  pmtilesUrl: string;
  onlineStyleUrl?: string;
  theme: Theme;
}

export function buildMapStyle(options: StyleOptions): string | StyleSpecification {
  const { mapMode, pmtilesUrl, onlineStyleUrl, theme } = options;
  if (mapMode === "online") {
    const custom = onlineStyleUrl?.trim() ?? "";
    if (custom) return custom;
    return theme === "dark"
      ? "https://tiles.openfreemap.org/styles/dark"
      : "https://tiles.openfreemap.org/styles/liberty";
  }
  const text = THEME_TEXT[theme];
  const base = layers("protomaps", namedFlavor(theme), { lang: "en" }) as LayerSpecification[];
  return {
    version: 8,
    name: `Whereabouts Map (${theme})`,
    sources: {
      protomaps: {
        type: "vector",
        url: `pmtiles://${pmtilesUrl}`,
        attribution: "© OpenStreetMap contributors · Protomaps",
      },
    },
    layers: base.map((layer) => {
      // Shield plates are drawn locally on a white/dark plate; recolour the
      // number and add a halo so A-road numbers stay legible in both modes.
      if (layer.id === "roads_shields" && layer.type === "symbol") {
        const paint = { ...(layer.paint ?? {}) } as Record<string, unknown>;
        paint["text-color"] = text.primary;
        paint["text-halo-color"] = text.surface;
        paint["text-halo-width"] = 1;
        return { ...layer, paint } as LayerSpecification;
      }
      return layer;
    }),
  };
}

/** Colours shared by map overlays and the app chrome, resolved per theme. */
export function themeColors(theme: Theme) {
  return {
    accent: ACCENT[theme],
    ok: STATUS.good,
    slight: STATUS.warning,
    serious: STATUS.serious,
    over: STATUS.critical,
    text: THEME_TEXT[theme].primary,
    muted: THEME_TEXT[theme].secondary,
    surface: THEME_TEXT[theme].surface,
  };
}
