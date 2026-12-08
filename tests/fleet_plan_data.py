"""A multi-inverter ``/api/v1/plan`` response in the shape EMHASS 0.19 returns.

Shape only: the column names, their order, the 30-minute step, the 48-step
horizon and the topology (3 inverters, batteries on 0 and 1, PV on inverter 2)
follow what the #33 tester's EMHASS returned. The numbers are synthetic and
carry no tester tuning. Rows 10-13 have the two batteries moving in opposite
directions, as seen under negative tariffs; this module only provides that data.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

START = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
STEP = timedelta(minutes=30)
STEPS = 48
OPPOSING_ROWS = range(10, 14)


def fleet_plan_response(
    *,
    start: datetime = START,
    steps: int = STEPS,
    batteries: int = 2,
    inverters: int = 3,
    pv_inverters: tuple[int, ...] = (2,),
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for step in range(steps):
        record: dict[str, Any] = {
            "timestamp": (start + STEP * step).isoformat().replace("+00:00", "Z"),
            "P_Load": 650.0 + 10 * step,
            "P_PV": 0.0,
            "P_grid": 0.0,
            "P_batt": 0.0,
        }
        battery_power = []
        for k in range(batteries):
            power = (-1500.0 if k else 1500.0) if step in OPPOSING_ROWS else 100.0 * (k + 1)
            battery_power.append(power)
            record[f"P_batt_{k}"] = power
        record["P_batt"] = sum(battery_power)
        for k in range(batteries):
            record[f"SOC_opt_{k}"] = round(0.40 + 0.005 * step + 0.1 * k, 4)
        for k in range(batteries):
            record[f"soc_deficit_cost_{k}"] = 0.0
            record[f"soc_surplus_cost_{k}"] = 0.0
        pv = 0.0
        for i in pv_inverters:
            solar = max(0.0, 4000.0 - 150.0 * abs(step - 24))
            record[f"P_PV_{i}"] = solar
            pv += solar
        record["P_PV"] = pv
        hybrid_total = 0.0
        for i in range(inverters):
            power = battery_power[i] if i < batteries else pv
            record[f"P_hybrid_inverter_{i}"] = power
            hybrid_total += power
        record["P_hybrid_inverter"] = hybrid_total
        record.update(
            {
                "P_grid": record["P_Load"] - hybrid_total,
                "unit_load_cost": -0.05 if step in OPPOSING_ROWS else 1.1,
                "unit_prod_price": -0.05 if step in OPPOSING_ROWS else 0.4,
                "optim_status": "Optimal",
                "cost_fun_profit": -0.01,
            }
        )
        records.append(record)
    return {
        "status": "ok",
        "generated_at": start.isoformat().replace("+00:00", "Z"),
        "emhass_schema_version": "1.1",
        "plan": records,
    }


def fleet_last_run(**overrides: Any) -> dict[str, Any]:
    response: dict[str, Any] = {
        "status": "ok",
        "timestamp": START.isoformat().replace("+00:00", "Z"),
        "action": "naive-mpc-optim",
        "emhass_version": "0.19.0",
        "schema_version": "1.1",
        "infeasible": False,
        "error_message": None,
        "warnings": [],
        "errors": [],
        "stage_times": {},
    }
    response.update(overrides)
    return response
