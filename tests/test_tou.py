"""Unit tests for the vendor-neutral TOU schedule compiler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.emhass_companion.models import Plan, PlanRow
from custom_components.emhass_companion.profiles.tou import (
    TouCompileConfig,
    compile_tou_schedule,
)

STOCKHOLM = ZoneInfo("Europe/Stockholm")


def _make_plan(
    start_utc: datetime,
    step_minutes: int,
    entries: list[tuple[float, float | None, float | None]],
) -> Plan:
    rows = [
        PlanRow(
            timestamp=start_utc + timedelta(minutes=step_minutes * i),
            p_batt=p_batt,
            p_grid=p_grid,
            p_hybrid_inverter=p_hyb,
        )
        for i, (p_batt, p_grid, p_hyb) in enumerate(entries)
    ]
    return Plan(generated_at=start_utc, schema_version="1.0", rows=rows)


@pytest.mark.parametrize("step_minutes", [15, 30, 60])
def test_cadence_uses_real_slot_boundaries_without_gaps(step_minutes: int) -> None:
    start = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
    plan = _make_plan(start, step_minutes, [(-2000, 2000, None), (-2000, 2000, None)])
    result = compile_tou_schedule(plan, start, TouCompileConfig(), tz=UTC, fallback_step_minutes=15)

    assert result["valid"] is True
    assert result["step_minutes"] == step_minutes
    assert len(result["windows"]) == 1
    win = result["windows"][0]
    assert win["duration_s"] == step_minutes * 60 * 2
    assert win["start"] == "08:00"
    end_hour = 8 + (step_minutes * 2) // 60
    end_min = (step_minutes * 2) % 60
    assert win["end"] == f"{end_hour:02d}:{end_min:02d}"
    assert win["is_current"] is True
    assert win["grid_charge"] is True


def test_midnight_split_and_23_59_end() -> None:
    start = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)
    plan = _make_plan(start, 60, [(-1500, 1500, None), (-1500, 1500, None), (-1500, 1500, None)])

    split_24 = compile_tou_schedule(
        plan, start, TouCompileConfig(split_at_midnight=True, midnight_end="24:00"), tz=UTC
    )
    assert [(w["date"], w["start"], w["end"], w["day_offset"]) for w in split_24["windows"]] == [
        ("2026-06-01", "22:00", "24:00", 0),
        ("2026-06-02", "00:00", "01:00", 1),
    ]
    assert split_24["windows"][0]["weekday"] == 1
    assert split_24["windows"][1]["weekday"] == 2

    split_2359 = compile_tou_schedule(
        plan, start, TouCompileConfig(split_at_midnight=True, midnight_end="23:59"), tz=UTC
    )
    assert split_2359["windows"][0]["end"] == "23:59"


def test_max_windows_truncates_and_marks_truncated() -> None:
    start = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
    plan = _make_plan(
        start,
        30,
        [(-1000, 1000, None), (1000, -1000, None), (-1000, 1000, None), (1000, -1000, None)],
    )
    result = compile_tou_schedule(plan, start, TouCompileConfig(max_windows=2), tz=UTC)
    assert result["truncated"] is True
    assert len(result["windows"]) == 2
    assert result["next_window"]["mode"] == "discharge"


def test_grid_charge_vs_pv_only_classification() -> None:
    start = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    plan = _make_plan(
        start,
        60,
        [
            (-2000, 0, 0),  # PV-only charge
            (-2000, 1500, None),  # grid charge via p_grid
            (-2000, 0, -500),  # grid charge via p_hybrid_inverter
        ],
    )
    no_merge = compile_tou_schedule(plan, start, TouCompileConfig(merge_adjacent=False), tz=UTC)
    assert [w["grid_charge"] for w in no_merge["windows"]] == [False, True, True]
    assert no_merge["has_grid_charge_window"] is True

    pv_only_plan = _make_plan(start, 60, [(-2000, 0, 0)])
    pv_only = compile_tou_schedule(pv_only_plan, start, TouCompileConfig(), tz=UTC)
    assert pv_only["has_grid_charge_window"] is False


def test_spring_forward_dst_compiles_without_blackout_or_cross_gap_merge() -> None:
    # Europe/Stockholm 2026-03-29: 02:00+01:00 jumps to 03:00+02:00 (01:00Z)
    start = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)  # 01:30+01:00
    plan = _make_plan(
        start,
        15,
        [
            (-1000, 1000, None),  # 01:30-01:45+01:00
            (-1000, 1000, None),  # 01:45-02:00+01:00
            (-1000, 1000, None),  # 03:00-03:15+02:00
            (-1000, 1000, None),  # 03:15-03:30+02:00
        ],
    )
    result = compile_tou_schedule(plan, start, TouCompileConfig(), tz=STOCKHOLM)
    assert result["valid"] is True
    assert result["dst_clamped"] is False
    assert [(w["start"], w["end"]) for w in result["windows"]] == [
        ("01:30", "02:00"),
        ("03:00", "03:30"),
    ]


def test_autumn_fallback_dst_clamp_drop_and_reject() -> None:
    # Europe/Stockholm 2026-10-25: 03:00+02:00 falls back to 02:00+01:00 (01:00Z)
    start = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)  # 02:30+02:00 (first pass)
    plan = _make_plan(
        start,
        15,
        [
            (-1000, 1000, None),  # 02:30-02:45+02:00 (00:30Z)
            (-1000, 1000, None),  # 02:45-03:00+02:00 (00:45Z)
            (-2000, 2000, None),  # 02:00-02:15+01:00 (01:00Z, fold=1)
            (-2000, 2000, None),  # 02:15-02:30+01:00 (01:15Z, fold=1)
            (-2000, 2000, None),  # 02:30-02:45+01:00 (01:30Z, fold=1)
            (-2000, 2000, None),  # 02:45-03:00+01:00 (01:45Z, fold=1)
            (1500, -1500, None),  # 03:00-03:15+01:00 (02:00Z, fold=0)
        ],
    )

    clamped = compile_tou_schedule(plan, start, TouCompileConfig(dst_policy="clamp"), tz=STOCKHOLM)
    assert clamped["valid"] is True
    assert clamped["dst_clamped"] is True
    assert [(w["start"], w["end"], w["mode"]) for w in clamped["windows"]] == [
        ("02:30", "03:00", "charge"),
    ]

    dropped = compile_tou_schedule(
        plan, start, TouCompileConfig(dst_policy="drop_ambiguous"), tz=STOCKHOLM
    )
    assert dropped["valid"] is True
    assert dropped["dst_clamped"] is True
    assert [(w["start"], w["end"], w["mode"]) for w in dropped["windows"]] == [
        ("02:30", "03:00", "charge"),
        ("03:00", "03:15", "discharge"),
    ]

    rejected = compile_tou_schedule(
        plan, start, TouCompileConfig(dst_policy="reject"), tz=STOCKHOLM
    )
    assert rejected["valid"] is False
    assert rejected["dst_clamped"] is True
    assert rejected["windows"] == []

    # Starting inside fold=1 compiles monotonically through the second pass and beyond.
    during_fold = datetime(2026, 10, 25, 1, 15, tzinfo=UTC)  # 02:15+01:00 (fold=1)
    fold_result = compile_tou_schedule(
        plan, during_fold, TouCompileConfig(dst_policy="clamp"), tz=STOCKHOLM
    )
    assert fold_result["valid"] is True
    assert fold_result["dst_clamped"] is False
    assert [(w["start"], w["end"], w["mode"]) for w in fold_result["windows"]] == [
        ("02:15", "03:00", "charge"),
        ("03:00", "03:15", "discharge"),
    ]


def test_current_slot_phase_guard_override_is_capped_and_not_merged() -> None:
    start = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    plan = _make_plan(start, 30, [(-5000, 5000, None), (-5000, 5000, None)])

    clamped = compile_tou_schedule(
        plan,
        start,
        TouCompileConfig(),
        tz=UTC,
        round_to=100,
        ceiling_w=2550,
        current_override_mode="charge",
        current_override_w=2550,
    )
    assert clamped["current_charge_w"] == 2500
    assert len(clamped["windows"]) == 2
    assert clamped["windows"][0]["power_w"] == 2500
    assert clamped["windows"][1]["power_w"] == 5000

    reversed_guard = compile_tou_schedule(
        plan,
        start,
        TouCompileConfig(),
        tz=UTC,
        round_to=10,
        ceiling_w=827,
        current_override_mode="discharge",
        current_override_w=827,
    )
    assert reversed_guard["current_discharge_w"] == 820
    assert reversed_guard["windows"][0]["mode"] == "discharge"
    assert reversed_guard["windows"][1]["mode"] == "charge"


def test_invalid_or_handback_plan_returns_empty_schedule() -> None:
    start = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    plan = _make_plan(start, 30, [(-3000, 3000, None)])
    result = compile_tou_schedule(plan, start, TouCompileConfig(), tz=UTC, valid_plan=False)
    assert result["valid"] is False
    assert result["windows"] == []
    assert result["current_window"] is None


def test_grid_charge_prefers_hybrid_reading_does_not_merge_and_preserves_override_permission() -> (
    None
):
    start = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    plan = _make_plan(
        start,
        30,
        [
            (-2000, 1500, 0),  # hybrid AC = 0 -> PV-only even though site imports for house load
            (-2000, 1500, -1000),  # hybrid AC = -1000 -> grid charge
        ],
    )
    result = compile_tou_schedule(plan, start, TouCompileConfig(), tz=UTC)
    assert [(w["start"], w["end"], w["grid_charge"]) for w in result["windows"]] == [
        ("10:00", "10:30", False),
        ("10:30", "11:00", True),
    ]

    # Phase-guard capping a PV-only charge must keep grid_charge False.
    capped = compile_tou_schedule(
        plan,
        start,
        TouCompileConfig(),
        tz=UTC,
        round_to=100,
        ceiling_w=1250,
        current_override_mode="charge",
        current_override_w=1250,
    )
    assert capped["windows"][0]["grid_charge"] is False
    assert capped["windows"][0]["power_w"] == 1200


def test_off_boundary_spring_forward_dst_splits_nonexistent_local_time() -> None:
    lord_howe = ZoneInfo("Australia/Lord_Howe")
    # 2026-10-04: 02:00+10:30 jumps to 02:30+11:00 at 15:30Z.
    start_lh = datetime(2026, 10, 3, 15, 0, tzinfo=UTC)  # 01:30+10:30
    plan_lh = _make_plan(start_lh, 60, [(-2000, 2000, None)])
    result_lh = compile_tou_schedule(
        plan_lh, start_lh, TouCompileConfig(), tz=lord_howe, fallback_step_minutes=60
    )
    assert result_lh["valid"] is True
    assert [(w["start"], w["end"]) for w in result_lh["windows"]] == [
        ("01:30", "02:00"),
        ("02:30", "03:00"),
    ]

    # Off-boundary 60-minute slot crossing Europe/Stockholm spring-forward jump.
    start_se = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)  # 01:30+01:00
    plan_se = _make_plan(start_se, 60, [(-2000, 2000, None)])
    result_se = compile_tou_schedule(
        plan_se, start_se, TouCompileConfig(), tz=STOCKHOLM, fallback_step_minutes=60
    )
    assert result_se["valid"] is True
    assert [(w["start"], w["end"]) for w in result_se["windows"]] == [
        ("01:30", "02:00"),
        ("03:00", "03:30"),
    ]
