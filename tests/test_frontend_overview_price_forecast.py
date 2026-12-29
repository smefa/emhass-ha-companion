"""Overview card price ribbon forecast-hatching tests (runs the real JS under node)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

FRONTEND = Path(__file__).parents[1] / "custom_components" / "emhass_companion" / "frontend"
OVERVIEW_CARD = FRONTEND / "emhass-overview-card.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_SCRIPT = """
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const hatchMatch = src.match(/function addForecastHatch\\([\\s\\S]*?\\n}\\n/);
if (!hatchMatch) throw new Error("addForecastHatch not found");
const ribbonMatch = src.match(/  _ribbon\\([\\s\\S]*?\\n  }\\n/);
if (!ribbonMatch) throw new Error("_ribbon not found");

const makeNode = (kind, cls, text) => ({
  kind,
  className: cls || "",
  textContent: text || "",
  attrs: {},
  children: [],
  style: {},
  title: "",
  offsetWidth: 32,
  clientWidth: 0,
  clientHeight: 0,
  appendChild(child) { this.children.push(child); return child; },
  remove() { this.removed = true; },
});

const svg = (name, attrs, parent) => {
  const node = makeNode(name, attrs && attrs.class);
  node.attrs = attrs || {};
  if (parent) parent.appendChild(node);
  return node;
};
const tag = (name, cls, parent, text) => {
  const node = makeNode(name, cls, text);
  if (parent) parent.appendChild(node);
  return node;
};

const payload = JSON.parse(process.argv[2]);
const ribbonEl = makeNode("div", "ribbon");
ribbonEl.clientWidth = payload.laneW;
Object.defineProperty(ribbonEl, "clientHeight", {
  get() {
    // Mirror CSS .ribbon:not(:empty) { min-height: 36px }: empty ribbon is collapsed.
    return this.children.length > 0 ? (payload.laneH || 40) : 16;
  },
  enumerable: true,
});
const scaleEl = makeNode("div", "scale");

const ctx = {
  _ui: {
    ribbon: ribbonEl,
    ribbonScale: scaleEl,
    priceNow: makeNode("span"),
    priceHi: makeNode("span"),
    priceLo: makeNode("span"),
  },
  _ribbonGap() {},
};

const fn = new Function(
  "svg",
  "tag",
  "isUsable",
  "num",
  "priceScale",
  "pastBand",
  "drawTimeTicks",
  "formatTime",
  "t",
  "let _canvasGradId = 0;\\n" +
    hatchMatch[0] +
    "\\nreturn ({ " +
    ribbonMatch[0] +
    " })._ribbon;"
)(
  svg,
  tag,
  (s) => Boolean(s && s.state !== undefined),
  (s) => Number(s.state),
  () => () => "#43a047",
  () => {},
  () => {},
  (ts) => `T${Math.round(ts / 3600000)}`,
  (_hass, key, vars) => (vars ? `${key}:${JSON.stringify(vars)}` : key),
);

fn.call(
  ctx,
  payload.prices,
  payload.buy,
  payload.t0,
  payload.t1,
  payload.now,
  {},
  payload.step,
  [],
  payload.laneW,
  null,
);

