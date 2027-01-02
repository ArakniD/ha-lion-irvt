/* BTS battery tester cards for Home Assistant.
 *
 *   custom:bts-slot-card     one slot: live chart | Stop Start Auto Charge Discharge Scan
 *   custom:bts-history-card  pick a cell (dropdown or scan) and chart its last discharge
 *   custom:bts-cells-card    every tested cell, sortable; tick some to print labels or build packs
 *   custom:bts-packs-card    the packs built, where their cells go, and printed pick lists
 *
 * Served and loaded by the lion_lvrt integration; no dashboard resource is needed.
 * Data comes from its /api/lion_lvrt/* endpoints. Charts are uPlot, barcode/QR
 * decoding is ZXing, both bundled in vendor/ beside this file.
 *
 * The chart overlays five measures on one plot area, each with its own y axis:
 * Voltage, Current, mAh, mWh, Temperature. Behind them: the time axis runs from
 * the start of the cycle to the expected end (capacity / current), and the
 * min-max envelope plus median of every logged cycle of the same cell type at the
 * same current is drawn for Voltage, mAh and Temperature, so a live cell can be compared with
 * the population as it runs.
 */

const BTS_VERSION = "1.7.1";
const VENDOR = new URL("vendor/", import.meta.url).href;

/* ---------------------------------------------------------------- loading */

const _loaded = {};
function loadScript(src) {
  if (!_loaded[src]) {
    _loaded[src] = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.onload = resolve;
      s.onerror = () => reject(new Error("could not load " + src));
      document.head.appendChild(s);
    });
  }
  return _loaded[src];
}
const loadUPlot = () => loadScript(VENDOR + "uPlot.iife.min.js?v=1.6.32").then(() => window.uPlot);
const loadZXing = () => loadScript(VENDOR + "zxing.min.js?v=0.21.3").then(() => window.ZXing);

/* ZXing-C++ compiled to WebAssembly (zxing-wasm 3.1.5, MIT). Much better than
 * the JS port at curved, small and partly-glared labels. The .wasm is served
 * from vendor/, never a CDN. Resolves to null if the browser cannot
 * run it, so the JS decoder carries on alone. */
let _wasm = null;
function loadZXingWasm() {
  if (!_wasm) {
    _wasm = loadScript(VENDOR + "zxing-wasm-reader.js?v=3.1.5")
      .then(() =>
        window.ZXingWASM.prepareZXingModule({
          overrides: {
            locateFile: (path, prefix) =>
              path.endsWith(".wasm") ? VENDOR + "zxing_reader.wasm?v=3.1.5" : prefix + path,
          },
          fireImmediately: true,
        })
      )
      .then(() => window.ZXingWASM)
      .catch((e) => {
        console.warn("BTS: WebAssembly barcode reader unavailable, using JS only", e);
        return null;
      });
  }
  return _wasm;
}

let _uplotCss = null;
async function uplotCss() {
  if (_uplotCss === null) {
    try {
      _uplotCss = await (await fetch(VENDOR + "uPlot.min.css?v=1.6.32")).text();
    } catch (e) {
      _uplotCss = "";
    }
  }
  return _uplotCss;
}

/* ---------------------------------------------------------------- series */

/* Categorical colours, fixed order, validated for colour-blind separation in
 * light and dark (worst adjacent CVD dE 9.1 light / 8.4 dark). Identity is never
 * colour alone: every series has a labelled legend chip and its own named axis. */
const SERIES = [
  { key: "v", idx: 1, label: "Voltage", unit: "V", dec: 3, light: "#2a78d6", dark: "#3987e5" },
  { key: "i", idx: 2, label: "Current", unit: "A", dec: 2, light: "#eb6834", dark: "#d95926" },
  { key: "mah", idx: 3, label: "Charge", unit: "mAh", dec: 0, light: "#1baf7a", dark: "#199e70" },
  { key: "mwh", idx: 4, label: "Energy", unit: "mWh", dec: 0, light: "#eda100", dark: "#c98500" },
  { key: "temp", idx: 5, label: "Temp", unit: "°C", dec: 1, light: "#e87ba4", dark: "#d55181" },
];
/* Measures the population band is drawn for (row index in /samples). */
const BANDED = { v: 1, mah: 3, temp: 5 };

function isDark(el) {
  const hass = el._hass;
  if (hass && hass.themes && typeof hass.themes.darkMode === "boolean") return hass.themes.darkMode;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function hexA(hex, a) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}

