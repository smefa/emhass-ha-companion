/**
 * Extracted from the single-bundle emhass-cards.js, which shipped all fourteen
 * elements in one module: when the frontend's own fixed element-registration
 * timeout (home-assistant/frontend#52960) is lost, the whole module fails, so
 * one lost race took down every card at once. Split into a shared core module
 * plus one bundle per card family, a lost race costs one family's elements.
 */

import {
  COLORS,
  CardEditor,
  DEFAULT_PLAN_HISTORY_HOURS,
  cleanSections,
  clipSeries,
  findHub,
  findLoads,
  formatHour,
  formatHours,
  formatPower,
  formatSpan,
  formatTime,
  hourTicks,
  loadHaForm,
  measuredBy,
  mergeHistory,
  readHistory,
  recordedRuns,
  sectionGrid,
  series,
  showsSection,
  stateOf,
  svg,
  t,
} from "./emhass-core.js?v=__VERSION__";


/** The lowest and highest value across several series, for a y-axis. */
function extent(lists) {
  let lo = Infinity;
  let hi = -Infinity;
  for (const list of lists) {
    for (const point of list) {
      if (point.v < lo) lo = point.v;
      if (point.v > hi) hi = point.v;
    }
  }
  if (!Number.isFinite(lo)) return [0, 1];
  if (lo === hi) return [lo - 1, hi + 1];
  return [lo, hi];
}

/** The first and last instant across several series, for a time axis. */
function timeExtent(lists) {
  let lo = Infinity;
  let hi = -Infinity;
  for (const list of lists) {
    for (const point of list) {
      if (point.t < lo) lo = point.t;
      if (point.t > hi) hi = point.t;
    }
  }
  return Number.isFinite(lo) ? [lo, hi] : [Date.now(), Date.now() + 86400000];
}

/* ------------------------------------------------------------- plan card */

/**
 * The sections the plan card is built from, in the order they are drawn.
 *
 * One list drives all three of them: what `_chart` puts on the card, what the
 * visual editor offers, and which keys are worth writing into the YAML -- the
 * same arrangement the later cards use, so a section added here appears in the
 * editor without the editor being touched.
 */
const PLAN_SECTIONS = [
  ["show_power"],
  ["show_price"],
  ["show_soc"],
  ["show_loads"],
  ["show_legend"],
];

/**
 * Where each series' historic side comes from: the plan's own sensor, or the
 * house's own meter when the config names one.
 *
 * Prices have no override, because there is nothing to override them with: the
 * Companion's own price sensor *is* the meter, and its recorded history is
 * what the house was actually charged.
 */
const PLAN_HISTORY = [
  ["pv", "sensor.pv_forecast", "solar_entity"],
  ["load", "sensor.load_forecast", "house_entity"],
  ["grid", "sensor.grid_forecast", "grid_entity"],
  ["battery", "sensor.battery_power", "battery_entity"],
  ["soc", "sensor.battery_soc", null],
  ["buy", "sensor.buy_price", null],
  ["sell", "sensor.sell_price", null],
];

/**
 * The whole plan in one chart: power, price, charge level and every load.
 *
 * The window is a rolling one -- a couple of hours back from now, out to the
 * end of the plan -- rather than whatever extent the data happens to have.
 * Drawing the data's own extent puts the left edge at last midnight, because
 * that is where a day-ahead price sensor begins publishing, and by noon that
 * is a third of the card spent on a morning nobody can do anything about.
 */
class EmhassPlanCard extends HTMLElement {
  static getStubConfig() {
    return { type: "custom:emhass-plan-card" };
  }

  /** The visual editor, with Home Assistant's own form widgets pulled in. */
  static async getConfigElement() {
    await loadHaForm();
    return document.createElement("emhass-plan-card-editor");
  }

  setConfig(config) {
    this._config = Object.assign({}, config);
    this._root = null;
  }

