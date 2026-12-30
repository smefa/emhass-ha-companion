/**
 * Extracted from the single-bundle emhass-cards.js, which shipped all fourteen
 * elements in one module: when the frontend's own fixed element-registration
 * timeout (home-assistant/frontend#52960) is lost, the whole module fails, so
 * one lost race took down every card at once. Split into a shared core module
 * plus one bundle per card family, a lost race costs one family's elements.
 */

import {
  CardEditor,
  DEFAULT_HISTORY_HOURS,
  DEFAULT_PLAN_HISTORY_HOURS,
  LiveCard,
  balanceText,
  cleanSections,
  clipSeries,
  findHub,
  findLoads,
  formatAgo,
  formatEnergy,
  formatHour,
  formatHours,
  formatPower,
  formatSpan,
  formatTime,
  hourTicks,
  integrate,
  isUsable,
  labelFor,
  loadHaForm,
  loadView,
  measuredBy,
  mergeHistory,
  moreInfo,
  num,
  pastBand,
  priceScale,
  readHistory,
  readPriceReference,
  sectionGrid,
  series,
  showsSection,
  statTile,
  stateOf,
  svg,
  t,
  tag,
  trackSvg,
} from "./emhass-core.js?v=__VERSION__";


/**
 * Infer the smallest positive cadence (in ms) from the opening of an unclipped
 * series so clipped single-point windows still know their bar width.
 */
function inferStep(points) {
  let step = Infinity;
  for (let i = 1; i < points.length && i < 24; i++) {
    const gap = points[i].t - points[i - 1].t;
    if (gap > 0) step = Math.min(step, gap);
  }
  return Number.isFinite(step) ? step : NaN;
}

let _canvasGradId = 0;

function addFadeGradient(defs, id, color, topOpacity, bottomOpacity) {
  const grad = svg("linearGradient", {
    id, x1: 0, y1: 0, x2: 0, y2: 1,
  }, defs);
  svg("stop", { offset: "0%", "stop-color": color, "stop-opacity": topOpacity }, grad);
  svg("stop", { offset: "100%", "stop-color": color, "stop-opacity": bottomOpacity }, grad);
}

/**
 * Diagonal 45-degree hatch in screen CSS pixels, compensating for the ribbon
 * SVG's non-uniform viewBox scaling (`preserveAspectRatio="none"`). Built from
 * plain polygons so it stays sharp on slim 15-minute bars and avoids browser
 * `non-scaling-stroke` quirks inside `<pattern>`.
 */
function addForecastHatch(defs, id, laneWidth, laneHeight, viewHeight) {
  const periodPx = 8;
  const fillFrac = 0.22;
  const sx = 1000 / Math.max(laneWidth || 400, 1);
  const sy = viewHeight / Math.max(laneHeight || viewHeight, 1);
  const w = periodPx * sx;
  const h = periodPx * sy;
  const hf = fillFrac / 2;
  const f = (n) => n.toFixed(2);
  const pat = svg("pattern", {
    id,
    width: f(w),
    height: f(h),
    patternUnits: "userSpaceOnUse",
  }, defs);
  svg("polygon", {
    class: "price-hatch-stripe",
    points: `0,0 ${f(w * hf)},0 0,${f(h * hf)}`,
  }, pat);
  svg("polygon", {
    class: "price-hatch-stripe",
    points: `0,${f(h * (1 - hf))} ${f(w * (1 - hf))},0 ${f(w)},0 ${f(w)},${f(h * hf)} ${f(w * hf)},${f(h)} 0,${f(h)}`,
  }, pat);
  svg("polygon", {
    class: "price-hatch-stripe",
    points: `${f(w)},${f(h)} ${f(w * (1 - hf))},${f(h)} ${f(w)},${f(h * (1 - hf))}`,
  }, pat);
}

/**
 * Draw subtle vertical timeline gridlines at whole-hour tick positions, with a
 * dashed day divider at midnight so every lane reads against the same clock.
 */
function drawTimeTicks(root, ticks, t0, t1, x, height) {
  if (!ticks || !ticks.length) return;
  const span = t1 - t0;
  if (!(span > 0)) return;
  for (const tick of ticks) {
    const share = (tick.t - t0) / span;
    if (share <= 0.01 || share >= 0.99) continue;
    const gx = x(tick.t).toFixed(1);
    svg("line", {
      class: tick.midnight ? "tick-line midnight" : "tick-line",
      x1: gx,
      x2: gx,
      y1: 0,
      y2: height,
    }, root);
  }
}

/**
 * Draw one translucent step-telemetry series with vertical gradient fade and
 * bright 2px outer caps. Positive values rise above `mid`; negative values
 * hang below `mid`.
 *
 * Samples are bucketed to the rendered CSS pixel width (preserving peak
 * magnitude per pixel column and separating sign and past/future boundaries),
 * then consecutive equal-height columns are merged so both fill rects and cap
 * paths stay aligned, bounded in node count, and free of overlapping alpha.
 */
function drawTelemetrySteps(root, points, step, t0, t1, now, x, mid, scaleUp, scaleDn, colors, options) {
  if (!points.length) return;
  const fixed = (v) => v.toFixed(1);
  const fixedX = (v) => v.toFixed(2);
  const midS = fixed(mid);
  const upHeight = options.upHeight;
  const dnHeight = options.dnHeight;
  const positiveOnly = options.positiveOnly === true;
  const fillPast = options.fillPast;
  const fillFuture = options.fillFuture;
  const capPast = options.capPast;
  const capFuture = options.capFuture;
  const pxWidth = Math.max(Math.round(options.width || 400), 1);
  const binW = 1000 / pxWidth;
  const nowPx = Number.isFinite(now)
    ? Math.max(0, Math.min(pxWidth, Math.round((x(now) / 1000) * pxWidth)))
    : pxWidth;

  const groups = [
    { isUp: true, isPast: true, minBin: 0, maxBin: nowPx - 1, bins: null, lo: pxWidth, hi: -1 },
    { isUp: true, isPast: false, minBin: nowPx, maxBin: pxWidth - 1, bins: null, lo: pxWidth, hi: -1 },
    { isUp: false, isPast: true, minBin: 0, maxBin: nowPx - 1, bins: null, lo: pxWidth, hi: -1 },
    { isUp: false, isPast: false, minBin: nowPx, maxBin: pxWidth - 1, bins: null, lo: pxWidth, hi: -1 },
  ];

  const pushSeg = (start, end, v, isPast) => {
    if (!(end > start)) return;
    const x0 = x(start);
    const x1 = x(end);
    if (!(x1 > x0)) return;
    const isUp = v > 0;
    const scale = isUp ? scaleUp : scaleDn;
    if (!(scale > 0)) return;
    const maxTall = isUp ? upHeight : dnHeight;
    if (!(maxTall > 0)) return;
    const g = groups[(isUp ? 0 : 2) + (isPast ? 0 : 1)];
    if (g.maxBin < g.minBin) return;
    let b0 = Math.floor((x0 / 1000) * pxWidth);
    let b1 = Math.ceil((x1 / 1000) * pxWidth) - 1;
    if (b1 < g.minBin || b0 > g.maxBin) return;
    b0 = Math.max(g.minBin, b0);
    b1 = Math.min(g.maxBin, b1);
    const tall = Math.max(2, (Math.abs(v) / scale) * maxTall);
    const capY = isUp ? mid - tall : mid + tall;
    if (!g.bins) g.bins = new Array(pxWidth);
    const bins = g.bins;
    for (let b = b0; b <= b1; b++) {
      const prev = bins[b];
      if (prev === undefined) {
        bins[b] = capY;
      } else {
        bins[b] = isUp ? Math.min(prev, capY) : Math.max(prev, capY);
      }
    }
    if (b0 < g.lo) g.lo = b0;
    if (b1 > g.hi) g.hi = b1;
  };

  for (let i = 0; i < points.length; i++) {
    const v = points[i].v;
    if (positiveOnly ? v <= 0 : v === 0) continue;
    const start = points[i].t;
    const rawEnd = i + 1 < points.length
      ? points[i + 1].t
      : Number.isFinite(step)
        ? start + step
        : NaN;
    if (!Number.isFinite(rawEnd)) continue;
    const end = Math.min(rawEnd, t1);
    if (end <= start) continue;
    if (start < now && end > now) {
      pushSeg(start, now, v, true);
      pushSeg(now, end, v, false);
    } else {
      pushSeg(start, end, v, end <= now);
    }
  }

  for (const g of groups) {
    if (!g.bins || g.hi < g.lo) continue;
    const rects = [];
    for (let b = g.lo; b <= g.hi; b++) {
      const capY = g.bins[b];
      if (capY === undefined) continue;
      const sy = fixed(capY);
      const last = rects[rects.length - 1];
      if (last && last.sy === sy && last.b1 === b) {
        last.b1 = b + 1;
      } else {
        rects.push({ b0: b, b1: b + 1, sy });
      }
    }
    if (!rects.length) continue;
    const fill = g.isUp ? colors.fillUp : colors.fillDown;
    const stroke = g.isUp ? colors.strokeUp : colors.strokeDown;
    const fillGroup = svg("g", {
      fill,
      "fill-opacity": g.isPast ? fillPast : fillFuture,
      "shape-rendering": "crispEdges",
    }, root);
    const capParts = [];
    let prevB1 = -1;
    for (const r of rects) {
      const sx0 = fixedX(r.b0 * binW);
      const sx1 = fixedX(r.b1 * binW);
      const rx0 = Number(sx0);
      const rx1 = Number(sx1);
      const capY = Number(r.sy);
      const yTop = g.isUp ? r.sy : midS;
      const tall = g.isUp ? mid - capY : capY - mid;
      if (tall > 0 && rx1 > rx0) {
        svg("rect", {
          x: sx0,
          y: yTop,
          width: fixedX(rx1 - rx0),
          height: fixed(tall),
        }, fillGroup);
      }
      if (r.b0 === prevB1) {
        capParts.push(`L ${sx0} ${r.sy} L ${sx1} ${r.sy}`);
      } else {
        capParts.push(`M ${sx0} ${r.sy} L ${sx1} ${r.sy}`);
      }
      prevB1 = r.b1;
    }
    svg("path", {
      class: "cap",
      d: capParts.join(" "),
      stroke,
      "stroke-opacity": g.isPast ? capPast : capFuture,
    }, root);
  }
}

