/**
 * Status and plan graphs for a site with several batteries or inverters.
 *
 * The other cards show the fleet as one composite battery. This one opens it
 * up: each battery's level, planned power and energy today, each inverter's
 * planned output, and one line per battery on the charts. Every part can be
 * switched off, like the other cards.
 */

import {
  CardEditor,
  LiveCard,
  cleanSections,
  clipSeries,
  findHub,
  formatEnergy,
  formatHour,
  formatPower,
  hourTicks,
  isUsable,
  loadHaForm,
  moreInfo,
  niceScale,
  num,
  sectionGrid,
  series,
  stateOf,
  statTile,
  svg,
  tag,
  valueBox,
} from "./emhass-core.js?v=__VERSION__";

const PLATFORM = "emhass_companion";

// Fixed, not theme variables: lines for neighbouring batteries have to stay
// apart, and the energy dashboard's colours are tuned for four fixed roles.
const LINE_COLORS = ["#1e88e5", "#e5732b", "#0a9a82", "#c2468f", "#7e57c2", "#9e9d24"];

/** Power below this is idle, not charging or discharging (matches the executor). */
const IDLE_W = 25;

/* ------------------------------------------------------------------- data */

/**
 * Everything the card draws, read from the hub's per-battery and per-inverter
 * entities. Those share one translation key per kind, so `findHub` (one entity
 * per key) cannot find them: they are told apart by their id attributes.
 */
function fleetView(hass, hub) {
  const registry = hass.entities || {};
  const batteries = new Map();
  const inverters = new Map();
  const control = new Map();
  let opposing = null;

  const battery = (id) => {
    if (!batteries.has(id)) batteries.set(id, { id, name: id });
    return batteries.get(id);
  };

  for (const entityId of Object.keys(registry)) {
    const entry = registry[entityId];
    if (entry.platform !== PLATFORM) continue;
    const stateObj = stateOf(hass, entityId);
    const attrs = stateObj && stateObj.attributes ? stateObj.attributes : {};
    switch (entry.translation_key) {
      case "fleet_battery_power": {
        if (!attrs.battery_id) break;
        const row = battery(attrs.battery_id);
        row.name = attrs.battery_name || row.name;
        row.inverterId = attrs.inverter_id || null;
        row.powerEntity = entityId;
        row.power = isUsable(stateObj) ? num(stateObj) : NaN;
        row.action = attrs.action || null;
        row.advisoryOnly = attrs.advisory_only === true;
        row.powerSeries = series(stateObj);
        break;
      }
      case "fleet_battery_soc": {
        if (!attrs.battery_id) break;
        const row = battery(attrs.battery_id);
        row.name = attrs.battery_name || row.name;
        row.socEntity = entityId;
        row.plannedSoc = isUsable(stateObj) ? num(stateObj) : NaN;
        row.capacityWh = Number(attrs.capacity_wh);
        row.socSeries = series(stateObj);
        const measured = attrs.measured_entity ? stateOf(hass, attrs.measured_entity) : null;
        row.measuredSoc = isUsable(measured) ? num(measured) : NaN;
        break;
      }
      case "fleet_battery_control":
        if (attrs.battery_id) control.set(attrs.battery_id, stateObj);
        break;
      case "fleet_inverter_power": {
        if (!attrs.inverter_id) break;
        inverters.set(attrs.inverter_id, {
          id: attrs.inverter_id,
          name: attrs.inverter_name || attrs.inverter_id,
          entity: entityId,
          power: isUsable(stateObj) ? num(stateObj) : NaN,
          pv: Number(attrs.pv_power_w),
          powerSeries: series(stateObj),
        });
        break;
      }
      case "fleet_opposing_flow":
        opposing = { entity: entityId, state: stateObj, attrs };
        break;
      default:
        break;
    }
  }

  const savings = stateOf(hass, hub["sensor.savings_today"]);
  const today = savings && savings.attributes && Array.isArray(savings.attributes.batteries)
    ? savings.attributes.batteries
    : [];
  for (const entry of today) {
    const row = batteries.get(entry.id);
    if (!row) continue;
    row.chargedKwh = Number(entry.charged_kwh);
    row.dischargedKwh = Number(entry.discharged_kwh);
  }

  const master = stateOf(hass, hub["switch.control_enabled"]);
  const list = [...batteries.values()].sort((a, b) => a.name.localeCompare(b.name));
  list.forEach((row, index) => {
    row.color = LINE_COLORS[index % LINE_COLORS.length];
    // A battery without a switch of its own follows the master switch.
    const gate = control.get(row.id) || master;
    row.controlOn = gate ? gate.state === "on" : null;
  });

  const sumOf = (rows, pick) => {
    const values = rows.map(pick).filter(Number.isFinite);
    return values.length ? values.reduce((a, b) => a + b, 0) : NaN;
  };
  // Capacity-weighted, the same mean the rest of the integration reports.
  let weighted = NaN;
  const sized = list.filter((row) => Number.isFinite(row.plannedSoc) && row.capacityWh > 0);
  if (sized.length) {
    const total = sized.reduce((sum, row) => sum + row.capacityWh, 0);
    weighted = sized.reduce((sum, row) => sum + row.plannedSoc * row.capacityWh, 0) / total;
  }

  return {
    batteries: list,
    inverters: [...inverters.values()].sort((a, b) => a.name.localeCompare(b.name)),
    summary: {
      batteryPower: sumOf(list, (row) => row.power),
      inverterPower: sumOf([...inverters.values()], (row) => row.power),
      soc: weighted,
    },
    opposing: opposing
      ? {
          entity: opposing.entity,
          watts: isUsable(opposing.state) ? num(opposing.state) : NaN,
          count: Number(opposing.attrs.flagged_count) || 0,
          warnings: Array.isArray(opposing.attrs.warnings) ? opposing.attrs.warnings : [],
        }
      : null,
  };
}

