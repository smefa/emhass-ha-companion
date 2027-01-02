"""Exercise the experimental TOU hybrid using the unmodified HA profile engine."""

from datetime import UTC, datetime, timedelta

from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import load_yaml
import pytest

from custom_components.emhass_companion.profiles import BUILTIN_ROOT, Profile
from custom_components.emhass_companion.profiles.engine import (
    async_execute_steps,
    render_action,
    without_skipped_steps,
)
from custom_components.emhass_companion.profiles.schema import ProfileError, validate_document

CHARGE = "number.total_charge"
GRID_ONLY = "number.grid_charge_maximum_power"
AC = "switch.charge_from_grid"
DIS = "number.discharge"
MODE = "select.working_mode"
PV = "select.pv_priority"
TOU = "sensor.tou"
BATT = "sensor.plan_battery"
NET = "sensor.plan_grid"
STALE = "binary_sensor.stale"
HEALTH = "binary_sensor.health"
STATUS = "sensor.optim_status"
ACTION = "sensor.battery_action"
SYSTEM = "select.system_mode"
NOW = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)
NUM = {"min": 0, "max": 5000, "unit_of_measurement": "W"}
MODES = {"options": ["time_of_use_luna2000", "maximise_self_consumption"]}
PV_MODES = {"options": ["charge", "fed_to_grid"]}


@pytest.fixture
async def setup_hybrid(hass, freezer):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(NOW)
    path = BUILTIN_ROOT / "inverter" / "huawei_tou_hybrid.yaml"
    doc = validate_document(load_yaml(str(path)))
    profile = Profile(
        key="inverter/huawei_tou_hybrid",
        path=str(path),
        kind="inverter",
        name=doc["name"],
        document=doc,
    )
    options = {
        "battery_device": "battery",
        "inverter_device": "inverter",
        "hybrid_charge_limit": CHARGE,
        "hybrid_ac_switch": AC,
        "hybrid_discharge_limit": DIS,
        "hybrid_mode": MODE,
        "hybrid_pv_priority": PV,
        "hybrid_tou_readback": TOU,
        "hybrid_battery_forecast": BATT,
        "hybrid_grid_forecast": NET,
        "hybrid_plan_stale": STALE,
        "hybrid_source_health": HEALTH,
        "hybrid_optim_status": STATUS,
        "hybrid_last_action": ACTION,
        "hybrid_system_mode": SYSTEM,
        "hybrid_charge_max_w": 5000,
        "hybrid_discharge_max_w": 5000,
    }
    hass.states.async_set(CHARGE, "5000", NUM)
    hass.states.async_set(GRID_ONLY, "4200", NUM)
    hass.states.async_set(AC, "on")
    hass.states.async_set(DIS, "5000", NUM)
    hass.states.async_set(MODE, "time_of_use_luna2000", MODES)
    hass.states.async_set(PV, "charge", PV_MODES)
    hass.states.async_set(STALE, "off")
    hass.states.async_set(HEALTH, "off", {"blind_critical_entities": []})
    hass.states.async_set(STATUS, "Optimal")
    hass.states.async_set(SYSTEM, "auto")
    readback(hass, [])
    return profile, options


def readback(hass, periods):
    hass.states.async_set(
        TOU, str(len(periods)), {f"Period {i + 1}": p for i, p in enumerate(periods)}
    )


def plan(hass, rows, start=NOW):
    times = [(start + timedelta(minutes=15 * i)).isoformat() for i in range(len(rows))]
    for entity, column in ((BATT, 0), (NET, 1)):
        hass.states.async_set(
            entity,
            str(rows[0][column]),
            {
                "forecast": [
                    {"time": t, "value": r[column]} for t, r in zip(times, rows, strict=True)
                ]
            },
        )


def calls(hass, setup_hybrid, action, power=0, **kwargs):
    profile, options = setup_hybrid
    result = without_skipped_steps(
        render_action(hass, profile, options, action, power_w=power, **kwargs)
    )
    assert all(step.get("target", {}).get("entity_id") != GRID_ONLY for step in result)
    return result


def service(steps, name):
    return [s for s in steps if s["service"] == name]


def values(steps, entity):
    return [
        s["data"]["value"]
        for s in service(steps, "number.set_value")
        if s["target"]["entity_id"] == entity
    ]