/**
 * Unified Solar + Battery + SOC step-telemetry canvas on the shared time axis.
 *
 * Keeps exact discrete intervals honest with vertical gradient fades and crisp
 * 2px outer caps so every 15-minute battery pulse stays legible alongside solar
 * and the haloed SOC trajectory without heavy box chrome.
 */
function energyCanvasSvg(options) {
  const height = options.height || 88;
  const root = svg("svg", {
    viewBox: `0 0 1000 ${height}`,
    preserveAspectRatio: "none",
    role: "img",
  });
  root.style.height = `${height}px`;

  const t0 = options.from;
  const t1 = options.to;
  if (!Number.isFinite(t0) || !Number.isFinite(t1)) return { svg: root, socDot: null };
  const x = (t) => ((t - t0) / (t1 - t0 || 1)) * 1000;
  const now = options.past;
  const bipolar = options.bipolar === true;
  const mid = bipolar ? Math.round(height * 0.52) : height - 1;
  const upHeight = Math.max(mid - 4, 1);
  const dnHeight = bipolar ? Math.max(height - mid - 4, 1) : 0;

  _canvasGradId = (_canvasGradId + 1) % 1000000;
  const gid = _canvasGradId;
  const defs = svg("defs", null, root);
  const solGrad = `emh-sol-${gid}`;
  const disGrad = `emh-dis-${gid}`;
  const chgGrad = `emh-chg-${gid}`;
  addFadeGradient(defs, solGrad, "var(--emh-solar)", 0.36, 0.03);
  addFadeGradient(defs, disGrad, "var(--emh-battery)", 0.38, 0.04);
  addFadeGradient(defs, chgGrad, "var(--emh-accent)", 0.04, 0.38);

  pastBand(root, now, x, t0, height);
  drawTimeTicks(root, options.ticks, t0, t1, x, height);
  svg("line", {
    class: "zero",
    x1: 0,
    x2: 1000,
    y1: mid,
    y2: mid,
  }, root);

  const solar = options.showSolar ? options.solar || [] : [];
  const battery = options.showBattery ? options.battery || [] : [];
  const soc = options.showSoc ? options.soc || [] : [];

  let solarPeak = 0;
  for (const pt of solar) {
    if (pt.v > solarPeak) solarPeak = pt.v;
  }
  let dischargePeak = 0;
  let chargePeak = 0;
  for (const pt of battery) {
    if (pt.v > dischargePeak) dischargePeak = pt.v;
    if (pt.v < 0 && -pt.v > chargePeak) chargePeak = -pt.v;
  }
  // Keep one watts-per-pixel scale across solar, discharge and charge so a
  // small charge blip does not look as tall as a multi-kilowatt discharge.
  // Keep tiny winter solar forecasts visually small when solar is present,
  // without squashing battery-only power on zero-solar nights.
  const maxPower = Math.max(solarPeak > 0 ? 1000 : 0, solarPeak, dischargePeak, chargePeak);

  if (options.showSolar && solar.length && maxPower > 0) {
    drawTelemetrySteps(
      root,
      solar,
      options.solarStep,
      t0,
      t1,
      now,
      x,
      mid,
      maxPower,
      0,
      {
        fillUp: `url(#${solGrad})`,
        fillDown: `url(#${solGrad})`,
        strokeUp: "var(--emh-solar)",
        strokeDown: "var(--emh-solar)",
      },
      {
        upHeight,
        dnHeight: 0,
        positiveOnly: true,
        fillPast: 0.45,
        fillFuture: 1,
        capPast: 0.45,
        capFuture: 0.95,
        width: options.width,
      },
    );
  }

  if (options.showBattery && battery.length && maxPower > 0) {
    drawTelemetrySteps(
      root,
      battery,
      options.batteryStep,
      t0,
      t1,
      now,
      x,
      mid,
      maxPower,
      maxPower,
      {
        fillUp: `url(#${disGrad})`,
        fillDown: `url(#${chgGrad})`,
        strokeUp: "var(--emh-battery)",
        strokeDown: "var(--emh-accent)",
      },
      {
        upHeight,
        dnHeight,
        positiveOnly: false,
        fillPast: 0.45,
        fillFuture: 1,
        capPast: 0.5,
        capFuture: 0.95,
        width: options.width,
      },
    );
  }

  let socDot = null;
  if (options.showSoc && soc.length > 1) {
    const socY = (v) => {
      const clamped = Math.max(0, Math.min(100, v));
      return height - 5 - (clamped / 100) * (height - 10);
    };
    const parts = soc.map(
      (pt, i) => `${i ? "L" : "M"} ${x(pt.t).toFixed(1)} ${socY(pt.v).toFixed(1)}`,
    );
    const d = parts.join(" ");
    svg("path", { class: "soc-halo", d }, root);
    svg("path", { class: "soc-line", d }, root);

    if (now >= t0 && now <= t1) {
      let nowVal = options.currentSoc;
      if (!Number.isFinite(nowVal)) {
        // Interpolate the SOC series at `now` when the live state is unavailable.
        for (let i = 0; i < soc.length; i++) {
          if (soc[i].t >= now) {
            if (i === 0) {
              nowVal = soc[0].v;
            } else {
              const prev = soc[i - 1];
              const next = soc[i];
              const span = next.t - prev.t || 1;
              const frac = Math.max(0, Math.min(1, (now - prev.t) / span));
              nowVal = prev.v + (next.v - prev.v) * frac;
            }
            break;
          }
        }
        if (!Number.isFinite(nowVal)) nowVal = soc[soc.length - 1].v;
      }
      if (Number.isFinite(nowVal)) {
        socDot = {
          leftPct: ((now - t0) / (t1 - t0 || 1)) * 100,
          topPct: (socY(nowVal) / height) * 100,
        };
      }
    }
  }

  if (now >= t0 && now <= t1) {
    svg("line", {
      class: "now",
      x1: x(now).toFixed(1),
      x2: x(now).toFixed(1),
      y1: 0,
      y2: height,
    }, root);
  }

  return { svg: root, socDot };
}

/**
 * One `name | lane | figure` row, the shape the overview's gantt is built from.
 *
 * Shared so the solar and battery lanes are laid out by the same code as the
 * load lanes rather than by a copy of it: the three only mean anything read
 * against each other, and that requires their lanes to start and end on the
 * same pixel.
 */
function laneRow(parent, name, color) {
  const row = tag("div", "grow-row", parent);
  const label = tag("div", "glabel", row);
  const dot = tag("i", "gdot", label);
  dot.style.background = color || "var(--emh-surface-2)";
  row.nameNode = tag("span", null, label, name);
  row.lane = tag("div", "lane", row);
  const figure = tag("div", "ghours", row, "–");
  row.figure = figure;
  row.setFigure = (text) => {
    figure.textContent = text;
  };
  row.setName = (text) => {
    row.nameNode.textContent = text;
  };
  row.setLane = (node) => {
    row.lane.textContent = "";
    row.lane.appendChild(node);
  };
  return row;
}

/* ---------------------------------------- info card 3: household overview */

/**
 * The sections the card is built from, in the order they are drawn.
 *
 * One list drives all three of them: what `build()` puts on the card, what the
 * visual editor offers, and which keys are worth writing into the YAML. A
 * section added here appears in the editor without the editor being touched,
 * which is the only way the two stay in step.
 */
const OVERVIEW_SECTIONS = [
  [
    "show_stats",
    (hass) => t(hass, "overview.section.stats.label"),
    (hass) => t(hass, "overview.section.stats.hint"),
  ],
  [
    "show_price",
    (hass) => t(hass, "overview.section.price.label"),
    (hass) => t(hass, "overview.section.price.hint"),
  ],
  [
    "show_surplus",
    (hass) => t(hass, "overview.section.surplus.label"),
    (hass) => t(hass, "overview.section.surplus.hint"),
  ],
  [
    "show_solar",
    (hass) => t(hass, "overview.section.solar.label"),
    (hass) => t(hass, "overview.section.solar.hint"),
  ],
  [
    "show_battery",
    (hass) => t(hass, "overview.section.battery.label"),
    (hass) => t(hass, "overview.section.battery.hint"),
  ],
  [
    "show_soc",
    (hass) => t(hass, "overview.section.soc.label"),
    (hass) => t(hass, "overview.section.soc.hint"),
  ],
  [
    "show_loads",
    (hass) => t(hass, "overview.section.loads.label"),
    (hass) => t(hass, "overview.section.loads.hint"),
  ],
];

/**
 * What an info box can be set to show.
 *
 * Each entry reads one thing out of a context the card assembles once per
 * update, and returns its own label with it: "Grid" is "Grid import" or "Grid
 * export" depending on the sign, and a box whose caption cannot follow its
 * value is a box that lies for half the day.
 *
 * The keys are what ends up in the YAML, so they are named for the quantity
 * rather than for the entity that happens to carry it.
 */
