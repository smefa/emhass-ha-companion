"""Price ribbon colours in the card core (runs the real JS under node)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

CORE = (
    Path(__file__).parents[1]
    / "custom_components"
    / "emhass_companion"
    / "frontend"
    / "emhass-core.js"
)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_SCRIPT = """
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("/* ------------------------------------------------------- price colouring */");
const end = src.indexOf("/**\\n * The energy under a stepped power series");
const body = src.slice(start, end).replace(/\\r/g, "");
const api = new Function(body + "; return { priceReference, priceScale };")();
const { kind, args } = JSON.parse(process.argv[2]);
if (kind === "reference") {
  console.log(JSON.stringify(api.priceReference(args.points, args.now)));
} else {
  const colour = api.priceScale(args.lo, args.hi, args.ref);
  console.log(JSON.stringify(args.prices.map(colour)));
}
"""

DAY = 86_400_000
DEEP_BLUE, BLUE, TEAL, GREEN, LIME, YELLOW, ORANGE, RED, PURPLE = (
    "#1e88e5",
    "#4fc3f7",
    "#1de9b6",
    "var(--emh-ok)",
    "#b2ff59",
    "#fdd835",
    "#fb8c00",
    "var(--emh-bad)",
    "#ab47bc",
)
REF = {"low": 0.2, "high": 1.0, "peak": 1.2}


def _run(kind: str, args: dict) -> object:
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(CORE), json.dumps({"kind": kind, "args": args})],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def _colours(prices: list[float], ref: dict | None) -> list[str]:
    return _run("scale", {"lo": min(prices), "hi": max(prices), "ref": ref, "prices": prices})  # type: ignore[return-value]


def _distinct(colours: list[str]) -> int:
    return len(set(colours))


def test_a_cheap_day_stays_between_blue_and_green() -> None:
    colours = _colours([0.20, 0.25, 0.30, 0.35], REF)
    assert colours[0] == BLUE
    assert colours[-1] == GREEN
    assert _distinct(colours) >= 3


def test_an_expensive_day_stays_between_yellow_and_purple() -> None:
    colours = _colours([0.80, 0.90, 1.00, 1.10, 1.30], REF)
    assert colours[0] == YELLOW
    assert colours[2] == RED
    assert colours[3].startswith(f"color-mix(in srgb, {PURPLE} ")
    assert colours[4] == PURPLE


def test_a_wide_day_uses_the_whole_ramp() -> None:
    # REF spans 0.2 to 1.0 (peak 1.2); colours sit at <0% (deep blue),
    # 0%, 10%, 22%, 36%, 50%, 75%, 100%, and >= peak (purple).
    colours = _colours([0.15, 0.20, 0.28, 0.376, 0.488, 0.60, 0.80, 1.00, 1.20], REF)
    assert colours == [DEEP_BLUE, BLUE, TEAL, GREEN, LIME, YELLOW, ORANGE, RED, PURPLE]


def test_cool_prices_transition_through_teal_to_green() -> None:
    # At 10% of the scale the ribbon is already teal, before reaching green at 22%.
    colours = _colours([0.20, 0.28, 0.376, 1.0], REF)
    assert colours[1] == TEAL
    assert colours[2] == GREEN


def test_a_flat_day_is_coloured_by_its_level_not_its_spread() -> None:
    assert _colours([0.1, 0.1], REF) == [DEEP_BLUE, DEEP_BLUE]
    assert _colours([0.2, 0.2], REF) == [BLUE, BLUE]
    assert _colours([1.0, 1.0], REF) == [RED, RED]
    assert _colours([1.2, 1.2], REF) == [PURPLE, PURPLE]


def test_tied_p90_and_p98_keeps_threshold_red_and_spikes_purple() -> None:
    colours = _colours([0.20, 1.00, 1.40], {"low": 0.2, "high": 1.0, "peak": 1.0})
    assert colours == [BLUE, RED, PURPLE]


def test_zero_and_negative_prices_are_always_deep_blue() -> None:
    colours = _colours([-0.4, 0.0, 0.5, 1.0], {"low": 0.0, "high": 1.0, "peak": 1.2})
    assert colours[0] == DEEP_BLUE
    assert colours[1] == DEEP_BLUE


def test_without_a_reference_the_window_fills_the_ramp() -> None:
    colours = _colours([0.30, 0.45, 0.60, 0.75, 0.90], None)
    assert colours[0] == BLUE
    assert colours[-1] == RED
    assert _distinct(colours) == 5


def test_a_reference_with_no_spread_is_ignored() -> None:
    assert _colours([0.30, 0.90], {"low": 0.5, "high": 0.5}) == [BLUE, RED]


def _history(prices: list[float], days: float) -> list[dict]:
    step = days * DAY / len(prices)
    return [{"t": i * step, "v": v} for i, v in enumerate(prices)]


def test_the_reference_uses_p1_p90_and_p98_and_ignores_a_lone_spike() -> None:
    # 1000 equal steps over 10 days with distinct P1 (0.30), P90 (0.80), and
    # P98 (1.20), plus a 0.1% negative outlier (-2.0) and a 0.1% spike (9.0).
    prices = [-2.0] + [0.30] * 9 + [0.80] * 890 + [1.20] * 80 + [1.60] * 19 + [9.0]
    ref = _run("reference", {"points": _history(prices, 10), "now": 10 * DAY})
    assert ref is not None
    assert ref["low"] == pytest.approx(0.30)
    assert ref["high"] == pytest.approx(0.80)
    assert ref["peak"] == pytest.approx(1.20)


def test_the_reference_low_end_is_never_below_zero() -> None:
    prices = [-0.5 + 1.5 * (i % 10) / 9 for i in range(1000)]
    ref = _run("reference", {"points": _history(prices, 10), "now": 10 * DAY})
    assert ref is not None
    assert ref["low"] == 0


def test_too_little_history_gives_no_reference() -> None:
    prices = [0.4 + 0.6 * (i % 10) / 9 for i in range(100)]
    assert _run("reference", {"points": _history(prices, 1), "now": DAY}) is None


def test_a_series_with_no_spread_gives_no_reference() -> None:
    assert _run("reference", {"points": _history([0.5] * 200, 10), "now": 10 * DAY}) is None


def test_a_recorder_outage_is_not_counted_as_time_at_the_last_price() -> None:
    # One day of prices, then `unavailable` (kept as a null reading) for nine.
    points = [*_history([0.4 + 0.6 * (i % 10) / 9 for i in range(100)], 1), {"t": DAY, "v": None}]
    assert _run("reference", {"points": points, "now": 10 * DAY}) is None


_STORAGE_SCRIPT = """
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("/* ------------------------------------------------------- price colouring */");
const end = src.indexOf("/**\\n * The energy under a stepped power series");
const body = src.slice(start, end).replace(/\\r/g, "");
const { saved, now, wsPoints } = JSON.parse(process.argv[2]);
const store = new Map(Object.entries(saved || {}));
const fakeWindow = {
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  },
};
const recordedSeries = (res) => res;
const api = new Function("window", "recordedSeries", body + "; return { readPriceReference };")(
  fakeWindow,
  recordedSeries,
);
let wsCalls = 0;
let refreshes = 0;
const card = { isConnected: true, refresh: () => { refreshes++; } };
const hass = {
  callWS: () => {
    wsCalls++;
    return Promise.resolve(wsPoints);
  },
};
const first = api.readPriceReference(card, hass, "sensor.buy_price", now);
setTimeout(() => {
  const after = api.readPriceReference(card, hass, "sensor.buy_price", now + 1000);
  console.log(JSON.stringify({ first, after, wsCalls, refreshes, stored: Object.fromEntries(store) }));
}, 0);
"""


def _run_storage(saved: dict[str, str], now: int, ws_points: list[dict]) -> dict:
    out = subprocess.run(
        [
            "node",
            "-e",
            _STORAGE_SCRIPT,
            str(CORE),
            json.dumps({"saved": saved, "now": now, "wsPoints": ws_points}),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def test_fresh_localstorage_reference_is_used_without_fetching() -> None:
    now = 10 * DAY
    saved = {
        "emhass-companion.price-ref.sensor.buy_price": json.dumps(
            {
                "low": 0.84,
                "high": 2.9,
                "peak": 3.2,
                "at": now - 3_600_000,
                "p0": 0.01,
                "p1": 0.9,
                "p2": 0.98,
            }
        )
    }
    res = _run_storage(saved, now, [])
    assert res["first"] == {"low": 0.84, "high": 2.9, "peak": 3.2}
    assert res["wsCalls"] == 0
    assert res["refreshes"] == 0


def test_stale_localstorage_reference_renders_immediately_and_refreshes() -> None:
    now = 10 * DAY
    saved = {
        "emhass-companion.price-ref.sensor.buy_price": json.dumps(
            {
                "low": 0.84,
                "high": 2.9,
                "peak": 3.2,
                "at": now - 13 * 3_600_000,
                "p0": 0.01,
                "p1": 0.9,
                "p2": 0.98,
            }
        )
    }
    fresh_points = _history([1.0 + 3.0 * (i % 10) / 9 for i in range(1000)], 10)
    res = _run_storage(saved, now, fresh_points)
    # First synchronous call still gets the cached colours, not null.
    assert res["first"] == {"low": 0.84, "high": 2.9, "peak": 3.2}
    assert res["wsCalls"] == 1
    assert res["refreshes"] == 1
    assert res["after"]["low"] >= 1.0
    assert res["after"]["peak"] >= res["after"]["high"]
    stored = json.loads(res["stored"]["emhass-companion.price-ref.sensor.buy_price"])
    assert stored["at"] == now
    assert stored["low"] == res["after"]["low"]
    assert stored["peak"] == res["after"]["peak"]


def test_localstorage_reference_with_old_percentiles_is_invalidated() -> None:
    now = 10 * DAY
    saved = {
        "emhass-companion.price-ref.sensor.buy_price": json.dumps(
            {"low": 0.84, "high": 2.9, "at": now - 3_600_000, "p0": 0.05, "p1": 0.9}
        )
    }
    fresh_points = _history([1.0 + 3.0 * (i % 10) / 9 for i in range(1000)], 10)
    res = _run_storage(saved, now, fresh_points)
    assert res["first"] is None
    assert res["wsCalls"] == 1
    assert res["refreshes"] == 1
    stored = json.loads(res["stored"]["emhass-companion.price-ref.sensor.buy_price"])
    assert stored["p0"] == 0.01
    assert stored["p1"] == 0.9
    assert stored["p2"] == 0.98
