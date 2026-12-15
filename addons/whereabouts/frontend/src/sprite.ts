/**
 * Runtime-generated map icons. gb.pmtiles carries vector geometry only; the
 * Protomaps style references sprite icons for shields, town dots, one-way
 * arrows and POIs. Generating these in-browser (instead of shipping or
 * fetching a sprite sheet) keeps the UI free of any external map requests.
 */
import type { Theme } from "./style";

type IconSpec = { kind: "dot" | "shield" | "arrow" | "townspot" | "capital"; label?: string };

const SIZE = 32;

export function generateIcon(id: string, theme: Theme): ImageData | null {
  const dark = theme === "dark";
  const canvas = document.createElement("canvas");
  canvas.width = SIZE;
  canvas.height = SIZE;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  ctx.clearRect(0, 0, SIZE, SIZE);

  const spec = specFor(id);
  if (!spec) return null;

  const ink = dark ? "#e6e9ee" : "#2a2f36";
  const paper = dark ? "#20262e" : "#ffffff";

  if (spec.kind === "shield") {
    // UK-style rounded plate behind road numbers (A96, B9010, M6).
    const w = 20;
    const h = 15;
    const x = (SIZE - w) / 2;
    const y = (SIZE - h) / 2;
    roundRect(ctx, x, y, w, h, 4);
    ctx.fillStyle = paper;
    ctx.fill();
    ctx.lineWidth = 1.6;
    ctx.strokeStyle = dark ? "#6f7b89" : "#67707c";
    ctx.stroke();
    return ctx.getImageData(0, 0, SIZE, SIZE);
  }

  if (spec.kind === "arrow") {
    // One-way chevron, drawn pointing north; the style rotates it.
    ctx.beginPath();
    ctx.moveTo(SIZE / 2, 6);
    ctx.lineTo(SIZE - 10, 24);
    ctx.lineTo(SIZE / 2, 19);
    ctx.lineTo(10, 24);
    ctx.closePath();
    ctx.fillStyle = dark ? "#8a95a2" : "#8a919c";
    ctx.fill();
    return ctx.getImageData(0, 0, SIZE, SIZE);
  }

  if (spec.kind === "capital" || spec.kind === "townspot") {
    const r = spec.kind === "capital" ? 6 : 4;
    ctx.beginPath();
    ctx.arc(SIZE / 2, SIZE / 2, r, 0, Math.PI * 2);
    ctx.fillStyle = ink;
    ctx.fill();
    if (spec.kind === "capital") {
      ctx.beginPath();
      ctx.arc(SIZE / 2, SIZE / 2, r + 3, 0, Math.PI * 2);
      ctx.strokeStyle = ink;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
    return ctx.getImageData(0, 0, SIZE, SIZE);
  }

  // Generic POI dot.
  ctx.beginPath();
  ctx.arc(SIZE / 2, SIZE / 2, 4.5, 0, Math.PI * 2);
  ctx.fillStyle = dark ? "#7b8794" : "#6b7480";
  ctx.fill();
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = paper;
  ctx.stroke();
  return ctx.getImageData(0, 0, SIZE, SIZE);
}

function specFor(id: string): IconSpec | null {
  if (!id) return null;
  if (id === "arrow") return { kind: "arrow" };
  if (id === "capital") return { kind: "capital" };
  if (id === "townspot") return { kind: "townspot" };
  if (/^generic_shield-\d+char$/.test(id)) return { kind: "shield" };
  if (/^(US:I|NL:S-road)-\d+char$/.test(id)) return { kind: "shield" };
  if (id === "train_station") return { kind: "dot" };
  // Every other sprite id in the Protomaps style is a POI kind.
  return { kind: "dot" };
}

function roundRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number,
): void {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}
