"""Parse a multi-inverter EMHASS plan against the maps its request was sent with.

EMHASS 0.19 (plan schema 1.1) names a multi-battery result by position:
``P_batt_{k}``, ``SOC_opt_{k}``, ``soc_deficit_cost_{k}`` and
``soc_surplus_cost_{k}`` by battery index; ``P_PV_{i}`` by inverter index, only
for inverters that carry PV; ``P_hybrid_inverter_{i}`` by inverter index for
every inverter. Positions mean nothing without the maps of the request that
produced them, so this module reads a result only through a
:class:`~.fleet.RequestSnapshot` and re-keys every column by immutable id.

Nothing here guesses. A column family that does not match the snapshot, or a
value that is not a finite number, refuses the whole plan: publishing a
plausible-looking subset would let an executor act on the wrong battery.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
import math
import re
from typing import Any

from .fleet import RequestSnapshot
from .models import FleetRow, Plan

_BATTERY_POWER = re.compile(r"^P_batt_(\d+)$")
_BATTERY_SOC = re.compile(r"^SOC_opt_(\d+)$")
_BATTERY_DEFICIT_COST = re.compile(r"^soc_deficit_cost_(\d+)$")
_BATTERY_SURPLUS_COST = re.compile(r"^soc_surplus_cost_(\d+)$")
_PV_POWER = re.compile(r"^P_PV_(\d+)$")
_INVERTER_POWER = re.compile(r"^P_hybrid_inverter_(\d+)$")

# Aggregates every multi-battery plan carries next to the per-index columns.
_REQUIRED_TOTALS = ("P_batt", "P_hybrid_inverter")
_OPTIONAL_TOTALS = ("P_PV",)

# Below this a battery counts as idle: EMHASS rounds its columns and a few
# watts of opposite sign are noise, not arbitrage between two batteries.
OPPOSING_FLOW_TOLERANCE_W = 50.0


class FleetPlanError(ValueError):
    """A multi-inverter plan that does not match its request or holds unusable numbers."""


def _indices(record: Mapping[str, Any], pattern: re.Pattern[str]) -> set[int]:
    return {int(match.group(1)) for key in record if (match := pattern.match(key))}


def _finite(record: Mapping[str, Any], key: str, row: int) -> float:
    value = record[key]
    try:
        number = float(value) if value is not None and not isinstance(value, bool) else math.nan
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        raise FleetPlanError(f"Plan row {row} has a non-finite {key} ({value!r}).")
    return number


def _check_family(
    record: Mapping[str, Any],
    pattern: re.Pattern[str],
    label: str,
    expected: Sequence[int],
    *,
    optional: bool = False,
) -> bool:
    """Whether the family is present; raises on any mismatch with ``expected``.

    An optional family may be absent altogether, but never partly present.
    """
    found = _indices(record, pattern)
    if optional and not found:
        return False
    if found != set(expected):
        raise FleetPlanError(
            f"EMHASS returned {len(found)} {label} columns {sorted(found)} but the request "
            f"expects {len(expected)} {sorted(expected)}."
        )
    return True


def _opposing_flow_w(powers: Sequence[float]) -> float:
    """The smaller of the charging and discharging totals beyond the tolerance, else 0."""
    charging = sum(p for p in powers if p > OPPOSING_FLOW_TOLERANCE_W)
    discharging = -sum(p for p in powers if p < -OPPOSING_FLOW_TOLERANCE_W)
    return min(charging, discharging)


def _weighted_soc(socs: Sequence[float], capacities_wh: Sequence[float]) -> float | None:
    total = sum(capacities_wh)
    if total <= 0:
        return None
    return sum(soc * capacity for soc, capacity in zip(socs, capacities_wh, strict=True)) / total


def parse_fleet_plan(
    plan: Plan,
    records: Sequence[Mapping[str, Any]],
    snapshot: RequestSnapshot,
    *,
    capacities_wh: Sequence[float] | None = None,
) -> Plan:
    """``plan`` bound to ``snapshot``, each row carrying its per-id fleet columns.

    ``records`` are the raw ``/api/v1/plan`` rows ``plan`` was parsed from.
    Raises :class:`FleetPlanError` when the columns present do not match the
    snapshot's battery, PV and inverter counts or a value is not finite.

    ``capacities_wh`` are the request's battery capacities by battery position.
    Given, each row's ``soc`` becomes the capacity-weighted mean of the batteries'
    ``SOC_opt``. An interval where one battery charges while another discharges is
    flagged on its :class:`~.models.FleetRow` and named in ``Plan.warnings``; so is
    a ``P_batt`` that is not the sum of the per-battery columns.
    """
    if len(records) != len(plan.rows):
        raise FleetPlanError("Plan rows and raw records differ in length.")

    batteries = range(len(snapshot.battery_ids))
    inverters = range(len(snapshot.inverter_ids))
    pv_inverters = snapshot.pv_inverter_indices
    if capacities_wh is not None and len(capacities_wh) != len(batteries):
        raise FleetPlanError(
            f"The request carries {len(capacities_wh)} battery capacities for "
            f"{len(batteries)} batteries."
        )

    rows = []
    flagged: list[datetime] = []
    mismatched = 0
    for position, (row, record) in enumerate(zip(plan.rows, records, strict=True)):
        _check_family(record, _BATTERY_POWER, "P_batt_k", batteries)
        _check_family(record, _BATTERY_SOC, "SOC_opt_k", batteries)
        has_deficit = _check_family(
            record, _BATTERY_DEFICIT_COST, "soc_deficit_cost_k", batteries, optional=True
        )
        has_surplus = _check_family(
            record, _BATTERY_SURPLUS_COST, "soc_surplus_cost_k", batteries, optional=True
        )
        _check_family(record, _PV_POWER, "P_PV_i", pv_inverters)
        _check_family(record, _INVERTER_POWER, "P_hybrid_inverter_i", inverters)
        for key in _REQUIRED_TOTALS:
            if key not in record:
                raise FleetPlanError(f"EMHASS returned no {key} column for a multi-battery plan.")
            _finite(record, key, position)
        for key in _OPTIONAL_TOTALS:
            if key in record:
                _finite(record, key, position)

        def by_battery(
            prefix: str, record: Mapping[str, Any] = record, position: int = position
        ) -> dict[str, float]:
            return {
                battery_id: _finite(record, f"{prefix}{k}", position)
                for k, battery_id in enumerate(snapshot.battery_ids)
            }

        battery_power = by_battery("P_batt_")
        battery_soc = by_battery("SOC_opt_")
        powers = list(battery_power.values())
        opposing = _opposing_flow_w(powers)
        if opposing:
            flagged.append(row.timestamp)
        # EMHASS rounds each column; allow that, and 0.1 % of the traffic, as slack.
        if abs(sum(powers) - float(record["P_batt"])) > max(
            1.0, 0.001 * sum(abs(power) for power in powers)
        ):
            mismatched += 1
        aggregate_soc = (
            _weighted_soc(list(battery_soc.values()), capacities_wh)
            if capacities_wh is not None
            else None
        )

        rows.append(
            replace(
                row,
                soc=row.soc if aggregate_soc is None else aggregate_soc,
                fleet=FleetRow(
                    battery_power_w=battery_power,
                    battery_soc=battery_soc,
                    battery_soc_deficit_cost=(
                        by_battery("soc_deficit_cost_") if has_deficit else {}
                    ),
                    battery_soc_surplus_cost=(
                        by_battery("soc_surplus_cost_") if has_surplus else {}
                    ),
                    pv_power_w={
                        snapshot.inverter_ids[i]: _finite(record, f"P_PV_{i}", position)
                        for i in pv_inverters
                    },
                    inverter_power_w={
                        inverter_id: _finite(record, f"P_hybrid_inverter_{i}", position)
                        for i, inverter_id in enumerate(snapshot.inverter_ids)
                    },
                    opposing_flow_w=opposing,
                ),
            )
        )
    warnings: list[str] = []
    if flagged:
        warnings.append(
            f"EMHASS planned batteries charging and discharging at the same time in "
            f"{len(flagged)} interval(s), the first at {flagged[0]:%Y-%m-%d %H:%M} UTC. "
            "These intervals are not dispatched: the battery is handed back to the inverter."
        )
    if mismatched:
        warnings.append(
            f"The plan's total battery power differs from the sum of the individual "
            f"batteries in {mismatched} interval(s)."
        )
    return replace(plan, rows=rows, snapshot=snapshot, warnings=tuple(warnings))