const TILE_METRICS = {
  none: { label: (hass) => t(hass, "overview.tile.none.label"), read: () => ({ k: "", v: "" }) },
  solar: {
    label: (hass) => t(hass, "overview.tile.solar.label"),
    hint: (hass) => t(hass, "overview.tile.solar.hint"),
    entity: "sensor.pv_forecast",
    read: (c) => ({ k: t(c.hass, "overview.tile.solar.caption"), v: formatPower(num(c.pv)) }),
  },
  house: {
    label: (hass) => t(hass, "overview.tile.house.label"),
    hint: (hass) => t(hass, "overview.tile.house.hint"),
    entity: "sensor.load_forecast",
    read: (c) => ({ k: t(c.hass, "overview.tile.house.caption"), v: formatPower(num(c.house)) }),
  },
  grid: {
    label: (hass) => t(hass, "overview.tile.grid.label"),
    hint: (hass) => t(hass, "overview.tile.grid.hint"),
    entity: "sensor.grid_forecast",
    read: (c) => {
      const watts = num(c.grid);
      return {
        k:
          Number.isFinite(watts) && watts < 0
            ? t(c.hass, "overview.tile.grid.caption_export")
            : t(c.hass, "overview.tile.grid.caption_import"),
        v: formatPower(Math.abs(watts)),
      };
    },
  },
  battery: {
    label: (hass) => t(hass, "overview.tile.battery.label"),
    hint: (hass) => t(hass, "overview.tile.battery.hint"),
    entity: "sensor.battery_power",
    read: (c) => {
      const watts = num(c.battery);
      return {
        k:
          Number.isFinite(watts) && watts < 0
            ? t(c.hass, "overview.tile.battery.caption_charging")
            : Number.isFinite(watts) && watts > 0
              ? t(c.hass, "overview.tile.battery.caption_discharging")
              : t(c.hass, "overview.tile.battery.caption"),
        v: `${formatPower(Math.abs(watts))}${
          isUsable(c.soc) ? ` · ${num(c.soc).toFixed(0)}%` : ""
        }`,
      };
    },
  },
  soc: {
    label: (hass) => t(hass, "overview.tile.soc.label"),
    hint: (hass) => t(hass, "overview.tile.soc.hint"),
    entity: "sensor.battery_soc",
    read: (c) => ({
      k: t(c.hass, "overview.tile.soc.caption"),
      v: isUsable(c.soc) ? `${num(c.soc).toFixed(0)} %` : "–",
    }),
  },
  end_soc: {
    label: (hass) => t(hass, "overview.tile.end_soc.label"),
    hint: (hass) => t(hass, "overview.tile.end_soc.hint"),
    entity: "sensor.end_soc_target",
    read: (c) => ({
      k: t(c.hass, "overview.tile.end_soc.caption"),
      v: isUsable(c.endSoc) ? `${num(c.endSoc).toFixed(0)} %` : "–",
    }),
  },
  price: {
    label: (hass) => t(hass, "overview.tile.price.label"),
    hint: (hass) => t(hass, "overview.tile.price.hint"),
    entity: "sensor.buy_price",
    read: (c) => ({
      k: t(c.hass, "overview.tile.price.caption"),
      v: isUsable(c.buy) ? num(c.buy).toFixed(3) : "–",
    }),
  },
  sell_price: {
    label: (hass) => t(hass, "overview.tile.sell_price.label"),
    hint: (hass) => t(hass, "overview.tile.sell_price.hint"),
    entity: "sensor.sell_price",
    read: (c) => ({
      k: t(c.hass, "overview.tile.sell_price.caption"),
      v: isUsable(c.sell) ? num(c.sell).toFixed(3) : "–",
    }),
  },
  cost: {
    label: (hass) => t(hass, "overview.tile.cost.label"),
    hint: (hass) => t(hass, "overview.tile.cost.hint"),
    entity: "sensor.forecast_cost_24h",
    read: (c) => ({ k: t(c.hass, "overview.tile.cost.caption"), v: balanceText(c.cost).text }),
  },
  solar_planned: {
    label: (hass) => t(hass, "overview.tile.solar_planned.label"),
    hint: (hass) => t(hass, "overview.tile.solar_planned.hint"),
    entity: "sensor.pv_forecast",
    read: (c) => ({
      k: t(c.hass, "overview.tile.solar_planned.caption"),
      v: formatEnergy(c.solarEnergy),
    }),
  },
  charge_planned: {
    label: (hass) => t(hass, "overview.tile.charge_planned.label"),
    hint: (hass) => t(hass, "overview.tile.charge_planned.hint"),
    entity: "sensor.battery_power",
    read: (c) => ({
      k: t(c.hass, "overview.tile.charge_planned.caption"),
      v: formatEnergy(c.chargeEnergy),
    }),
  },
  surplus: {
    label: (hass) => t(hass, "overview.tile.surplus.label"),
    hint: (hass) => t(hass, "overview.tile.surplus.hint"),
    entity: "sensor.solar_surplus_energy",
    read: (c) => ({
      k: t(c.hass, "overview.tile.surplus.caption"),
      v: isUsable(c.surplusEnergy) ? formatEnergy(num(c.surplusEnergy)) : "–",
    }),
  },
  loads: {
    label: (hass) => t(hass, "overview.tile.loads.label"),
    hint: (hass) => t(hass, "overview.tile.loads.hint"),
    read: (c) => ({
      k: t(c.hass, "overview.tile.loads.caption"),
      v: c.loadsTotal
        ? t(c.hass, "overview.tile.loads.value", { on: c.loadsOn, total: c.loadsTotal })
        : "–",
    }),
  },
  age: {
    label: (hass) => t(hass, "overview.tile.age.label"),
    hint: (hass) => t(hass, "overview.tile.age.hint"),
    entity: "binary_sensor.plan_stale",
    read: (c) => ({
      k: t(c.hass, "overview.tile.age.caption"),
      v: Number.isFinite(c.plannedAt) ? formatAgo(c.plannedAt, c.hass) : "–",
    }),
  },
};

// The order the dropdown offers them in: the four "right now" readings first,
// since those are what a box is usually set to, then the plan's own figures.
const TILE_ORDER = [
  "none",
  "solar",
  "house",
  "grid",
  "battery",
  "soc",
  "end_soc",
  "price",
  "sell_price",
  "cost",
  "solar_planned",
  "charge_planned",
  "surplus",
  "loads",
  "age",
];

// Six boxes, the first four being what the card showed before it had any say
// in the matter, so an existing card is unchanged by the new ones.
const TILE_DEFAULTS = ["solar", "house", "grid", "battery", "price", "cost"];

function tileMetric(config, index) {
  const wanted = config ? config[`tile_${index}`] : undefined;
  return wanted && TILE_METRICS[wanted] ? wanted : TILE_DEFAULTS[index - 1];
}

/**
 * The whole plan on one time axis: prices, solar, the battery and every load.
 *
 * The existing plan card answers "what will the power do"; this answers "why
 * is it doing that", by putting the price ribbon, the two power profiles and
 * the loads on the *same* axis. A load block sitting under the cheapest hour
 * of the night, or a charge block under the fattest part of the solar curve,
 * is the optimiser explaining itself, and it takes no reading of a chart to
 * see. Every row is laid out by `laneRow`, so the lanes start and end on the
 * same pixel -- without that the comparison the card is for is a lie.
 */
class EmhassOverviewCard extends LiveCard {
  static getStubConfig() {
    return { type: "custom:emhass-overview-card" };
  }

  /** The visual editor, with Home Assistant's own form widgets pulled in. */
  static async getConfigElement() {
    await loadHaForm();
    return document.createElement("emhass-overview-card-editor");
  }

  getCardSize() {
    let size = 2;
    if (showsSection(this._config, "show_stats")) size += 1;
    if (showsSection(this._config, "show_price")) size += 1;
    if (
      showsSection(this._config, "show_solar") ||
      showsSection(this._config, "show_battery")
    ) {
      size += 2;
    }
    if (showsSection(this._config, "show_loads")) size += 2;
    return size;
  }

  build(card) {
    if (this._resizer) {
      this._resizer.disconnect();
      this._resizer = null;
    }
    const ui = {};
    this._ui = ui;
    const shows = (key) => showsSection(this._config, key);
    const pad = tag("div", "pad", card);

    const head = tag("div", "head", pad);
    const grow = tag("div", "grow", head);
    ui.title = tag("div", "name", grow, "");
    ui.sub = tag("div", "sub", grow, "");
    ui.pill = tag("div", "pill", head);
    tag("span", "dot", ui.pill);
    ui.pillText = tag("span", null, ui.pill, "");

    if (shows("show_stats")) {
      ui.stats = tag("div", "stats", pad);
      // A box set to "Nothing" is not built at all rather than emptied: the
      // row is an auto-fit grid, and an empty cell would still take a column.
      ui.tiles = TILE_DEFAULTS.map((_default, index) => {
        const metric = tileMetric(this._config, index + 1);
        if (metric === "none") return null;
        const spec = TILE_METRICS[metric];
        const tile = statTile(ui.stats, "");
        tile.metric = metric;
        if (spec.entity) {
          tile.classList.add("tap");
          tile.addEventListener("click", () => moreInfo(this, this._hubId(spec.entity)));
        }
        return tile;
      });
      if (!ui.stats.childElementCount) ui.stats.style.display = "none";
    }

    if (shows("show_price")) {
      ui.priceSection = tag("div", "section", pad, "");
      // The price sits in a lane of its own rather than spanning the card, so
      // it lines up with the lanes below it. A ribbon that is 90 px wider than
      // the loads it explains puts every block under the wrong hour.
      ui.priceRow = laneRow(pad, "", "var(--emh-accent)");
      ui.priceRow.classList.add("price-row");
      ui.priceRow.figure.textContent = "";
      ui.priceRow.figure.classList.add("price-figs");
      ui.priceHi = tag("span", "price-ext hi", ui.priceRow.figure, "");
      ui.priceNow = tag("span", "price-now", ui.priceRow.figure, "–");
      ui.priceLo = tag("span", "price-ext lo", ui.priceRow.figure, "");
      ui.ribbon = tag("div", "ribbon", ui.priceRow.lane);
      ui.ribbonScale = tag("div", "scale", pad);
      ui.priceRow.addEventListener("click", () => moreInfo(this, this._hubId("sensor.buy_price")));
    }

    if (shows("show_surplus")) {
      ui.surplusNote = tag("div", "surplus tap", pad);
      ui.surplusNote.addEventListener("click", () =>
        moreInfo(this, this._hubId("sensor.solar_surplus_energy")),
      );
    }

    ui.showSolar = shows("show_solar");
    ui.showBattery = shows("show_battery");
    ui.showSoc = shows("show_soc");
    if (ui.showSolar || ui.showBattery) {
      ui.powerSection = tag("div", "section", pad, "");
      ui.power = tag("div", "power-row", pad);
      ui.powerLabels = tag("div", "power-labels", ui.power);
      ui.powerLane = tag("div", "lane power-lane", ui.power);
      ui.powerFigs = tag("div", "power-figs", ui.power);

      const makeItem = (color, isLine, figClass, entityKey) => {
        const lbl = tag("div", "power-item tap", ui.powerLabels);
        const dot = tag("i", isLine ? "gdot line" : "gdot", lbl);
        dot.style.background = color;
        const name = tag("span", null, lbl, "");
        const fig = tag("div", `power-fig tap ${figClass}`, ui.powerFigs);
        const figName = tag("span", "fig-name", fig, "");
        const figVal = tag("span", "fig-val", fig, "–");
        const open = () => moreInfo(this, this._hubId(entityKey));
        lbl.addEventListener("click", open);
        fig.addEventListener("click", open);
        return { lbl, name, fig, figName, figVal };
      };

      if (ui.showSolar) {
        ui.solarItem = makeItem("var(--emh-solar)", false, "c-solar", "sensor.pv_forecast");
      }
      if (ui.showBattery) {
        ui.dischargeItem = makeItem("var(--emh-battery)", false, "c-battery", "sensor.battery_power");
        ui.chargeItem = makeItem("var(--emh-accent)", false, "c-charge", "sensor.battery_power");
      }
      if (ui.showBattery && ui.showSoc) {
        ui.socItem = makeItem("var(--emh-s-ink)", true, "c-soc", "sensor.battery_soc");
      }

      ui.powerLane.addEventListener("click", () => {
        const entityKey = this._powerEntity || (ui.showBattery ? "sensor.battery_power" : "sensor.pv_forecast");
        moreInfo(this, this._hubId(entityKey));
      });
      ui.axis = tag("div", "axis", pad);
      ui.powerKey = tag("div", "key", pad);
    }

    if (!ui.axis && ui.priceRow) ui.axis = tag("div", "axis", pad);

    if (shows("show_loads")) {
      ui.loadsSection = tag("div", "section", pad, "");
      ui.gantt = tag("div", "gantt", pad);
    }

    if (!ui.axis && ui.gantt) ui.axis = tag("div", "axis", pad);
    this._captions(this._hass);
    this._observe();
  }