async def test_compiles_periods_and_sets_exact_charge_power(hass, setup_hybrid):
    plan(hass, [(-3000, 4100), (-1000, 2100), (0, 1000), (1500, 300), (2500, -1000)])
    steps = calls(hass, setup_hybrid, "force_charge", 3000)
    assert (
        service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"]
        == "08:00-08:30/2/+\n08:45-09:15/2/-"
    )
    assert not values(steps, DIS)
    assert values(steps, CHARGE) == [3000]
    assert not service(steps, "select.select_option")
    assert not service(steps, "huawei_solar.forcible_discharge")


async def test_prearm_only_after_schedule_confirmation(hass, setup_hybrid):
    plan(hass, [(0, 1000), (-2200, 3000), (-5000, 6000)])
    steps = calls(hass, setup_hybrid, "idle")
    assert service(steps, "huawei_solar.set_tou_periods")
    assert not values(steps, CHARGE)
    readback(hass, ["08:15-08:45/2/+"])
    steps = calls(hass, setup_hybrid, "idle")
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert values(steps, CHARGE) == [2200]
    assert not values(steps, DIS)
    assert service(steps, "select.select_option")[-1]["data"]["option"] == "fed_to_grid"


async def test_partial_discharge_in_tou_without_force(hass, setup_hybrid):
    plan(hass, [(1200, 800), (1500, 500)])
    steps = calls(hass, setup_hybrid, "force_discharge", 1200)
    assert values(steps, DIS) == [1200]
    assert service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"] == "08:00-08:30/2/-"
    assert not service(steps, "huawei_solar.forcible_discharge")


async def test_export_is_time_limited_and_clamped(hass, setup_hybrid, freezer):
    plan(hass, [(5000, -4200), (4000, -3000)])
    freezer.move_to(NOW + timedelta(minutes=12, seconds=30))
    steps = calls(hass, setup_hybrid, "force_discharge", 6000)
    assert not values(steps, DIS)
    assert service(steps, "huawei_solar.forcible_discharge")[0]["data"] == {
        "power": 5000,
        "duration": 3,
    }
    assert not service(steps, "huawei_solar.stop_forcible_charge")
    steps = calls(hass, setup_hybrid, "force_discharge", 1500, no_discharge_to_grid=True)
    assert not service(steps, "huawei_solar.forcible_discharge")
    assert service(steps, "huawei_solar.stop_forcible_charge")


async def test_pv_only_charge_does_not_arm_grid(hass, setup_hybrid):
    plan(hass, [(-1500, 0), (-1300, -500)])
    hass.states.async_set(PV, "fed_to_grid", PV_MODES)
    hass.states.async_set(CHARGE, "5000", NUM)
    steps = calls(hass, setup_hybrid, "self_consume")
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert values(steps, CHARGE) == [1500]
    assert not service(steps, "switch.turn_off")
    assert service(steps, "select.select_option")[0]["data"]["option"] == "charge"


@pytest.mark.parametrize("bad", ["stale", "blind", "relaxed", "manual", "restore"])
async def test_unhealthy_or_manual_hands_back_without_schedule(hass, setup_hybrid, bad):
    plan(hass, [(-3000, 4000), (-3000, 4000)])
    hass.states.async_set(CHARGE, "3000", NUM)
    if bad == "stale":
        hass.states.async_set(STALE, "on")
    elif bad == "blind":
        hass.states.async_set(HEALTH, "on", {"blind_critical_entities": ["sensor.soc"]})
    elif bad == "relaxed":
        hass.states.async_set(STATUS, "Optimal (Relaxed)")
    elif bad == "manual":
        hass.states.async_set(SYSTEM, "self_consume")
    steps = calls(hass, setup_hybrid, "restore" if bad == "restore" else "self_consume")
    assert values(steps, CHARGE) == [5000]
    assert not values(steps, DIS)
    assert service(steps, "switch.turn_off")
    assert not service(steps, "switch.turn_on")
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert service(steps, "huawei_solar.stop_forcible_charge")
    assert (
        service(steps, "select.select_option")[0]["data"]["option"] == "maximise_self_consumption"
    )


async def test_midnight_and_seven_period_limit(hass, setup_hybrid, freezer):
    start = NOW.replace(hour=23, minute=45)
    freezer.move_to(start)
    plan(hass, [(-1000, 2500)] * 2 + [(1000, 100), (-1000, 2500)] * 5, start)
    steps = calls(hass, setup_hybrid, "force_charge", 1000)
    periods = service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"].splitlines()
    assert len(periods) == 7
    assert periods[:2] == ["23:45-24:00/2/+", "00:00-00:15/3/+"]


