"""Fleet card data reading (runs the real JS under node)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

CARD = (
    Path(__file__).parents[1] / "custom_components/emhass_companion/frontend/emhass-fleet-card.js"
)
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_SCRIPT = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const pick = (re) => src.match(re)[0];
const body = [
  pick(/const PLATFORM[^\n]*\n/),
  pick(/const LINE_COLORS[^\n]*\n/),
  pick(/const IDLE_W[^\n]*\n/),
  pick(/function fleetView[\s\S]*?\n}\n/),
  pick(/function describePower[\s\S]*?\n}\n/),
  pick(/const FLEET_SECTIONS = [\s\S]*?\n];\n/),
  pick(/const FLEET_KEYS[^\n]*\n/),
  pick(/function fleetOrder[\s\S]*?\n}\n/),
].join("\n");
const stateOf = (hass, id) => (id ? hass.states[id] : undefined);
const isUsable = (s) => Boolean(s) && s.state !== "unknown" && s.state !== "unavailable";
const num = (s) => Number(s.state);
const series = (s) => ((s && s.attributes.forecast) || []).map((p) => ({ t: Date.parse(p.time), v: p.value }));
const formatPower = (w) => `${Math.round(w)} W`;
const factory = new Function("stateOf", "isUsable", "num", "series", "formatPower",
  body + "; return { fleetView, describePower, fleetOrder };");
const { fleetView, describePower, fleetOrder } = factory(stateOf, isUsable, num, series, formatPower);
const input = JSON.parse(process.argv[2]);
console.log(JSON.stringify({
  view: fleetView(input.hass, input.hub),
  charging: describePower(-1500, "charge"),
  held: describePower(900, "held"),
  idle: describePower(10, "idle"),
  order: fleetOrder({ order: ["show_warnings", "bogus", "show_batteries", "show_warnings"] }),
}));
"""


def _run(payload: dict) -> dict:
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(CARD), json.dumps(payload)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def test_two_batteries_are_told_apart_by_id_and_weighted_by_capacity() -> None:
    def reg(key: str) -> dict:
        return {"platform": "emhass_companion", "translation_key": key}

    hass = {
        "entities": {
            "sensor.p_a": reg("fleet_battery_power"),
            "sensor.p_b": reg("fleet_battery_power"),
            "sensor.s_a": reg("fleet_battery_soc"),
            "sensor.s_b": reg("fleet_battery_soc"),
            "sensor.inv": reg("fleet_inverter_power"),
            "switch.b_ctl": reg("fleet_battery_control"),
        },
        "states": {
            "sensor.p_a": {
                "state": "-1000",
                "attributes": {"battery_id": "a", "battery_name": "House"},
            },
            "sensor.p_b": {
                "state": "500",
                "attributes": {"battery_id": "b", "battery_name": "Garage"},
            },
            "sensor.s_a": {
                "state": "80",
                "attributes": {"battery_id": "a", "battery_name": "House", "capacity_wh": 13000},
            },
            "sensor.s_b": {
                "state": "20",
                "attributes": {"battery_id": "b", "battery_name": "Garage", "capacity_wh": 3000},
            },
            "sensor.inv": {
                "state": "700",
                "attributes": {"inverter_id": "i", "inverter_name": "SPA1"},
            },
            "switch.b_ctl": {"state": "off", "attributes": {"battery_id": "b"}},
            "switch.master": {"state": "on", "attributes": {}},
            "sensor.savings": {
                "state": "1",
                "attributes": {
                    "batteries": [
                        {"id": "a", "name": "House", "charged_kwh": 2.5, "discharged_kwh": 1}
                    ]
                },
            },
        },
    }
    hub = {"sensor.savings_today": "sensor.savings", "switch.control_enabled": "switch.master"}
    result = _run({"hass": hass, "hub": hub})
    view = result["view"]

    assert [b["name"] for b in view["batteries"]] == ["Garage", "House"]
    house = view["batteries"][1]
    assert house["chargedKwh"] == 2.5
    # No switch of its own: follows the master switch. The garage has one.
    assert house["controlOn"] is True
    assert view["batteries"][0]["controlOn"] is False
    assert view["summary"]["batteryPower"] == -500
    assert view["summary"]["soc"] == pytest.approx((80 * 13000 + 20 * 3000) / 16000)
    assert view["inverters"][0]["name"] == "SPA1"
    assert result["charging"]["kind"] == "charge"
    assert result["held"]["kind"] == "held"
    assert result["idle"]["kind"] == "idle"


def test_section_order_drops_unknown_keys_and_appends_missing_ones() -> None:
    order = _run({"hass": {"entities": {}, "states": {}}, "hub": {}})["order"]
    assert order[:2] == ["show_warnings", "show_batteries"]
    assert "bogus" not in order
    assert len(order) == len(set(order)) == 7
