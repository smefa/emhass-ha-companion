"""Plan card step-bar rendering (runs the real JS method under node)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

FRONTEND = Path(__file__).parents[1] / "custom_components" / "emhass_companion" / "frontend"
PLAN_CARD = FRONTEND / "emhass-plan-card.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_SCRIPT = """
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const match = src.match(/  _stepBars\\([\\s\\S]*?\\n  }\\n/);
if (!match) throw new Error("_stepBars not found");
const elements = [];
const svg = (tag, attrs) => {
  elements.push({ tag, attrs });
  return { tag, attrs };
};
const fn = new Function(
  "svg",
  "return ({ " + match[0] + " })._stepBars;"
)(svg);
const payload = JSON.parse(process.argv[2]);
const x = (t) => t;
const y = (v) => 100 - v;
fn(null, payload.slots, payload.now, x, y, 100, "url(#up)", "url(#dn)", "#00f", payload.options);
console.log(JSON.stringify(elements));
"""


def _run_step_bars(slots: list[dict], *, now: float, options: dict | None = None) -> list[dict]:
    args = json.dumps({"slots": slots, "now": now, "options": options})
    out = subprocess.run(
        ["node", "-e", _SCRIPT, str(PLAN_CARD), args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def test_step_bars_without_risers_draws_horizontal_caps_and_keeps_fill() -> None:
    slots = [
        {"start": 0, "end": 10, "v": 20},
        {"start": 10, "end": 20, "v": 20},
        {"start": 20, "end": 30, "v": 40},
        {"start": 30, "end": 40, "v": 10},
    ]

    elements = _run_step_bars(slots, now=0, options={"connectSteps": False})

    assert len(elements) == 2
    fill_path, cap_path = elements[0]["attrs"]["d"], elements[1]["attrs"]["d"]
    assert fill_path == (
        "M 0.00 100.0 L 0.00 80.0 L 10.00 80.0 "
        "L 10.00 80.0 L 20.00 80.0 "
        "L 20.00 60.0 L 30.00 60.0 "
        "L 30.00 90.0 L 40.00 90.0 L 40.00 100.0 Z"
    )
    assert cap_path == (
        "M 0.00 80.0 L 10.00 80.0 L 20.00 80.0 M 20.00 60.0 L 30.00 60.0 M 30.00 90.0 L 40.00 90.0"
    )


def test_step_bars_default_connects_adjacent_steps() -> None:
    slots = [
        {"start": 0, "end": 10, "v": 20},
        {"start": 10, "end": 20, "v": 40},
    ]

    elements = _run_step_bars(slots, now=0)

    assert len(elements) == 2
    cap_path = elements[1]["attrs"]["d"]
    assert cap_path == "M 0.00 80.0 L 10.00 80.0 L 10.00 60.0 L 20.00 60.0"