async def test_phase_guard_idle_blocks_active_charge(hass, setup_hybrid):
    plan(hass, [(-5000, 6000), (-5000, 6000)])
    readback(hass, ["08:00-08:30/2/+"])
    hass.states.async_set(CHARGE, "5000", NUM)
    steps = calls(hass, setup_hybrid, "idle")
    assert not values(steps, CHARGE)
    assert not values(steps, DIS)
    assert service(steps, "switch.turn_off")
    assert not service(steps, "switch.turn_on")
    assert not service(steps, "huawei_solar.set_tou_periods")


async def test_invalid_actuator_is_rejected_before_any_write(hass, setup_hybrid):
    plan(hass, [(0, 1000)])
    hass.states.async_set(DIS, "0", {**NUM, "unit_of_measurement": "kW"})
    with pytest.raises(ProfileError, match="TOU hybrid: reconfigure"):
        calls(hass, setup_hybrid, "idle")


async def test_local_weekday_is_not_utc_weekday(hass, setup_hybrid, freezer):
    await hass.config.async_set_time_zone("Europe/Stockholm")
    start = NOW.replace(hour=22, minute=45)
    freezer.move_to(start)
    plan(hass, [(-1200, 2500)] * 2, start)
    steps = calls(hass, setup_hybrid, "force_charge", 1200)
    assert (
        service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"]
        == "23:45-24:00/2/+\n00:00-00:15/3/+"
    )


async def test_missing_readback_does_not_prearm(hass, setup_hybrid):
    plan(hass, [(0, 1000), (-3000, 4000)])
    hass.states.async_set(TOU, "unavailable")
    hass.states.async_set(CHARGE, "5000", NUM)
    steps = calls(hass, setup_hybrid, "idle")
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert not values(steps, CHARGE)
    assert service(steps, "switch.turn_off")
    assert values(steps, DIS) == [0]


async def test_phase_guard_discharge_does_not_force_grid_export(hass, setup_hybrid):
    plan(hass, [(-3000, 4000), (-3000, 4000)])
    steps = calls(hass, setup_hybrid, "force_discharge", 1000)
    assert not service(steps, "huawei_solar.forcible_discharge")
    assert values(steps, DIS) == [1000]
    assert (
        service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"]
        == "08:00-08:15/2/-\n08:15-08:30/2/+"
    )


async def test_identical_pending_write_has_two_minute_grace(hass, setup_hybrid, freezer):
    plan(hass, [(0, 1000), (-3000, 4000)])
    first = calls(hass, setup_hybrid, "idle")
    sent = service(first, "huawei_solar.set_tou_periods")
    assert sent
    hass.states.async_set(
        ACTION,
        "idle",
        {
            "control_enabled": True,
            "applied": True,
            "error": None,
            "at": NOW.isoformat(),
            "steps": sent,
        },
    )
    freezer.move_to(NOW + timedelta(seconds=30))
    # The hardware sensor still shows the old schedule; do not immediately rewrite.
    assert not service(calls(hass, setup_hybrid, "idle"), "huawei_solar.set_tou_periods")
    freezer.move_to(NOW + timedelta(seconds=121))
    assert service(calls(hass, setup_hybrid, "idle"), "huawei_solar.set_tou_periods")
    freezer.move_to(NOW + timedelta(seconds=45))
    plan(hass, [(0, 1000), (0, 1000), (-3000, 4000)])
    assert service(calls(hass, setup_hybrid, "idle"), "huawei_solar.set_tou_periods")