  getCardSize() {
    return 8;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  connectedCallback() {
    this._observe();
  }

  disconnectedCallback() {
    if (this._resizer) this._resizer.disconnect();
    this._resizer = null;
  }

  /**
   * Redraw when the card's width changes. The chart is drawn in real pixels, so
   * a new width is a new drawing; the guard stops the redraw's own layout from
   * calling itself.
   */
  _observe() {
    if (this._resizer || typeof ResizeObserver !== "function" || !this._root) return;
    const body = this.shadowRoot.querySelector(".body");
    if (!body) return;
    this._resizer = new ResizeObserver(() => {
      if (Math.abs(Math.round(body.clientWidth) - (this._width || 0)) > 1) this.refresh();
    });
    this._resizer.observe(body);
  }

  /** Redraw with the state already in hand, for history that arrived late. */
  refresh() {
    if (this._hass) this._render();
  }

  /** How far back the window reaches, in milliseconds. */
  _historyMs() {
    const hours = Number(this._config.history_hours);
    return (Number.isFinite(hours) && hours >= 0 ? hours : DEFAULT_PLAN_HISTORY_HOURS) * 3600000;
  }

  /**
   * What each series actually did, before the plan starts.
   *
   * Without this the card had nothing at all to the left of now -- an MPC run
   * begins at the timestep it was made in, so every line simply started at the
   * present and the whole left-hand side was blank rail. The recorder has the
   * answer for all series and deferrable loads in one call.
   */
  _history(hass, hub, loads, now) {
    const wanted = {};
    const invert = [];
    const binary = [];
    // This card's own option wins where it is set -- pointing one card at a
    // different meter is a deliberate choice -- and the Companion's configured
    // sensor is the default under it.
    const measured = measuredBy(hass, hub, "sensor.battery_power");
    for (const [name, key, option] of PLAN_HISTORY) {
      const chosen = option ? this._config[option] : null;
      if (name === "battery") {
        const source = chosen
          ? { entity: chosen, invert: this._config.invert_battery === true }
          : measured;
        wanted[name] = source ? source.entity : hub[key];
        if (source && source.invert) invert.push(name);
        continue;
      }
      wanted[name] = chosen || hub[key];
    }
    for (const entry of loads) {
      if (entry.entities && entry.entities.running) {
        const key = `load:${entry.id}`;
        wanted[key] = entry.entities.running;
        binary.push(key);
      }
    }
    return readHistory(this, hass, wanted, invert, this._historyMs(), now, binary);
  }

  _render() {
    const hass = this._hass;
    if (!hass) return;

    if (!this._root) {
      // Attached at most once per element: setConfig clears _root so the
      // markup below is rebuilt, and the card editor calls setConfig again on
      // the *same* element every time an option changes. A second attachShadow
      // throws NotSupportedError, which red-cards the whole card.
      if (!this.shadowRoot) this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `
        <style>
          :host { display: block; max-width: var(--emh-plan-max-width, var(--emh-max-width, 960px)); margin-inline: auto; }
          ha-card { padding: 16px 14px 10px 14px; }
          .head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
                  padding: 0 2px 10px 2px;
                  border-bottom: 1px solid var(--divider-color, rgba(127, 127, 127, .24)); }
          .grow { flex: 1; min-width: 0; }
          .title { font-size: 1.08rem; font-weight: 600; letter-spacing: -.015em; }
          .sub { font-size: .74rem; color: var(--secondary-text-color); margin-top: 2px;
                 font-variant-numeric: tabular-nums; }
          .sub:empty { display: none; }
          .status { display: inline-flex; align-items: center; gap: 6px;
                    color: var(--secondary-text-color); font-size: .72rem; font-weight: 600;
                    letter-spacing: .01em; padding: 4px 10px 4px 8px; border-radius: 999px;
                    background: rgba(127, 127, 127, .08);
                    background: color-mix(in srgb, var(--primary-text-color) 6%, transparent); }
          .status::before { content: ""; width: 6px; height: 6px; border-radius: 50%;
                            background: currentColor; }
          .status.on { color: var(--success-color, #43a047);
                       background: rgba(67, 160, 71, .14);
                       background: color-mix(in srgb, var(--success-color, #43a047) 14%, transparent); }
          .status.bad { color: var(--error-color, #db4437);
                        background: rgba(219, 68, 55, .14);
                        background: color-mix(in srgb, var(--error-color, #db4437) 14%, transparent); }
          .status:empty { display: none; }
          .body { padding-top: 8px; }
          .legend { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 8px;
                    padding: 10px 4px 4px 4px;
                    border-top: 1px solid var(--divider-color, rgba(127, 127, 127, .24));
                    font-size: .7rem; color: var(--secondary-text-color); }
          .legend:empty { display: none; }
          .legend span { display: inline-flex; align-items: center; gap: 5px; }
          .swatch { width: 10px; height: 2px; border-radius: 1px; display: inline-block; }
          .swatch.band { width: 8px; height: 8px; border-radius: 2px; opacity: .35; }
          .empty { padding: 14px 4px; font-size: .86rem; color: var(--secondary-text-color); }
          svg { width: 100%; display: block; }
        </style>
        <ha-card><div class="head"><div class="grow"><div class="title"></div><div class="sub"></div></div><div class="status"></div></div>
        <div class="body"></div><div class="legend"></div></ha-card>`;
      this._root = this.shadowRoot.querySelector("ha-card");
      // The old observer watched the body that innerHTML just replaced.
      if (this._resizer) this._resizer.disconnect();
      this._resizer = null;
      this._observe();
    }

    const hub = findHub(hass);
    const status = stateOf(hass, hub["sensor.optimization_status"]);
    const now = Date.now();
    const loadEntries = showsSection(this._config, "show_loads") ? findLoads(hass) : [];
    const past = this._history(hass, hub, loadEntries, now);

    // History in front of the plan on every lane, so the chart reads left to
    // right as one story: what happened, then what is going to.
    const planned = (key) => series(stateOf(hass, hub[key]));
    const planGrid = planned("sensor.grid_forecast");
    const planBattery = planned("sensor.battery_power");
    const pv = mergeHistory(past.pv, planned("sensor.pv_forecast"));
    const load = mergeHistory(past.load, planned("sensor.load_forecast"));
    const grid = mergeHistory(past.grid, planGrid);
    // The plan stores battery power positive while discharging. Drawn the other
    // way up, so a charge sits above the zero line and a discharge below it.
    // History was already brought into the plan's convention, so one flip
    // turns the whole line over together.
    const battery = mergeHistory(past.battery, planBattery).map((point) => ({
      t: point.t,
      v: -point.v,
    }));
    const soc = mergeHistory(past.soc, planned("sensor.battery_soc"));
    const buy = mergeHistory(past.buy, planned("sensor.buy_price"));
    const sell = mergeHistory(past.sell, planned("sensor.sell_price"));

    this.shadowRoot.querySelector(".title").textContent =
      this._config.title || t(hass, "plan.title");
    const statusNode = this.shadowRoot.querySelector(".status");
    const attrs = (status && status.attributes) || {};
    const stateText = status ? `${status.state}` : "";
    if (attrs.error_message) {
      statusNode.textContent = t(hass, "health.status.run_failed");
      statusNode.className = "status bad";
    } else if (attrs.infeasible === true) {
      statusNode.textContent = t(hass, "health.status.infeasible");
      statusNode.className = "status bad";
    } else {
      statusNode.textContent = stateText;
      statusNode.className =
        stateText === "ok" || stateText === "optimal"
          ? "status on"
          : stateText === "error" || stateText === "infeasible"
            ? "status bad"
            : "status";
    }

    const body = this.shadowRoot.querySelector(".body");
    const subNode = this.shadowRoot.querySelector(".sub");
    body.textContent = "";

    if (!pv.length && !load.length && !grid.length && !buy.length) {
      subNode.textContent = "";
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = t(hass, "plan.empty");
      body.appendChild(empty);
      this.shadowRoot.querySelector(".legend").textContent = "";
      return;
    }

    const loads = loadEntries.map((entry) => ({
      name: entry.name,
      points: series(stateOf(hass, entry.entities.scheduled_power), "schedule"),
      history: past[`load:${entry.id}`] || [],
    }));

    // Measured once the body is empty, so it is the room the chart has. Not
    // narrower than a phone in portrait: below that the labels collide anyway.
    this._width = Math.max(300, Math.round(body.clientWidth) || 600);
    const gridStep = planGrid.length > 1 ? this._interval(planGrid) : this._interval(grid);
    const batteryStep = planBattery.length > 1 ? this._interval(planBattery) : this._interval(battery);
    const rendered = this._chart({
      pv,
      load,
      grid,
      battery,
      soc,
      buy,
      sell,
      loads,
      now,
      width: this._width,
      gridStep,
      batteryStep,
    });
    subNode.textContent = formatSpan(rendered.t0, rendered.t1, hass);
    body.appendChild(rendered.svg);
    this._legend(hass, loads.length > 0);
  }

  _legend(hass, hasLoads) {
    const node = this.shadowRoot.querySelector(".legend");
    if (!showsSection(this._config, "show_legend")) {
      node.textContent = "";
      return;
    }
    const items = [];
    if (showsSection(this._config, "show_power")) {
      items.push(
        [t(hass, "plan.legend.solar"), COLORS.pv],
        [t(hass, "plan.legend.consumption"), COLORS.load],
        [t(hass, "plan.legend.grid"), COLORS.gridIn],
        [t(hass, "plan.legend.battery"), COLORS.battery],
      );
    }
    if (showsSection(this._config, "show_soc")) items.push([t(hass, "plan.legend.charge_level"), COLORS.soc]);
    if (showsSection(this._config, "show_price")) {
      items.push(
        [t(hass, "plan.legend.import_price"), COLORS.buy],
        [t(hass, "plan.legend.export_price"), COLORS.sell],
      );
    }
    if (hasLoads) items.push([t(hass, "plan.legend.scheduled_loads"), COLORS.gridOut]);
    node.textContent = "";
    for (const [label, color] of items) {
      const span = document.createElement("span");
      const swatch = document.createElement("i");
      swatch.className = "swatch";
      swatch.style.background = color;
      span.appendChild(swatch);
      span.appendChild(document.createTextNode(label));
      node.appendChild(span);
    }
    // Named rather than left to be guessed: a recorded reading and a forecast
    // look identical once they are drawn, and the shading is the only thing
    // that says which half of the chart is a record.
    const hours = this._historyMs() / 3600000;
    if (hours > 0) {
      const span = document.createElement("span");
      const swatch = document.createElement("i");
      swatch.className = "swatch band";
      swatch.style.background = COLORS.past;
      span.appendChild(swatch);
      span.appendChild(document.createTextNode(t(hass, "plan.legend.recorded", { span: formatHours(hours, hass) })));
      node.appendChild(span);
    }
  }

  _chart(data) {
    // Drawn in the pixels it is shown in. A fixed 600-unit viewBox stretched to
    // the card's width scales every label with it, which on a full-width view
    // is text three times the size it was designed at.
    const width = data.width;
    const padL = 0;
    const padR = 0;
    const showPower = showsSection(this._config, "show_power");
    const showPrice = showsSection(this._config, "show_price");
    const showSoc = showsSection(this._config, "show_soc");
    const powerH = showPower ? 142 : 0;
    const priceH = showPrice || showSoc ? 92 : 0;
    // One lane per deferrable load, with its name inside: a shared box ran the
    // rows into each other, and a name in the gutter was cut to seven letters.
    const loadH = 26;
    const loadGap = 6;
    const loadsH = data.loads.length
      ? data.loads.length * loadH + (data.loads.length - 1) * loadGap
      : 0;
    // Room above each panel for its eyebrow title.
    const gap = 26;
    const panels = [powerH, priceH, loadsH].filter(Boolean);
    const height = panels.reduce((sum, size) => sum + size, 0) + gap * panels.length + 22;

    const root = svg("svg", {
      viewBox: `0 0 ${width} ${height}`,
      preserveAspectRatio: "none",
      role: "img",
    });
    // Pinned: the height must not follow the card's width.
    root.style.height = `${height}px`;

    // A rolling window, not the data's own extent: the price series alone
    // reaches back to last midnight, and eleven hours of spent morning squeeze
    // the part of the plan that can still be changed into a third of the card.
    const lists = [data.pv, data.load, data.grid, data.buy, ...data.loads.map((l) => l.points)];
    // A price sample is the start of its interval. The window has to include
    // that interval, or the last hour is a point with no width.
    let t1 = Math.max(timeExtent(lists)[1], data.now);
    t1 = Math.max(
      t1,
      this._seriesEnd(data.grid, data.gridStep),
      this._seriesEnd(data.battery, data.batteryStep),
      this._seriesEnd(data.buy),
      this._seriesEnd(data.sell),
    );
    for (const load of data.loads) t1 = Math.max(t1, this._seriesEnd(load.points));
    const ahead = Number(this._config.horizon_hours);
    if (Number.isFinite(ahead) && ahead > 0) {
      t1 = Math.min(t1, data.now + ahead * 3600000);
    }
    const t0 = Math.min(data.now - this._historyMs(), t1 - 60000);
    const plotW = width - padL - padR;
    const x = (t) => padL + ((t - t0) / (t1 - t0 || 1)) * plotW;
    const clip = (points) => clipSeries(points, t0, t1);
    const maxTicks = Math.max(2, Math.min(24, Math.floor(plotW / 40)));
    const ticks = hourTicks(t0, t1, maxTicks);

    const dark = Boolean(this._hass && this._hass.themes && this._hass.themes.darkMode);
    const cardBg = "var(--ha-card-background, var(--card-background-color, #1c1c1c))";
    const fill = dark
      ? "color-mix(in srgb, var(--card-background-color, #1c1c1c) 80%, black)"
      : "var(--secondary-background-color, #f5f5f5)";

    this._gradId = ((this._gradId || 0) + 1) % 1000000;
    const gid = this._gradId;
    const defs = svg("defs", null, root);
    const addUserGrad = (id, color, y1, y2, op1, op2) => {
      const grad = svg("linearGradient", {
        id, gradientUnits: "userSpaceOnUse", x1: 0, x2: 0, y1, y2,
      }, defs);
      svg("stop", { offset: "0%", "stop-color": color, "stop-opacity": op1 }, grad);
      svg("stop", { offset: "100%", "stop-color": color, "stop-opacity": op2 }, grad);
    };

    const ctx = {
      x, t0, t1, now: data.now, x0: padL, x1: width - padR,
      boxes: [], labels: [], fill, cardBg, ticks,
    };
    let top = gap;

    /* ---- power panel ---- */
    if (showPower) {
      const pv = clip(data.pv);
      const houseLoad = clip(data.load);
      const gridSlots = this._stepSlots(data.grid, data.gridStep, t0, t1);
      const batterySlots = this._stepSlots(data.battery, data.batteryStep, t0, t1);
      const [pLo, pHi] = extent([pv, houseLoad, gridSlots, batterySlots]);
      const lo = Math.min(pLo, 0);
      const hi = Math.max(pHi, 0);
      const y = (v) => top + 4 + (powerH - 8) - ((v - lo) / (hi - lo || 1)) * (powerH - 8);
      const yZero = y(0);
      const panelTop = Math.min(top + 4, yZero - 1);
      const panelBot = Math.max(top + powerH - 4, yZero + 1);
      const pvGrad = `emh-p-pv-${gid}`;
      const gridUpGrad = `emh-p-gu-${gid}`;
      const gridDnGrad = `emh-p-gd-${gid}`;
      const battUpGrad = `emh-p-bu-${gid}`;
      const battDnGrad = `emh-p-bd-${gid}`;
      addUserGrad(pvGrad, COLORS.pv, panelTop, yZero, 0.34, 0.03);
      addUserGrad(gridUpGrad, COLORS.gridIn, panelTop, yZero, 0.34, 0.04);
      addUserGrad(gridDnGrad, COLORS.gridIn, yZero, panelBot, 0.04, 0.34);
      addUserGrad(battUpGrad, COLORS.battery, panelTop, yZero, 0.38, 0.04);
      addUserGrad(battDnGrad, COLORS.battery, yZero, panelBot, 0.04, 0.38);

      this._panel(root, ctx, top, powerH, t(this._hass, "plan.panel.power"), false);
      if (lo < 0) {
        svg("line", {
          x1: padL, x2: width - padR, y1: yZero, y2: yZero,
          stroke: COLORS.muted, "stroke-width": 1, "stroke-opacity": 0.35,
        }, root);
      }

      // Solar as a soft gradient curve; Grid as translucent step bars with
      // horizontal-only caps (no vertical risers); Battery as translucent step
      // bars with crisp outer caps; Consumption as a haloed curve on top.
      this._area(root, pv, x, y, COLORS.pv, yZero, `url(#${pvGrad})`);
      this._stepBars(
        root,
        gridSlots,
        data.now,
        x,
        y,
        yZero,
        `url(#${gridUpGrad})`,
        `url(#${gridDnGrad})`,
        COLORS.gridIn,
        { connectSteps: false },
      );
      this._stepBars(root, batterySlots, data.now, x, y, yZero, `url(#${battUpGrad})`, `url(#${battDnGrad})`, COLORS.battery);
      this._haloLine(root, houseLoad, x, y, COLORS.load, 1.8, null, cardBg);
      this._axis(ctx, top, powerH, [lo, hi], formatPower);
      top += powerH + gap;
    }

    /* ---- price panel, with charge level on the right ---- */
    if (priceH) {
      const buy = clip(data.buy);
      const sell = clip(data.sell);
      this._panel(
        root,
        ctx,
        top,
        priceH,
        showPrice && showSoc
          ? t(this._hass, "plan.panel.price_and_charge")
          : showPrice
            ? t(this._hass, "plan.panel.price")
            : t(this._hass, "plan.panel.charge_level"),
        false,
      );
      svg("line", {
        x1: padL, x2: width - padR, y1: top + priceH / 2, y2: top + priceH / 2,
        stroke: COLORS.grid, "stroke-width": 1, "stroke-opacity": 0.45,
      }, root);

      let priceBounds = null;
      if (showPrice) {
        const [cLo, cHi] = extent([buy, sell]);
        priceBounds = [cLo, cHi];
        const yP = (v) => top + 4 + (priceH - 8) - ((v - cLo) / (cHi - cLo || 1)) * (priceH - 8);
        // Held flat for the interval. A price does not ramp between hours, and
        // a slope here is a tariff the house was never charged.
        this._line(root, sell, x, yP, COLORS.sell, 1.5, null, true, t1);
        this._line(root, buy, x, yP, COLORS.buy, 1.5, null, true, t1);
      }

      const soc = clip(data.soc);
      if (showSoc && soc.length) {
        const panelTop = top;
        const yS = (v) => panelTop + 4 + (priceH - 8) - (v / 100) * (priceH - 8);
        this._haloLine(root, soc, x, yS, COLORS.soc, 1.6, "3 2", cardBg);
        if (!showPrice) {
          this._axis(ctx, top, priceH, [0, 100], (v) => `${v.toFixed(0)}%`);
        } else {
          ctx.labels.push([width - padR - 3, top + 12, "100%", COLORS.soc, "end", cardBg]);
          ctx.labels.push([width - padR - 3, top + priceH - 4, "0%", COLORS.soc, "end", cardBg]);
        }
      }
      if (priceBounds) {
        this._axis(ctx, top, priceH, priceBounds, (v) => v.toFixed(2));
      }
      top += priceH + gap;
    }

    /* ---- deferrable load rows ---- */
    if (loadsH) {
      svg("text", {
        x: padL, y: top - 8, fill: COLORS.muted, "font-size": 10.5, "font-weight": 600,
        "letter-spacing": "0.08em",
      }, root).textContent = t(this._hass, "plan.panel.deferrable_loads").toUpperCase();
      let rowY = top;
      data.loads.forEach((entry) => {
        this._panel(root, ctx, rowY, loadH, null, true);
        // Recorded runs sit in the shaded past half; planned blocks start at
        // now so the divider cleanly separates what happened from what is planned.
        this._recordedBlocks(
          root,
          recordedRuns(entry.history, t0, Math.min(data.now, t1)),
          x,
          rowY + 3,
          loadH - 6,
        );
        // The blocks fill the lane, and the name is laid over them with a halo
        // in the lane's own colour so it stays readable where a run is under it.
        this._blocks(
          root,
          entry.points,
          x,
          rowY + 3,
          loadH - 6,
          Math.max(t0, data.now),
          t1,
          this._interval(entry.points),
        );
        svg("text", {
          x: padL + 8, y: rowY + loadH / 2 + 4, fill: "var(--primary-text-color, #212121)",
          "font-size": 11, stroke: ctx.fill,
          "stroke-width": 3, "paint-order": "stroke", "stroke-linejoin": "round",
        }, root).textContent = entry.name;
        rowY += loadH + loadGap;
      });
      top += loadsH + gap;
    }

    /* ---- now marker, inset labels on top of it, and the time axis ---- */
    if (data.now >= t0 && data.now <= t1) {
      const nowX = x(data.now);
      for (const [boxTop, boxH] of ctx.boxes) {
        svg("line", {
          x1: nowX, x2: nowX, y1: boxTop, y2: boxTop + boxH,
          stroke: "var(--primary-text-color, #212121)", "stroke-width": 1.5,
        }, root);
      }
    }
    for (const args of ctx.labels) {
      this._insetLabel(root, args[0], args[1], args[2], args[3], args[4], args[5]);
    }

    this._timeAxis(root, ctx, height - 5);
    return { svg: root, t0, t1 };
  }

  /**
   * Open Studio panel (or subtle rail for deferrable load rows): past shading,
   * vertical hour/midnight gridlines, top/bottom hairlines, and an uppercase
   * eyebrow title above when given.
   */
  _panel(root, ctx, top, height, title, rail) {
    const { x, t0, t1, now, x0, x1, ticks } = ctx;
    const panelW = x1 - x0;
    if (rail) {
      svg("rect", { x: x0, y: top, width: panelW, height, rx: 4, fill: ctx.fill }, root);
    }
    if (now > t0) {
      svg("rect", {
        x: x0, y: top, width: Math.max(Math.min(x(now), x1) - x0, 0), height,
        fill: COLORS.past, "fill-opacity": rail ? 0.12 : 0.08,
      }, root);
    }
    if (!rail) {
      svg("line", {
        x1: x0, x2: x1, y1: top, y2: top,
        stroke: COLORS.grid, "stroke-width": 1, "stroke-opacity": 0.75,
      }, root);
      svg("line", {
        x1: x0, x2: x1, y1: top + height, y2: top + height,
        stroke: COLORS.grid, "stroke-width": 1, "stroke-opacity": 0.75,
      }, root);
    }
    const span = t1 - t0;
    if (span > 0 && ticks) {
      for (const tick of ticks) {
        const share = (tick.t - t0) / span;
        if (share <= 0.01 || share >= 0.99) continue;
        const gx = x(tick.t);
        const attrs = {
          x1: gx, x2: gx, y1: top, y2: top + height,
          stroke: tick.midnight ? COLORS.muted : COLORS.grid,
          "stroke-width": 1,
          "stroke-opacity": tick.midnight ? 0.38 : 0.55,
        };
        if (tick.midnight) attrs["stroke-dasharray"] = "2 3";
        svg("line", attrs, root);
      }
    }
    if (title) {
      svg("text", {
        x: x0, y: top - 8, fill: COLORS.muted, "font-size": 10.5, "font-weight": 600,
        "letter-spacing": "0.08em",
      }, root).textContent = title.toUpperCase();
    }
    ctx.boxes.push([top, height]);
  }

  _insetLabel(root, x, y, text, color, anchor, halo) {
    svg("text", {
      x, y, fill: color, "font-size": 10, "font-weight": 500,
      "text-anchor": anchor,
      stroke: halo, "stroke-width": 3.5, "paint-order": "stroke",
      "stroke-linejoin": "round",
    }, root).textContent = text;
  }

  _axis(ctx, top, height, bounds, format) {
    ctx.labels.push([ctx.x0 + 3, top + 12, format(bounds[1]), COLORS.muted, "start", ctx.cardBg]);
    ctx.labels.push([ctx.x0 + 3, top + height - 4, format(bounds[0]), COLORS.muted, "start", ctx.cardBg]);
  }

  /** Width-responsive whole-hour timeline with weekday midnight labels and collision avoidance. */
  _timeAxis(root, ctx, baselineY) {
    const { x, x0, x1, t0, t1, ticks } = ctx;
    const span = t1 - t0;
    const plotW = x1 - x0;
    if (!(span > 0) || !(plotW > 0)) return;
    if (!ticks || !ticks.length) {
      svg("text", {
        x: x0, y: baselineY, fill: COLORS.muted, "font-size": 10, "text-anchor": "start",
      }, root).textContent = formatTime(t0, this._hass);
      if (plotW >= 90) {
        svg("text", {
          x: x1, y: baselineY, fill: COLORS.muted, "font-size": 10, "text-anchor": "end",
        }, root).textContent = formatTime(t1, this._hass);
      }
      return;
    }
    const language = this._hass && this._hass.locale ? this._hass.locale.language : undefined;
    const items = [];
    for (const tick of ticks) {
      const share = (tick.t - t0) / span;
      if (share < 0 || share > 1) continue;
      const text = tick.midnight
        ? new Date(tick.t).toLocaleDateString(language, { weekday: "short" })
        : formatHour(tick.t, this._hass);
      const estW = Math.max(text.length * 6.4, 24);
      const px = x(tick.t);
      const leftPx = Math.max(x0, Math.min(x1 - estW, px - estW / 2));
      items.push({ tick, text, leftPx, rightPx: leftPx + estW });
    }
    const placed = [];
    const collides = (cand) =>
      placed.some((other) => cand.leftPx < other.rightPx + 8 && other.leftPx < cand.rightPx + 8);
    // Reserve weekday midnight labels before placing regular hour ticks so an
    // edge-clamped hour cannot crowd out a day boundary.
    for (const item of items) {
      if (item.tick.midnight && !collides(item)) placed.push(item);
    }
    for (const item of items) {
      if (!item.tick.midnight && !collides(item)) placed.push(item);
    }
    placed.sort((a, b) => a.leftPx - b.leftPx);
    for (const item of placed) {
      svg("text", {
        x: item.leftPx,
        y: baselineY,
        fill: item.tick.midnight ? "var(--primary-text-color, #212121)" : COLORS.muted,
        "font-size": 10,
        "font-weight": item.tick.midnight ? 600 : 400,
        "text-anchor": "start",
      }, root).textContent = item.text;
    }
  }

  /** Compute explicit [start, end] slots from original timestamps, then clip to [t0, t1]. */
  _stepSlots(points, knownStep, t0, t1) {
    if (!points.length) return [];
    const step = Number.isFinite(knownStep) && knownStep > 0 ? knownStep : this._interval(points);
    const out = [];
    for (let i = 0; i < points.length; i++) {
      const rawStart = points[i].t;
      const rawEnd = i + 1 < points.length ? points[i + 1].t : rawStart + step;
      const start = Math.max(rawStart, t0);
      const end = Math.min(rawEnd, t1);
      if (end > start) out.push({ t: start, start, end, v: points[i].v });
    }
    return out;
  }

  /**
   * Translucent vertical gradient step fills with crisp outer caps.
   *
   * Contiguous same-sign, same-era runs are merged into one fill path and one
   * cap path so dense recorder history never stacks translucent rectangles on
   * top of the same pixels and uses far fewer SVG nodes. When `connectSteps`
   * is false, caps are drawn as horizontal segments without vertical risers
   * between adjacent steps of different heights.
   */
  _stepBars(root, slots, now, x, y, y0, gradUp, gradDn, strokeColor, options) {
    const connectSteps = !options || options.connectSteps !== false;
    const fixed = (v) => v.toFixed(1);
    const y0s = fixed(y0);
    const runs = [];
    let current = null;

    const pushSeg = (start, end, v, isPast) => {
      if (!(end > start)) return;
      const x0 = x(start);
      const x1 = x(end);
      if (!(x1 > x0)) return;
      const isUp = v > 0;
      const rawY = y(v);
      const yv = isUp ? Math.min(rawY, y0 - 1.5) : Math.max(rawY, y0 + 1.5);
      if (
        !current ||
        current.isUp !== isUp ||
        current.isPast !== isPast ||
        start > current.lastEnd + 1000
      ) {
        current = { isUp, isPast, lastEnd: end, segs: [] };
        runs.push(current);
      } else {
        current.lastEnd = end;
      }
      current.segs.push({ x0, x1, yv });
    };

    for (const slot of slots) {
      const v = slot.v;
      if (v === 0) {
        current = null;
        continue;
      }
      if (slot.start < now && slot.end > now) {
        pushSeg(slot.start, now, v, true);
        pushSeg(now, slot.end, v, false);
      } else {
        pushSeg(slot.start, slot.end, v, slot.end <= now);
      }
    }

    for (const run of runs) {
      const segs = run.segs;
      if (!segs.length) continue;
      const fixedX = (v) => v.toFixed(2);
      const fillParts = [];
      const capParts = [];
      let prevX1 = "";
      let prevY = "";
      for (let i = 0; i < segs.length; i++) {
        const sx0 = fixedX(segs[i].x0);
        const sx1 = fixedX(segs[i].x1);
        if (Number(sx1) <= Number(sx0)) continue;
        const sy = fixed(segs[i].yv);
        if (capParts.length && sx1 === prevX1 && sy === prevY) continue;
        if (!capParts.length) {
          fillParts.push(`M ${sx0} ${y0s}`);
          capParts.push(`M ${sx0} ${sy} L ${sx1} ${sy}`);
        } else if (connectSteps) {
          capParts.push(`L ${sx0} ${sy} L ${sx1} ${sy}`);
        } else if (sy === prevY && sx0 === prevX1) {
          capParts.push(`L ${sx1} ${sy}`);
        } else {
          capParts.push(`M ${sx0} ${sy} L ${sx1} ${sy}`);
        }
        fillParts.push(`L ${sx0} ${sy} L ${sx1} ${sy}`);
        prevX1 = sx1;
        prevY = sy;
      }
      if (!capParts.length) continue;
      fillParts.push(`L ${prevX1} ${y0s} Z`);
      svg("path", {
        d: fillParts.join(" "),
        fill: run.isUp ? gradUp : gradDn,
        "fill-opacity": run.isPast ? 0.45 : 1,
      }, root);
      svg("path", {
        d: capParts.join(" "),
        fill: "none",
        stroke: strokeColor,
        "stroke-width": 1.8,
        "stroke-opacity": run.isPast ? 0.5 : 0.95,
        "stroke-linejoin": "round",
        "stroke-linecap": "butt",
      }, root);
    }
  }

  _haloLine(root, points, x, y, color, width, dash, halo) {
    if (points.length < 2) return;
    const d = this._curvePath(points, x, y);
    svg("path", {
      d, fill: "none", stroke: halo, "stroke-width": width + 2,
      "stroke-opacity": 0.72, "stroke-linejoin": "round", "stroke-linecap": "round",
      "vector-effect": "non-scaling-stroke",
    }, root);
    svg("path", {
      d, fill: "none", stroke: color, "stroke-width": width,
      "stroke-dasharray": dash || null, "stroke-linejoin": "round", "stroke-linecap": "round",
      "vector-effect": "non-scaling-stroke",
    }, root);
  }

  /**
   * How long the last sample stays in force.
   *
   * The tail gap, not the first: clipping a window moves the opening point
   * onto the edge, and that fragment is shorter than a real interval.
   */
  _interval(points) {
    for (let i = points.length - 1; i > 0; i--) {
      const span = points[i].t - points[i - 1].t;
      if (span > 0 && span <= 6 * 3600000) return span;
    }
    return 1800000;
  }

  _seriesEnd(points, knownStep) {
    if (!points.length) return -Infinity;
    const step = Number.isFinite(knownStep) && knownStep > 0 ? knownStep : this._interval(points);
    return points[points.length - 1].t + step;
  }

  /**
   * A monotone cubic through the samples.
   *
   * Straight segments keep every corner of a 30-minute plan, which reads as
   * jitter. The tangents are limited so the curve cannot overshoot a sample:
   * a spline that does would draw solar below zero between two positive hours.
   */
  _curvePath(points, xOf, yOf) {
    const px = [];
    for (let i = 0; i < points.length; i++) {
      const X = xOf(points[i].t);
      const Y = yOf(points[i].v);
      const last = px.length ? px[px.length - 1] : null;
      if (last && X - last.x < 0.01) {
        last.y = Y;
        continue;
      }
      px.push({ x: X, y: Y });
    }
    const n = px.length;
    if (!n) return "";
    if (n < 3) {
      return px.map((p, i) => `${i ? "L" : "M"}${p.x},${p.y}`).join("");
    }
    const dx = [];
    const slope = [];
    for (let i = 0; i < n - 1; i++) {
      dx[i] = px[i + 1].x - px[i].x;
      slope[i] = (px[i + 1].y - px[i].y) / dx[i];
    }
    const tangent = new Array(n);
    tangent[0] = slope[0];
    tangent[n - 1] = slope[n - 2];
    for (let i = 1; i < n - 1; i++) {
      tangent[i] = slope[i - 1] * slope[i] <= 0 ? 0 : (slope[i - 1] + slope[i]) / 2;
    }
    for (let i = 0; i < n - 1; i++) {
      if (slope[i] === 0) {
        tangent[i] = 0;
        tangent[i + 1] = 0;
        continue;
      }
      const a = tangent[i] / slope[i];
      const b = tangent[i + 1] / slope[i];
      const sized = a * a + b * b;
      if (sized > 9) {
        const scale = 3 / Math.sqrt(sized);
        tangent[i] = scale * a * slope[i];
        tangent[i + 1] = scale * b * slope[i];
      }
    }
    let d = `M${px[0].x},${px[0].y}`;
    for (let i = 0; i < n - 1; i++) {
      const span = dx[i] / 3;
      d +=
        `C${px[i].x + span},${px[i].y + tangent[i] * span} ` +
        `${px[i + 1].x - span},${px[i + 1].y - tangent[i + 1] * span} ` +
        `${px[i + 1].x},${px[i + 1].y}`;
    }
    return d;
  }

  /** Held flat until the next sample, then a vertical step. One interval wide at the end. */
  _stepPath(points, x, y, maxT) {
    const hold = this._interval(points);
    let d = "";
    for (let i = 0; i < points.length; i++) {
      const left = points[i].t;
      const rawRight = i + 1 < points.length ? points[i + 1].t : left + hold;
      const right = Number.isFinite(maxT) ? Math.min(rawRight, maxT) : rawRight;
      const yy = y(points[i].v);
      d += `${i ? "L" : "M"}${x(left)},${yy}L${x(right)},${yy}`;
    }
    return d;
  }

  _line(root, points, x, y, color, width, dash, stepped, maxT) {
    if (stepped ? !points.length : points.length < 2) return;
    svg("path", {
      d: stepped ? this._stepPath(points, x, y, maxT) : this._curvePath(points, x, y),
      fill: "none", stroke: color, "stroke-width": width,
      "stroke-dasharray": dash || null,
      "stroke-linejoin": stepped ? "miter" : "round",
      "vector-effect": "non-scaling-stroke",
    }, root);
  }

  _area(root, points, x, y, color, baseline, fillOverride) {
    if (points.length < 2) return;
    const d =
      this._curvePath(points, x, y) +
      `L${x(points[points.length - 1].t)},${baseline}` +
      `L${x(points[0].t)},${baseline}Z`;
    svg("path", { d, fill: fillOverride || color, "fill-opacity": fillOverride ? 1 : 0.25, stroke: "none" }, root);
    this._line(root, points, x, y, color, 1.5);
  }

  _recordedBlocks(root, runs, x, top, height) {
    for (const run of runs) {
      svg("rect", {
        x: x(run.start), y: top,
        width: Math.max(x(run.end) - x(run.start), 1), height,
        fill: COLORS.gridOut, "fill-opacity": 0.8, rx: 2,
      }, root);
    }
  }

  _blocks(root, points, x, top, height, minT, maxT, hold) {
    // Compute each slot's true [start, end] before clipping to [minT, maxT], so
    // an expired trailing slot cannot be shifted onto `now` as a phantom run.
    for (let i = 0; i < points.length; i++) {
      if (points[i].v <= 0) continue;
      const rawStart = points[i].t;
      const step = Number.isFinite(hold) ? hold : i > 0 ? points[i].t - points[i - 1].t : 1800000;
      const rawEnd = i + 1 < points.length ? points[i + 1].t : rawStart + step;
      const start = Number.isFinite(minT) ? Math.max(rawStart, minT) : rawStart;
      const end = Number.isFinite(maxT) ? Math.min(rawEnd, maxT) : rawEnd;
      if (end <= start) continue;
      svg("rect", {
        x: x(start), y: top,
        width: Math.max(x(end) - x(start), 1), height,
        fill: COLORS.gridOut, "fill-opacity": 0.8, rx: 2,
      }, root);
    }
  }
}

/* ------------------------------------------------------- plan card editor */

// The entity overrides, in the order the lanes are drawn.
const PLAN_ENTITY_OPTIONS = ["solar_entity", "house_entity", "grid_entity", "battery_entity"];

function planSchema(hass) {
  return [
  { name: "title", selector: { text: {} } },
  sectionGrid(PLAN_SECTIONS),
  // Folded away by default: the window and four pickers are worth having, but
  // not worth being the first thing between the title and the switches.
  {
    name: "",
    type: "expandable",
    title: t(hass, "plan.editor.history"),
    icon: "mdi:history",
    schema: [
      {
        name: "",
        type: "grid",
        column_min_width: "200px",
        schema: [
          {
            name: "history_hours",
            selector: { number: { min: 0, max: 24, step: 0.5, mode: "box", unit_of_measurement: "h" } },
          },
          {
            name: "horizon_hours",
            selector: { number: { min: 0, max: 72, step: 1, mode: "box", unit_of_measurement: "h" } },
          },
        ],
      },
      {
        name: "",
        type: "grid",
        column_min_width: "260px",
        schema: PLAN_ENTITY_OPTIONS.map((name) => ({
          name,
          selector: { entity: { filter: { domain: "sensor" } } },
        })),
      },
      { name: "invert_battery", selector: { boolean: {} } },
    ],
  },
  ];
}

/** What the plan card draws, and where its historic side comes from. */
class EmhassPlanCardEditor extends CardEditor {
  get labels() {
    const hass = this._hass;
    return {
      title: t(hass, "plan.editor.title"),
      history_hours: t(hass, "plan.editor.history_hours"),
      horizon_hours: t(hass, "plan.editor.horizon_hours"),
      solar_entity: t(hass, "plan.editor.solar_entity"),
      house_entity: t(hass, "plan.editor.house_entity"),
      grid_entity: t(hass, "plan.editor.grid_entity"),
      battery_entity: t(hass, "plan.editor.battery_entity"),
      invert_battery: t(hass, "plan.editor.invert_battery"),
      show_power: t(hass, "plan.editor.show_power"),
      show_price: t(hass, "plan.editor.show_price"),
      show_soc: t(hass, "plan.editor.show_soc"),
      show_loads: t(hass, "plan.editor.show_loads"),
      show_legend: t(hass, "plan.editor.show_legend"),
    };
  }