/** The plan sign convention is positive = discharging; this is the display one. */
function describePower(watts, action) {
  if (!Number.isFinite(watts)) return { text: "–", kind: "unknown" };
  if (action === "held") return { text: "Held", kind: "held" };
  if (Math.abs(watts) <= IDLE_W) return { text: "Idle", kind: "idle" };
  return watts < 0
    ? { text: `Charging ${formatPower(-watts)}`, kind: "charge" }
    : { text: `Discharging ${formatPower(watts)}`, kind: "discharge" };
}

/* ----------------------------------------------------------------- charts */

/**
 * Lines for several series on one shared time axis. The labels are HTML, laid
 * over an SVG stretched to the card's width, so they stay a readable size.
 */
function lineChart({ lines, now, hours, yFixed, yFormat, stepped, zero }) {
  const wrap = tag("div", "chart-frame");
  const t0 = now - 3600000;
  let t1 = now + hours * 3600000;
  const kept = lines.map((line) => ({ ...line, points: clipSeries(line.points, t0, t1) }));
  const ends = kept.map((line) => (line.points.length ? line.points[line.points.length - 1].t : t0));
  t1 = Math.max(t0 + 3600000, Math.min(t1, Math.max(...ends, t0)));

  let lo = 0;
  let hi = 1;
  if (yFixed) {
    [lo, hi] = yFixed;
  } else {
    const values = kept.flatMap((line) => line.points.map((point) => point.v));
    const scale = niceScale(Math.min(0, ...values), Math.max(0, ...values), 4);
    lo = scale.lo;
    hi = scale.hi;
  }

  const yAxis = tag("div", "y-axis", wrap);
  tag("span", "", yAxis, yFormat(hi));
  tag("span", "", yAxis, yFormat(lo));

  const height = 140;
  const root = svg("svg", { viewBox: `0 0 1000 ${height}`, preserveAspectRatio: "none", role: "img" });
  root.style.height = `${height}px`;
  const x = (t) => ((t - t0) / (t1 - t0 || 1)) * 1000;
  const y = (v) => height - ((v - lo) / (hi - lo || 1)) * height;

  svg("line", { x1: 0, x2: 1000, y1: height, y2: height, stroke: "var(--emh-hairline)", "stroke-width": 1 }, root);
  if (zero && lo < 0) {
    svg("line", {
      x1: 0, x2: 1000, y1: y(0), y2: y(0), stroke: "var(--emh-dim)",
      "stroke-width": 1, "stroke-dasharray": "3 3", "vector-effect": "non-scaling-stroke",
    }, root);
  }
  svg("line", {
    x1: x(now), x2: x(now), y1: 0, y2: height, stroke: "var(--emh-dim)",
    "stroke-width": 1, "stroke-dasharray": "2 3", "vector-effect": "non-scaling-stroke",
  }, root);

  for (const line of kept) {
    if (!line.points.length) continue;
    let d = "";
    line.points.forEach((point, index) => {
      if (index === 0) d += `M${x(point.t).toFixed(1)} ${y(point.v).toFixed(1)}`;
      else if (stepped) d += ` H${x(point.t).toFixed(1)} V${y(point.v).toFixed(1)}`;
      else d += ` L${x(point.t).toFixed(1)} ${y(point.v).toFixed(1)}`;
    });
    // Held for the last interval, so a stepped line does not stop short.
    if (stepped) d += ` H${x(t1).toFixed(1)}`;
    svg("path", {
      d, fill: "none", stroke: line.color, "stroke-width": 2,
      "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke",
    }, root);
  }
  tag("div", "plot", wrap).appendChild(root);

  const xAxis = tag("div", "x-axis", wrap);
  for (const tick of hourTicks(t0, t1, 6)) {
    const label = tag("span", "x-tick", xAxis, formatHour(tick.t));
    const pct = ((tick.t - t0) / (t1 - t0 || 1)) * 100;
    label.style.left = `${pct}%`;
    if (pct <= 6) label.classList.add("start");
    else if (pct >= 94) label.classList.add("end");
  }
  return wrap;
}

