/**
 * Speed-over-time chart with the posted limit as a reference line.
 *
 * Form: change-over-time -> 2px line, one series (observed speed) plus a
 * dashed reference line in the secondary text colour (never a series hue).
 * Hover/focus shows a crosshair + tooltip; a table view exposes every value.
 * Canvas 2D keeps the bundle light for the HA add-on image.
 */
import type { TripPoint } from "./api";
import { speedValue, speedUnitLabel, getUnits, pointMph } from "./units";
import { STATUS, type Theme } from "./style";

export interface ChartSample {
  t: number;
  speed: number | null;
  limit: number | null;
}

export interface SpeedChartOptions {
  points: TripPoint[];
  theme: Theme;
  /** Show the table-view twin under the chart. */
  showTable?: boolean;
}

export class SpeedChart {
  private root: HTMLElement;
  private canvas: HTMLCanvasElement;
  private tooltip: HTMLElement;
  private table: HTMLElement;
  private samples: ChartSample[] = [];
  private theme: Theme;
  private hoverIndex: number | null = null;
  private width = 0;
  private height = 0;
  private dpr = 1;
  private showTable: boolean;
  private resizeObserver?: ResizeObserver;

  constructor(options: SpeedChartOptions) {
    this.theme = options.theme;
    this.showTable = options.showTable ?? false;
    this.samples = buildSamples(options.points);

    this.root = document.createElement("div");
    this.root.className = "chart";
    this.canvas = document.createElement("canvas");
    this.canvas.className = "chart-canvas";
    this.canvas.tabIndex = 0;
    this.canvas.setAttribute("role", "img");
    this.canvas.setAttribute(
      "aria-label",
      `Speed in ${speedUnitLabel()} over time with the posted limit. ${this.samples.length} samples. Use the Table view for exact values.`,
    );
    this.tooltip = document.createElement("div");
    this.tooltip.className = "chart-tooltip";
    this.tooltip.hidden = true;
    this.root.append(this.canvas, this.tooltip);

    this.table = document.createElement("div");
    this.table.className = "chart-table";
    this.table.hidden = !this.showTable;
    this.root.append(this.table);

    this.attach();
  }

  mount(parent: HTMLElement): void {
    parent.append(this.root);
    this.resize();
    if (typeof ResizeObserver !== "undefined") {
      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(this.root);
    }
    window.addEventListener("resize", this.onWindowResize);
    this.renderTable();
  }

  /** Re-measure and redraw (call after the sheet is attached to the DOM). */
  refresh(): void {
    this.resize();
  }

  destroy(): void {
    this.resizeObserver?.disconnect();
    window.removeEventListener("resize", this.onWindowResize);
    this.root.remove();
  }

  setTheme(theme: Theme): void {
    this.theme = theme;
    this.draw();
    if (this.showTable) this.renderTable();
  }

  toggleTable(force?: boolean): boolean {
    this.showTable = force ?? !this.showTable;
    this.table.hidden = !this.showTable;
    if (this.showTable) this.renderTable();
    return this.showTable;
  }

  get hasData(): boolean {
    return this.samples.filter((sample) => sample.speed !== null).length > 1;
  }

  private onWindowResize = (): void => this.resize();