console.log(JSON.stringify({ ribbon: ribbonEl, scale: scaleEl }));
"""


def _run_ribbon(
    prices: list[dict],
    *,
    t0: int,
    t1: int,
    now: int,
    step: int = 3600000,
    lane_w: int = 500,
    lane_h: int = 40,
    forecast_from: str | None = None,
) -> dict:
    buy = {"state": str(prices[0]["v"]), "attributes": {}}
    if forecast_from is not None:
        buy["attributes"]["forecast_from"] = forecast_from
    args = json.dumps(
        {
            "prices": prices,
            "buy": buy,
            "t0": t0,
            "t1": t1,
            "now": now,
            "step": step,
            "laneW": lane_w,
            "laneH": lane_h,
        }
    )
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(OVERVIEW_CARD), args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def _walk(node: dict):
    yield node
    for child in node.get("children", []):
        yield from _walk(child)


def test_published_only_prices_emit_no_forecast_hatch_or_legend() -> None:
    hour = 3600000
    prices = [{"t": i * hour, "v": 0.5 + i * 0.1} for i in range(4)]
    result = _run_ribbon(prices, t0=0, t1=4 * hour, now=hour, forecast_from=None)

    svg_nodes = list(_walk(result["ribbon"]))
    assert not any(n["kind"] == "pattern" for n in svg_nodes)
    assert not any(n["attrs"].get("class") == "price-forecast-zone" for n in svg_nodes)
    assert not any(n["attrs"].get("class") == "price-fc-cap" for n in svg_nodes)
    assert not any(n["attrs"].get("class") == "forecast-boundary" for n in svg_nodes)
    assert not any(n["className"] == "price-fc-key" for n in _walk(result["scale"]))


def test_forecast_tail_adds_aspect_corrected_hatch_boundary_and_legend() -> None:
    hour = 3600000
    prices = [{"t": i * hour, "v": 0.5 + i * 0.1} for i in range(6)]
    forecast_iso = "1970-01-01T03:00:00Z"
    result = _run_ribbon(
        prices,
        t0=0,
        t1=6 * hour,
        now=hour,
        lane_w=250,
        lane_h=40,
        forecast_from=forecast_iso,
    )

    svg_nodes = list(_walk(result["ribbon"]))
    patterns = [n for n in svg_nodes if n["kind"] == "pattern"]
    assert len(patterns) == 1
    # lane_w=250 -> sx=1000/250=4 -> pattern width = 8 * 4 = 32.00, height = 8.00
    assert float(patterns[0]["attrs"]["width"]) == pytest.approx(32.0, abs=0.05)
    assert float(patterns[0]["attrs"]["height"]) == pytest.approx(8.0, abs=0.05)

    zones = [n for n in svg_nodes if n["attrs"].get("class") == "price-forecast-zone"]
    assert len(zones) == 1
    assert zones[0]["attrs"]["x"] == "500.0"
    assert zones[0]["attrs"]["width"] == "500.0"

    caps = [n for n in svg_nodes if n["attrs"].get("class") == "price-fc-cap"]
    assert len(caps) == 3  # bars at hours 3, 4, 5

    boundaries = [n for n in svg_nodes if n["attrs"].get("class") == "forecast-boundary"]
    assert len(boundaries) == 1
    assert boundaries[0]["attrs"]["x1"] == "500.0"

    titles = [n["textContent"] for n in svg_nodes if n["kind"] == "title"]
    assert sum("overview.price.bar_forecast" in txt for txt in titles) == 3

    scale_texts = [n["textContent"] for n in _walk(result["scale"]) if n["textContent"]]
    assert any("overview.price.forecast_from" in txt for txt in scale_texts)


def test_all_forecast_window_hatches_every_bar_without_left_boundary() -> None:
    hour = 3600000
    prices = [{"t": (i + 2) * hour, "v": 0.4 + i * 0.1} for i in range(4)]
    result = _run_ribbon(
        prices,
        t0=2 * hour,
        t1=6 * hour,
        now=2 * hour,
        forecast_from="1970-01-01T00:00:00Z",
    )

    svg_nodes = list(_walk(result["ribbon"]))
    zones = [n for n in svg_nodes if n["attrs"].get("class") == "price-forecast-zone"]
    assert len(zones) == 1
    assert zones[0]["attrs"]["x"] == "0.0"
    assert zones[0]["attrs"]["width"] == "1000.0"

    caps = [n for n in svg_nodes if n["attrs"].get("class") == "price-fc-cap"]
    assert len(caps) == 4
    assert not any(n["attrs"].get("class") == "forecast-boundary" for n in svg_nodes)

    scale_texts = [n["textContent"] for n in _walk(result["scale"]) if n["textContent"]]
    assert any(txt == "overview.price.forecast_only" for txt in scale_texts)


def test_leading_gap_does_not_receive_forecast_hatch_or_floating_boundary() -> None:
    hour = 3600000
    # Visible window starts at hour 0, cutoff is hour 1, but first bar is at hour 2.
    prices = [{"t": (i + 2) * hour, "v": 0.4 + i * 0.1} for i in range(4)]
    result = _run_ribbon(
        prices,
        t0=0,
        t1=6 * hour,
        now=2 * hour,
        forecast_from="1970-01-01T01:00:00Z",
    )

    svg_nodes = list(_walk(result["ribbon"]))
    zones = [n for n in svg_nodes if n["attrs"].get("class") == "price-forecast-zone"]
    assert len(zones) == 1
    # Hatch starts at hour 2 (x=333.3), not hour 1 inside the empty leading gap.
    assert float(zones[0]["attrs"]["x"]) == pytest.approx(333.3, abs=0.2)
    assert float(zones[0]["attrs"]["width"]) == pytest.approx(666.7, abs=0.2)
    assert not any(n["attrs"].get("class") == "forecast-boundary" for n in svg_nodes)