function legend(parent, entries) {
  const row = tag("div", "legend", parent);
  for (const entry of entries) {
    const chip = tag("span", "chip", row, entry.name);
    chip.style.color = entry.color;
  }
  return row;
}

/* ------------------------------------------------------------------- card */

const FLEET_SECTIONS = [
  ["show_summary", "Fleet summary", "Combined battery power, charge level and inverter output right now"],
  ["show_warnings", "Warnings", "Batteries working against each other, and other plan warnings"],
  ["show_batteries", "Batteries", "One row per battery: level, planned power, energy today and control"],
  ["show_inverters", "Inverters", "One row per inverter: planned AC output and the solar it carries"],
  ["show_soc_chart", "Charge level chart", "The planned level of every battery"],
  ["show_power_chart", "Power chart", "The planned charge and discharge of every battery"],
  ["show_inverter_chart", "Inverter chart", "The planned AC output of every inverter"],
];

const FLEET_LABELS = {};
const FLEET_HELPERS = {};
for (const section of FLEET_SECTIONS) {
  FLEET_LABELS[section[0]] = section[1];
  FLEET_HELPERS[section[0]] = section[2];
}
const FLEET_KEYS = FLEET_SECTIONS.map((section) => section[0]);
const FLEET_OFF_BY_DEFAULT = new Set(["show_inverter_chart"]);
FLEET_LABELS.order = "Order";
FLEET_HELPERS.order = "Drag to change the order the sections appear in";

/** The configured `order`, with unknown keys dropped and missing ones appended. */
function fleetOrder(config) {
  const wanted = config && Array.isArray(config.order) ? config.order : [];
  const order = [];
  for (const key of wanted) if (FLEET_KEYS.includes(key) && !order.includes(key)) order.push(key);
  for (const key of FLEET_KEYS) if (!order.includes(key)) order.push(key);
  return order;
}

function showsFleetSection(config, key) {
  const value = config ? config[key] : undefined;
  if (value === undefined) return !FLEET_OFF_BY_DEFAULT.has(key);
  return value !== false;
}