  private attach(): void {
    const move = (event: PointerEvent) => {
      const rect = this.canvas.getBoundingClientRect();
      this.updateHover(event.clientX - rect.left, event.clientY - rect.top);
    };
    this.canvas.addEventListener("pointermove", move);
    this.canvas.addEventListener("pointerdown", move);
    this.canvas.addEventListener("pointerleave", () => this.clearHover());
    this.canvas.addEventListener("blur", () => this.clearHover());
    this.canvas.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const dir = event.key === "ArrowRight" ? 1 : -1;
        const next = this.hoverIndex === null ? 0 : clamp(this.hoverIndex + dir, 0, this.samples.length - 1);
        this.hoverIndex = next;
        this.draw();
        this.showTooltipAt(next);
      } else if (event.key === "Escape") {
        this.clearHover();
      }
    });
  }

  private resize(): void {
    const rect = this.canvas.getBoundingClientRect();
    const width = rect.width > 0 ? rect.width : this.root.clientWidth - 8;
    if (width <= 0) return;
    this.dpr = Math.min(window.devicePixelRatio || 1, 3);
    this.width = width;
    this.height = Math.max(150, Math.min(220, width * 0.5));
    this.canvas.width = Math.round(this.width * this.dpr);
    this.canvas.height = Math.round(this.height * this.dpr);
    this.canvas.style.height = `${this.height}px`;
    this.draw();
  }

  private updateHover(x: number, _y: number): void {
    if (this.samples.length < 2) return;
    const pad = padding();
    const plotW = this.width - pad.left - pad.right;
    if (plotW <= 0) return;
    const t = (x - pad.left) / plotW;
    const idx = clamp(Math.round(t * (this.samples.length - 1)), 0, this.samples.length - 1);
    this.hoverIndex = idx;
    this.draw();
    this.showTooltipAt(idx);
  }

  private clearHover(): void {
    this.hoverIndex = null;
    this.tooltip.hidden = true;
    this.draw();
  }

  private showTooltipAt(index: number): void {
    const sample = this.samples[index];
    if (!sample) return;
    const pad = padding();
    const plotW = this.width - pad.left - pad.right;
    const x = pad.left + (index / Math.max(1, this.samples.length - 1)) * plotW;
    const unit = speedUnitLabel();
    const speed = sample.speed === null ? "—" : `${Math.round(sample.speed)} ${unit}`;
    const limit = sample.limit === null ? "Limit unknown" : `Limit ${Math.round(sample.limit)} ${unit}`;
    this.tooltip.innerHTML = "";
    const time = document.createElement("strong");
    time.textContent = new Date(sample.t * 1000).toLocaleTimeString("en-GB", {
      hour: "2-digit",
      minute: "2-digit",
      timeZone: "Europe/London",
    });
    const a = document.createElement("span");
    a.textContent = speed;
    const b = document.createElement("span");
    b.className = "muted";
    b.textContent = limit;
    this.tooltip.append(time, a, b);
    this.tooltip.hidden = false;
    const tipW = this.tooltip.offsetWidth || 120;
    const left = clamp(x - tipW / 2, 4, this.width - tipW - 4);
    this.tooltip.style.transform = `translate(${left}px, 4px)`;
  }

  private draw(): void {
    const ctx = this.canvas.getContext("2d");
    if (!ctx || this.width <= 0) return;
    const dark = this.theme === "dark";
    const surface = dark ? "#191919" : "#ffffff";
    const textPrimary = dark ? "#efefef" : "#191919";
    const textSecondary = dark ? "#9c9c9c" : "#666666";
    const grid = dark ? "#2c2c2c" : "#ededed";
    const series = dark ? "#338ced" : "#257de0";
    const area = dark ? "rgba(51,140,237,0.10)" : "rgba(37,125,224,0.10)";

    ctx.save();
    ctx.scale(this.dpr, this.dpr);
    ctx.clearRect(0, 0, this.width, this.height);
    ctx.fillStyle = surface;
    ctx.fillRect(0, 0, this.width, this.height);

    const pad = padding();
    const plotW = this.width - pad.left - pad.right;
    const plotH = this.height - pad.top - pad.bottom;
    if (plotW <= 8 || plotH <= 8) {
      ctx.restore();
      return;
    }

    const speeds = this.samples.map((s) => s.speed).filter((v): v is number => v !== null);
    const limits = this.samples.map((s) => s.limit).filter((v): v is number => v !== null);
    const maxSpeed = Math.max(10, ...speeds, ...limits);
    const yMax = niceCeil(maxSpeed * 1.1);
    const unit = speedUnitLabel();

    const xOf = (i: number) => pad.left + (i / Math.max(1, this.samples.length - 1)) * plotW;
    const yOf = (v: number) => pad.top + plotH - (v / yMax) * plotH;

    // Recessive gridlines + y ticks.
    ctx.font = "11px system-ui, -apple-system, 'Segoe UI', sans-serif";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    const ticks = niceTicks(yMax, 4);
    for (const tick of ticks) {
      const y = Math.round(yOf(tick)) + 0.5;
      ctx.strokeStyle = grid;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(this.width - pad.right, y);
      ctx.stroke();
      ctx.fillStyle = textSecondary;
      ctx.fillText(String(Math.round(tick)), pad.left - 8, y);
    }

    // x-axis time labels (start, mid, end).
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const labelIdx = [0, Math.floor((this.samples.length - 1) / 2), this.samples.length - 1];
    for (const i of labelIdx) {
      const sample = this.samples[i];
      if (!sample) continue;
      const label = new Date(sample.t * 1000).toLocaleTimeString("en-GB", {
        hour: "2-digit",
        minute: "2-digit",
        timeZone: "Europe/London",
      });
      const x = clamp(xOf(i), pad.left + 16, this.width - pad.right - 16);
      ctx.fillStyle = textSecondary;
      ctx.fillText(label, x, pad.top + plotH + 8);
    }

    // Limit reference line: 1.5px dashed, secondary colour, ends in its label.
    let lastLimit: number | null = null;
    let limitStart = -1;
    for (let i = 0; i < this.samples.length; i++) {
      const limit = this.samples[i].limit;
      if (limit !== null && limit !== lastLimit) {
        // Change of posted limit: break the reference run.
        if (lastLimit !== null && limitStart >= 0) {
          this.drawLimitRun(ctx, xOf, yOf, limitStart, i - 1, lastLimit, textSecondary);
        }
        lastLimit = limit;
        limitStart = i;
      } else if (limit === null && lastLimit !== null) {
        this.drawLimitRun(ctx, xOf, yOf, limitStart, i - 1, lastLimit, textSecondary);
        lastLimit = null;
        limitStart = -1;
      }
    }
    if (lastLimit !== null && limitStart >= 0) {
      this.drawLimitRun(ctx, xOf, yOf, limitStart, this.samples.length - 1, lastLimit, textSecondary);
    }

    // Observed speed: contiguous runs (gaps where a fix had no speed).
    const runs: Array<Array<{ x: number; y: number }>> = [];
    let run: Array<{ x: number; y: number }> = [];
    for (let i = 0; i < this.samples.length; i++) {
      const speed = this.samples[i].speed;
      if (speed === null) {
        if (run.length > 0) runs.push(run);
        run = [];
        continue;
      }
      run.push({ x: xOf(i), y: yOf(speed) });
    }
    if (run.length > 0) runs.push(run);

    // 10% area wash under the line.
    for (const r of runs) {
      if (r.length < 2) continue;
      ctx.beginPath();
      ctx.moveTo(r[0].x, pad.top + plotH);
      for (const point of r) ctx.lineTo(point.x, point.y);
      ctx.lineTo(r[r.length - 1].x, pad.top + plotH);
      ctx.closePath();
      ctx.fillStyle = area;
      ctx.fill();
    }

    // 2px line, round joins.
    ctx.strokeStyle = series;
    ctx.lineWidth = 2;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    for (const r of runs) {
      if (r.length < 2) continue;
      ctx.beginPath();
      ctx.moveTo(r[0].x, r[0].y);
      for (const point of r) ctx.lineTo(point.x, point.y);
      ctx.stroke();
    }

    // Crosshair on hover/focus.
    if (this.hoverIndex !== null && this.samples[this.hoverIndex]) {
      const x = xOf(this.hoverIndex);
      ctx.strokeStyle = textSecondary;
      ctx.globalAlpha = 0.5;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, pad.top);
      ctx.lineTo(x, pad.top + plotH);
      ctx.stroke();
      ctx.globalAlpha = 1;
      const speed = this.samples[this.hoverIndex].speed;
      if (speed !== null) {
        ctx.fillStyle = series;
        ctx.strokeStyle = surface;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(x, yOf(speed), 4.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
    }

    // Two-series key (observed speed + posted limit reference) at the top
    // right, with a line sample beside each name.
    ctx.font = "600 11px system-ui, -apple-system, 'Segoe UI', sans-serif";
    const keyY = 7;
    const keyRight = this.width - pad.right;
    const limitText = `Limit (${unit})`;
    const speedText = `Speed (${unit})`;
    const limitW = ctx.measureText(limitText).width;
    const speedW = ctx.measureText(speedText).width;
    // If the two keys cannot fit on one line, keep only the measured series.
    const keyWidth = limitW + speedW + 48;
    let cursor = keyRight;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    if (keyWidth > this.width - pad.left - pad.right) {
      ctx.fillStyle = textPrimary;
      ctx.fillText(speedText, keyRight, keyY + 4);
      ctx.restore();
      return;
    }
    // Limit key (dashed neutral).
    ctx.fillStyle = textSecondary;
    ctx.fillText(limitText, cursor, keyY + 4);
    cursor -= limitW + 6;
    ctx.strokeStyle = textSecondary;
    ctx.lineWidth = 1.5;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    ctx.moveTo(cursor - 14, keyY + 4);
    ctx.lineTo(cursor, keyY + 4);
    ctx.stroke();
    ctx.setLineDash([]);
    cursor -= 24;
    // Speed key (solid accent).
    ctx.fillStyle = textPrimary;
    ctx.fillText(speedText, cursor, keyY + 4);
    cursor -= speedW + 6;
    ctx.strokeStyle = series;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(cursor - 14, keyY + 4);
    ctx.lineTo(cursor, keyY + 4);
    ctx.stroke();

    ctx.restore();
  }

  private drawLimitRun(
    ctx: CanvasRenderingContext2D,
    xOf: (i: number) => number,
    yOf: (v: number) => number,
    from: number,
    to: number,
    limit: number,
    color: string,
  ): void {
    const x0 = xOf(from);
    const x1 = xOf(to);
    if (x1 - x0 < 4) return;
    const y = Math.round(yOf(limit)) + 0.5;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    ctx.moveTo(x0, y);
    ctx.lineTo(x1, y);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.restore();

    // Name and number at the end of the reference run.
    const label = `Limit ${Math.round(limit)}`;
    ctx.font = "11px system-ui, -apple-system, 'Segoe UI', sans-serif";
    const width = ctx.measureText(label).width;
    if (x1 - x0 > width + 14) {
      ctx.fillStyle = color;
      ctx.textAlign = "right";
      ctx.textBaseline = "bottom";
      ctx.fillText(label, x1 - 2, y - 3);
    }
  }

  private renderTable(): void {
    if (!this.showTable) return;
    const unit = speedUnitLabel();
    const rows = this.samples
      .filter((_, i) => i % Math.max(1, Math.floor(this.samples.length / 40)) === 0)
      .slice(0, 60);
    const table = document.createElement("table");
    const head = document.createElement("thead");
    const hr = document.createElement("tr");
    for (const label of ["Time", `Speed (${unit})`, `Limit (${unit})`, "Status"]) {
      const th = document.createElement("th");
      th.textContent = label;
      hr.append(th);
    }
    head.append(hr);
    const body = document.createElement("tbody");
    for (const sample of rows) {
      const tr = document.createElement("tr");
      const time = document.createElement("td");
      time.textContent = new Date(sample.t * 1000).toLocaleTimeString("en-GB", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        timeZone: "Europe/London",
      });
      const speed = document.createElement("td");
      speed.textContent = sample.speed === null ? "—" : String(Math.round(sample.speed));
      const limit = document.createElement("td");
      limit.textContent = sample.limit === null ? "—" : String(Math.round(sample.limit));
      const status = document.createElement("td");
      const state =
        sample.speed === null || sample.limit === null
          ? "Unknown"
          : sample.speed <= sample.limit * 1.1 + 2
            ? "Within limit"
            : sample.speed <= sample.limit * 1.25 + 5
              ? "Slight excess"
              : "Speeding";
      // Status is carried by an icon + label, never colour alone.
      const stateDot = document.createElement("span");
      stateDot.setAttribute("aria-hidden", "true");
      stateDot.style.display = "inline-block";
      stateDot.style.width = "7px";
      stateDot.style.height = "7px";
      stateDot.style.borderRadius = "50%";
      stateDot.style.marginRight = "5px";
      stateDot.style.background =
        state === "Speeding"
          ? STATUS.critical
          : state === "Slight excess"
            ? STATUS.warning
            : state === "Within limit"
              ? STATUS.good
              : "var(--text-3)";
      status.append(stateDot, document.createTextNode(state));
      tr.append(time, speed, limit, status);
      body.append(tr);
    }
    table.append(head, body);
    this.table.innerHTML = "";
    this.table.append(table);
  }
}