  connectedCallback() {
    super.connectedCallback();
    this._observe();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this._resizer) this._resizer.disconnect();
    this._resizer = null;
  }

  _laneWidth() {
    const ui = this._ui;
    const el = (ui && (ui.axis || ui.powerLane || ui.ribbon)) || null;
    const w = el ? el.clientWidth : 0;
    return w > 0 ? w : 400;
  }

  _observe() {
    if (this._resizer || typeof ResizeObserver !== "function" || !this._ui) return;
    const target = this._ui.axis || this._ui.powerLane || this._ui.ribbon;
    if (!target) return;
    this._resizer = new ResizeObserver(() => {
      const w = Math.round(target.clientWidth);
      if (w > 0 && Math.abs(w - (this._lastLaneWidth || 0)) > 2) {
        this.refresh();
      }
    });
    this._resizer.observe(target);
  }

  /** The static text, reapplied on every update so a language change shows. */
  _captions(hass) {
    const ui = this._ui;
    ui.title.textContent = this._config.title || t(hass, "overview.title");
    if (ui.tiles) {
      for (const tile of ui.tiles) {
        if (!tile) continue;
        const spec = TILE_METRICS[tile.metric];
        tile.setKey(spec.label(hass));
        if (spec.hint) tile.title = spec.hint(hass);
      }
    }
    if (ui.priceRow) {
      ui.priceSection.textContent = t(hass, "overview.section.price.label");
      ui.priceRow.setName(t(hass, "overview.lane.price"));
      ui.priceRow.title = t(hass, "overview.price.tooltip");
    }
    if (ui.surplusNote) ui.surplusNote.title = t(hass, "overview.surplus.tooltip");
    if (ui.powerSection) {
      ui.powerSection.textContent =
        ui.showSolar && ui.showBattery
          ? t(hass, "overview.section.solar_and_battery")
          : ui.showSolar
            ? t(hass, "overview.section.solar_only")
            : t(hass, "overview.section.battery_only");
    }
    const setItemLabel = (item, text) => {
      if (!item) return;
      item.name.textContent = text;
      item.figName.textContent = text;
    };
    setItemLabel(ui.solarItem, t(hass, "overview.lane.solar"));
    setItemLabel(ui.dischargeItem, t(hass, "overview.lane.discharge"));
    setItemLabel(ui.chargeItem, t(hass, "overview.lane.charge"));
    setItemLabel(ui.socItem, t(hass, "overview.lane.soc"));
    if (ui.loadsSection) ui.loadsSection.textContent = t(hass, "overview.section.loads.label");
  }

  _hubId(key) {
    return this._hub ? this._hub[key] : null;
  }

  /** How far back the window reaches, in milliseconds. */
  _historyMs() {
    const hours = Number(this._config.history_hours);
    return (Number.isFinite(hours) && hours >= 0 ? hours : DEFAULT_PLAN_HISTORY_HOURS) * 3600000;
  }

  /**
   * What solar, the battery and the price actually did, from the recorder.
   *
   * The plan is no use behind the present: an MPC run starts at the timestep
   * it was made in, so the moment the window reaches into the past these
   * lanes would start with blank rail. The backend trims `buy_price` the same
   * way it trims every plan series -- to `window_start` onward -- so the
   * ribbon needs its own recorder lookup exactly as the power lanes do. The
   * recorder has the answer, and it is one call for all three.
   *
   * Solar and battery are read from the Companion's own sensors by default,
   * whose sign convention is known -- positive is discharge -- and which need
   * no configuration to work. `solar_entity` and `battery_entity` point it at
   * the house's own meters instead, which is the difference between "what was
   * forecast" and "what happened".
   */
  _history(hass, hub, now) {
    // Card option first, then whatever the Companion itself was configured
    // with, then the plan's own figure.
    const battery = this._config.battery_entity
      ? { entity: this._config.battery_entity, invert: this._config.invert_battery === true }
      : measuredBy(hass, hub, "sensor.battery_power");
    // The charge level has no sign convention to get wrong, so the Companion's
    // measured sensor, where it has one, is used as is.
    const measuredSoc = measuredBy(hass, hub, "sensor.battery_soc");
    const wanted = {
      solar: this._config.solar_entity || hub["sensor.pv_forecast"],
      battery: battery ? battery.entity : hub["sensor.battery_power"],
      soc: measuredSoc ? measuredSoc.entity : hub["sensor.battery_soc"],
      price: hub["sensor.buy_price"],
    };
    // Only an outside sensor can have the other sign convention: the plan's
    // own battery series is positive while discharging by definition.
    const invert = battery && battery.invert ? ["battery"] : [];
    return readHistory(this, hass, wanted, invert, this._historyMs(), now);
  }

  update(hass) {
    const ui = this._ui;
    this._captions(hass);
    const hub = findHub(hass);
    this._hub = hub;
    const pv = stateOf(hass, hub["sensor.pv_forecast"]);
    const houseLoad = stateOf(hass, hub["sensor.load_forecast"]);
    const grid = stateOf(hass, hub["sensor.grid_forecast"]);
    const battery = stateOf(hass, hub["sensor.battery_power"]);
    const soc = stateOf(hass, hub["sensor.battery_soc"]);
    const buy = stateOf(hass, hub["sensor.buy_price"]);
    const sell = stateOf(hass, hub["sensor.sell_price"]);
    const cost = stateOf(hass, hub["sensor.forecast_cost_24h"]);
    const endSoc = stateOf(hass, hub["sensor.end_soc_target"]);
    const status = stateOf(hass, hub["sensor.optimization_status"]);
    const stale = stateOf(hass, hub["binary_sensor.plan_stale"]);
    const surplusStart = stateOf(hass, hub["sensor.solar_surplus_start"]);
    const surplusEnd = stateOf(hass, hub["sensor.solar_surplus_end"]);
    const surplusEnergy = stateOf(hass, hub["sensor.solar_surplus_energy"]);

    const isStale = Boolean(stale) && stale.state === "on";
    ui.pill.className = `pill ${isStale ? "warn" : "on"}`;
    ui.pillText.textContent = isStale ? t(hass, "overview.pill.out_of_date") : status ? labelFor(hass, status) : "–";

    /* --- one axis for everything below --- */
    const now = Date.now();
    const planPrices = series(buy);
    const planSolar = series(pv);
    const planBattery = series(battery);
    const history = this._history(hass, hub, now);
    // The backend trims the price forecast to start at "now" like every
    // other plan series, so the ribbon needs the same recorder backfill the
    // power lanes get below -- without it, everything before "now" reads as
    // "no prices published yet".
    const prices = mergeHistory(history.price, planPrices);
    const solarPoints = mergeHistory(history.solar, planSolar);
    const batteryPoints = mergeHistory(history.battery, planBattery);
    const socPoints = mergeHistory(history.soc, series(soc));
    const measuredSoc = measuredBy(hass, hub, "sensor.battery_soc");
    const liveSoc = measuredSoc && isUsable(stateOf(hass, measuredSoc.entity))
      ? stateOf(hass, measuredSoc.entity)
      : soc;
    const loads = findLoads(hass).map((load) => loadView(hass, load));
    // A rolling window rather than the extent of the data: the plan's own
    // series only reach back to "now", and eleven hours of spent morning
    // squeeze the part of the plan that can still be changed into a third of
    // the card. The end is still the data's, since that is the horizon.
    const lists = [prices, solarPoints, batteryPoints]
      .concat(loads.map((view) => view.points))
      .filter((list) => list.length);
    let t1 = -Infinity;
    for (const list of lists) t1 = Math.max(t1, list[list.length - 1].t);
    const t0 = now - this._historyMs();
    // A plan that has run out entirely would otherwise be drawn on a window
    // running backwards, which puts every block off the left of the card.
    if (t1 < now) t1 = now;
    const planEnd = t1;
    const ahead = Number(this._config.horizon_hours);
    if (Number.isFinite(ahead) && ahead > 0) {
      t1 = Math.min(t1, now + ahead * 3600000);
    }

    // The boxes are filled before the "no plan yet" bail-out below: most of
    // them are live readings, and a house that has never been optimised is
    // exactly when someone looks at the card.
    if (ui.tiles) {
      const staleAttrs = stale && stale.attributes ? stale.attributes : {};
      const plannedAt = staleAttrs.last_successful_run
        ? Date.parse(staleAttrs.last_successful_run)
        : NaN;
      this._tiles({
        hass,
        pv,
        house: houseLoad,
        grid,
        battery,
        soc,
        endSoc,
        buy,
        sell,
        cost,
        surplusEnergy,
        // The plan's own series, not the merged one: a box captioned "in the
        // plan" must not quietly count the two hours of recorded history the
        // lanes now carry in front of it, nor truncate at horizon_hours.
        solarEnergy: integrate(planSolar, planEnd).up,
        chargeEnergy: integrate(planBattery, planEnd).down,
        loadsOn: loads.filter((view) => view.status === "running" || view.status === "should")
          .length,
        loadsTotal: loads.length,
        plannedAt,
      });
    }

    if (!lists.length) {
      ui.sub.textContent = t(hass, "overview.no_plan");
      return;
    }
    ui.sub.textContent = formatSpan(t0, t1, hass);
    ui.sub.title = t(hass, "overview.axis_tooltip");

    // Every series is trimmed to the window before it is drawn. The lanes are
    // laid out from t0 and t1 alone, so a point outside them is not clipped by
    // the SVG -- it is drawn off the side of the card. Infer bar cadence from
    // the forecast series (not merged recorder history, where sensor updates
    // seconds apart would collapse the final forecast bar width).
    const laneW = this._laneWidth();
    this._lastLaneWidth = Math.round(laneW);
    const maxTicks = Math.max(2, Math.min(24, Math.floor(laneW / 40)));
    const ticks = hourTicks(t0, t1, maxTicks);

    const priceStep = Number.isFinite(inferStep(planPrices)) ? inferStep(planPrices) : inferStep(prices);
    const solarStep = Number.isFinite(inferStep(planSolar)) ? inferStep(planSolar) : inferStep(solarPoints);
    const batteryStep = Number.isFinite(inferStep(planBattery)) ? inferStep(planBattery) : inferStep(batteryPoints);
    if (ui.ribbon) {
      const reference = readPriceReference(this, hass, hub["sensor.buy_price"], now);
      this._ribbon(clipSeries(prices, t0, t1), buy, t0, t1, now, hass, priceStep, ticks, laneW, reference);
    }
    if (ui.surplusNote) this._surplus(surplusStart, surplusEnd, surplusEnergy, hass);
    if (ui.power) {
      this._power(
        clipSeries(solarPoints, t0, t1),
        clipSeries(batteryPoints, t0, t1),
        clipSeries(socPoints, t0, t1),
        t0,
        t1,
        now,
        hass,
        solarPoints,
        liveSoc,
        solarStep,
        batteryStep,
        ticks,
      );
    }
    if (ui.gantt) this._gantt(loads, t0, t1, now, hass, ticks);
    if (ui.axis) {
      if (ui.axis.parentNode) {
        const powerVisible = Boolean(ui.power) && ui.power.style.display !== "none";
        const target = powerVisible
          ? ui.powerKey
          : ui.priceRow
            ? ui.loadsSection || null
            : null;
        if (ui.axis.nextSibling !== target) ui.axis.parentNode.insertBefore(ui.axis, target);
      }
      this._axis(t0, t1, hass, ticks, laneW);
    }
  }

  /** Each info box asks its own metric for a caption and a value. */
  _tiles(context) {
    for (const tile of this._ui.tiles) {
      if (!tile) continue;
      const shown = TILE_METRICS[tile.metric].read(context);
      tile.set(shown.v, shown.k);
    }
  }

  /**
   * The price curve as variable-height bars in cheap-to-dear colours, matching
   * the briefing card's price lane and aligned to the same SVG time axis as
   * the solar, battery and load lanes below.
   */
  _ribbon(prices, buy, t0, t1, now, hass, knownStep, ticks, laneW, reference) {
    const ui = this._ui;
    ui.ribbon.textContent = "";
    ui.ribbonScale.textContent = "";
    ui.priceNow.textContent = isUsable(buy) ? num(buy).toFixed(3) : "–";
    ui.priceHi.textContent = "";
    ui.priceLo.textContent = "";
    if (!prices.length || !Number.isFinite(t0) || !Number.isFinite(t1)) return;
    // Prefer the cadence inferred from the unclipped forecast; fall back to
    // the second gap (the first can be a fragment at the left clip edge).
    const step = Number.isFinite(knownStep)
      ? knownStep
      : prices.length > 2
        ? prices[2].t - prices[1].t
        : prices.length > 1
          ? prices[1].t - prices[0].t
          : NaN;
    if (!Number.isFinite(step) || step <= 0) return;

    const bars = [];
    let lo = Infinity;
    let hi = -Infinity;
    for (let i = 0; i < prices.length; i++) {
      const start = prices[i].t;
      const end = Math.min(i + 1 < prices.length ? prices[i + 1].t : start + step, t1);
      if (end <= start) continue;
      const v = prices[i].v;
      bars.push({ start, end, v });
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
    if (!bars.length) return;
    const span = hi - lo || 1;
    const colourOf = priceScale(lo, hi, reference);

    const height = 40;
    const rawForecastFrom = buy && buy.attributes ? buy.attributes.forecast_from : null;
    const forecastFrom = rawForecastFrom ? Date.parse(rawForecastFrom) : NaN;
    const firstForecastBar = Number.isFinite(forecastFrom)
      ? bars.find((bar) => bar.start >= forecastFrom)
      : null;
    const hasForecast = Boolean(firstForecastBar);

    const x = (t) => ((t - t0) / (t1 - t0 || 1)) * 1000;
    const fixed = (value) => value.toFixed(1);
    const root = svg(
      "svg",
      { viewBox: `0 0 1000 ${height}`, preserveAspectRatio: "none", role: "img" },
      ui.ribbon,
    );
    // Measure after appending the SVG so .ribbon:not(:empty) { min-height: 36px }
    // is active instead of reading the collapsed empty-container height.
    const width = ui.ribbon.clientWidth || (laneW > 0 ? laneW : 0);
    const laneHeight = ui.ribbon.clientHeight || height;
    let hatchId = null;
    if (hasForecast) {
      _canvasGradId = (_canvasGradId + 1) % 1000000;
      hatchId = `emh-fc-${_canvasGradId}`;
      const defs = svg("defs", null, root);
      addForecastHatch(defs, hatchId, width || 400, laneHeight, height);
    }
    pastBand(root, now, x, t0, height);

    if (hasForecast && hatchId) {
      const fcStart = Math.max(0, x(firstForecastBar.start));
      const fcEnd = Math.min(1000, x(bars[bars.length - 1].end));
      if (fcEnd > fcStart) {
        svg(
          "rect",
          {
            class: "price-forecast-zone",
            fill: `url(#${hatchId})`,
            x: fixed(fcStart),
            y: 0,
            width: fixed(fcEnd - fcStart),
            height,
          },
          root,
        );
      }
    }

    // Prices rarely cover the entire axis before tomorrow's day-ahead prices
    // publish. Unknown stretches get a muted gap rect instead of stretching
    // the last known price across hours with no price.
    if (bars[0].start > t0) this._ribbonGap(root, t0, bars[0].start, x, height, hass);

    for (const bar of bars) {
      const share = (bar.v - lo) / span;
      const tall = 4 + share * (height - 4);
      const isForecast = hasForecast && bar.start >= forecastFrom;
      const isPast = bar.end <= now;
      const col = colourOf(bar.v);
      const bx = fixed(x(bar.start));
      const by = fixed(height - tall);
      const bw = fixed(Math.max(x(bar.end) - x(bar.start) - 1, 0.5));
      const bh = fixed(tall);
      const cell = svg(
        "rect",
        {
          fill: col,
          "fill-opacity": isPast ? (isForecast ? 0.30 : 0.45) : isForecast ? 0.50 : null,
          x: bx,
          y: by,
          width: bw,
          height: bh,
        },
        root,
      );
      const tip = svg("title", null, cell);
      tip.textContent = isForecast
        ? t(hass, "overview.price.bar_forecast", {
            time: formatTime(bar.start, hass),
            value: bar.v.toFixed(3),
          })
        : `${formatTime(bar.start, hass)} · ${bar.v.toFixed(3)}`;
      if (isForecast) {
        svg(
          "rect",
          {
            class: "price-fc-cap",
            fill: col,
            "fill-opacity": isPast ? 0.55 : 0.95,
            x: bx,
            y: by,
            width: bw,
            height: fixed(Math.min(2.2, tall)),
          },
          root,
        );
      }
    }

    const covered = bars[bars.length - 1].end;
    if (covered < t1) this._ribbonGap(root, covered, t1, x, height, hass);

    drawTimeTicks(root, ticks, t0, t1, x, height);

    if (
      hasForecast &&
      firstForecastBar !== bars[0] &&
      firstForecastBar.start > t0 &&
      firstForecastBar.start < t1
    ) {
      svg(
        "line",
        {
          class: "forecast-boundary",
          x1: fixed(x(firstForecastBar.start)),
          x2: fixed(x(firstForecastBar.start)),
          y1: 0,
          y2: height,
        },
        root,
      );
    }

    if (now > t0 && now < t1) {
      svg(
        "line",
        { class: "now", x1: fixed(x(now)), x2: fixed(x(now)), y1: 0, y2: height },
        root,
      );
    }

    if (hi > lo && width >= 100 && t1 > t0) {
      const extremeRuns = (target) => {
        const runs = [];
        let runStart = NaN;
        let runEnd = NaN;
        for (const bar of bars) {
          if (Math.abs(bar.v - target) <= 1e-6) {
            if (!Number.isFinite(runStart) || bar.start > runEnd + 1) {
              if (Number.isFinite(runStart)) runs.push({ start: runStart, end: runEnd });
              runStart = bar.start;
            }
            runEnd = bar.end;
          } else if (Number.isFinite(runStart)) {
            runs.push({ start: runStart, end: runEnd });
            runStart = NaN;
            runEnd = NaN;
          }
        }
        if (Number.isFinite(runStart)) runs.push({ start: runStart, end: runEnd });
        // Prefer future runs, then longer contiguous runs.
        runs.sort((a, b) => {
          const aFuture = a.end > now ? 1 : 0;
          const bFuture = b.end > now ? 1 : 0;
          if (aFuture !== bFuture) return bFuture - aFuture;
          return (b.end - b.start) - (a.end - a.start);
        });
        return runs;
      };
      const hiRuns = extremeRuns(hi);
      const loRuns = extremeRuns(lo);
      if (hiRuns.length && loRuns.length) {
        const hiText = t(hass, "overview.price.high");
        const loText = t(hass, "overview.price.low");
        const hiEl = tag("span", "ribbon-tag hi", ui.ribbon, hiText);
        const loEl = tag("span", "ribbon-tag lo", ui.ribbon, loText);
        const hiW = hiEl.offsetWidth || Math.max(hiText.length * 6.5 + 8, 30);
        const loW = loEl.offsetWidth || Math.max(loText.length * 6.5 + 8, 28);
        const pad = 2;
        const gap = 6;
        const clampLeft = (time, w) => {
          const center = ((time - t0) / (t1 - t0)) * width;
          return Math.max(pad, Math.min(width - w - pad, center - w / 2));
        };
        let match = null;
        if (hiW + loW + gap + pad * 2 <= width) {
          for (let i = 0; i < hiRuns.length && !match; i++) {
            const hiAt = (hiRuns[i].start + hiRuns[i].end) / 2;
            const hiLeft = clampLeft(hiAt, hiW);
            for (let j = 0; j < loRuns.length; j++) {
              const loAt = (loRuns[j].start + loRuns[j].end) / 2;
              const loLeft = clampLeft(loAt, loW);
              const overlaps = hiLeft < loLeft + loW + gap && loLeft < hiLeft + hiW + gap;
              if (!overlaps) {
                match = { hiAt, hiLeft, loAt, loLeft };
                break;
              }
            }
          }
        }
        if (!match) {
          hiEl.remove();
          loEl.remove();
        } else {
          hiEl.style.left = `${((match.hiLeft / width) * 100).toFixed(2)}%`;
          loEl.style.left = `${((match.loLeft / width) * 100).toFixed(2)}%`;
          const hiDot = tag("span", "ribbon-dot hi", ui.ribbon);
          hiDot.style.left = `${(((match.hiAt - t0) / (t1 - t0)) * 100).toFixed(2)}%`;
          const loDot = tag("span", "ribbon-dot lo", ui.ribbon);
          loDot.style.left = `${(((match.loAt - t0) / (t1 - t0)) * 100).toFixed(2)}%`;
        }
      }
    }

    if (hi > lo) {
      ui.priceHi.textContent = hi.toFixed(3);
      ui.priceHi.title = t(hass, "overview.price.most_expensive", { value: hi.toFixed(3) });
      ui.priceLo.textContent = lo.toFixed(3);
      ui.priceLo.title = t(hass, "overview.price.cheapest", { value: lo.toFixed(3) });
    }

    tag("span", null, ui.ribbonScale, t(hass, "overview.price.cheapest", { value: lo.toFixed(3) }));
    if (hasForecast) {
      const fcKey = tag("span", "price-fc-key", ui.ribbonScale);
      tag("i", "price-fc-sw", fcKey);
      const fcText =
        forecastFrom > t0
          ? t(hass, "overview.price.forecast_from", { time: formatTime(forecastFrom, hass) })
          : t(hass, "overview.price.forecast_only");
      tag("span", null, fcKey, fcText);
    }
    tag(
      "span",
      null,
      ui.ribbonScale,
      t(hass, "overview.price.most_expensive", { value: hi.toFixed(3) }),
    );
  }

  /** A stretch of the axis with no published price behind it. */
  _ribbonGap(root, from, to, x, height, hass) {
    const left = x(from);
    const width = Math.max(x(to) - left, 0.5);
    const cell = svg(
      "rect",
      {
        class: "price-gap",
        x: left.toFixed(1),
        y: 0,
        width: width.toFixed(1),
        height,
      },
      root,
    );
    const tip = svg("title", null, cell);
    tip.textContent = t(hass, "overview.price.gap", {
      from: formatTime(from, hass),
      to: formatTime(to, hass),
    });
  }

  _surplus(start, end, energy, hass) {
    const ui = this._ui;
    ui.surplusNote.textContent = "";
    if (!isUsable(start) || !isUsable(end)) {
      ui.surplusNote.style.display = "none";
      return;
    }
    ui.surplusNote.style.display = "";
    const icon = document.createElement("ha-icon");
    icon.setAttribute("icon", "mdi:white-balance-sunny");
    ui.surplusNote.appendChild(icon);
    const kwh = num(energy);
    const span = {
      from: formatTime(Date.parse(start.state), hass),
      to: formatTime(Date.parse(end.state), hass),
      kwh: Number.isFinite(kwh) ? kwh.toFixed(1) : "",
    };
    tag(
      "span",
      null,
      ui.surplusNote,
      Number.isFinite(kwh)
        ? t(hass, "overview.surplus.window_energy", span)
        : t(hass, "overview.surplus.window", span),
    );
  }

  /**
   * The solar figure, latched to today's highest so far.
   *
   * The window this card draws from is a rolling few hours of history plus
   * whatever forecast is still ahead, so once midday's real peak ages out of
   * that window the figure would otherwise fall back to the afternoon's lower
   * window max -- a solar number that drops as the sun goes down reads as a
   * fault. Bounding to today and latching it to the running max keeps the
   * day's actual best on screen until the day turns over, at which point it
   * has to fall since the new day hasn't produced one yet. Tomorrow's
   * forecast is excluded on purpose: this figure describes today, not a
   * preview of the plan running past midnight.
   */
  _solarDayPeak(points, now) {
    const day = new Date(now).toDateString();
    if (!this._solarPeak || this._solarPeak.day !== day) {
      this._solarPeak = { day, value: 0 };
    }
    const endOfToday = new Date(now).setHours(24, 0, 0, 0);
    const today = clipSeries(points, -Infinity, endOfToday);
    this._solarPeak.value = Math.max(this._solarPeak.value, integrate(today, endOfToday).peak);
    return this._solarPeak.value;
  }

  /**
   * Solar, battery power and SOC in one unified step-telemetry lane under the
   * same time axis as the price ribbon and deferrable loads.
   */
  _power(
    solarPoints,
    batteryPoints,
    socPoints,
    t0,
    t1,
    now,
    hass,
    fullSolarPoints,
    socState,
    solarStep,
    batteryStep,
    ticks,
  ) {
    const ui = this._ui;
    const solar = integrate(solarPoints, t1);
    const battery = integrate(batteryPoints, t1);
    const hasSolar = ui.showSolar && solarPoints.length > 0;
    const hasBattery = ui.showBattery && batteryPoints.length > 0;
    const showSoc = hasBattery && ui.showSoc && socPoints.length > 1;
    const visible = hasSolar || hasBattery;

    ui.powerSection.style.display = visible ? "" : "none";
    ui.power.style.display = visible ? "" : "none";
    ui.powerKey.textContent = "";
    ui.powerKey.style.display = visible ? "" : "none";
    if (!visible) return;

    let dischargePeak = 0;
    let chargePeak = 0;
    for (const pt of batteryPoints) {
      if (pt.v > dischargePeak) dischargePeak = pt.v;
      if (pt.v < 0 && -pt.v > chargePeak) chargePeak = -pt.v;
    }

    const solarTip = this._config.solar_entity
      ? t(hass, "overview.solar.tooltip_measured", { entity: this._config.solar_entity })
      : t(hass, "overview.solar.tooltip_forecast");
    const batteryTip = this._config.battery_entity
      ? t(hass, "overview.battery.tooltip_measured", { entity: this._config.battery_entity })
      : t(hass, "overview.battery.tooltip_plan");

    if (ui.solarItem) {
      const disp = hasSolar ? "" : "none";
      ui.solarItem.lbl.style.display = disp;
      ui.solarItem.fig.style.display = disp;
      if (hasSolar) {
        ui.solarItem.figVal.textContent = formatPower(
          this._solarDayPeak(fullSolarPoints || solarPoints, now),
        );
        ui.solarItem.lbl.title = solarTip;
        ui.solarItem.fig.title = solarTip;
      }
    }

    if (ui.dischargeItem && ui.chargeItem) {
      const disp = hasBattery ? "" : "none";
      ui.dischargeItem.lbl.style.display = disp;
      ui.dischargeItem.fig.style.display = disp;
      ui.chargeItem.lbl.style.display = disp;
      ui.chargeItem.fig.style.display = disp;
      if (hasBattery) {
        ui.dischargeItem.figVal.textContent = formatPower(dischargePeak);
        ui.chargeItem.figVal.textContent = formatPower(chargePeak);
        ui.dischargeItem.lbl.title = batteryTip;
        ui.dischargeItem.fig.title = batteryTip;
        ui.chargeItem.lbl.title = batteryTip;
        ui.chargeItem.fig.title = batteryTip;
      }
    }

    const currentSoc = isUsable(socState) ? num(socState) : NaN;
    if (ui.socItem) {
      const disp = showSoc ? "" : "none";
      ui.socItem.lbl.style.display = disp;
      ui.socItem.fig.style.display = disp;
      if (showSoc) {
        ui.socItem.figVal.textContent = Number.isFinite(currentSoc)
          ? `${Math.round(currentSoc)}%`
          : "–";
        const socTip = t(hass, "overview.tile.soc.hint");
        ui.socItem.lbl.title = socTip;
        ui.socItem.fig.title = socTip;
      }
    }

    const canvas = energyCanvasSvg({
      solar: solarPoints,
      solarStep,
      battery: batteryPoints,
      batteryStep,
      soc: socPoints,
      showSolar: hasSolar,
      showBattery: hasBattery,
      showSoc,
      bipolar: hasBattery,
      currentSoc,
      from: t0,
      to: t1,
      past: now,
      ticks,
      width: this._laneWidth(),
      height: hasBattery ? 88 : 44,
    });
    ui.powerLane.textContent = "";
    ui.powerLane.appendChild(canvas.svg);
    if (canvas.socDot) {
      const dot = tag("span", "soc-dot", ui.powerLane);
      dot.style.left = `${canvas.socDot.leftPct.toFixed(2)}%`;
      dot.style.top = `${canvas.socDot.topPct.toFixed(2)}%`;
    }
    ui.powerLane.title = hasBattery ? batteryTip : solarTip;
    this._powerEntity = hasBattery ? "sensor.battery_power" : "sensor.pv_forecast";

    const legend = [];
    if (hasSolar) legend.push(["var(--emh-solar)", t(hass, "overview.legend.solar", { energy: formatEnergy(solar.up) }), false]);
    if (hasBattery) {
      legend.push(["var(--emh-battery)", t(hass, "overview.legend.discharge", { energy: formatEnergy(battery.up) }), false]);
      legend.push(["var(--emh-accent)", t(hass, "overview.legend.charge", { energy: formatEnergy(battery.down) }), false]);
      if (showSoc) {
        legend.push(["var(--emh-s-ink)", t(hass, "overview.legend.charge_level"), true]);
      }
    }
    for (const [color, text, isLine] of legend) {
      const item = tag("span", "leg", ui.powerKey);
      tag("i", `sw${isLine ? " line" : ""}`, item).style.background = color;
      tag("span", null, item, text);
    }
  }

  _gantt(loads, t0, t1, now, hass, ticks) {
    const ui = this._ui;
    ui.gantt.textContent = "";
    const visible = loads.length > 0;
    ui.loadsSection.style.display = visible ? "" : "none";
    ui.gantt.style.display = visible ? "" : "none";
    if (!visible) return;
    for (const view of loads) {
      const row = laneRow(
        ui.gantt,
        view.name,
        view.status === "running" || view.status === "should"
          ? "var(--emh-ok)"
          : "var(--emh-surface-2)",
      );
      row.setLane(
        trackSvg({
          points: view.points,
          from: t0,
          to: t1,
          past: now,
          deadline: view.deadline,
          ticks,
          height: 18,
          labels: false,
          color: view.isEnabled ? "var(--emh-solar)" : "var(--emh-dim)",
          hass,
        }),
      );
      row.setFigure(Number.isFinite(view.ranToday) ? formatHours(view.ranToday) : "–");
      row.title = t(hass, "overview.load.tooltip");
      row.addEventListener("click", () =>
        moreInfo(this, view.find("should_run") ? view.find("should_run").entity_id : null),
      );
    }
  }

  _axis(t0, t1, hass, ticks, laneW) {
    const ui = this._ui;
    ui.axis.textContent = "";
    const span = t1 - t0;
    if (!(span > 0)) return;
    const width = laneW > 0 ? laneW : 400;
    if (!ticks || !ticks.length) {
      const start = tag("span", "tick start", ui.axis, formatTime(t0, hass));
      start.style.left = "0%";
      if (width >= 90) {
        const end = tag("span", "tick end", ui.axis, formatTime(t1, hass));
        end.style.left = "100%";
      }
      return;
    }
    const language = hass && hass.locale ? hass.locale.language : undefined;
    let lastRight = -Infinity;
    for (const tick of ticks) {
      const share = (tick.t - t0) / span;
      if (share < 0 || share > 1) continue;
      const text = tick.midnight
        ? new Date(tick.t).toLocaleDateString(language, { weekday: "short" })
        : formatHour(tick.t, hass);
      const label = tag("span", tick.midnight ? "tick strong" : "tick", ui.axis, text);
      const measured = label.offsetWidth;
      const w = measured > 0 ? measured : Math.max(text.length * 6.5, 24);
      const px = share * width;
      const leftPx = Math.max(0, Math.min(width - w, px - w / 2));
      if (leftPx < lastRight + 6) {
        label.remove();
        continue;
      }
      label.classList.add("start");
      label.style.left = `${((leftPx / width) * 100).toFixed(2)}%`;
      lastRight = leftPx + w;
    }
  }
}