class EmhassFleetCard extends LiveCard {
  static getStubConfig() {
    return { type: "custom:emhass-fleet-card" };
  }

  static async getConfigElement() {
    await loadHaForm();
    return document.createElement("emhass-fleet-card-editor");
  }

  getCardSize() {
    const layout = this._layout || {};
    let size = 1;
    if (layout.summary) size += 1;
    if (layout.batteries) size += 3;
    if (layout.inverters) size += 2;
    if (layout.socChart) size += 3;
    if (layout.powerChart) size += 3;
    if (layout.inverterChart) size += 3;
    return size;
  }

  build(card) {
    const ui = {};
    this._ui = ui;
    const config = this._config;
    this._layout = {
      summary: showsFleetSection(config, "show_summary"),
      batteries: showsFleetSection(config, "show_batteries"),
      inverters: showsFleetSection(config, "show_inverters"),
      socChart: showsFleetSection(config, "show_soc_chart"),
      powerChart: showsFleetSection(config, "show_power_chart"),
      inverterChart: showsFleetSection(config, "show_inverter_chart"),
      warnings: showsFleetSection(config, "show_warnings"),
    };
    const layout = this._layout;
    const slots = {};

    const pad = tag("div", "pad", card);
    ui.title = tag("div", "name", pad, config.title || "Batteries and inverters");
    ui.empty = tag(
      "div",
      "hint",
      pad,
      "Nothing to show yet. This card needs a site with two or more batteries or inverters.",
    );

    ui.body = tag("div", "body", pad);
    for (const key of fleetOrder(config)) slots[key] = tag("div", "slot", ui.body);
    if (layout.summary) {
      ui.summaryWrap = tag("div", "stats", slots.show_summary);
      ui.batteryPowerTile = statTile(ui.summaryWrap, "Battery power now");
      ui.socTile = statTile(ui.summaryWrap, "Charge level");
      ui.socTile.title = "The planned level of all batteries together, weighted by their capacity.";
      ui.inverterPowerTile = statTile(ui.summaryWrap, "Inverter output now");
    }
    if (layout.warnings) {
      ui.warnings = tag("div", "fleet-warn", slots.show_warnings);
      ui.warnings.style.display = "none";
    }
    ui.batterySection = layout.batteries ? tag("div", "section", slots.show_batteries, "Batteries") : null;
    ui.batteryRows = layout.batteries ? tag("div", "units", slots.show_batteries) : null;
    ui.inverterSection = layout.inverters ? tag("div", "section", slots.show_inverters, "Inverters") : null;
    ui.inverterRows = layout.inverters ? tag("div", "stats inverters", slots.show_inverters) : null;
    ui.chartSlots = {
      soc: slots.show_soc_chart,
      power: slots.show_power_chart,
      inverter: slots.show_inverter_chart,
    };
  }

  update(hass) {
    const ui = this._ui;
    const layout = this._layout;
    const hub = findHub(hass);
    const view = fleetView(hass, hub);
    const found = view.batteries.length > 0 || view.inverters.length > 0;
    ui.empty.style.display = found ? "none" : "";
    ui.body.style.display = found ? "" : "none";
    if (!found) return;

    if (layout.summary) {
      const power = describePower(view.summary.batteryPower, null);
      const flow = Math.abs(view.summary.batteryPower);
      ui.batteryPowerTile.set(
        power.kind === "charge" ? `↑ ${formatPower(flow)}` : power.kind === "discharge" ? `↓ ${formatPower(flow)}` : power.text,
        "Battery power",
      );
      ui.socTile.set(Number.isFinite(view.summary.soc) ? `${view.summary.soc.toFixed(0)}%` : "–");
      ui.inverterPowerTile.set(formatPower(view.summary.inverterPower));
    }

    if (layout.warnings) this._renderWarnings(view.opposing);

    if (layout.batteries) {
      ui.batterySection.style.display = view.batteries.length ? "" : "none";
      this._renderBatteries(view.batteries);
    }
    if (layout.inverters) {
      ui.inverterSection.style.display = view.inverters.length ? "" : "none";
      this._renderInverters(view.inverters);
    }
    this._renderCharts(view);
  }