  get helpers() {
    const hass = this._hass;
    return {
      history_hours: t(hass, "plan.editor.history_hours_help"),
      horizon_hours: t(hass, "plan.editor.horizon_hours_help"),
      solar_entity: t(hass, "plan.editor.solar_entity_help"),
      house_entity: t(hass, "plan.editor.house_entity_help"),
      grid_entity: t(hass, "plan.editor.grid_entity_help"),
      battery_entity: t(hass, "plan.editor.battery_entity_help"),
      invert_battery: t(hass, "plan.editor.invert_battery_help"),
      show_power: t(hass, "plan.editor.show_power_help"),
      show_price: t(hass, "plan.editor.show_price_help"),
      show_soc: t(hass, "plan.editor.show_soc_help"),
      show_loads: t(hass, "plan.editor.show_loads_help"),
      show_legend: t(hass, "plan.editor.show_legend_help"),
    };
  }

  schema(hass) {
    return planSchema(hass);
  }

  data() {
    const data = { title: this._config.title || "" };
    for (const section of PLAN_SECTIONS) {
      data[section[0]] = showsSection(this._config, section[0]);
    }
    const hours = Number(this._config.history_hours);
    data.history_hours = Number.isFinite(hours) ? hours : DEFAULT_PLAN_HISTORY_HOURS;
    const ahead = Number(this._config.horizon_hours);
    data.horizon_hours = Number.isFinite(ahead) ? ahead : 0;
    data.invert_battery = this._config.invert_battery === true;
    // Left out rather than set empty: an entity selector reads "" as a
    // selection that does not exist and clears itself on the next keystroke.
    for (const key of PLAN_ENTITY_OPTIONS) {
      if (this._config[key]) data[key] = this._config[key];
    }
    return data;
  }

  clean(config) {
    cleanSections(config, PLAN_SECTIONS);
    if (!config.title) delete config.title;
    delete config.chart;
    for (const key of PLAN_ENTITY_OPTIONS) {
      if (!config[key]) delete config[key];
    }
    if (config.invert_battery !== true) delete config.invert_battery;
    if (
      config.history_hours === undefined ||
      Number(config.history_hours) === DEFAULT_PLAN_HISTORY_HOURS
    ) {
      delete config.history_hours;
    }
    if (!Number(config.horizon_hours)) delete config.horizon_hours;
    return config;
  }
}

customElements.define("emhass-plan-card", EmhassPlanCard);
customElements.define("emhass-plan-card-editor", EmhassPlanCardEditor);

window.customCards = window.customCards || [];
window.customCards.push(
  {
    type: "emhass-plan-card",
    name: "EMHASS Companion plan",
    description: "The optimisation plan: solar, consumption, grid, battery, prices and scheduled loads.",
    preview: true,
    documentationURL: "https://github.com/smefa/emhass-ha-companion",
  },
);
