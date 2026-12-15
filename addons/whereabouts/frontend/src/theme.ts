/** Theme preference: explicit choice wins, otherwise follow the OS. */
export type Theme = "light" | "dark";

const KEY = "whereabouts.theme";
const LEGACY_KEY = "roadtrack.theme";

export function readThemePreference(): Theme | null {
  try {
    const saved = localStorage.getItem(KEY) ?? localStorage.getItem(LEGACY_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    /* storage unavailable (private mode) */
  }
  return null;
}

export function systemTheme(): Theme {
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function currentTheme(): Theme {
  return readThemePreference() ?? systemTheme();
}

export function applyTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#0b0f14" : "#f7f8fa");
}

export function saveTheme(theme: Theme | null): void {
  try {
    if (theme) localStorage.setItem(KEY, theme);
    else localStorage.removeItem(KEY);
    localStorage.removeItem(LEGACY_KEY);
  } catch {
    /* ignore */
  }
}

export function watchSystemTheme(fn: (theme: Theme) => void): () => void {
  const media = window.matchMedia?.("(prefers-color-scheme: dark)");
  if (!media) return () => {};
  const handler = () => fn(currentTheme());
  media.addEventListener("change", handler);
  return () => media.removeEventListener("change", handler);
}