async def test_idle_without_period_keeps_both_nonzero_limits(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    hass.states.async_set(CHARGE, "3200", NUM)
    hass.states.async_set(DIS, "2700", NUM)
    readback(hass, ["00:00-00:14//+"])
    steps = calls(hass, setup_hybrid, "idle")
    assert not service(steps, "number.set_value")
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert not service(steps, "switch.turn_off")
    assert not service(steps, "switch.turn_on")


async def test_stale_charge_window_is_cleared_between_ac_switch_writes(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    readback(hass, ["08:00-08:30/2/+"])
    steps = calls(hass, setup_hybrid, "idle")
    services = [step["service"] for step in steps]
    assert services.index("switch.turn_off") < services.index("huawei_solar.set_tou_periods")
    assert services.index("huawei_solar.set_tou_periods") < services.index("switch.turn_on")
    assert service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"] == "00:00-00:14//+"
    assert not service(steps, "number.set_value")


async def test_normal_export_same_cap_does_not_rewrite_numbers(hass, setup_hybrid):
    plan(hass, [(5000, -4200), (5000, -4200)])
    readback(hass, ["08:00-08:30/2/-"])
    steps = calls(hass, setup_hybrid, "force_discharge", 5000)
    assert not service(steps, "number.set_value")
    assert service(steps, "huawei_solar.forcible_discharge")[0]["data"]["power"] == 5000
    assert not service(steps, "huawei_solar.set_tou_periods")


async def test_stale_active_discharge_window_inhibits_until_cleared(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    readback(hass, ["08:00-08:30/2/-"])
    steps = calls(hass, setup_hybrid, "idle")
    assert values(steps, DIS) == [0]
    assert not values(steps, CHARGE)
    assert service(steps, "huawei_solar.set_tou_periods")[0]["data"]["periods"] == "00:00-00:14//+"


async def test_prearm_next_discharge_only_when_readback_confirmed(hass, setup_hybrid):
    plan(hass, [(0, 1000), (1700, 500)])
    steps = calls(hass, setup_hybrid, "idle")
    assert not values(steps, DIS)
    readback(hass, ["08:15-08:30/2/-"])
    steps = calls(hass, setup_hybrid, "idle")
    assert values(steps, DIS) == [1700]
    hass.states.async_set(DIS, "1700", NUM)
    steps = calls(hass, setup_hybrid, "idle")
    assert not values(steps, DIS)


async def test_recover_nonzero_cap_after_inhibited_discharge(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    readback(hass, ["00:00-00:14//+"])
    hass.states.async_set(DIS, "0", NUM)
    assert values(calls(hass, setup_hybrid, "idle"), DIS) == [5000]
    hass.states.async_set(DIS, "5000", NUM)
    assert not values(calls(hass, setup_hybrid, "idle"), DIS)


async def test_failed_schedule_replacement_does_not_restore_ac(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    readback(hass, ["08:00-08:30/2/+"])
    steps = calls(hass, setup_hybrid, "idle")
    executed = []

    async def record(call: ServiceCall):
        executed.append(f"{call.domain}.{call.service}")
        if call.domain == "switch":
            hass.states.async_set(AC, "off" if call.service == "turn_off" else "on")
        if call.service == "set_tou_periods":
            raise HomeAssistantError("simulated inverter write failure")

    for step in steps:
        domain, service_name = step["service"].split(".", 1)
        hass.services.async_register(domain, service_name, record)
    with pytest.raises(HomeAssistantError, match="simulated inverter write failure"):
        await async_execute_steps(hass, steps)
    assert executed[0] == "switch.turn_off"
    assert "switch.turn_on" not in executed
    assert hass.states.get(AC).state == "off"


async def test_old_profile_options_fail_without_touching_hardware(hass, setup_hybrid):
    plan(hass, [(0, 1000), (0, 1000)])
    _, options = setup_hybrid
    del options["hybrid_charge_limit"]
    options["hybrid_grid_limit"] = GRID_ONLY
    with pytest.raises(ProfileError, match="TOU hybrid: reconfigure"):
        calls(hass, setup_hybrid, "idle")


async def test_full_day_forecast_matching_period_and_power_needs_no_number_write(
    hass, setup_hybrid
):
    # Typical full 96-slot EMHASS horizon: one active charging window and
    # later discharge/support windows, with the remaining periods idle.
    rows = [(0, 1000)] * 96
    rows[:4] = [(-3000, 4000)] * 4
    rows[24:28] = [(2100, 500)] * 4
    rows[52:56] = [(-2500, 4000)] * 4
    plan(hass, rows)
    readback(hass, ["08:00-09:00/2/+", "14:00-15:00/2/-", "21:00-22:00/2/+"])
    hass.states.async_set(CHARGE, "3000", NUM)
    # The next discharge cap was pre-armed on the preceding action.
    hass.states.async_set(DIS, "2100", NUM)
    steps = calls(hass, setup_hybrid, "force_charge", 3000)
    assert not service(steps, "huawei_solar.set_tou_periods")
    assert not service(steps, "number.set_value")
    assert not service(steps, "switch.turn_off")
    assert not service(steps, "switch.turn_on")