  _renderWarnings(opposing) {
    const node = this._ui.warnings;
    const messages = [];
    if (opposing && opposing.count > 0) {
      messages.push(
        `One battery charges while another discharges in ${opposing.count} planned interval${opposing.count === 1 ? "" : "s"}. Those intervals are held idle rather than sent to the batteries.`,
      );
    }
    if (opposing) messages.push(...opposing.warnings);
    node.style.display = messages.length ? "" : "none";
    node.textContent = messages.join(" ");
    node.onclick = opposing ? () => moreInfo(this, opposing.entity) : null;
  }

  _renderBatteries(batteries) {
    const host = this._ui.batteryRows;
    const key = JSON.stringify(batteries.map((row) => [row.id, row.name]));
    if (this._ui.batteryKey !== key) {
      this._ui.batteryKey = key;
      host.textContent = "";
      this._ui.batteryNodes = batteries.map((row) => {
        const box = tag("div", "unit", host);
        const head = tag("div", "unit-head", box);
        const dot = tag("span", "unit-dot", head);
        dot.style.background = row.color;
        const name = tag("span", "unit-name", head, row.name);
        const state = tag("span", "unit-pill", head, "");
        const meter = tag("div", "meter", box);
        const fill = tag("div", "fill", meter);
        fill.style.background = row.color;
        const facts = tag("div", "unit-facts", box);
        const level = tag("span", "", facts);
        const today = tag("span", "", facts);
        const gate = tag("span", "gate", facts);
        name.classList.add("tap");
        name.addEventListener("click", () => {
          const target = this._ui.batteryTargets && this._ui.batteryTargets[row.id];
          if (target) moreInfo(this, target);
        });
        return { id: row.id, state, fill, level, today, gate };
      });
    }
    this._ui.batteryTargets = {};
    batteries.forEach((row, index) => {
      const node = this._ui.batteryNodes[index];
      this._ui.batteryTargets[row.id] = row.powerEntity || row.socEntity;
      const power = describePower(row.power, row.action);
      node.state.textContent = power.text;
      node.state.className = `unit-pill ${power.kind}`;
      const soc = Number.isFinite(row.measuredSoc) ? row.measuredSoc : row.plannedSoc;
      node.fill.style.width = `${Number.isFinite(soc) ? Math.min(Math.max(soc, 0), 100) : 0}%`;
      const live = Number.isFinite(row.measuredSoc);
      node.level.textContent = Number.isFinite(soc)
        ? `${soc.toFixed(0)}% ${live ? "now" : "planned"}${live && Number.isFinite(row.plannedSoc) ? ` · plan ${row.plannedSoc.toFixed(0)}%` : ""}`
        : "Level unknown";
      node.today.textContent =
        Number.isFinite(row.chargedKwh) || Number.isFinite(row.dischargedKwh)
          ? `↑ ${formatEnergy(row.chargedKwh)} · ↓ ${formatEnergy(row.dischargedKwh)} today`
          : "";
      if (row.controlOn === null) {
        node.gate.textContent = "";
      } else {
        node.gate.textContent = row.controlOn && !row.advisoryOnly ? "Control on" : "Advisory only";
        node.gate.title = row.advisoryOnly
          ? "This plan is shown but not sent to the battery."
          : row.controlOn
            ? "The plan is sent to this battery."
            : "Control is off. Turn it on with the control switch.";
      }
    });
  }

  _renderInverters(inverters) {
    const host = this._ui.inverterRows;
    const key = JSON.stringify(inverters.map((row) => [row.id, row.name]));
    if (this._ui.inverterKey !== key) {
      this._ui.inverterKey = key;
      host.textContent = "";
      this._ui.inverterNodes = inverters.map((row) => {
        const box = valueBox(host, row.name, "Planned AC output now, and the solar it carries.");
        box.classList.add("tap");
        box.addEventListener("click", () => moreInfo(this, row.entity));
        return box;
      });
    }
    inverters.forEach((row, index) => {
      const solar = Number.isFinite(row.pv) ? `Solar ${formatPower(row.pv)}` : "";
      this._ui.inverterNodes[index].set(formatPower(row.power), solar);
    });
  }