EmhassOverviewCard.ticks = true;
EmhassOverviewCard.css = `
  /* One geometry for every row on the card. The lanes only mean anything read
     against each other, so the label and figure columns are declared once and
     the axis is inset by exactly those two widths. */
  .pad { --gcol-label: 82px; --gcol-figure: 58px; --gcol-gap: 10px;
         container-type: inline-size; }
  .price-row .lane { align-self: stretch; display: flex; }
  .ribbon { position: relative; flex: 1; }
  .ribbon:not(:empty) { min-height: 36px; }
  .ribbon svg { position: absolute; inset: 0; width: 100%; height: 100%;
                display: block; border-radius: 3px; }
  .ribbon-tag { position: absolute; top: 2px; font-size: .58rem; font-weight: 600;
                letter-spacing: .03em; text-transform: uppercase; line-height: 1;
                pointer-events: none; user-select: none; white-space: nowrap;
                padding: 1px 4px; border-radius: 3px;
                color: var(--primary-text-color);
                background: var(--ha-card-background, var(--card-background-color, #fff));
                border: 1px solid var(--emh-hairline); }
  .ribbon-tag.hi { border-color: var(--emh-bad); }
  .ribbon-tag.lo { border-color: var(--emh-ok); }
  .ribbon-dot { position: absolute; width: 4px; height: 4px; border-radius: 50%;
                transform: translateX(-50%); pointer-events: none;
                box-shadow: 0 0 0 1px var(--ha-card-background, var(--card-background-color, #fff)); }
  .ribbon-dot.hi { top: 0; background: var(--emh-bad); }
  .ribbon-dot.lo { bottom: 2px; background: var(--emh-ok); }
  .ribbon .price-gap { fill: var(--emh-surface-2); fill-opacity: .35; }
  .ribbon .price-forecast-zone, .ribbon .price-fc-cap { pointer-events: none; }
  .ribbon .price-hatch-stripe { fill: var(--emh-s-ink); fill-opacity: .09; }
  .ribbon .forecast-boundary { stroke: var(--emh-s-ink); stroke-opacity: .48;
                               stroke-width: 1.2; stroke-dasharray: 3 2;
                               vector-effect: non-scaling-stroke; pointer-events: none; }
  .ribbon .tick-line, .power-lane .tick-line { stroke: var(--emh-hairline); stroke-width: 1;
                                               stroke-opacity: .65;
                                               vector-effect: non-scaling-stroke;
                                               pointer-events: none; }
  .ribbon .tick-line.midnight, .power-lane .tick-line.midnight { stroke: var(--emh-dim);
                                                                 stroke-opacity: .38;
                                                                 stroke-dasharray: 2 3; }
  .ribbon .now { stroke: var(--emh-s-ink); stroke-width: 1.5;
                 vector-effect: non-scaling-stroke; }
  .scale { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
           gap: 2px 8px; font-size: .66rem;
           color: var(--emh-dim); font-variant-numeric: tabular-nums; margin-top: 4px;
           padding-left: calc(var(--gcol-label) + var(--gcol-gap));
           padding-right: calc(var(--gcol-figure) + var(--gcol-gap)); }
  .scale .price-fc-key { display: inline-flex; align-items: center; gap: 5px; }
  .scale .price-fc-sw { width: 12px; height: 8px; border-radius: 2px; flex: 0 0 auto;
                        box-sizing: border-box;
                        background: repeating-linear-gradient(
                          -45deg,
                          color-mix(in srgb, var(--emh-dim) 42%, transparent) 0 1.5px,
                          color-mix(in srgb, var(--emh-dim) 14%, transparent) 1.5px 4px
                        );
                        border: 1px solid color-mix(in srgb, var(--emh-dim) 35%, transparent);
                        border-top: 2px solid color-mix(in srgb, var(--emh-dim) 90%, transparent); }
  .surplus { display: flex; align-items: center; gap: 6px; font-size: .78rem;
             font-weight: 500; color: var(--emh-solar); margin-top: 10px; }
  .surplus ha-icon { --mdc-icon-size: 16px; }
  .surplus.tap { cursor: pointer; }
  .surplus.tap:hover { opacity: .8; }
  .gantt { display: grid; gap: 6px; }
  .grow-row { display: flex; align-items: center; gap: var(--gcol-gap);
              cursor: pointer; border-radius: 6px; padding: 2px 0;
              transition: background 160ms var(--emh-ease); }
  .grow-row:hover { background: var(--emh-surface); }
  .glabel { flex: 0 0 var(--gcol-label); display: flex; align-items: center;
            gap: 6px; font-size: .74rem; color: var(--emh-dim); min-width: 0; }
  .glabel span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .gdot { width: 7px; height: 7px; border-radius: 2px; flex: 0 0 auto; }
  .gdot.line { width: 9px; height: 2px; border-radius: 1px; }
  .lane { flex: 1; min-width: 0; }
  .power-row { display: flex; align-items: center; gap: var(--gcol-gap); }
  .power-labels { flex: 0 0 var(--gcol-label); display: flex; flex-direction: column;
                  gap: 4px; min-width: 0; }
  .power-item { display: flex; align-items: center; gap: 6px; font-size: .72rem;
                color: var(--emh-dim); line-height: 1.3; min-width: 0; }
  .power-item span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .power-item.tap, .power-fig.tap { cursor: pointer; }
  .power-item.tap:hover, .power-fig.tap:hover { opacity: .8; }
  .power-lane { position: relative; cursor: pointer; }
  .power-lane svg { width: 100%; display: block; overflow: visible; }
  .power-lane .zero { stroke: var(--emh-hairline); stroke-width: 1;
                      vector-effect: non-scaling-stroke; }
  .power-lane .cap { fill: none; stroke-width: 2; stroke-linejoin: round;
                     stroke-linecap: butt; vector-effect: non-scaling-stroke; }
  .power-lane .soc-halo { fill: none; stroke: var(--ha-card-background, var(--card-background-color, #fff));
                          stroke-width: 4; stroke-opacity: .72; stroke-linejoin: round;
                          stroke-linecap: round; vector-effect: non-scaling-stroke; }
  .power-lane .soc-line { fill: none; stroke: var(--emh-s-ink); stroke-width: 1.75;
                          stroke-opacity: .9; stroke-linejoin: round; stroke-linecap: round;
                          vector-effect: non-scaling-stroke; }
  .power-lane .now { stroke: var(--emh-s-ink); stroke-width: 1.5;
                     vector-effect: non-scaling-stroke; }
  .power-lane .soc-dot { position: absolute; width: 6px; height: 6px; border-radius: 50%;
                         background: var(--emh-s-ink); pointer-events: none;
                         transform: translate(-50%, -50%);
                         box-shadow: 0 0 0 1.5px var(--ha-card-background, var(--card-background-color, #fff)); }
  .power-figs { flex: 0 0 var(--gcol-figure); display: flex; flex-direction: column;
                gap: 4px; text-align: right; font-size: .72rem; font-weight: 600;
                font-variant-numeric: tabular-nums; line-height: 1.3; }
  .power-fig.c-solar { color: var(--emh-solar); }
  .power-fig.c-battery { color: var(--emh-battery); }
  .power-fig.c-charge { color: var(--emh-accent); }
  .power-fig.c-soc { color: var(--emh-dim); font-weight: 500; }
  .power-fig .fig-name { display: none; color: var(--emh-dim); font-weight: 400; }
  .ghours { flex: 0 0 var(--gcol-figure); text-align: right; font-size: .76rem;
            font-weight: 600; color: var(--primary-text-color);
            font-variant-numeric: tabular-nums; }
  .price-figs { display: flex; flex-direction: column; align-items: flex-end; gap: 1px;
                line-height: 1.15; }
  .price-figs .price-now { font-size: .76rem; font-weight: 600;
                           color: var(--primary-text-color); }
  .price-figs .price-ext { font-size: .64rem; font-weight: 600; }
  .price-figs .price-ext:empty { display: none; }
  .price-figs .price-ext.hi { color: var(--emh-bad); }
  .price-figs .price-ext.lo { color: var(--emh-ok); }
  .axis { position: relative; height: 16px; font-size: .66rem;
          color: var(--emh-dim); font-variant-numeric: tabular-nums; margin-top: 6px;
          margin-left: calc(var(--gcol-label) + var(--gcol-gap));
          margin-right: calc(var(--gcol-figure) + var(--gcol-gap)); }
  .axis .tick { position: absolute; top: 0; transform: translateX(-50%);
                white-space: nowrap; line-height: 16px; }
  .axis .tick.start { transform: none; }
  .axis .tick.end { transform: translateX(-100%); }
  .axis .tick.strong { color: var(--emh-s-ink); font-weight: 600; }
  .key { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 8px;
         font-size: .7rem; color: var(--emh-dim);
         padding-left: calc(var(--gcol-label) + var(--gcol-gap)); }
  .key .leg { display: inline-flex; align-items: center; gap: 5px; }
  .key .sw { width: 8px; height: 8px; border-radius: 2px; }
  .key .sw.line { height: 2px; width: 10px; border-radius: 1px; }

  @container (max-width: 440px) {
    .grow-row { flex-wrap: wrap; row-gap: 4px; }
    .glabel { flex: 1 1 0; order: 1; }
    .ghours { flex: 0 0 auto; order: 2; }
    .price-figs { flex-direction: row; align-items: baseline; gap: 6px; }
    .grow-row .lane { flex: 0 0 100%; order: 3; }
    .scale { padding-left: 0; padding-right: 0; }
    .power-row { flex-wrap: wrap; row-gap: 6px; }
    .power-labels { display: none; }
    .power-figs { flex: 0 0 100%; order: 1; flex-direction: row; flex-wrap: wrap;
                  justify-content: flex-start; gap: 4px 12px; text-align: left; }
    .power-fig { display: inline-flex; align-items: center; gap: 4px; }
    .power-fig .fig-name { display: inline; }
    .power-fig::before { content: ""; width: 7px; height: 7px; border-radius: 2px;
                         background: currentColor; flex: 0 0 auto; }
    .power-fig.c-soc::before { width: 9px; height: 2px; border-radius: 1px;
                               background: var(--emh-s-ink); }
    .power-lane { flex: 0 0 100%; order: 2; }
    .key { padding-left: 0; }
    .axis { margin-left: 0; margin-right: 0; }
  }
`;