function fmtDur(s) {
  if (s == null || !isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}` : `${m}:${String(r).padStart(2, "0")}`;
}

function fmtNum(v, dec) {
  return v == null || !isFinite(v) ? "–" : Number(v).toFixed(dec);
}

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

function fmtDate(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleString(undefined, { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

function fmtDay(ts) {
  return new Date(ts * 1000).toLocaleDateString(undefined, { day: "2-digit", month: "short", year: "numeric" });
}

/* Expected cycle length: capacity / current, with the population's median as
 * a better guess once there is one. */
function expectedEnd(run, pop) {
  if (pop && pop.n) return pop.duration_med;
  if (run && run.capacity_mah && run.current_a) {
    const h = run.capacity_mah / 1000 / run.current_a;
    // A charge tapers at the end; allow for it.
    return h * 3600 * (run.direction === "charge" ? 1.15 : 1.0);
  }
  return null;
}

/* Why there is no comparison band. Only cells of one type are compared. */
function noPopulation(run) {
  if (run && !run.cell_type) return "cell type not known, scan the cell to compare it";
  return `no other ${run ? esc(run.cell_type) + " " : ""}cycles at this current yet`;
}

/* ---------------------------------------------------------------- chart */

/** One uPlot instance plus its legend and table fallback, inside a host div. */
class BtsChart {
  constructor(host, owner) {
    this.host = host;
    this.owner = owner;
    this.plot = null;
    this.samples = [];
    this.pop = null;
    this.run = null;
    this.hidden = {};
    this._ro = new ResizeObserver(() => this._resize());
    this._ro.observe(host);
  }

  destroy() {
    this._ro.disconnect();
    if (this.plot) this.plot.destroy();
    this.plot = null;
  }

  set(run, samples, pop) {
    const runChanged = !this.run || !run || this.run.id !== run.id;
    this.run = run;
    this.samples = samples || [];
    if (pop !== undefined) this.pop = pop;
    if (runChanged || !this.plot) this._safe(this._build());
    else this._update();
  }

  _safe(promise) {
    Promise.resolve(promise).catch((e) => {
      console.error("BTS chart failed", e);
      this.owner._toast && this.owner._toast(`Chart failed to load: ${e.message || e}`, true);
    });
  }

  append(rows) {
    if (!rows || !rows.length) return;
    this.samples = this.samples.concat(rows);
    this._update();
  }

  _colors() {
    const dark = isDark(this.owner);
    return {
      dark,
      ink: dark ? "#c3c2b7" : "#52514e",
      grid: dark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.07)",
      series: SERIES.map((s) => (dark ? s.dark : s.light)),
    };
  }

  /* Columns for uPlot: x, 5 live series, then per banded measure lo/med/hi. */
  _data() {
    const pop = this.pop && this.pop.n ? this.pop : null;
    const rows = this.samples;
    const xLive = rows.map((r) => r[0]);
    const grid = pop ? pop.t : [];
    // Merge both x grids so the band and the live line share one x array.
    const xs = Array.from(new Set(xLive.concat(grid))).sort((a, b) => a - b);
    const liveAt = new Map(rows.map((r) => [r[0], r]));
    const popAt = new Map(grid.map((t, k) => [t, k]));
    const cols = [xs];
    for (const s of SERIES) {
      cols.push(xs.map((x) => { const r = liveAt.get(x); return r ? r[s.idx] : null; }));
    }
    for (const key of Object.keys(BANDED)) {
      for (const part of ["lo", "med", "hi"]) {
        cols.push(xs.map((x) => {
          const k = popAt.get(x);
          return pop && k !== undefined ? pop[key][part][k] : null;
        }));
      }
    }
    return cols;
  }

  _xMax() {
    const last = this.samples.length ? this.samples[this.samples.length - 1][0] : 0;
    const exp = expectedEnd(this.run, this.pop) || 0;
    const popMax = this.pop && this.pop.n ? this.pop.duration_max : 0;
    return Math.max(60, last * 1.02, exp * 1.05, popMax);
  }

  async _build() {
    const uPlot = await loadUPlot();
    if (this.plot) { this.plot.destroy(); this.plot = null; }
    const c = this._colors();
    const width = Math.max(240, this.host.clientWidth);
    const height = this.host.clientHeight || 260;
    const that = this;

    const axisFor = (s, k, side) => ({
      scale: s.key,
      side,
      stroke: c.series[k],
      grid: { show: k === 0, stroke: c.grid, width: 1 },
      ticks: { show: false },
      size: 40,
      gap: 2,
      font: "11px sans-serif",
      values: (u, vals) => vals.map((v) => (v == null ? "" : Number(v).toFixed(s.dec > 1 ? 2 : s.dec))),
      show: !this.hidden[s.key],
    });

    const series = [{ label: "Time", value: (u, v) => fmtDur(v) }];
    SERIES.forEach((s, k) => {
      series.push({
        label: s.label,
        scale: s.key,
        stroke: c.series[k],
        width: 2,
        spanGaps: true,
        points: { show: false },
        show: !this.hidden[s.key],
        value: (u, v) => (v == null ? "–" : `${fmtNum(v, s.dec)} ${s.unit}`),
      });
    });
    const bands = [];
    Object.keys(BANDED).forEach((key) => {
      const k = SERIES.findIndex((s) => s.key === key);
      const base = series.length;
      for (const part of ["lo", "med", "hi"]) {
        series.push({
          label: `${SERIES[k].label} ${part}`,
          scale: key,
          stroke: part === "med" ? hexA(c.series[k], 0.55) : hexA(c.series[k], 0.25),
          width: part === "med" ? 1 : 0.5,
          dash: part === "med" ? [4, 4] : undefined,
          spanGaps: true,
          points: { show: false },
          show: !this.hidden[key],
          value: (u, v) => (v == null ? "" : fmtNum(v, SERIES[k].dec)),
        });
      }
      // Fill between hi (base+2) and lo (base).
      bands.push({ series: [base + 2, base], fill: hexA(c.series[k], c.dark ? 0.16 : 0.12) });
    });

    const scales = { x: { time: false, range: () => [0, that._xMax()] } };
    for (const s of SERIES) scales[s.key] = { auto: true };
    // Voltage reads better on a fixed cell window.
    scales.v = { range: (u, lo, hi) => [Math.min(2.5, lo ?? 2.5), Math.max(4.3, hi ?? 4.3)] };
    scales.mah = { range: (u, lo, hi) => [0, Math.max(100, (hi ?? 0) * 1.05)] };
    scales.mwh = { range: (u, lo, hi) => [0, Math.max(300, (hi ?? 0) * 1.05)] };
    scales.i = { range: (u, lo, hi) => [Math.min(0, lo ?? 0), Math.max(1, (hi ?? 0) * 1.1)] };
    scales.temp = { range: (u, lo, hi) => [Math.min(15, lo ?? 15), Math.max(45, (hi ?? 0) + 2)] };

    const axes = [
      {
        stroke: c.ink,
        grid: { stroke: c.grid, width: 1 },
        ticks: { show: false },
        font: "11px sans-serif",
        size: 28,
        values: (u, vals) => vals.map((v) => fmtDur(v)),
      },
      axisFor(SERIES[0], 0, 3),
      axisFor(SERIES[1], 1, 3),
      axisFor(SERIES[2], 2, 1),
      axisFor(SERIES[3], 3, 1),
      axisFor(SERIES[4], 4, 1),
    ];

    const opts = {
      width,
      height,
      series,
      bands,
      scales,
      axes,
      legend: { show: false },
      cursor: { drag: { x: false, y: false }, points: { size: 8 } },
      padding: [8, 4, 0, 4],
      hooks: {
        drawClear: [(u) => that._drawBackdrop(u)],
        setCursor: [(u) => that._tooltip(u)],
      },
    };
    this.plot = new uPlot(opts, this._data(), this.host);
    this.plot.root.addEventListener("mouseleave", () => this.owner._hideTip && this.owner._hideTip());
  }

  _update() {
    if (!this.plot) return this._safe(this._build());
    this.plot.setData(this._data(), true);
  }

  _resize() {
    if (!this.plot) return;
    const w = Math.max(240, this.host.clientWidth);
    const h = this.host.clientHeight || 260;
    if (w !== this.plot.width || h !== this.plot.height) this.plot.setSize({ width: w, height: h });
  }

  toggle(key) {
    this.hidden[key] = !this.hidden[key];
    if (!this.plot) return;
    const show = !this.hidden[key];
    this.plot.series.forEach((s, i) => {
      if (i && s.scale === key) this.plot.setSeries(i, { show });
    });
    const ax = this.plot.axes.findIndex((a) => a.scale === key);
    if (ax > 0) { this.plot.axes[ax].show = show; this.plot.redraw(false, true); }
  }

  /* Background: shade the window from now to the expected end, and mark the
   * expected end (and the population's earliest/latest finish). */
  _drawBackdrop(u) {
    const ctx = u.ctx;
    const { left, top, width, height } = u.bbox;
    const c = this._colors();
    const exp = expectedEnd(this.run, this.pop);
    const last = this.samples.length ? this.samples[this.samples.length - 1][0] : 0;
    ctx.save();
    if (this.pop && this.pop.n) {
      const x0 = u.valToPos(this.pop.duration_min, "x", true);
      const x1 = u.valToPos(this.pop.duration_max, "x", true);
      ctx.fillStyle = c.dark ? "rgba(255,255,255,0.05)" : "rgba(3,128,124,0.07)";
      ctx.fillRect(x0, top, Math.max(1, x1 - x0), height);
    }
    if (exp) {
      const x = u.valToPos(exp, "x", true);
      ctx.strokeStyle = c.dark ? "rgba(255,255,255,0.45)" : "rgba(3,81,77,0.6)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1 * devicePixelRatio;
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, top + height);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = c.ink;
      ctx.font = `${10 * devicePixelRatio}px sans-serif`;
      ctx.textAlign = x > left + width * 0.8 ? "right" : "left";
      const pad = 4 * devicePixelRatio * (ctx.textAlign === "right" ? -1 : 1);
      ctx.fillText(`expected end ${fmtDur(exp)}`, x + pad, top + 12 * devicePixelRatio);
    }
    if (this.run && this.run.live && last) {
      const x = u.valToPos(last, "x", true);
      ctx.fillStyle = c.dark ? "rgba(255,255,255,0.03)" : "rgba(0,0,0,0.025)";
      ctx.fillRect(x, top, left + width - x, height);
    }
    ctx.restore();
  }

  _tooltip(u) {
    const idx = u.cursor.idx;
    if (idx == null) return this.owner._hideTip && this.owner._hideTip();
    const x = u.data[0][idx];
    const lines = [`<b>${fmtDur(x)}</b>`];
    SERIES.forEach((s, k) => {
      if (this.hidden[s.key]) return;
      // Nearest live sample at or before the cursor.
      let v = null;
      for (let j = idx; j >= 0 && v == null; j--) v = u.data[k + 1][j];
      lines.push(`<span class="sw" style="background:${u.series[k + 1].stroke()}"></span>${s.label} ${fmtNum(v, s.dec)} ${s.unit}`);
    });
    if (this.pop && this.pop.n) {
      const k = this.pop.t.findIndex((t) => t >= x);
      if (k >= 0 && this.pop.v.med[k] != null) {
        lines.push(`<span class="muted">${esc(this.pop.cell_type)} cells (${this.pop.n}) median ${fmtNum(this.pop.v.med[k], 3)} V · ${fmtNum(this.pop.mah.med[k], 0)} mAh</span>`);
      }
    }
    const left = u.cursor.left + u.over.offsetLeft, top = u.cursor.top + u.over.offsetTop;
    this.owner._showTip && this.owner._showTip(lines.join("<br>"), left, top, this.host.clientWidth);
  }
}

/* ---------------------------------------------------------------- scanner */

/** Scan a cell label. Resolves with the decoded text, or null.
 *
 * In the Home Assistant companion app this uses the app's own native scanner
 * (Google ML Kit on Android, Apple Vision on iOS) - the same class of decoder
 * as the phone's built-in QR reader, and far better at a label wrapped round
 * a cell than anything that runs in a web page. Everywhere else, and if the
 * app does not offer it, the in-page camera scanner below is used.
 *
 * With `next`, the in-page scanner also offers that number, for a new cell.
 * Choosing it resolves with NEXT_CODE rather than the number: the server gives
 * the number out, so that two slots never get the same one.
 */
const NEXT_CODE = Symbol("next code");

async function scanCode(root, hass, next = "") {
  const ext = hass && hass.auth && hass.auth.external;
  if (ext && ext.config && ext.config.hasBarCodeScanner && typeof ext.addCommandHandler === "function") {
    const r = await nativeScan(ext);
    if (r.ok) return r.text;
    if (r.reason === "canceled") return null;
    // "alternative_options" (the user asked for another way) or an error:
    // fall through to the in-page scanner, which also has the text box.
  }
  return browserScan(root, next);
}

/* The companion app's native scanner, over the same external-bus messages
 * HA's own QR dialog uses (bar_code/scan -> bar_code/scan_result | aborted). */
function nativeScan(ext) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (r) => {
      if (done) return;
      done = true;
      resolve(r);
    };
    // HA dispatches app commands to every handler until one returns true.
    // Only claim our own scan messages, and only while this scan is open.
    ext.addCommandHandler((msg) => {
      if (done || !msg) return false;
      if (msg.command === "bar_code/scan_result") {
        const text = msg.payload && msg.payload.rawValue;
        if (navigator.vibrate) navigator.vibrate(60);
        ext.fireMessage({ type: "bar_code/close" });
        finish({ ok: true, text, format: msg.payload && msg.payload.format });
        ext.fireMessage({ id: msg.id, type: "result", success: true, result: null });
        return true;
      }
      if (msg.command === "bar_code/aborted") {
        finish({ ok: false, reason: (msg.payload && msg.payload.reason) || "canceled" });
        ext.fireMessage({ id: msg.id, type: "result", success: true, result: null });
        return true;
      }
      return false;
    });
    try {
      ext.fireMessage({
        type: "bar_code/scan",
        payload: {
          title: "Scan cell label",
          description: "Point the camera at the QR code on the cell",
          alternative_option_label: "Type it in",
        },
      });
    } catch (e) {
      finish({ ok: false, reason: "error" });
    }
  });
}

/* ---------------------------------------------- cylinder unwrap (wrapped labels)
 *
 * A label wrapped a third or more of the way round a cell is squeezed towards
 * the cell's edges, and when the cell is turned slightly (the label not facing
 * the camera square-on) one side is crushed so hard the decoder cannot find
 * its finder pattern. Measured on simulated 18650 cells: a 3/8 wrap turned
 * 0.2 rad read 0/8 frames before, 8/8 after unwrapping about the cell's axis.
 *
 * The cell's two long sides are found in the rows above and below the label
 * (the label's own black/white edges are far stronger than the cell outline,
 * so its rows are skipped). That gives the axis, the radius and the tilt.
 * The frame is straightened, then each output column is sampled from screen
 * x = axis + R*sin(angle): equal steps of angle, so the label comes out flat.
 */
function cellLuma(ctx, W, H) {
  const d = ctx.getImageData(0, 0, W, H).data;
  const L = new Uint8Array(W * H);
  for (let i = 0, k = 0; i < L.length; i++, k += 4) L[i] = (d[k] * 77 + d[k + 1] * 151 + d[k + 2] * 28) >> 8;
  return L;
}

/* The two strongest left/right luminance steps across a band of rows that are a
 * plausible cell width apart and straddle the middle of the frame. */
function cellEdgePair(L, W, rows) {
  const g = new Float32Array(W);
  for (const y of rows) {
    const o = y * W;
    for (let x = 1; x < W; x++) g[x] += Math.abs(L[o + x] - L[o + x - 1]);
  }
  const s = new Float32Array(W);
  for (let x = 3; x < W - 3; x++) s[x] = g[x - 3] + g[x - 2] + g[x - 1] + g[x] + g[x + 1] + g[x + 2] + g[x + 3];
  const peaks = [];
  for (let x = 4; x < W - 4; x++) if (s[x] >= s[x - 1] && s[x] > s[x + 1]) peaks.push([s[x], x]);
  peaks.sort((a, b) => b[0] - a[0]);
  const top = peaks.slice(0, 6).map((p) => p[1]);
  let best = null;
  for (let i = 0; i < top.length; i++) {
    for (let j = i + 1; j < top.length; j++) {
      const a = Math.min(top[i], top[j]), b = Math.max(top[i], top[j]);
      if (b - a < W * 0.06 || b - a > W * 0.9 || a > W * 0.62 || b < W * 0.38) continue;
      const sc = s[a] + s[b];
      if (!best || sc > best.sc) best = { a, b, sc };
    }
  }
  return best;
}

/* Candidate cell axes {cx, R, roll} for an upright cell, best first. */
function findCell(ctx, W, H) {
  const L = cellLuma(ctx, W, H);
  // Rows with many sharp steps are the label; the quiet ones show only the cell.
  const busy = new Uint16Array(H);
  let busyMax = 0;
  for (let y = 0; y < H; y += 2) {
    const o = y * W;
    let n = 0;
    for (let x = 2; x < W; x += 2) if (Math.abs(L[o + x] - L[o + x - 2]) > 40) n++;
    busy[y] = n;
    if (n > busyMax) busyMax = n;
  }
  const quiet = (y) => busy[y] <= Math.max(3, busyMax * 0.15);
  let top = -1;
  for (let y = 0; y < H; y += 2) if (!quiet(y)) { top = y; break; }
  const above = [], below = [];
  for (let y = 0; y < H; y += 2) if (quiet(y)) (top >= 0 && y < top ? above : below).push(y);
  const pa = above.length >= 6 ? cellEdgePair(L, W, above) : null;
  const pb = below.length >= 6 ? cellEdgePair(L, W, below) : null;
  const out = [];
  if (pa && pb) {
    const ya = above.reduce((s, y) => s + y, 0) / above.length;
    const yb = below.reduce((s, y) => s + y, 0) / below.length;
    const ca = (pa.a + pa.b) / 2, cb = (pb.a + pb.b) / 2;
    // Image y points down, so the tilt that straightens the cell is negated.
    const roll = -Math.atan2(cb - ca, yb - ya);
    const R = ((pa.b - pa.a) + (pb.b - pb.a)) / 4 * Math.cos(roll);
    const cMid = ca + (cb - ca) * ((H / 2 - ya) / (yb - ya));
    out.push({ cx: W / 2 + (cMid - W / 2) * Math.cos(roll), R, roll });
  }
  // One band alone still locates an upright cell.
  for (const p of [pa, pb]) if (p) out.push({ cx: (p.a + p.b) / 2, R: (p.b - p.a) / 2, roll: 0 });
  return out.slice(0, 2);
}

/* Flatten the label: straighten by -roll, then resample columns evenly in angle. */
function unwrapCell(src, W, H, cell, kR, rot, out) {
  let from = src;
  if (Math.abs(cell.roll) > 0.01) {
    rot.width = W; rot.height = H;
    const r = rot.getContext("2d", { willReadFrequently: true });
    r.save(); r.translate(W / 2, H / 2); r.rotate(-cell.roll); r.drawImage(src, -W / 2, -H / 2); r.restore();
    from = rot;
  }
  const R = cell.R * kR;
  const span = Math.min(R, cell.cx, W - cell.cx) * 0.98;
  if (span < 8) return null;
  const amax = Math.asin(Math.min(1, span / R));
  const ow = Math.max(8, Math.round(2 * R * amax));
  out.width = ow; out.height = H;
  const o = out.getContext("2d", { willReadFrequently: true });
  for (let j = 0; j < ow; j++) {
    const a = (j / (ow - 1) * 2 - 1) * amax;
    o.drawImage(from, cell.cx + R * Math.sin(a), 0, 1, H, j, 0, 1, H);
  }
  return out;
}

/* ------------------------------------- QR located by its finder squares
 *
 * When a cell lies across the frame and the QR fills the label edge to edge,
 * there are no plain cell edges above and below it for findCell() to use. So
 * find the QR itself instead: its three corner "finder" squares read
 * dark:light:dark:light:dark = 1:1:3:1:1 along any line through them. Their
 * positions give the QR's corners and, because the wrap shortens one side,
 * which direction is curved. That side is then resampled evenly in angle
 * round the cell (a plain stretch to 1:1 does NOT work: rows near the cell's
 * edge are crushed far more than rows near its middle).
 *
 * On the real photo bcode.jpg (25R-002000, ~3/8 wrap, cell lying sideways)
 * this read 9 of 10 hand-held variants (tilt +/-12 deg, noise, smaller) at
 * 1280x720 in 0.1-0.4 s, where the 1.3.0 path read 2 of 10 at 4-6 s each.
 */
function finderLuma(canvas) {
  const W = canvas.width, H = canvas.height;
  const d = canvas.getContext("2d", { willReadFrequently: true }).getImageData(0, 0, W, H).data;
  const L = new Uint8Array(W * H);
  for (let i = 0, k = 0; i < L.length; i++, k += 4) L[i] = (d[k] * 77 + d[k + 1] * 151 + d[k + 2] * 28) >> 8;
  return { L, W, H };
}

/* Dark = 1 where a pixel is darker than the mean of the block around it, so
 * the cell's shading and glare do not flip whole regions. */
function finderBinarize({ L, W, H }, block) {
  const W1 = W + 1, ii = new Float64Array(W1 * (H + 1));
  for (let y = 0; y < H; y++) {
    let row = 0;
    for (let x = 0; x < W; x++) { row += L[y * W + x]; ii[(y + 1) * W1 + x + 1] = ii[y * W1 + x + 1] + row; }
  }
  const B = new Uint8Array(W * H), r = block >> 1;
  for (let y = 0; y < H; y++) {
    const y0 = Math.max(0, y - r), y1 = Math.min(H, y + r + 1);
    for (let x = 0; x < W; x++) {
      const x0 = Math.max(0, x - r), x1 = Math.min(W, x + r + 1);
      const sum = ii[y1 * W1 + x1] - ii[y0 * W1 + x1] - ii[y1 * W1 + x0] + ii[y0 * W1 + x0];
      B[y * W + x] = L[y * W + x] < (sum / ((x1 - x0) * (y1 - y0))) * 0.9 ? 1 : 0;
    }
  }
  return B;
}

/* Runs along one line; push the centre of every 1:1:3:1:1 dark-led pattern. */
function finderScanLine(get, n, hits, at) {
  const runs = [], starts = [];
  let cur = get(0), len = 0, st = 0;
  for (let i = 0; i < n; i++) {
    const v = get(i);
    if (v === cur) len++;
    else { runs.push(cur, len); starts.push(st); cur = v; len = 1; st = i; }
  }
  runs.push(cur, len); starts.push(st);
  const tol = 0.7;
  for (let i = 0; i + 4 < starts.length; i++) {
    if (runs[2 * i] !== 1) continue;
    const r0 = runs[2 * i + 1], r1 = runs[2 * i + 3], r2 = runs[2 * i + 5], r3 = runs[2 * i + 7], r4 = runs[2 * i + 9];
    const tot = r0 + r1 + r2 + r3 + r4;
    if (tot < 14) continue;
    const m = tot / 7;
    if (Math.abs(r0 - m) < m * tol && Math.abs(r1 - m) < m * tol && Math.abs(r2 - 3 * m) < 3 * m * tol * 0.8 &&
        Math.abs(r3 - m) < m * tol && Math.abs(r4 - m) < m * tol) {
      hits.push(at(starts[i + 2] + r2 / 2, tot));
    }
  }
}

/* Candidate finder centres {x, y, w, h}, strongest first. */
function findFinders(canvas) {
  const lum = finderLuma(canvas), { W, H } = lum;
  const B = finderBinarize(lum, Math.max(15, Math.round(Math.min(W, H) / 12) | 1));
  const hx = [], hy = [];
  for (let y = 0; y < H; y += 2) finderScanLine((i) => B[y * W + i], W, hx, (c, tot) => ({ x: c, y, w: tot }));
  for (let x = 0; x < W; x += 2) finderScanLine((i) => B[i * W + x], H, hy, (c, tot) => ({ x, y: c, h: tot }));
  // A finder centre is where row hits and column hits cross: bin both into a grid.
  const g = 8, cells = new Map();
  const cell = (x, y) => {
    const k = Math.round(x / g) + "," + Math.round(y / g);
    let c = cells.get(k);
    if (!c) { c = { x: 0, y: 0, n: 0, rx: 0, cy: 0, w: 0, h: 0 }; cells.set(k, c); }
    return c;
  };
  for (const p of hx) { const c = cell(p.x, p.y); c.x += p.x; c.y += p.y; c.n++; c.rx++; c.w += p.w; }
  for (const p of hy) { const c = cell(p.x, p.y); c.x += p.x; c.y += p.y; c.n++; c.cy++; c.h += p.h; }
  const pts = [];
  for (const c of cells.values()) if (c.rx && c.cy) pts.push({ x: c.x / c.n, y: c.y / c.n, c });
  if (pts.length < 3) return [];
  // Join crossings closer than ~1/3 of a finder (single link, fixed radius, so
  // three separate finders never merge into one).
  const sizes = hx.map((p) => p.w).concat(hy.map((p) => p.h)).sort((a, b) => a - b);
  const link = Math.max(10, sizes[sizes.length >> 1] * 0.35);
  const parent = pts.map((_, i) => i);
  const root = (i) => (parent[i] === i ? i : (parent[i] = root(parent[i])));
  for (let i = 0; i < pts.length; i++)
    for (let j = i + 1; j < pts.length; j++)
      if (Math.hypot(pts[i].x - pts[j].x, pts[i].y - pts[j].y) < link) parent[root(i)] = root(j);
  const groups = new Map();
  pts.forEach((p, i) => {
    const r = root(i);
    const b = groups.get(r) || { x: 0, y: 0, n: 0, rx: 0, cy: 0, w: 0, h: 0 };
    b.x += p.c.x; b.y += p.c.y; b.n += p.c.n; b.rx += p.c.rx; b.cy += p.c.cy; b.w += p.c.w; b.h += p.c.h;
    groups.set(r, b);
  });
  return [...groups.values()]
    .map((b) => ({ x: b.x / b.n, y: b.y / b.n, w: b.rx ? b.w / b.rx : 0, h: b.cy ? b.h / b.cy : 0, s: Math.min(b.rx, b.cy) }))
    .sort((p, q) => q.s - p.s)
    .slice(0, 8);
}

/* The QR's three finders: similar sizes, at a right angle round the corner one.
 * The wrap shortens one arm, so the two arms may differ (up to ~2x). */
function pickFinderTriple(blobs) {
  let best = null;
  for (let i = 0; i < blobs.length; i++) {
    for (let j = 0; j < blobs.length; j++) {
      for (let k = j + 1; k < blobs.length; k++) {
        if (i === j || i === k) continue;
        const c = blobs[i], a = blobs[j], b = blobs[k];
        const ux = a.x - c.x, uy = a.y - c.y, vx = b.x - c.x, vy = b.y - c.y;
        const lu = Math.hypot(ux, uy), lv = Math.hypot(vx, vy);
        const size = (c.w + c.h + a.w + a.h + b.w + b.h) / 6;
        if (lu < size * 1.5 || lv < size * 1.5) continue;
        const cos = (ux * vx + uy * vy) / (lu * lv);
        if (Math.abs(cos) > 0.35) continue;
        const ratio = Math.max(lu, lv) / Math.min(lu, lv);
        if (ratio > 2.2) continue;
        const sz = [c, a, b].map((p) => (p.w + p.h) / 2);
        const spread = Math.max(...sz) / Math.min(...sz);
        if (spread > 1.8) continue;
        const score = Math.abs(cos) * 2 + (spread - 1) + (ratio - 1) * 0.3;
        if (!best || score < best.score) best = { c, a, b, lu, lv, size, score };
      }
    }
  }
  return best;
}

/* Resample the QR found by its finders into a flat square, for one radius
 * guess k (radius = k x half the curved extent). `scale` maps finder
 * coordinates (found on a reduced copy) back to the full frame `src`. */
function unwrapByFinders(src, t, scale, k, out) {
  const ua = { x: (t.a.x - t.c.x) / t.lu, y: (t.a.y - t.c.y) / t.lu };
  const ub = { x: (t.b.x - t.c.x) / t.lv, y: (t.b.y - t.c.y) / t.lv };
  const pad = t.size * 0.75;                                 // half a finder plus quiet zone
  const La = (t.lu + 2 * pad) * scale, Lb = (t.lv + 2 * pad) * scale;
  const ox = (t.c.x - (ua.x + ub.x) * pad) * scale, oy = (t.c.y - (ua.y + ub.y) * pad) * scale;
  const curvedA = t.lu < t.lv;                               // the wrap shortens the curved side
  const Lc = curvedA ? La : Lb, Lf = curvedA ? Lb : La;
  const uc = curvedA ? ua : ub, uf = curvedA ? ub : ua;
  const S = Math.min(900, Math.round(Math.max(La, Lb))), M = 20;
  const W = src.width, H = src.height;
  const sd = src.getContext("2d", { willReadFrequently: true }).getImageData(0, 0, W, H).data;
  out.width = out.height = S + 2 * M;
  const o = out.getContext("2d", { willReadFrequently: true });
  const img = o.createImageData(S + 2 * M, S + 2 * M), od = img.data;
  od.fill(255);
  const R = (Lc / 2) * k, amax = Math.asin(1 / k);
  for (let j = 0; j < S; j++) {
    const sc = Lc / 2 + R * Math.sin((j / (S - 1) * 2 - 1) * amax);   // even steps of angle
    for (let i = 0; i < S; i++) {
      const sf = (i / (S - 1)) * Lf;
      const xi = (ox + uc.x * sc + uf.x * sf) | 0, yi = (oy + uc.y * sc + uf.y * sf) | 0;
      if (xi < 0 || yi < 0 || xi >= W || yi >= H) continue;
      const s = (yi * W + xi) * 4, q = ((j + M) * (S + 2 * M) + i + M) * 4;
      od[q] = sd[s]; od[q + 1] = sd[s + 1]; od[q + 2] = sd[s + 2];
    }
  }
  o.putImageData(img, 0, 0);
  return out;
}

/** In-page camera scanner. Resolves with the decoded text, or null.
 *
 * Each frame goes through, cheapest first:
 *
 *   1. ZXing-C++ (WebAssembly) on the whole frame (~50 ms). Reads flat and
 *      lightly curved labels, and labels wrapped half way round when they face
 *      the camera.
 *   2. The QR located by its three finder squares and flattened along its
 *      curve (see unwrapByFinders). Handles the cell lying across the frame
 *      with the label edge to edge, and hand-held tilt - the case in the real
 *      photo bcode.jpg that every other step missed.
 *   3. The cell unwrap above, then ZXing-C++ again - for labels wrapped 1/3 to
 *      1/2 of the way round, especially with the cell turned or tilted. The
 *      cell may stand up or lie across the frame; both are tried.
 *   4. Every third frame only: ZXing JS on centre crops at three zooms with both
 *      binarizers, which is best with a glare stripe across the label. It costs
 *      up to a few seconds a frame when nothing is there, so running it every
 *      frame (as 1.2.0 did) left the camera barely sampling on a hard label.
 *
 * Measured on simulated 18650 cells (8 frames each, before -> after):
 *   3/8 wrap, cell turned        0/8 -> 8/8     0.42 wrap, turned   0/8 -> 8/8
 *   3/8 wrap, turned + tilted    0/8 -> 8/8     flat / 1/4 wrap     8/8 -> 8/8
 *   1/3 wrap, turned+tilted+glare 0/8 -> 6/8   3/8 same            0/8 -> 3/8
 * Glare that wipes out modules is the remaining limit: turn the cell a little.
 *
 * Restricting the formats to QR changed nothing in testing, so QR, Code 39,
 * Code 128 and Data Matrix all stay on - old Code 39 labels still scan.
 *
 * The JS decoder is driven per frame, never through ZXing's
 * decodeFromConstraints: in @zxing/library 0.21.x that path inverts every
 * frame it reads, so a normal black-on-white label is never found.
 */
async function browserScan(root, next = "") {
  const [ZXing, ZXW] = await Promise.all([loadZXing(), loadZXingWasm()]);
  return new Promise((resolve) => {
    const wrap = document.createElement("div");
    wrap.className = "bts-scan";
    wrap.innerHTML = `
      <div class="bts-scan-box">
        <video playsinline muted autoplay></video>
        <div class="bts-scan-aim"></div>
        <div class="bts-scan-msg">Point the camera at the cell's QR label</div>
        <div class="bts-scan-stat"></div>
        <div class="bts-scan-row">
          <input type="text" placeholder="or type: VTC6-002384" autocapitalize="characters" />
          <button class="ok">Use</button>
          <button class="torch" hidden>Light</button>
          <button class="cancel">Cancel</button>
        </div>
        ${next ? `<div class="bts-scan-row"><button class="next" style="flex:1">New cell: use next number, ${esc(next)}</button></div>` : ""}
      </div>`;
    root.appendChild(wrap);
    const video = wrap.querySelector("video");
    const input = wrap.querySelector("input");
    const msg = wrap.querySelector(".bts-scan-msg");
    const stat = wrap.querySelector(".bts-scan-stat");
    const torchBtn = wrap.querySelector(".torch");
    let done = false, stream = null, timer = null, frames = 0;

    const hints = new Map();
    hints.set(ZXing.DecodeHintType.POSSIBLE_FORMATS, [
      ZXing.BarcodeFormat.QR_CODE,
      ZXing.BarcodeFormat.CODE_39,
      ZXing.BarcodeFormat.CODE_128,
      ZXing.BarcodeFormat.DATA_MATRIX,
    ]);
    hints.set(ZXing.DecodeHintType.TRY_HARDER, true);
    const reader = new ZXing.MultiFormatReader();
    reader.setHints(hints);
    const WASM_FORMATS = ["QRCode", "Code39", "Code128", "DataMatrix"];

    const frame = document.createElement("canvas");
    const fctx = frame.getContext("2d", { willReadFrequently: true });
    const crop = document.createElement("canvas");
    const cctx = crop.getContext("2d", { willReadFrequently: true });
    const side = document.createElement("canvas");   // frame turned 90 deg (cell lying down)
    const sctx = side.getContext("2d", { willReadFrequently: true });
    const rot = document.createElement("canvas");    // straightened frame
    const flat = document.createElement("canvas");   // unwrapped label

    /* JS decode of one canvas, never inverted. Returns the text or null. */
    const decodeJs = (canvas, Binarizer) => {
      try {
        const src = new ZXing.HTMLCanvasElementLuminanceSource(canvas, false);
        return reader.decodeWithState(new ZXing.BinaryBitmap(new Binarizer(src))).getText();
      } catch (e) {
        return null; // NotFound / Checksum / Format: try the next one
      } finally {
        reader.reset();
      }
    };

    /* ZXing-C++ on a canvas. Returns the text or null. */
    const decodeWasm = async (canvas, ctx) => {
      if (!ZXW) return null;
      try {
        const res = await ZXW.readBarcodes(ctx.getImageData(0, 0, canvas.width, canvas.height), {
          formats: WASM_FORMATS, tryHarder: true, maxNumberOfSymbols: 1,
        });
        return res.length && res[0].isValid && res[0].text ? res[0].text : null;
      } catch (e) {
        return null;
      }
    };

    /* Find the QR by its finder squares (on a ~800 px copy, for speed), then
     * flatten it along its curved side and decode. */
    const small = document.createElement("canvas");
    const square = document.createElement("canvas");
    const decodeByFinders = async (vw, vh) => {
      const sc = Math.min(1, 800 / Math.max(vw, vh));
      small.width = Math.round(vw * sc); small.height = Math.round(vh * sc);
      small.getContext("2d", { willReadFrequently: true }).drawImage(frame, 0, 0, small.width, small.height);
      const t = pickFinderTriple(findFinders(small));
      if (!t) return null;
      for (const k of [1.02, 1.1, 1.25, 1.45, 1.8, 2.5]) {
        const out = unwrapByFinders(frame, t, 1 / sc, k, square);
        const r = (await decodeWasm(out, out.getContext("2d", { willReadFrequently: true }))) ||
          decodeJs(out, ZXing.HybridBinarizer);
        if (r) return r;
      }
      return null;
    };

    /* Find the cell in an upright view and decode its unwrapped label. */
    const decodeUnwrapped = async (canvas, ctx) => {
      const W = canvas.width, H = canvas.height;
      for (const cell of findCell(ctx, W, H)) {
        // The detected edge sits just inside the true radius: try it and either side.
        for (const k of [1.0, 0.94, 1.06]) {
          const out = unwrapCell(canvas, W, H, cell, k, rot, flat);
          if (!out) continue;
          const t = await decodeWasm(out, out.getContext("2d", { willReadFrequently: true }));
          if (t) return t;
        }
      }
      return null;
    };

    const decodeFrame = async (vw, vh, n) => {
      frame.width = vw; frame.height = vh;
      fctx.drawImage(video, 0, 0, vw, vh);
      // 1) ZXing-C++ on the whole frame.
      let t = await decodeWasm(frame, fctx);
      if (t) return t;
      // 2) The QR found by its three finder squares, flattened along its curve.
      t = await decodeByFinders(vw, vh);
      if (t) return t;
      if (ZXW) {
        // 3) Unwrap the cell found by its edges: standing up, then lying across.
        t = await decodeUnwrapped(frame, fctx);
        if (t) return t;
        side.width = vh; side.height = vw;
        sctx.save(); sctx.translate(vh, 0); sctx.rotate(Math.PI / 2); sctx.drawImage(frame, 0, 0); sctx.restore();
        t = await decodeUnwrapped(side, sctx);
        if (t) return t;
      }
      // 4) ZXing JS on centre crops (best against glare). Slow when there is
      // nothing to find, so only every third frame - unless wasm is missing.
      if (ZXW && n % 3 !== 0) return null;
      for (const z of [0.35, 0.6, 1.0]) {
        const cw = Math.round(vw * z), ch = Math.round(vh * z);
        const scale = Math.max(1, Math.min(3, 1000 / cw));
        crop.width = Math.round(cw * scale); crop.height = Math.round(ch * scale);
        cctx.imageSmoothingEnabled = true; cctx.imageSmoothingQuality = "high";
        cctx.drawImage(frame, Math.round((vw - cw) / 2), Math.round((vh - ch) / 2), cw, ch, 0, 0, crop.width, crop.height);
        t = decodeJs(crop, ZXing.HybridBinarizer) || decodeJs(crop, ZXing.GlobalHistogramBinarizer);
        if (t) return t;
      }
      return null;
    };

    const tick = async () => {
      if (done) return;
      const vw = video.videoWidth, vh = video.videoHeight;
      if (vw && vh && video.readyState >= 2) {
        frames++;
        const text = await decodeFrame(vw, vh, frames);
        if (done) return;
        if (text) {
          if (navigator.vibrate) navigator.vibrate(60);
          finish(text);
          return;
        }
        if (frames % 4 === 0) stat.textContent = `Scanning… ${vw}×${vh}${ZXW ? "" : " (basic decoder)"}`;
      }
      timer = setTimeout(tick, 60);
    };

    const stop = () => {
      clearTimeout(timer);
      if (stream) stream.getTracks().forEach((t) => t.stop());
      stream = null;
    };
    const finish = (text) => {
      if (done) return;
      done = true;
      stop();
      wrap.remove();
      resolve(text);
    };
    wrap.querySelector(".cancel").onclick = () => finish(null);
    if (next) wrap.querySelector(".next").onclick = () => finish(NEXT_CODE);
    wrap.querySelector(".ok").onclick = () => finish(input.value.trim() || null);
    input.onkeydown = (e) => { if (e.key === "Enter") finish(input.value.trim() || null); };

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) {
      msg.textContent = "Camera needs HTTPS (or the HA app). Type the code instead.";
      input.focus();
      return;
    }
    navigator.mediaDevices
      .getUserMedia({
        audio: false,
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: 1920 },
          height: { ideal: 1080 },
          // Continuous autofocus where the phone supports it; a label at
          // 10-20 cm is out of focus at the default fixed focus.
          advanced: [{ focusMode: "continuous" }],
        },
      })
      .then(async (s) => {
        if (done) { s.getTracks().forEach((t) => t.stop()); return; }
        stream = s;
        video.srcObject = s;
        try { await video.play(); } catch (e) { /* autoplay attribute covers it */ }
        const track = s.getVideoTracks()[0];
        const caps = track && track.getCapabilities ? track.getCapabilities() : {};
        if (caps.torch) {
          let on = false;
          torchBtn.hidden = false;
          torchBtn.onclick = () => {
            on = !on;
            track.applyConstraints({ advanced: [{ torch: on }] }).catch(() => {});
            torchBtn.classList.toggle("on", on);
          };
        }
        tick();
      })
      .catch((err) => {
        msg.textContent = `Camera unavailable (${err && err.name ? err.name : err}). Type the code instead.`;
        input.focus();
      });
  });
}

/* ---------------------------------------------------------------- re-assign */

/* TYPE-NUMBER, number 6 digits (8 for the old Code 39 labels). Mirrors
 * parse_label in history_store.py; the server checks again. */
function normaliseLabel(text) {
  const t = String(text || "").trim().replace(/^\*+|\*+$/g, "").toUpperCase();
  const all = [...t.matchAll(/([A-Z0-9]{2,12})-(\d{4,10})(?![0-9])/g)];
  if (!all.length) return { error: `"${text}" is not a cell label. Expected TYPE-NUMBER, e.g. VTC6-002384` };
  const [, type, num] = all[all.length - 1];
  if (num.length !== 6 && num.length !== 8) return { error: `The number should be 6 digits, e.g. ${type}-${num.padStart(6, "0").slice(-6)}` };
  return { id: `${type}-${num}`, type };
}

/** Dialog: type or scan the new ID. Resolves with the new ID, or null. */
function askNewId(root, current, hass) {
  return new Promise((resolve) => {
    const wrap = document.createElement("div");
    wrap.className = "bts-scan";
    wrap.innerHTML = `
      <div class="bts-dlg">
        <div class="bts-dlg-t">Re-assign ID</div>
        <div class="bts-dlg-s">Every logged cycle of <b>${esc(current)}</b> moves to the new ID. The cell type comes from the new label.</div>
        <input type="text" placeholder="New ID, e.g. VTC6-002384" autocapitalize="characters" autocomplete="off" />
        <div class="bts-dlg-e"></div>
        <div class="bts-dlg-r">
          <button class="scan"><ha-icon icon="mdi:qrcode-scan"></ha-icon> Scan</button>
          <span style="flex:1"></span>
          <button class="cancel">Cancel</button>
          <button class="ok">Next</button>
        </div>
      </div>`;
    root.appendChild(wrap);
    const input = wrap.querySelector("input");
    const err = wrap.querySelector(".bts-dlg-e");
    const finish = (v) => { wrap.remove(); resolve(v); };
    const submit = () => {
      const r = normaliseLabel(input.value);
      if (r.error) { err.textContent = r.error; input.focus(); return; }
      finish(r.id);
    };
    wrap.querySelector(".ok").onclick = submit;
    wrap.querySelector(".cancel").onclick = () => finish(null);
    input.onkeydown = (e) => { if (e.key === "Enter") submit(); if (e.key === "Escape") finish(null); };
    input.oninput = () => (err.textContent = "");
    wrap.querySelector(".scan").onclick = async () => {
      wrap.style.display = "none";
      const text = await scanCode(root, hass);
      wrap.style.display = "";
      if (text) { input.value = text; submit(); }
    };
    setTimeout(() => input.focus(), 50);
  });
}

/* ---------------------------------------------------------------- styles */

const STYLE = `
  :host { display: block; }
  ha-card { padding: 10px; overflow: hidden; }
  .hdr { display: flex; align-items: center; gap: 8px; height: 30px; padding: 0 10px; margin: -10px -10px 8px;
         background: var(--teal-dark, #03514D); color: #fff; font-weight: bold; font-size: 12px;
         text-transform: uppercase; border-radius: 5px 5px 0 0; }
  .hdr .grow { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .hdr .pill { font-weight: normal; text-transform: none; font-size: 12px; opacity: .9; white-space: nowrap; }
  .body { display: grid; grid-template-columns: minmax(0, 1fr) 96px; gap: 8px; }
  .chartcol { min-width: 0; display: flex; flex-direction: column; gap: 4px; }
  .chart { position: relative; height: 270px; }
  .legend { display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 12px; color: var(--secondary-text-color); }
  .legend button { all: unset; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; padding: 2px 0; }
  .legend button.off { opacity: .4; text-decoration: line-through; }
  .legend .val { color: var(--primary-text-color); font-variant-numeric: tabular-nums; }
  .sw { display: inline-block; width: 10px; height: 3px; border-radius: 2px; vertical-align: middle; margin-right: 4px; }
  .meta { display: flex; flex-wrap: wrap; gap: 4px 12px; font-size: 12px; color: var(--secondary-text-color); }
  .meta b { color: var(--primary-text-color); font-weight: 600; }
  .muted { color: var(--secondary-text-color); }
  .btns { display: flex; flex-direction: column; gap: 6px; }
  .btn { all: unset; box-sizing: border-box; cursor: pointer; background: #fff; border-radius: 5px;
         height: 46px; display: flex; flex-direction: column; align-items: center; justify-content: center;
         font-size: 12px; font-weight: bold; color: var(--grey, #999); border: 1px solid rgba(0,0,0,.06); }
  .btn ha-icon { --mdc-icon-size: 22px; color: var(--grey, #999); }
  .btn.on, .btn.on ha-icon { color: var(--teal, #03807C); }
  .btn:active { transform: scale(.97); }
  .btn[disabled] { opacity: .45; pointer-events: none; }
  .btn.busy { opacity: .6; }
  .serial { font-size: 11px; text-align: center; color: var(--primary-text-color); word-break: break-all;
            line-height: 1.2; min-height: 14px; font-weight: 600; }
  .serial.none { color: var(--secondary-text-color); font-weight: normal; }
  .nextcode { font-size: 10px; text-align: center; color: var(--secondary-text-color); word-break: break-all; line-height: 1.2; }
  .tip { position: absolute; pointer-events: none; z-index: 3; background: var(--card-background-color, #fff);
         color: var(--primary-text-color); border: 1px solid var(--divider-color, #ddd); border-radius: 5px;
         padding: 6px 8px; font-size: 11px; line-height: 1.5; white-space: nowrap; box-shadow: 0 2px 6px rgba(0,0,0,.15); display: none; }
  .toast { font-size: 12px; margin-top: 4px; min-height: 16px; color: var(--secondary-text-color); }
  .toast.err { color: var(--error-color, #db4437); }
  .empty { display: flex; align-items: center; justify-content: center; height: 100%; color: var(--secondary-text-color); font-size: 13px; text-align: center; }
  .pick { display: flex; gap: 8px; align-items: center; margin-bottom: 8px; flex-wrap: wrap; }
  .pick select { flex: 1; min-width: 180px; height: 40px; border-radius: 5px; border: 1px solid var(--divider-color, #ccc);
                 background: var(--card-background-color, #fff); color: var(--primary-text-color); padding: 0 8px; font-size: 14px; }
  .pick select.type { flex: 0 1 130px; min-width: 110px; }
  .cells { max-height: 65vh; overflow: auto; color: var(--primary-text-color); border: 1px solid var(--divider-color, #eee); border-radius: 5px; }
  .cells table { margin: 0; font-size: 13px; }
  .cells th { position: sticky; top: 0; z-index: 1; background: var(--card-background-color, #fff); white-space: nowrap; padding: 0; }
  .cells th button { all: unset; box-sizing: border-box; cursor: pointer; padding: 8px 6px; width: 100%; }
  .cells th button:focus-visible { outline: 2px solid var(--teal, #03807C); outline-offset: -2px; }
  .cells th.n button { text-align: right; }
  .cells th[aria-sort="ascending"] button::after { content: " ▲"; }
  .cells th[aria-sort="descending"] button::after { content: " ▼"; }
  .cells td { padding: 7px 6px; white-space: nowrap; }
  .cells .tick { width: 34px; text-align: center; padding: 0; }
  .cells input { width: 18px; height: 18px; accent-color: var(--teal, #03807C); cursor: pointer; vertical-align: middle; }
  .cells tbody tr { cursor: pointer; }
  .cells tr.sel td { background: rgba(3, 128, 124, .12); }
  .print { color: var(--primary-text-color); display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin-top: 10px; font-size: 13px; }
  .print .sum { flex: 1; min-width: 150px; }
  .print input[type="number"] { width: 58px; height: 32px; border-radius: 5px; border: 1px solid var(--divider-color, #ccc); padding: 0 6px;
                 font-size: 14px; background: var(--card-background-color, #fff); color: var(--primary-text-color); }
  .print .btn { height: 40px; width: 150px; flex-direction: row; gap: 6px; }
  .btn.go { background: var(--teal, #03807C); color: #fff; }
  .btn.go ha-icon { color: #fff; }
  .cells tr.used td { color: var(--secondary-text-color); }
  .cells td.pack { max-width: 170px; overflow: hidden; text-overflow: ellipsis; }
  .build { border-top: 1px solid var(--divider-color, #ddd); margin-top: 12px; }
  .build input[type="text"], .packs input[type="text"] { height: 32px; border-radius: 5px; border: 1px solid var(--divider-color, #ccc); padding: 0 8px;
                 font-size: 14px; background: var(--card-background-color, #fff); color: var(--primary-text-color); width: 170px; box-sizing: border-box; }
  .pk { border: 1px solid var(--divider-color, #ddd); border-radius: 5px; padding: 8px 10px; margin-top: 10px; color: var(--primary-text-color); }
  .pk-t { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; }
  .pk-t b { font-size: 16px; }
  .pk .wrap { overflow-x: auto; }
  .pk td { vertical-align: top; }
  .pk th.n { text-align: right; }
  .pk td.s { font-weight: bold; }
  .pk .c { display: inline-block; white-space: nowrap; margin-right: 14px; font-variant-numeric: tabular-nums; }
  .pk .c i { font-style: normal; color: var(--secondary-text-color); }
  .pk-b { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .pk-b .btn { height: 36px; width: auto; padding: 0 12px; flex-direction: row; gap: 6px; }
  .pk-b .btn ha-icon { --mdc-icon-size: 18px; }
  .warn { color: var(--error-color, #db4437); font-size: 13px; margin-top: 8px; }
  .from { font-size: 13px; color: var(--primary-text-color); white-space: nowrap; align-self: center; }
  .from input.start { width: 58px; height: 32px; border-radius: 5px; border: 1px solid var(--divider-color, #ccc); padding: 0 6px; box-sizing: border-box;
                 font-size: 14px; background: var(--card-background-color, #fff); color: var(--primary-text-color); }
  .from .where { display: inline-block; min-width: 88px; color: var(--secondary-text-color); font-size: 12px; }
  .toast .again { all: unset; cursor: pointer; color: var(--teal, #03807C); font-weight: bold; text-decoration: underline; }
  .toast .again:focus-visible { outline: 2px solid var(--teal, #03807C); }
  .toast a { color: var(--teal, #03807C); font-weight: bold; }
  .pick .btn { height: 40px; width: 90px; flex-direction: row; gap: 6px; }
  .pick .btn.wide { width: 130px; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 6px; margin-top: 8px; }
  .stat { background: var(--secondary-background-color, rgba(0,0,0,.03)); border-radius: 5px; padding: 6px 8px; }
  .stat .k { font-size: 11px; color: var(--secondary-text-color); }
  .stat .v { font-size: 16px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .stat .d { font-size: 11px; color: var(--secondary-text-color); }
  table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 8px; }
  th, td { text-align: left; padding: 4px 6px; border-bottom: 1px solid var(--divider-color, #eee); }
  th { color: var(--secondary-text-color); font-weight: 600; }
  td.n { text-align: right; font-variant-numeric: tabular-nums; }
  details summary { cursor: pointer; font-size: 12px; color: var(--secondary-text-color); margin-top: 6px; }
  .bts-scan { position: fixed; inset: 0; z-index: 9999; background: rgba(0,0,0,.85); display: flex; align-items: center; justify-content: center; }
  .bts-scan-box { position: relative; width: min(94vw, 520px); display: flex; flex-direction: column; gap: 10px; }
  .bts-scan video { width: 100%; border-radius: 8px; background: #000; max-height: 60vh; object-fit: cover; }
  .bts-scan-aim { position: absolute; left: 20%; right: 20%; top: 20%; height: 36%; border: 2px solid #38BEAC; border-radius: 6px; pointer-events: none; }
  .bts-scan-msg { color: #fff; font-size: 14px; text-align: center; }
  .bts-scan-stat { color: rgba(255,255,255,.6); font-size: 11px; text-align: center; min-height: 13px; }
  .bts-scan-row button.torch.on { background: #FBB130; color: #000; }
  .bts-scan-row { display: flex; gap: 8px; }
  .bts-scan-row input { flex: 1; height: 40px; border-radius: 5px; border: none; padding: 0 10px; font-size: 16px; }
  .bts-scan-row button { height: 40px; border: none; border-radius: 5px; padding: 0 14px; font-weight: bold; background: #fff; color: #03807C; }
  .bts-scan-row button.cancel { color: #999; }
  .bts-dlg { width: min(92vw, 420px); background: var(--card-background-color, #fff); color: var(--primary-text-color, #222);
             border-radius: 8px; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
  .bts-dlg-t { font-weight: bold; font-size: 16px; }
  .bts-dlg-s { font-size: 13px; color: var(--secondary-text-color); line-height: 1.4; }
  .bts-dlg input { height: 42px; border-radius: 5px; border: 1px solid var(--divider-color, #ccc); padding: 0 10px; font-size: 16px;
                   background: var(--card-background-color, #fff); color: var(--primary-text-color); text-transform: uppercase; }
  .bts-dlg-e { font-size: 12px; color: var(--error-color, #db4437); min-height: 14px; }
  .bts-dlg-r { display: flex; gap: 8px; align-items: center; }
  .bts-dlg-r button { all: unset; cursor: pointer; height: 38px; padding: 0 14px; border-radius: 5px; font-weight: bold; font-size: 13px;
                      display: inline-flex; align-items: center; gap: 6px; color: var(--grey, #999); border: 1px solid var(--divider-color, #ddd); background: #fff; }
  .bts-dlg-r button.ok { color: #fff; background: var(--teal, #03807C); border-color: var(--teal, #03807C); }
  .bts-dlg-r button.scan { color: var(--teal, #03807C); }
  .bts-dlg-r ha-icon { --mdc-icon-size: 18px; }
  @media (max-width: 520px) {
    .body { grid-template-columns: minmax(0, 1fr) 76px; }
    .chart { height: 230px; }
    .btn { height: 42px; font-size: 11px; }
  }
`;

/* ---------------------------------------------------------------- base */

/* Where on the sheet printing starts, for a sheet that has labels missing. */
const LABELS_ACROSS = 3;
const START_FIELD = `<span class="from"><label title="For a sheet that already has labels missing. Counted across, then down.">Print from label
  <input type="number" class="start" min="1" max="30" value="1"></label> <span class="where"></span></span>`;

/* What is typed there, as the number of labels to skip. */
function labelSkip(input) {
  const top = Number(input.max) || 30;
  return Math.min(top, Math.max(1, Math.round(Number(input.value)) || 1)) - 1;
}

class BtsBase extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._tip = null;
  }

  /* Never throws: Home Assistant replaces a card whose hass setter throws with a
   * bare "Configuration error". Any failure is shown inside the card instead. */
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) Promise.resolve().then(() => this._init()).catch((e) => this._fatal(e));
  }

  _fatal(e) {
    console.error("BTS card failed to start", e);
    const msg = String((e && (e.message || e.body?.message)) || e).replace(/</g, "&lt;");
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card><div class="hdr"><span class="grow">BTS</span></div>
      <div class="toast err">Card could not start: ${msg}</div></ha-card>`;
  }

  async _init() {}

  async _api(path) {
    return this._hass.callApi("GET", "lion_lvrt/" + path);
  }

  _showTip(html, x, y, w) {
    if (!this._tip) return;
    this._tip.innerHTML = html;
    this._tip.style.display = "block";
    const tw = this._tip.offsetWidth;
    const left = x + 14 + tw > w ? Math.max(0, x - tw - 10) : x + 14;
    this._tip.style.left = left + "px";
    this._tip.style.top = Math.max(0, y - 10) + "px";
  }

  _hideTip() {
    if (this._tip) this._tip.style.display = "none";
  }

  _legend(el, chart, valuesFrom) {
    el.innerHTML = "";
    const dark = isDark(this);
    SERIES.forEach((s) => {
      const b = document.createElement("button");
      b.className = chart.hidden[s.key] ? "off" : "";
      b.title = `Show/hide ${s.label}`;
      const last = valuesFrom && valuesFrom.length ? valuesFrom[valuesFrom.length - 1][s.idx] : null;
      b.innerHTML = `<span class="sw" style="background:${dark ? s.dark : s.light}"></span>${s.label} <span class="val">${fmtNum(last, s.dec)} ${s.unit}</span>`;
      b.onclick = () => { chart.toggle(s.key); b.classList.toggle("off"); };
      el.appendChild(b);
    });
  }

  /* A card may show "print from label" in more than one place: they move
   * together, and `changed` hears of it. */
  _wireStart(changed) {
    this._startChanged = changed;
    this.shadowRoot.addEventListener("input", (e) => {
      if (e.target.matches(".start")) this._setStart(e.target.value, e.target);
    });
    // Once typing is done, show the number that will be used.
    this.shadowRoot.addEventListener("change", (e) => {
      if (e.target.matches(".start")) this._setStart(labelSkip(e.target) + 1);
    });
    this._setStart(1);
  }

  _setStart(value, typing = null) {
    for (const input of this.shadowRoot.querySelectorAll(".start")) {
      if (input !== typing) input.value = value;
      const skip = labelSkip(input);
      input.closest(".from").querySelector(".where").textContent = skip
        ? `row ${Math.floor(skip / LABELS_ACROSS) + 1}, ${["left", "middle", "right"][skip % LABELS_ACROSS]}` : "a new sheet";
    }
    if (this._startChanged) this._startChanged();
  }

  _skip() {
    return labelSkip(this.shadowRoot.querySelector(".start"));
  }

  /* Open a label sheet, and say what is left of the last page for next time. */
  async _openLabels(sheet, skip) {
    const top = Number(this.shadowRoot.querySelector(".start").max) || 30;
    const next = ((skip + sheet.labels) % top) + 1;
    await this._openSheet(sheet.id, `Open the sheet (${sheet.labels} label${sheet.labels === 1 ? "" : "s"})`,
      " and print it at 100 %, not “fit to page”. " +
      (next === 1 ? "It fills the last page." : `The last page then has labels ${next} to ${top} free. <button class="again">Print from ${next} next time</button>`));
    const again = this._els.toast.querySelector(".again");
    if (again) again.onclick = () => { this._setStart(next); again.remove(); };
  }

  /* A PDF needs the user's token, which a new tab cannot send: open it through
   * a signed address. The link stays in the message, for a browser that blocks
   * the tab from opening itself. */
  async _openSheet(id, label, after = "") {
    const signed = await this._hass.callWS({ type: "auth/sign_path", path: `/api/lion_lvrt/sheets/${id}`, expires: 600 });
    const url = this._hass.hassUrl ? this._hass.hassUrl(signed.path) : signed.path;
    this._els.toast.classList.remove("err");
    this._els.toast.innerHTML = `<a target="_blank" rel="noopener" href="${esc(url)}">${esc(label)}</a>${after}`;
    this._els.toast.querySelector("a").click();
  }

  /* Labels for the cells of built packs, with the pack and the place in it, and
   * one for the outside of each pack. `layout` is where on the sheet they go. */
  async _packLabels(serials, layout) {
    const sheet = await this._hass.callApi("POST", "lion_lvrt/pack_labels", { packs: serials, ...layout });
    await this._openLabels(sheet, layout.skip);
  }

  async _pickLists(serials) {
    const sheet = await this._hass.callApi("POST", "lion_lvrt/pick_lists", { packs: serials });
    await this._openSheet(sheet.id, serials.length === 1 ? `Open the pick list of ${serials[0]}` : `Open the pick lists of ${serials.length} packs`);
  }

  getCardSize() { return 6; }
}

/* ---------------------------------------------------------------- slot card */

class BtsSlotCard extends BtsBase {
  setConfig(config) {
    if (!config.slot) throw new Error("bts-slot-card: set 'slot' (1-8)");
    this._config = { interval: 3, ...config };
  }

  static getStubConfig() { return { slot: 1 }; }

  async _init() {
    const css = await uplotCss();
    const slot = this._config.slot;
    this.shadowRoot.innerHTML = `
      <style>${css}${STYLE}</style>
      <ha-card>
        <div class="hdr"><span class="grow">Slot ${slot}</span><span class="pill state"></span></div>
        <div class="body">
          <div class="chartcol">
            <div class="chart"><div class="tip"></div></div>
            <div class="legend"></div>
            <div class="meta"></div>
            <div class="toast"></div>
          </div>
          <div class="btns">
            <button class="btn" data-a="stop"><ha-icon icon="mdi:stop"></ha-icon>Stop</button>
            <button class="btn" data-a="start"><ha-icon icon="mdi:play"></ha-icon>Start</button>
            <button class="btn" data-a="auto"><ha-icon icon="mdi:auto-mode"></ha-icon>Auto</button>
            <button class="btn" data-a="charge"><ha-icon icon="mdi:battery-arrow-up"></ha-icon>Charge</button>
            <button class="btn" data-a="discharge"><ha-icon icon="mdi:battery-arrow-down"></ha-icon>Discharge</button>
            <button class="btn" data-a="scan"><ha-icon icon="mdi:qrcode-scan"></ha-icon>Scan</button>
            <button class="btn" data-a="next" disabled title="New cell: enter the number after the last one entered"><ha-icon icon="mdi:skip-next"></ha-icon>Next</button>
            <div class="serial none">no serial</div>
            <div class="nextcode"></div>
          </div>
        </div>
      </ha-card>`;
    const $ = (q) => this.shadowRoot.querySelector(q);
    this._els = {
      chart: $(".chart"), legend: $(".legend"), meta: $(".meta"), toast: $(".toast"),
      state: $(".state"), serial: $(".serial"), next: $(".nextcode"),
      btn: Object.fromEntries([...this.shadowRoot.querySelectorAll(".btn")].map((b) => [b.dataset.a, b])),
    };
    this._tip = $(".tip");
    this._chart = new BtsChart(this._els.chart, this);
    for (const [a, b] of Object.entries(this._els.btn)) b.onclick = () => this._press(a, b);
    this._data = null;
    this._listen();
    this._poll();
  }

  connectedCallback() {
    if (!this._els) return;
    this._listen();
    if (!this._timer) this._poll();
  }

  /* A number entered in one slot changes what comes next in all of them. */
  _listen() {
    if (this._entered) return;
    this._entered = (e) => { if (e.detail !== this) this._poll(); };
    window.addEventListener("bts-code-entered", this._entered);
  }

  disconnectedCallback() {
    window.removeEventListener("bts-code-entered", this._entered);
    this._entered = null;
    clearTimeout(this._timer);
    this._timer = null;
  }

  async _poll() {
    clearTimeout(this._timer);
    try {
      await this._refresh();
    } catch (e) {
      this._toast(`Cannot reach the cycle log: ${e.message || e.body?.message || e}`, true);
    }
    if (this.isConnected) this._timer = setTimeout(() => this._poll(), this._config.interval * 1000);
  }

  async _refresh(forceFull = false) {
    const slot = this._config.slot;
    const have = this._data && this._data.run && !forceFull ? this._data.run.id : "";
    const after = have && this._chart.samples.length ? this._chart.samples[this._chart.samples.length - 1][0] : -1;
    const popDue = !this._popAt || Date.now() - this._popAt > 60000;
    const q = `slot/${slot}?run=${have}&after=${after}${popDue ? "&pop=1" : ""}`;
    const d = await this._api(q);
    if (d.population) this._popAt = Date.now();
    const run = d.run;
    if (!run) {
      this._chart.set(null, [], { n: 0 });
      this._els.chart.querySelector(".empty") || this._els.chart.insertAdjacentHTML("beforeend", `<div class="empty">No cycles logged for this slot yet.</div>`);
    } else {
      const e = this._els.chart.querySelector(".empty");
      if (e) e.remove();
      if (d.full || !this._data || !this._data.run || this._data.run.id !== run.id) {
        this._chart.set(run, d.samples, d.population);
      } else {
        this._chart.run = run;
        if (d.population) this._chart.pop = d.population;
        this._chart.append(d.samples);
        if (d.population) this._chart._update();
      }
    }
    this._data = d;
    this._render();
  }

  _render() {
    const d = this._data;
    if (!d) return;
    const st = d.status, run = d.run, prof = d.profile;
    const dir = st.mode === "charge" ? "charging" : st.mode === "discharge" ? "discharging" : null;
    this._els.state.textContent = !st.available ? "offline" : st.paused ? "paused" : dir ? `${dir} · ${st.state}` : st.state;

    const b = this._els.btn;
    const on = (k, v) => b[k].classList.toggle("on", !!v);
    on("stop", st.available && !st.busy);
    on("start", st.test);
    on("auto", d.auto);
    on("charge", st.mode === "charge");
    on("discharge", st.mode === "discharge");
    on("scan", !!d.code);
    for (const k of ["stop", "start", "charge", "discharge"]) b[k].toggleAttribute("disabled", !st.available);

    this._els.serial.textContent = d.code || "no serial";
    this._els.serial.classList.toggle("none", !d.code);
    this._els.next.textContent = d.next_code ? `next ${d.next_code}` : "";
    b.next.toggleAttribute("disabled", !d.next_code);

    this._legend(this._els.legend, this._chart, this._chart.samples);

    const pop = this._chart.pop;
    const meta = [];
    if (run) {
      const label = run.serial || run.run_no;
      meta.push(`<span>${run.live ? "Run" : "Last run"} <b>${esc(label)}</b></span>`);
      meta.push(`<span>${run.phase === "recharge" ? "ship recharge" : run.direction} @ <b>${fmtNum(d.match_current_a || run.current_a, 2)} A</b></span>`);
      const t = this._chart.samples.length ? this._chart.samples[this._chart.samples.length - 1][0] : run.active_s;
      const exp = expectedEnd({ ...run, capacity_mah: run.capacity_mah || prof.capacity_mah }, pop);
      meta.push(`<span><b>${fmtDur(t)}</b> of ~${fmtDur(exp)}</span>`);
      if (!run.live) meta.push(`<span>${run.outcome || "ended"} ${fmtDate(run.ended)}</span>`);
    } else if (prof.capacity_mah) {
      meta.push(`<span>${prof.model || prof.chemistry} ${fmtNum(prof.capacity_mah, 0)} mAh</span>`);
    }
    meta.push(pop && pop.n ? `<span>vs <b>${pop.n}</b> logged ${esc(pop.cell_type)} cycles (band = min–max, dashed = median)</span>` : `<span class="muted">${noPopulation(run)}</span>`);
    // The ship recharge is never drawn: the graph keeps the cycle before it.
    if (d.recharging) meta.unshift(`<span><b>Ship recharge running</b> · not graphed</span>`);
    this._els.meta.innerHTML = meta.join("");
  }

  _toast(text, err = false) {
    this._els.toast.textContent = text || "";
    this._els.toast.classList.toggle("err", !!err);
    clearTimeout(this._toastT);
    if (text) this._toastT = setTimeout(() => (this._els.toast.textContent = ""), 8000);
  }

  async _press(action, btn) {
    const slot = this._config.slot;
    const hass = this._hass;
    btn.classList.add("busy");
    try {
      if (action === "auto") {
        const auto = this._data && this._data.entities.auto;
        if (!auto) throw new Error("The tester is not set up, so there is no auto start switch yet");
        await hass.callService("switch", "toggle", { entity_id: auto });
        this._toast(`Auto ${this._data && this._data.auto ? "off" : "on"}: ${this._data && this._data.auto ? "scanning only sets the slot up" : "scanning a cell into an idle slot starts the test"}`);
      } else if (action === "scan" || action === "next") {
        const text = action === "next" ? NEXT_CODE : await scanCode(this.shadowRoot, this._hass, this._data && this._data.next_code);
        if (!text) return;
        const next = text === NEXT_CODE, now = this._data && this._data.code;
        // One tap is easily a wrong one, and this would relabel the cell in there.
        if (next && now && !confirm(`Slot ${slot} already holds ${now}. Give it a new number instead?`)) return;
        const res = await hass.callWS({
          type: "call_service",
          domain: "lion_lvrt",
          service: next ? "scan_next" : "scan",
          service_data: { slot_number: slot, ...(next ? {} : { code: text }) },
          return_response: true,
        });
        window.dispatchEvent(new CustomEvent("bts-code-entered", { detail: this }));
        const r = (res && res.response) || {};
        const warn = (r.warnings || []).join("; ");
        this._toast(`${r.code || (next ? "Next number" : text)}: ${r.action || "stored"}${warn ? " — " + warn : ""}`, !!warn && !r.action);
      } else {
        if (action === "stop" && this._data && this._data.status.busy && !confirm(`Stop slot ${slot}?`)) return;
        await hass.callService("lion_lvrt", "command", { slot_number: slot, action });
      }
      await this._refresh(true);
    } catch (e) {
      this._toast(e.message || String(e), true);
    } finally {
      btn.classList.remove("busy");
    }
  }
}

/* Offer the types present in `cells`, keeping the current choice if it is still there. */
function fillTypes(select, cells) {
  const was = select.value;
  const types = [...new Set(cells.map((c) => c.cell_type).filter(Boolean))].sort();
  select.innerHTML = `<option value="">All types</option>` + types.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
  select.value = types.includes(was) ? was : "";
}

/* ---------------------------------------------------------------- history card */

class BtsHistoryCard extends BtsBase {
  setConfig(config) {
    this._config = { direction: "discharge", ...config };
  }

  static getStubConfig() { return {}; }

  async _init() {
    const css = await uplotCss();
    this.shadowRoot.innerHTML = `
      <style>${css}${STYLE}</style>
      <ha-card>
        <div class="hdr"><span class="grow">Last ${this._config.direction} by cell</span><span class="pill count"></span></div>
        <div class="pick">
          <select class="type" aria-label="Cell type"><option value="">All types</option></select>
          <select class="cell" aria-label="Cell"><option value="">Loading…</option></select>
          <button class="btn" data-a="scan"><ha-icon icon="mdi:qrcode-scan"></ha-icon>Scan</button>
          <button class="btn" data-a="reload"><ha-icon icon="mdi:refresh"></ha-icon>Reload</button>
          <button class="btn wide" data-a="reassign" disabled><ha-icon icon="mdi:tag-edit-outline"></ha-icon>Re-assign ID</button>
        </div>
        <div class="chart"><div class="tip"></div></div>
        <div class="legend"></div>
        <div class="meta"></div>
        <div class="stats"></div>
        <details><summary>All cycles for this cell</summary><div class="runs"></div></details>
        <div class="toast"></div>
      </ha-card>`;
    const $ = (q) => this.shadowRoot.querySelector(q);
    this._els = {
      select: $("select.cell"), type: $("select.type"), chart: $(".chart"), legend: $(".legend"), meta: $(".meta"), stats: $(".stats"),
      runs: $(".runs"), toast: $(".toast"), count: $(".count"),
    };
    this._tip = $(".tip");
    this._chart = new BtsChart(this._els.chart, this);
    this._els.select.onchange = () => this._show(this._els.select.value);
    this._els.type.onchange = () => this._listCells();
    $('[data-a="scan"]').onclick = async () => {
      const text = await scanCode(this.shadowRoot, this._hass);
      if (!text) return;
      const r = normaliseLabel(text);
      this._show("serial:" + (r.id || text.trim().replace(/^\*+|\*+$/g, "").toUpperCase()), true);
    };
    $('[data-a="reload"]').onclick = () => this._loadCells(this._els.select.value);
    this._els.reassign = $('[data-a="reassign"]');
    this._els.reassign.onclick = () => this._reassign();
    this._loadCells();
  }

  async _reassign() {
    const run = this._run;
    if (!run) return;
    const current = run.serial || run.run_no;
    const newId = await askNewId(this.shadowRoot, current, this._hass);
    if (!newId) return;
    const target = run.serial ? { old_serial: run.serial } : { run_no: run.run_no };
    const call = (extra) => this._hass.callWS({
      type: "call_service", domain: "lion_lvrt", service: "reassign",
      service_data: { new_id: newId, ...target, ...extra }, return_response: true,
    }).then((r) => (r && r.response) || {});
    try {
      const check = await call({ dry_run: true });
      if (check.new === run.serial) { this._toast(`${current} is already filed under ${check.new}`, true); return; }
      const moving = check.moving_runs != null ? `${check.moving_runs} cycle${check.moving_runs === 1 ? "" : "s"}` : "this test's cycles";
      let msg = `Move ${moving} from ${current} to ${check.new} (type ${check.new_type})?`;
      if (check.existing_runs) msg += `\n\n${check.new} already has ${check.existing_runs} cycle${check.existing_runs === 1 ? "" : "s"}. They will be merged into one cell.`;
      if (!confirm(msg)) return;
      const r = await call({});
      this._toast(`Re-assigned ${r.moved} cycle${r.moved === 1 ? "" : "s"}: ${r.old} → ${r.new}${r.merged_with ? ` (merged with ${r.merged_with})` : ""}${r.slots ? ` · slot ${r.slots.join(", ")} updated` : ""}`);
      await this._loadCells("serial:" + r.new);
    } catch (e) {
      this._toast(e.message || String(e), true);
    }
  }

  async _loadCells(keep) {
    try {
      const d = await this._api(`cells?direction=${this._config.direction}`);
      this._cells = d.cells || [];
      fillTypes(this._els.type, this._cells);
      this._listCells(keep);
    } catch (e) {
      this._toast(`Cannot reach the cycle log: ${e.message || e}`, true);
    }
  }

  /* Fill the cell picker with the chosen type and show one of them: `keep` if
   * given, else the newest. */
  _listCells(keep) {
    const type = this._els.type.value;
    const cells = this._cells.filter((c) => !type || c.cell_type === type);
    const sel = this._els.select;
    const scanned = cells.filter((c) => c.serial);
    const unscanned = cells.filter((c) => !c.serial);
    const keyOf = (c) => (c.serial ? "serial:" + c.serial : "run:" + c.run_no);
    const opt = (c) => {
      const extra = `${fmtNum(c.mah, 0)} mAh · ${fmtNum(c.current_a, 1)} A · ${fmtDate(c.started)}${c.count > 1 ? ` · ${c.count} runs` : ""}${c.scrapped ? " · scrapped" : ""}`;
      return `<option value="${esc(keyOf(c))}">${esc(c.serial || c.run_no)} — ${extra}</option>`;
    };
    sel.innerHTML =
      `<option value="">Select a cell (${cells.length})</option>` +
      (scanned.length ? `<optgroup label="By serial">${scanned.map(opt).join("")}</optgroup>` : "") +
      (unscanned.length ? `<optgroup label="Not scanned (by run number)">${unscanned.map(opt).join("")}</optgroup>` : "");
    this._els.count.textContent = `${scanned.length} cells · ${unscanned.length} unscanned`;
    const want = keep || (cells[0] && keyOf(cells[0]));
    if (want) { sel.value = want; this._show(want); }
    else this._els.chart.insertAdjacentHTML("beforeend", `<div class="empty">No ${this._config.direction} cycles logged yet.</div>`);
  }

  async _show(key, fromScan = false) {
    if (!key) return;
    const [kind, val] = [key.slice(0, key.indexOf(":")), key.slice(key.indexOf(":") + 1)];
    const q = kind === "serial" ? `serial=${encodeURIComponent(val)}` : `run_no=${encodeURIComponent(val)}`;
    try {
      const d = await this._api(`run?${q}&direction=${this._config.direction}`);
      if (!d.run) {
        this._toast(`${val}: no ${this._config.direction} cycle logged for this cell`, true);
        return;
      }
      if (fromScan) {
        const sel = this._els.select;
        if (![...sel.options].some((o) => o.value === key)) sel.insertAdjacentHTML("beforeend", `<option value="${esc(key)}">${esc(val)}</option>`);
        sel.value = key;
      }
      const e = this._els.chart.querySelector(".empty");
      if (e) e.remove();
      this._run = d.run;
      this._els.reassign.removeAttribute("disabled");
      this._chart.set(d.run, d.samples, d.population || { n: 0 });
      this._legend(this._els.legend, this._chart, d.samples);
      this._renderStats(d.run, d.population);
      this._toast("");
      if (d.run.serial) this._loadRuns(d.run.serial);
      else this._els.runs.innerHTML = `<p class="muted">Not scanned: filed under run number ${d.run.run_no}.</p>`;
    } catch (e) {
      this._toast(e.message || String(e), true);
    }
  }

  _renderStats(run, pop) {
    const meta = [
      `<span><b>${esc(run.serial || run.run_no)}</b></span>`,
      `<span>slot ${run.slot} · ${fmtDate(run.started)}</span>`,
      `<span>${run.direction} @ <b>${fmtNum(run.current_a, 2)} A</b>${run.c_rate ? ` (${fmtNum(run.c_rate, 2)} C)` : ""}</span>`,
      `<span>${run.outcome}</span>`,
      pop && pop.n ? `<span>vs <b>${pop.n}</b> other ${esc(pop.cell_type)} cycles at this current</span>` : `<span class="muted">${noPopulation(run)}</span>`,
    ];
    this._els.meta.innerHTML = meta.join("");

    const finals = (pop && pop.finals) || [];
    const rank = (key, v) => {
      const vals = finals.map((f) => f[key]).filter((x) => x != null);
      if (!vals.length || v == null) return "";
      const below = vals.filter((x) => x < v).length;
      const med = vals.slice().sort((a, b) => a - b)[Math.floor(vals.length / 2)];
      const pct = med ? ((v - med) / med) * 100 : 0;
      return `${pct >= 0 ? "+" : ""}${pct.toFixed(1)}% vs median · beats ${below}/${vals.length}`;
    };
    const stat = (k, v, d) => `<div class="stat"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d || "&nbsp;"}</div></div>`;
    this._els.stats.innerHTML = [
      stat("Capacity", `${fmtNum(run.mah, 0)} mAh`, rank("mah", run.mah)),
      stat("Energy", `${fmtNum(run.mwh, 0)} mWh`, rank("mwh", run.mwh)),
      stat("Duration", fmtDur(run.active_s), rank("active_s", run.active_s)),
      stat("Avg voltage", run.mah ? `${fmtNum(run.mwh / run.mah, 3)} V` : "–", ""),
      stat("Max temp", run.t_max != null ? `${fmtNum(run.t_max, 1)} °C` : "–", ""),
      stat("Rated", run.capacity_mah ? `${fmtNum(run.capacity_mah, 0)} mAh` : "–", run.capacity_mah && run.mah ? `${fmtNum((run.mah / run.capacity_mah) * 100, 0)}% of rating` : ""),
    ].join("");
  }

  async _loadRuns(serial) {
    try {
      const d = await this._api(`runs?serial=${encodeURIComponent(serial)}`);
      const rows = (d.runs || []).map((r) =>
        `<tr><td>${fmtDate(r.started)}</td><td>${r.phase === "recharge" ? "ship" : r.direction}</td><td>${r.slot}</td>` +
        `<td class="n">${fmtNum(r.current_a, 2)} A</td><td class="n">${fmtNum(r.mah, 0)}</td><td class="n">${fmtNum(r.mwh, 0)}</td>` +
        `<td class="n">${fmtDur(r.active_s)}</td><td>${r.outcome || (r.ended ? "" : "running")}</td></tr>`
      );
      this._els.runs.innerHTML = `<table><thead><tr><th>When</th><th>Cycle</th><th>Slot</th><th>Current</th><th>mAh</th><th>mWh</th><th>Time</th><th>Result</th></tr></thead><tbody>${rows.join("")}</tbody></table>`;
    } catch (e) {
      this._els.runs.textContent = String(e.message || e);
    }
  }

  _toast(text, err = false) {
    this._els.toast.textContent = text || "";
    this._els.toast.classList.toggle("err", !!err);
  }

  getCardSize() { return 9; }
}

/* ---------------------------------------------------------------- packs */

const ah = (mah) => `${fmtNum(mah / 1000, 2)} Ah`;
const wh = (mwh) => `${fmtNum(mwh / 1000, 1)} Wh`;

/* What a pack holds and which cell goes where, for a proposed or a built one. */
function packBody(p) {
  const stat = (k, v, d) => `<div class="stat"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`;
  const lost = p.total_mwh - p.usable_mwh;
  return `<div class="stats">
      ${stat("Usable capacity", ah(p.usable_mah), `of ${ah(p.total_mah)} in the average block`)}
      ${stat("Usable energy", wh(p.usable_mwh), `of ${wh(p.total_mwh)} in all cells`)}
      ${stat("Balance", `${fmtNum(p.balance_pct, 1)} %`, "weakest block ÷ strongest")}
      ${stat("Lost to imbalance", wh(lost), `${fmtNum((lost / p.total_mwh) * 100, 1)} % of the energy`)}
    </div>
    <div class="wrap"><table>
      <thead><tr><th title="S1 is the most negative block of the pack">Block, S1 = −</th><th>Cells in parallel (mAh)</th><th class="n">Block mAh</th><th class="n">Over weakest</th></tr></thead>
      <tbody>${p.blocks.map((b) => `<tr><td class="s">S${b.block}</td>` +
        `<td>${b.cells.map((c) => `<span class="c">${esc(c.serial)} <i>${fmtNum(c.mah, 0)}</i></span>`).join("")}</td>` +
        `<td class="n">${fmtNum(b.mah, 0)}</td><td class="n">+${fmtNum(b.over_mah, 0)}</td></tr>`).join("")}
      </tbody></table></div>`;
}

/* ---------------------------------------------------------------- cells card */

/* Why a cell's temperature rise carries an asterisk, here and on its label. */
const TEMP_NOTES = {
  part_charge: "The charge started part-full, so the rise reads low",
  warm_start: "The cell was still warm when the charge started, so the rise reads low",
};

const CELL_COLUMNS = [
  { key: "serial", label: "Cell" },
  { key: "cell_type", label: "Type" },
  { key: "recorded", label: "Recorded", desc: true, show: (c) => fmtDate(c.recorded) },
  {
    key: "mah", label: "mAh", num: true, desc: true, show: (c) => fmtNum(c.mah, 0),
    title: (c) => (c.mah == null ? "No discharge that ran to its end" : `Discharged at ${fmtNum(c.discharge_a, 1)} A`),
  },
  { key: "mwh", label: "mWh", num: true, desc: true, show: (c) => fmtNum(c.mwh, 0) },
  {
    key: "temp_rise_c", label: "ΔT °C", num: true,
    show: (c) => fmtNum(c.temp_rise_c, 1) + (c.temp_note ? "*" : ""),
    title: (c) =>
      c.temp_rise_c == null ? "No charge logged before the discharge"
        : `${fmtNum(c.temp_start_c, 1)} °C at the start, ${fmtNum(c.temp_peak_c, 1)} °C peak, over a ${fmtNum(c.charge_mah, 0)} mAh charge` +
          (c.temp_note ? `. ${TEMP_NOTES[c.temp_note]}` : ""),
  },
  {
    key: "pack", label: "Status", cls: "pack", sort: (c) => (c.pack ? c.pack.serial : c.scrapped ? String(c.scrapped) : null),
    show: (c) => (c.pack ? `${c.pack.serial}${c.pack.name ? ` ${c.pack.name}` : ""}` : c.scrapped ? `Scrapped ${fmtDay(c.scrapped)}` : ""),
    title: (c) => (c.pack ? `Used in ${c.pack.serial} ${c.pack.name}` : c.scrapped ? "Thrown out. Its test record is kept." : "Free to use"),
  },
];

/* A printer's own offset is a property of this computer, not of the bench. */
const PRINT_KEY = "bts-label-offset";
function printOffset() {
  try {
    return { dx_mm: 0, dy_mm: 0, ...JSON.parse(localStorage.getItem(PRINT_KEY) || "{}") };
  } catch (e) {
    return { dx_mm: 0, dy_mm: 0 };
  }
}

class BtsCellsCard extends BtsBase {
  setConfig(config) {
    this._config = { ...config };
  }

  static getStubConfig() { return {}; }

  async _init() {
    this._cells = [];
    this._picked = new Set();
    this._perSheet = 30;
    this._sort = { key: "recorded", desc: true };
    const off = printOffset();
    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <ha-card>
        <div class="hdr"><span class="grow">Tested cells</span><span class="pill count"></span></div>
        <div class="pick">
          <select class="type" aria-label="Cell type"><option value="">All types</option></select>
          <select class="type use" aria-label="Status"><option value="">Kept cells</option><option value="free">Not in a pack</option><option value="used">In a pack</option><option value="scrapped">Scrapped</option></select>
          <span style="flex:1"></span>
          <button class="btn" data-a="reload"><ha-icon icon="mdi:refresh"></ha-icon>Reload</button>
        </div>
        <div class="cells"><table>
          <thead><tr>
            <th class="tick"><input type="checkbox" class="all" aria-label="Select every cell shown"></th>
            ${CELL_COLUMNS.map((c) => `<th data-k="${c.key}" class="${c.num ? "n" : ""}"><button>${c.label}</button></th>`).join("")}
          </tr></thead><tbody></tbody>
        </table></div>
        <div class="muted" style="font-size:11px;margin-top:4px">* The charge started part-full or on a warm cell, so ΔT reads low. Printed with the asterisk.</div>
        <div class="print">
          <span class="sum"></span>
          ${START_FIELD}
          <button class="btn" data-a="scrap" disabled></button>
          <button class="btn go" data-a="print" disabled><ha-icon icon="mdi:printer"></ha-icon>Print labels</button>
        </div>
        <details><summary>Printer alignment</summary>
          <div class="print">
            <label>Shift right <input type="number" class="dx" step="0.5" min="-20" max="20" value="${Number(off.dx_mm) || 0}"> mm</label>
            <label>Shift down <input type="number" class="dy" step="0.5" min="-20" max="20" value="${Number(off.dy_mm) || 0}"> mm</label>
            <label><input type="checkbox" class="outline"> Draw label outlines</label>
          </div>
        </details>
        <div class="toast"></div>
        <div class="build">
          <div class="print">
            <b>Build packs</b>
            <label><input type="number" class="count" min="1" max="50" value="1"> packs of</label>
            <label><input type="number" class="par" min="1" max="50" value="2"> P</label>
            <label><input type="number" class="ser" min="1" max="100" value="5"> S</label>
            <label>Name <input type="text" class="pname" maxlength="50" placeholder="optional"></label>
            <button class="btn go" data-a="match"><ha-icon icon="mdi:battery-sync"></ha-icon>Match cells</button>
          </div>
          <div class="muted need" style="font-size:12px;margin-top:6px"></div>
          <div class="plan"></div>
        </div>
      </ha-card>`;
    const $ = (q) => this.shadowRoot.querySelector(q);
    this._els = {
      type: $("select.type"), use: $("select.use"), body: $("tbody"), all: $(".all"), count: $(".count"), sum: $(".sum"),
      dx: $(".dx"), dy: $(".dy"), outline: $(".outline"), print: $('[data-a="print"]'), scrap: $('[data-a="scrap"]'), toast: $(".toast"),
      packs: $(".count[type]"), par: $(".par"), ser: $(".ser"), pname: $(".pname"), need: $(".need"), match: $('[data-a="match"]'), plan: $(".plan"),
    };
    this._els.type.onchange = () => this._render();
    this._els.use.onchange = () => {
      // Scrapped cells are restored, the others scrapped: never tick both.
      if ((this._els.use.value === "scrapped") !== this._inScrap) this._picked.clear();
      this._inScrap = this._els.use.value === "scrapped";
      this._render();
    };
    this._inScrap = false;
    this._els.scrap.onclick = () => this._scrap();
    this._els.packs.oninput = this._els.par.oninput = this._els.ser.oninput = () => this._renderPicked();
    this._els.match.onclick = () => this._match();
    this._wireStart(() => this._renderPicked());
    this._els.all.onchange = () => {
      for (const c of this._shown()) this._picked[this._els.all.checked ? "add" : "delete"](c.serial);
      this._render();
    };
    for (const th of this.shadowRoot.querySelectorAll("th[data-k]")) {
      th.querySelector("button").onclick = () => {
        const col = CELL_COLUMNS.find((c) => c.key === th.dataset.k);
        this._sort = { key: col.key, desc: this._sort.key === col.key ? !this._sort.desc : !!col.desc };
        this._render();
      };
    }
    // One listener for every row: a click anywhere on it ticks it.
    this._els.body.onclick = (e) => {
      const row = e.target.closest("tr[data-s]");
      if (!row) return;
      const s = row.dataset.s;
      this._picked.has(s) ? this._picked.delete(s) : this._picked.add(s);
      row.classList.toggle("sel", this._picked.has(s));
      row.querySelector("input").checked = this._picked.has(s);
      this._renderPicked();
    };
    $('[data-a="reload"]').onclick = () => this._load();
    this._els.print.onclick = () => this._print();
    await this._load();
  }

  async _load() {
    try {
      const d = await this._api("summaries");
      this._cells = d.cells || [];
      this._perSheet = d.labels_per_sheet || 30;
      for (const input of this.shadowRoot.querySelectorAll(".start")) input.max = this._perSheet;
      const known = new Set(this._cells.map((c) => c.serial));
      for (const s of [...this._picked]) if (!known.has(s)) this._picked.delete(s);
      fillTypes(this._els.type, this._cells);
      this._render();
    } catch (e) {
      this._toast(`Cannot reach the cycle log: ${e.message || e.body?.message || e}`, true);
    }
  }

  /* The cells of the chosen type, in the chosen order. No value sorts last either way. */
  _shown() {
    const type = this._els.type.value, use = this._els.use.value;
    return this._sorted(
      this._cells.filter((c) =>
        (!type || c.cell_type === type) &&
        !!c.scrapped === (use === "scrapped") &&
        (use !== "free" || !c.pack) && (use !== "used" || !!c.pack))
    );
  }

  _sorted(cells) {
    const { key, desc } = this._sort;
    const value = CELL_COLUMNS.find((c) => c.key === key).sort || ((c) => c[key]);
    return cells
      .sort((a, b) => {
        const x = value(a), y = value(b);
        if (x == null || y == null) return (x == null) - (y == null) || (a.serial < b.serial ? -1 : 1);
        const d = typeof x === "string" ? x.localeCompare(y) : x - y;
        return (desc ? -d : d) || (a.serial < b.serial ? -1 : 1);
      });
  }

  _render() {
    const rows = this._shown();
    this._els.count.textContent = `${rows.length} cells`;
    for (const th of this.shadowRoot.querySelectorAll("th[data-k]")) {
      th.setAttribute("aria-sort", th.dataset.k !== this._sort.key ? "none" : this._sort.desc ? "descending" : "ascending");
    }
    this._els.body.innerHTML = rows.length
      ? rows.map((c) => {
          const on = this._picked.has(c.serial);
          return `<tr data-s="${esc(c.serial)}" class="${on ? "sel" : ""}${c.pack ? " used" : ""}">` +
            `<td class="tick"><input type="checkbox" aria-label="${esc(c.serial)}" ${on ? "checked" : ""}></td>` +
            CELL_COLUMNS.map((col) =>
              `<td class="${col.cls || (col.num ? "n" : "")}"${col.title ? ` title="${esc(col.title(c))}"` : ""}>${esc(col.show ? col.show(c) : c[col.key])}</td>`
            ).join("") + `</tr>`;
        }).join("")
      : `<tr><td colspan="${CELL_COLUMNS.length + 1}" class="muted">No scanned cells logged yet.</td></tr>`;
    this._renderPicked();
  }

  _renderPicked() {
    const shown = this._shown(), n = this._picked.size;
    const here = shown.filter((c) => this._picked.has(c.serial)).length;
    this._els.all.checked = here > 0 && here === shown.length;
    this._els.all.indeterminate = here > 0 && here < shown.length;
    this._els.print.toggleAttribute("disabled", !n);
    this._els.scrap.toggleAttribute("disabled", !n);
    this._els.scrap.innerHTML = this._inScrap
      ? `<ha-icon icon="mdi:restore"></ha-icon>Restore` : `<ha-icon icon="mdi:recycle"></ha-icon>Scrap`;
    const sheets = Math.ceil((n + this._skip()) / this._perSheet);
    this._els.sum.innerHTML = n
      ? `<b>${n}</b> selected${here < n ? ` (${n - here} not shown)` : ""} · ${sheets} sheet${sheets === 1 ? "" : "s"}`
      : `<span class="muted">Tick the cells to label or to build packs from</span>`;
    this._renderNeed();
  }

  /* How many cells the packs take and how many there are. A proposal made from
   * another selection or shape no longer holds, so it goes. */
  _renderNeed() {
    const { count, parallel, series } = this._shape(), need = count * parallel * series;
    const picked = this._cells.filter((c) => this._picked.has(c.serial));
    const free = picked.filter((c) => !c.pack && !c.scrapped && c.mah);
    const types = [...new Set(free.map((c) => c.cell_type))].sort();
    const used = picked.filter((c) => c.pack).length, gone = picked.filter((c) => c.scrapped).length;
    const blank = picked.length - free.length - used - gone;
    const out = [used && `${used} already in a pack`, gone && `${gone} scrapped`, blank && `${blank} with no measured capacity`].filter(Boolean);
    let text = `${count} × ${parallel}P${series}S takes ${need} cells. ${free.length} of the ${picked.length} selected can be used`;
    if (out.length) text += `; ${out.join(", ")}`;
    if (types.length > 1) text += `. Select one type: these are ${types.join(", ")}`;
    this._els.need.textContent = text + ".";
    this._els.match.toggleAttribute("disabled", free.length < need || types.length !== 1);
    const key = JSON.stringify([count, parallel, series, [...this._picked].sort()]);
    if (key !== this._planKey) {
      this._planKey = key;
      this._plan = null;
      this._els.plan.innerHTML = "";
    }
  }

  async _scrap() {
    const serials = [...this._picked].sort(), n = serials.length, btn = this._els.scrap;
    const these = `${n} cell${n === 1 ? "" : "s"}`;
    if (!this._inScrap) {
      const list = serials.slice(0, 12).join(", ") + (n > 12 ? ` and ${n - 12} more` : "");
      if (!confirm(`Scrap ${these}?\n\n${list}\n\nThey leave this list and cannot be used in packs. Their test records are kept, and you can restore them under Scrapped.`)) return;
    }
    btn.classList.add("busy");
    try {
      await this._hass.callApi("POST", `lion_lvrt/cells/${this._inScrap ? "restore" : "scrap"}`, { serials });
      this._picked.clear();
      await this._load();
      this._toast(`${these} ${this._inScrap ? "restored" : "scrapped"}.`);
    } catch (e) {
      this._toast(`Nothing was changed: ${e.body?.message || e.message || e}`, true);
    } finally {
      btn.classList.remove("busy");
    }
  }

  _shape() {
    const whole = (el) => Math.min(Number(el.max), Math.max(1, Math.round(Number(el.value)) || 1));
    return { count: whole(this._els.packs), parallel: whole(this._els.par), series: whole(this._els.ser) };
  }

  async _match() {
    const btn = this._els.match, key = this._planKey;
    btn.classList.add("busy");
    btn.setAttribute("disabled", "");
    this._els.plan.innerHTML = `<div class="muted" style="margin-top:8px">Matching…</div>`;
    try {
      const plan = await this._hass.callApi("POST", "lion_lvrt/packs/plan", { ...this._shape(), serials: [...this._picked] });
      if (key !== this._planKey) return; // the selection moved on meanwhile
      this._plan = plan;
      const n = plan.packs.length, base = this._els.pname.value.trim();
      this._els.plan.innerHTML =
        plan.warnings.map((w) => `<div class="warn">${esc(w)}</div>`).join("") +
        plan.packs.map((p, i) => `<div class="pk">
            <div class="pk-t"><b>${n > 1 ? `Pack ${i + 1} of ${n}` : "Proposed pack"}</b><span>${plan.parallel}P${plan.series}S · ${p.cells} × ${esc(plan.cell_type)}</span>
              <label>Name <input type="text" maxlength="60" value="${esc(base && n > 1 ? `${base} ${i + 1}` : base)}" placeholder="optional"></label></div>
            ${packBody(p)}</div>`).join("") +
        (plan.unused.length ? `<div class="muted" style="font-size:12px;margin-top:8px">Left over: ${plan.unused.map(esc).join(", ")}</div>` : "") +
        `<div class="pk-b"><button class="btn go" data-a="use"><ha-icon icon="mdi:check"></ha-icon>Use in ${n > 1 ? `${n} packs` : "pack"}</button></div>`;
      this._els.plan.querySelector('[data-a="use"]').onclick = (e) => this._use(e.currentTarget);
    } catch (e) {
      if (key === this._planKey) this._els.plan.innerHTML = `<div class="warn">${esc(e.body?.message || e.message || e)}</div>`;
    } finally {
      btn.classList.remove("busy");
      btn.removeAttribute("disabled");
      this._renderNeed();
    }
  }

  async _use(btn) {
    const plan = this._plan;
    if (!plan) return;
    const names = [...this._els.plan.querySelectorAll(".pk input")].map((i) => i.value);
    btn.classList.add("busy");
    btn.setAttribute("disabled", "");
    try {
      const d = await this._hass.callApi("POST", "lion_lvrt/packs", {
        parallel: plan.parallel,
        series: plan.series,
        packs: plan.packs.map((p, i) => ({ name: names[i], blocks: p.blocks.map((b) => b.cells.map((c) => c.serial)) })),
      });
      for (const p of d.packs) for (const b of p.blocks) for (const c of b.cells) this._picked.delete(c.serial);
      this._els.pname.value = "";
      await this._load();
      this._els.plan.innerHTML = `<div class="pk"><div class="pk-t"><b>Saved</b></div>` +
        d.packs.map((p) => `<div style="margin-top:6px">Write <b>${esc(p.serial)}</b> on ${p.name ? `“${esc(p.name)}”` : "the pack"} · ${ah(p.usable_mah)}, ${wh(p.usable_mwh)}, ${fmtNum(p.balance_pct, 1)} % balanced</div>`).join("") +
        `<div class="pk-b">
          <button class="btn go" data-a="lists"><ha-icon icon="mdi:format-list-checks"></ha-icon>Print pick list${d.packs.length > 1 ? "s" : ""}</button>
          <button class="btn go" data-a="labels"><ha-icon icon="mdi:printer"></ha-icon>Print pack labels</button>${START_FIELD}</div>
        <div class="muted" style="font-size:12px;margin-top:6px">One label per cell with its pack and place, and one for the outside of each pack. The pick list goes on plain paper.</div></div>`;
      this._setStart(this._skip() + 1);
      const serials = d.packs.map((p) => p.serial);
      const print = (what, job) => job.catch((e) => this._toast(`Could not make the ${what}: ${e.body?.message || e.message || e}`, true));
      this._els.plan.querySelector('[data-a="lists"]').onclick = () => print("pick list", this._pickLists(serials));
      this._els.plan.querySelector('[data-a="labels"]').onclick = () => print("sheet", this._packLabels(serials, this._layout()));
      window.dispatchEvent(new CustomEvent("bts-packs-changed"));
    } catch (e) {
      btn.classList.remove("busy");
      btn.removeAttribute("disabled");
      this._els.plan.querySelector(".pk-b").insertAdjacentHTML("afterend", `<div class="warn">Nothing was saved: ${esc(e.body?.message || e.message || e)}</div>`);
    }
  }

  /* Where the labels go on the sheet. The printer's offset is remembered. */
  _layout() {
    const offset = { dx_mm: Number(this._els.dx.value) || 0, dy_mm: Number(this._els.dy.value) || 0 };
    try { localStorage.setItem(PRINT_KEY, JSON.stringify(offset)); } catch (e) { /* private window */ }
    return { skip: this._skip(), outline: this._els.outline.checked, ...offset };
  }

  async _print() {
    const btn = this._els.print;
    // In the order of the table, shown or not.
    const serials = this._sorted(this._cells.filter((c) => this._picked.has(c.serial))).map((c) => c.serial);
    btn.classList.add("busy");
    try {
      const layout = this._layout();
      await this._openLabels(await this._hass.callApi("POST", "lion_lvrt/labels", { serials, ...layout }), layout.skip);
    } catch (e) {
      this._toast(`Could not make the sheet: ${e.body?.message || e.message || e}`, true);
    } finally {
      btn.classList.remove("busy");
    }
  }

  _toast(text, err = false) {
    this._els.toast.textContent = text || "";
    this._els.toast.classList.toggle("err", !!err);
  }

  getCardSize() { return 10; }
}

/* ---------------------------------------------------------------- packs card */

class BtsPacksCard extends BtsBase {
  setConfig(config) {
    this._config = { ...config };
  }

  static getStubConfig() { return {}; }

  async _init() {
    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <ha-card>
        <div class="hdr"><span class="grow">Battery packs</span><span class="pill count"></span></div>
        <div class="pick">
          <label class="muted" style="font-size:13px"><input type="checkbox" class="old"> Show packs taken apart</label>
          ${START_FIELD}
          <span style="flex:1"></span>
          <button class="btn" data-a="reload"><ha-icon icon="mdi:refresh"></ha-icon>Reload</button>
        </div>
        <div class="toast"></div>
        <div class="packs"></div>
      </ha-card>`;
    const $ = (q) => this.shadowRoot.querySelector(q);
    this._els = { count: $(".count"), old: $(".old"), toast: $(".toast"), packs: $(".packs") };
    this._packs = [];
    this._wireStart();
    this._els.old.onchange = () => this._render();
    $('[data-a="reload"]').onclick = () => this._load();
    this._els.packs.onclick = (e) => {
      const btn = e.target.closest("button[data-a]");
      if (btn) this._press(btn.dataset.a, this._packs.find((p) => p.serial === btn.closest(".pk").dataset.s), btn);
    };
    this._listen();
    await this._load();
  }

  connectedCallback() { if (this._els) this._listen(); }

  disconnectedCallback() {
    window.removeEventListener("bts-packs-changed", this._changed);
    this._changed = null;
  }

  /* A pack built in the cells card on the same dashboard shows up here at once. */
  _listen() {
    if (this._changed) return;
    this._changed = () => this._load();
    window.addEventListener("bts-packs-changed", this._changed);
  }

  async _load() {
    try {
      this._packs = (await this._api("packs")).packs || [];
      this._render();
    } catch (e) {
      this._toast(`Cannot reach the cycle log: ${e.body?.message || e.message || e}`, true);
    }
  }

  _render() {
    const packs = this._packs.filter((p) => this._els.old.checked || !p.disbanded);
    const built = this._packs.filter((p) => !p.disbanded).length;
    this._els.count.textContent = `${built} pack${built === 1 ? "" : "s"}`;
    const open = new Set([...this._els.packs.querySelectorAll("details[open]")].map((d) => d.closest(".pk").dataset.s));
    this._els.packs.innerHTML = packs.length
      ? packs.map((p) => `<div class="pk" data-s="${esc(p.serial)}">
          <div class="pk-t"><b>${esc(p.serial)}</b>${p.name ? `<span>${esc(p.name)}</span>` : ""}
            <span class="muted">${p.parallel}P${p.series}S · ${p.cells} × ${esc(p.cell_type)} · ${fmtDate(p.created)}${p.disbanded ? ` · taken apart ${fmtDate(p.disbanded)}` : ""}</span></div>
          <div style="margin-top:4px;font-size:13px"><b>${ah(p.usable_mah)}</b> · <b>${wh(p.usable_mwh)}</b> usable · <b>${fmtNum(p.balance_pct, 1)} %</b> balanced</div>
          <details ${open.has(p.serial) ? "open" : ""}><summary>Cells and blocks</summary>${packBody(p)}</details>
          <div class="pk-b">
            ${p.disbanded ? "" : `<button class="btn" data-a="labels"><ha-icon icon="mdi:printer"></ha-icon>Labels</button>`}
            <button class="btn" data-a="list"><ha-icon icon="mdi:format-list-checks"></ha-icon>Pick list</button>
            <button class="btn" data-a="rename"><ha-icon icon="mdi:pencil"></ha-icon>Rename</button>
            ${p.disbanded ? "" : `<button class="btn" data-a="disband"><ha-icon icon="mdi:package-variant"></ha-icon>Take apart</button>`}
          </div></div>`).join("")
      : `<p class="muted">No packs yet. Select cells in the tested cells card and use Build packs.</p>`;
  }

  async _press(action, pack, btn) {
    const path = `lion_lvrt/packs/${encodeURIComponent(pack.serial)}/`;
    let body = null;
    if (action === "rename") {
      const name = prompt(`Name of ${pack.serial}`, pack.name);
      if (name === null) return;
      body = { name: name.trim().slice(0, 60) };
    }
    if (action === "disband" && !confirm(`Take ${pack.serial}${pack.name ? ` “${pack.name}”` : ""} apart?\n\nIts ${pack.cells} cells can then be used in other packs. The number ${pack.serial} is not given out again.`)) return;
    btn.classList.add("busy");
    try {
      if (action === "list") await this._pickLists([pack.serial]);
      else if (action === "labels") await this._packLabels([pack.serial], { skip: this._skip(), ...printOffset() });
      else {
        await this._hass.callApi("POST", path + action, body || {});
        this._toast("");
        await this._load();
      }
    } catch (e) {
      this._toast(e.body?.message || e.message || String(e), true);
    } finally {
      btn.classList.remove("busy");
    }
  }

  _toast(text, err = false) {
    this._els.toast.textContent = text || "";
    this._els.toast.classList.toggle("err", !!err);
  }

  getCardSize() { return 8; }
}

/* A copy left from the old bts_log resource may have been here first; defining
 * a name twice throws and would take the other cards down with it. */
for (const [name, card] of [
  ["bts-slot-card", BtsSlotCard],
  ["bts-history-card", BtsHistoryCard],
  ["bts-cells-card", BtsCellsCard],
  ["bts-packs-card", BtsPacksCard],
]) {
  if (!customElements.get(name)) customElements.define(name, card);
  else console.warn(`BTS: ${name} is already defined. Remove the old /local/bts/bts-cards.js dashboard resource.`);
}
window.customCards = window.customCards || [];
window.customCards.push(
  { type: "bts-slot-card", name: "BTS slot", description: "Live BTS slot chart with controls and scanner" },
  { type: "bts-history-card", name: "BTS cell history", description: "Last discharge of a cell versus others of its type" },
  { type: "bts-cells-card", name: "BTS cells and labels", description: "Every tested cell, with label printing and the pack builder" },
  { type: "bts-packs-card", name: "BTS packs", description: "Battery packs built from tested cells, with pick lists" }
);
console.info(`%c BTS-CARDS %c v${BTS_VERSION} `, "color:#fff;background:#03807C;font-weight:bold", "color:#03807C");