  _renderCharts(view) {
    const ui = this._ui;
    const layout = this._layout;
    const wanted = [];
    if (layout.socChart && view.batteries.some((row) => row.socSeries.length)) wanted.push("soc");
    if (layout.powerChart && view.batteries.some((row) => row.powerSeries.length)) wanted.push("power");
    if (layout.inverterChart && view.inverters.some((row) => row.powerSeries.length)) wanted.push("inverter");

    // Rebuilt only when the data moved: a chart redraw on every state push is
    // wasted work, and the plan only changes a few times an hour.
    const stamp = JSON.stringify([
      wanted,
      view.batteries.map((row) => [row.id, row.name, row.powerSeries.length, row.socSeries.length,
        row.powerSeries[0] && row.powerSeries[0].v, row.socSeries[0] && row.socSeries[0].v]),
      view.inverters.map((row) => [row.id, row.powerSeries.length, row.powerSeries[0] && row.powerSeries[0].v]),
      Math.floor(Date.now() / 300000),
    ]);
    if (ui.chartStamp === stamp) return;
    ui.chartStamp = stamp;
    for (const slot of Object.values(ui.chartSlots)) slot.textContent = "";
    const now = Date.now();

    if (wanted.includes("soc")) {
      tag("div", "section", ui.chartSlots.soc, "Charge level");
      const lines = view.batteries.map((row) => ({ name: row.name, color: row.color, points: row.socSeries }));
      ui.chartSlots.soc.appendChild(
        lineChart({ lines, now, hours: 24, yFixed: [0, 100], yFormat: (v) => `${Math.round(v)}%`, stepped: false }),
      );
      legend(ui.chartSlots.soc, lines);
    }
    if (wanted.includes("power")) {
      tag("div", "section", ui.chartSlots.power, "Planned power (above zero charges, below discharges)");
      // The plan stores discharge as positive; flipped so a charge reads upward.
      const lines = view.batteries.map((row) => ({
        name: row.name,
        color: row.color,
        points: row.powerSeries.map((point) => ({ t: point.t, v: -point.v })),
      }));
      ui.chartSlots.power.appendChild(
        lineChart({ lines, now, hours: 24, yFormat: formatPower, stepped: true, zero: true }),
      );
      legend(ui.chartSlots.power, lines);
    }
    if (wanted.includes("inverter")) {
      tag("div", "section", ui.chartSlots.inverter, "Inverter output");
      const lines = view.inverters.map((row, index) => ({
        name: row.name,
        color: LINE_COLORS[index % LINE_COLORS.length],
        points: row.powerSeries,
      }));
      ui.chartSlots.inverter.appendChild(
        lineChart({ lines, now, hours: 24, yFormat: formatPower, stepped: true, zero: true }),
      );
      legend(ui.chartSlots.inverter, lines);
    }
  }
}