/* ------------------------------------------------- overview visual editor */

function overviewLabels(hass) {
  const labels = {
    title: t(hass, "overview.editor.title"),
    history_hours: t(hass, "overview.editor.history_hours"),
    horizon_hours: t(hass, "overview.editor.horizon_hours"),
    solar_entity: t(hass, "overview.editor.solar_entity"),
    battery_entity: t(hass, "overview.editor.battery_entity"),
    invert_battery: t(hass, "overview.editor.invert_battery"),
  };
  for (const section of OVERVIEW_SECTIONS) labels[section[0]] = section[1](hass);
  for (let i = 1; i <= TILE_DEFAULTS.length; i++) {
    labels[`tile_${i}`] = t(hass, "overview.editor.box", { n: i });
  }
  return labels;
}

function overviewHelpers(hass) {
  const helpers = {
    history_hours: t(hass, "overview.editor.history_hours_helper"),
    horizon_hours: t(hass, "overview.editor.horizon_hours_helper"),
    solar_entity: t(hass, "overview.editor.solar_entity_helper"),
    battery_entity: t(hass, "overview.editor.battery_entity_helper"),
    invert_battery: t(hass, "overview.editor.invert_battery_helper"),
  };
  for (const section of OVERVIEW_SECTIONS) helpers[section[0]] = section[2](hass);
  return helpers;
}

