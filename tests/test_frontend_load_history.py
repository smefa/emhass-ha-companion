"""Recorded deferrable-load binary history helpers (runs the real JS under node)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

FRONTEND = Path(__file__).parents[1] / "custom_components" / "emhass_companion" / "frontend"
CORE = FRONTEND / "emhass-core.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_SCRIPT = """
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const rs = src.match(/function recordedSeries[\\s\\S]*?\\n}\\n/)[0];
const rr = src.match(/function recordedRuns[\\s\\S]*?\\n}\\n/)[0];
const { recordedSeries, recordedRuns } = new Function(
  rs + "\\n" + rr + "; return { recordedSeries, recordedRuns };"
)();
const payload = JSON.parse(process.argv[2]);
if (payload.op === "series") {
  console.log(JSON.stringify(
    recordedSeries(payload.result, payload.entityId, payload.invert, payload.binary)
  ));
} else {
  console.log(JSON.stringify(recordedRuns(payload.points, payload.from, payload.to)));
}
"""


def _series(
    result: dict, entity_id: str, *, invert: bool = False, binary: bool = False
) -> list[dict]:
    args = json.dumps(
        {
            "op": "series",
            "result": result,
            "entityId": entity_id,
            "invert": invert,
            "binary": binary,
        }
    )
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(CORE), args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def _runs(points: list[dict], start: float, end: float) -> list[dict]:
    args = json.dumps({"op": "runs", "points": points, "from": start, "to": end})
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(CORE), args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def test_binary_recorded_series_maps_on_off_and_closes_on_unavailable() -> None:
    result = {
        "binary_sensor.hot_water_running": [
            {"s": "off", "lu": 100},
            {"s": "on", "lu": 200},
            {"s": "unavailable", "lu": 300},
            {"state": "on", "last_updated": 400},
            {"s": "off", "lu": 500},
        ]
    }

    points = _series(result, "binary_sensor.hot_water_running", binary=True)

    assert points == [
        {"t": 100_000, "v": 0},
        {"t": 200_000, "v": 1},
        {"t": 300_000, "v": 0},
        {"t": 400_000, "v": 1},
        {"t": 500_000, "v": 0},
    ]


def test_numeric_recorded_series_still_skips_unavailable_and_inverts() -> None:
    result = {
        "sensor.battery_power": [
            {"s": "1000", "lu": 10},
            {"s": "unavailable", "lu": 20},
            {"s": "-500", "lu": 30},
        ]
    }

    points = _series(result, "sensor.battery_power", invert=True, binary=False)

    assert points == [
        {"t": 10_000, "v": -1000},
        {"t": 30_000, "v": 500},
    ]


def test_recorded_runs_clips_boundaries_and_extends_active_run_to_now() -> None:
    points = [
        {"t": 50, "v": 1},  # started before window [100, 500]
        {"t": 150, "v": 0},
        {"t": 250, "v": 1},
        {"t": 300, "v": 1},  # duplicate on point merges
        {"t": 350, "v": 0},
        {"t": 450, "v": 1},  # still running at end of window
    ]

    assert _runs(points, 100, 500) == [
        {"start": 100, "end": 150},
        {"start": 250, "end": 350},
        {"start": 450, "end": 500},
    ]


def test_recorded_runs_ignores_out_of_window_and_empty_spans() -> None:
    points = [
        {"t": 10, "v": 1},
        {"t": 50, "v": 0},
        {"t": 600, "v": 1},
    ]

    assert _runs(points, 100, 500) == []
    assert _runs(points, 500, 500) == []
    assert _runs([], 100, 500) == []