EmhassFleetCard.ticks = true;
EmhassFleetCard.css = `
  .name { margin-bottom: 8px; }
  .hint { color: var(--emh-dim); font-size: .82rem; }
  .fleet-warn { margin-top: 10px; padding: 8px 10px; border-radius: 8px; font-size: .78rem;
          border-left: 2px solid var(--emh-warn);
          background: color-mix(in srgb, var(--emh-warn) 12%, transparent); cursor: pointer; }

  .units { display: grid; gap: 0; }
  .inverters { grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); }
  .inverters .stat .k { white-space: normal; line-height: 1.25; }
  .unit { padding: 10px 0; background: transparent; }
  .unit + .unit { border-top: 1px solid var(--emh-hairline); }
  .unit-head { display: flex; align-items: center; gap: 8px; }
  .unit-name { flex: 1; min-width: 0; font-weight: 600; font-size: .92rem;
              letter-spacing: -.01em; overflow: hidden;
              text-overflow: ellipsis; white-space: nowrap; }
  .tap { cursor: pointer; }
  .unit-dot { width: 8px; height: 8px; border-radius: 2px; flex: 0 0 auto; }
  .unit-pill { font-size: .7rem; font-weight: 600; padding: 2px 9px; border-radius: 999px;
          background: var(--emh-surface); color: var(--emh-dim); white-space: nowrap; }
  .unit-pill.charge { color: var(--emh-ok);
          background: color-mix(in srgb, var(--emh-ok) 14%, transparent); }
  .unit-pill.discharge { color: var(--emh-battery);
          background: color-mix(in srgb, var(--emh-battery) 14%, transparent); }
  .unit-pill.held { color: var(--emh-warn);
          background: color-mix(in srgb, var(--emh-warn) 14%, transparent); }
  .meter { height: 6px; border-radius: 999px; margin: 8px 0 6px 0; overflow: hidden;
           background: var(--emh-surface-2); }
  .fill { height: 100%; border-radius: 999px; transition: width 400ms var(--emh-ease); }
  .unit-facts { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: .74rem;
                color: var(--emh-dim); font-variant-numeric: tabular-nums; }

  .chip { display: inline-flex; align-items: center; gap: 6px; font-size: .72rem;
          color: var(--emh-dim); }
  .chip::before { content: ""; width: 10px; height: 2px; border-radius: 1px; background: currentColor; }
  .legend { display: flex; flex-wrap: wrap; gap: 4px 16px; margin-top: 8px; }

  .chart-frame { display: grid; grid-template-columns: auto minmax(0, 1fr);
                 column-gap: 8px; align-items: stretch; }
  .y-axis { grid-column: 1; grid-row: 1; display: flex; flex-direction: column;
            justify-content: space-between; align-items: flex-end; color: var(--emh-dim);
            font-size: .66rem; line-height: 1; font-variant-numeric: tabular-nums; }
  .plot { grid-column: 2; grid-row: 1; min-width: 0; }
  .plot svg { width: 100%; display: block; }
  .x-axis { grid-column: 2; grid-row: 2; position: relative; height: 1rem; margin-top: 4px; }
  .x-tick { position: absolute; top: 0; transform: translateX(-50%); font-size: .66rem;
            color: var(--emh-dim); line-height: 1rem; white-space: nowrap;
            font-variant-numeric: tabular-nums; }
  .x-tick.start { transform: none; }
  .x-tick.end { transform: translateX(-100%); }
`;

/* ------------------------------------------------------------------ editor */

class EmhassFleetCardEditor extends CardEditor {
  get labels() {
    return FLEET_LABELS;
  }

  get helpers() {
    return FLEET_HELPERS;
  }

  schema() {
    return [
      sectionGrid(FLEET_SECTIONS),
      {
        name: "order",
        selector: {
          select: {
            multiple: true,
            reorder: true,
            options: FLEET_SECTIONS.map((section) => ({ value: section[0], label: section[1] })),
          },
        },
      },
    ];
  }

  data() {
    const data = {};
    for (const key of FLEET_KEYS) data[key] = showsFleetSection(this._config, key);
    data.order = fleetOrder(this._config);
    return data;
  }

  clean(config) {
    config.order = fleetOrder(config);
    if (config.order.every((key, index) => key === FLEET_KEYS[index])) delete config.order;
    return cleanSections(config, FLEET_SECTIONS, FLEET_OFF_BY_DEFAULT);
  }
}

customElements.define("emhass-fleet-card", EmhassFleetCard);
customElements.define("emhass-fleet-card-editor", EmhassFleetCardEditor);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "emhass-fleet-card",
  name: "EMHASS Companion batteries and inverters",
  description: "Status and plan graphs for every battery and inverter on a multi-battery site.",
  preview: true,
  documentationURL: "https://github.com/smefa/emhass-ha-companion",
});