function overviewSchema(hass) {
  const tileOptions = TILE_ORDER.map((key) => ({
    value: key,
    label: TILE_METRICS[key].label(hass),
  }));
  return [
    { name: "title", selector: { text: {} } },
    sectionGrid(OVERVIEW_SECTIONS.map((section) => [section[0]])),
    // Folded away by default: the window and the six dropdowns are worth having,
    // but not worth being the first thing between the title and the switches.
    {
      name: "",
      type: "expandable",
      title: t(hass, "overview.editor.window_section"),
      icon: "mdi:history",
      schema: [
        {
          name: "",
          type: "grid",
          column_min_width: "200px",
          schema: [
            {
              name: "history_hours",
              selector: { number: { min: 0, max: 12, step: 0.5, mode: "box", unit_of_measurement: "h" } },
            },
            {
              name: "horizon_hours",
              selector: { number: { min: 0, max: 72, step: 1, mode: "box", unit_of_measurement: "h" } },
            },
          ],
        },
        { name: "solar_entity", selector: { entity: { domain: "sensor" } } },
        { name: "battery_entity", selector: { entity: { domain: "sensor" } } },
        { name: "invert_battery", selector: { boolean: {} } },
      ],
    },
    {
      name: "",
      type: "expandable",
      title: t(hass, "overview.editor.boxes_section"),
      icon: "mdi:view-grid-outline",
      schema: [
        {
          name: "",
          type: "grid",
          column_min_width: "220px",
          schema: TILE_DEFAULTS.map((_default, index) => ({
            name: `tile_${index + 1}`,
            selector: { select: { mode: "dropdown", options: tileOptions } },
          })),
        },
      ],
    },
  ];
}