function buildSamples(points: TripPoint[]): ChartSample[] {
  const samples: ChartSample[] = [];
  for (const point of points) {
    if (!point.ts_utc) continue;
    if (point.is_valid === false || point.is_valid === 0) continue;
    const mph = pointMph(point);
    samples.push({
      t: point.ts_utc,
      speed: speedValue(mph),
      limit: speedValue(point.speed_limit_mph),
    });
  }
  samples.sort((a, b) => a.t - b.t);
  return samples;
}

function padding() {
  return { top: 28, right: 14, bottom: 26, left: 38 };
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function niceCeil(value: number): number {
  const steps = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 120, 140, 160, 180, 200];
  for (const step of steps) if (value <= step) return step;
  return Math.ceil(value / 50) * 50;
}

function niceTicks(max: number, count: number): number[] {
  const rough = max / count;
  const magnitude = 10 ** Math.floor(Math.log10(Math.max(1, rough)));
  const residual = rough / magnitude;
  const niceStep =
    (residual <= 1 ? 1 : residual <= 2 ? 2 : residual <= 2.5 ? 2.5 : residual <= 5 ? 5 : 10) *
    magnitude;
  const ticks: number[] = [];
  for (let v = 0; v <= max + 0.001; v += niceStep) ticks.push(Math.round(v * 10) / 10);
  return ticks;
}

export function chartUnitsNote(): string {
  return getUnits() === "metric" ? "All speeds in km/h" : "All speeds in mph";
}