/** Which parts of the overview card to draw, and what its boxes carry. */
class EmhassOverviewCardEditor extends CardEditor {
  get labels() {
    return overviewLabels(this._hass);
  }

  get helpers() {
    return overviewHelpers(this._hass);
  }

  schema(hass) {
    return overviewSchema(hass);
  }

  data() {
    const data = { title: this._config.title || "" };
    for (const section of OVERVIEW_SECTIONS) {
      data[section[0]] = showsSection(this._config, section[0]);
    }
    for (let i = 1; i <= TILE_DEFAULTS.length; i++) {
      data[`tile_${i}`] = tileMetric(this._config, i);
    }
    const hours = Number(this._config.history_hours);
    data.history_hours = Number.isFinite(hours) ? hours : DEFAULT_HISTORY_HOURS;
    const ahead = Number(this._config.horizon_hours);
    data.horizon_hours = Number.isFinite(ahead) && ahead > 0 ? ahead : 0;
    data.invert_battery = this._config.invert_battery === true;
    // Left out rather than set empty: an entity selector reads "" as a
    // selection that does not exist and clears itself on the next keystroke.
    if (this._config.solar_entity) data.solar_entity = this._config.solar_entity;
    if (this._config.battery_entity) data.battery_entity = this._config.battery_entity;
    return data;
  }

  clean(config) {
    cleanSections(config, OVERVIEW_SECTIONS);
    for (let i = 1; i <= TILE_DEFAULTS.length; i++) {
      if (config[`tile_${i}`] === TILE_DEFAULTS[i - 1]) delete config[`tile_${i}`];
    }
    if (!config.title) delete config.title;
    if (!config.solar_entity) delete config.solar_entity;
    if (!config.battery_entity) delete config.battery_entity;
    if (config.invert_battery !== true) delete config.invert_battery;
    if (
      config.history_hours === undefined ||
      Number(config.history_hours) === DEFAULT_HISTORY_HOURS
    ) {
      delete config.history_hours;
    }
    if (!(Number(config.horizon_hours) > 0)) delete config.horizon_hours;
    return config;
  }
}

customElements.define("emhass-overview-card", EmhassOverviewCard);
customElements.define("emhass-overview-card-editor", EmhassOverviewCardEditor);

window.customCards = window.customCards || [];
window.customCards.push(
  {
    type: "emhass-overview-card",
    name: "EMHASS Companion overview",
    description: "Prices, solar, the battery and every load on one shared time axis.",
    preview: true,
    documentationURL: "https://github.com/smefa/emhass-ha-companion",
  },
);
