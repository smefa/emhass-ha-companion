"""Vendor-neutral Time-of-Use (TOU) schedule compiler for inverter profiles.

Compiles an EMHASS :class:`~..models.Plan` into contiguous local-time windows
that any TOU or schedule-based inverter profile can format into its own vendor
syntax. Handles variable plan cadences (15, 30, 60 min), midnight splits, DST
transitions without a 24-hour blackout, and current-slot phase-guard overrides.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
import math
from typing import Any

from homeassistant.core import HomeAssistant

from ..const import TOU_DST_CLAMP, TOU_DST_DROP_AMBIGUOUS, TOU_DST_POLICIES, TOU_DST_REJECT
from ..models import Plan
from .schema import Profile, ProfileError

_ONE_US = timedelta(microseconds=1)
_FLAG_BY_MODE = {
    "charge": "+",
    "discharge": "-",
    "idle": "0",
}


@dataclass(frozen=True, slots=True)
class TouCompileConfig:
    """Validated runtime configuration for :func:`compile_tou_schedule`."""

    horizon_hours: float = 24.0
    charge_threshold_w: float = 100.0
    discharge_threshold_w: float = 100.0
    grid_charge_threshold_w: float = 100.0
    max_windows: int | None = None
    split_at_midnight: bool = True
    midnight_end: str = "24:00"
    include_idle: bool = False
    merge_adjacent: bool = True
    dst_policy: str = TOU_DST_CLAMP


def empty_tou_schedule(*, step_minutes: int = 0, dst_clamped: bool = False) -> dict[str, Any]:
    """Return the canonical empty/invalid TOU schedule dict exposed to templates."""
    return {
        "valid": False,
        "step_minutes": step_minutes,
        "dst_clamped": dst_clamped,
        "truncated": False,
        "windows": [],
        "current_window": None,
        "next_window": None,
        "has_charge_window": False,
        "has_discharge_window": False,
        "has_grid_charge_window": False,
        "current_charge_w": 0,
        "current_discharge_w": 0,
    }


def _coerce_float(
    raw: Any, field: str, *, min_value: float, max_value: float | None = None
) -> float:
    if isinstance(raw, bool):
        raise ProfileError(f"control.tou.{field} must be a number, got bool")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ProfileError(
            f"control.tou.{field} resolved to {raw!r}, which is not a number"
        ) from None
    if not math.isfinite(value) or value < min_value:
        raise ProfileError(f"control.tou.{field} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ProfileError(f"control.tou.{field} must be <= {max_value}, got {value}")
    return value


def _coerce_optional_int(raw: Any, field: str, *, min_value: int) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ProfileError(f"control.tou.{field} must be an integer, got bool")
    try:
        num = float(raw)
    except (TypeError, ValueError):
        raise ProfileError(
            f"control.tou.{field} resolved to {raw!r}, which is not an integer"
        ) from None
    if not math.isfinite(num) or int(num) != num or int(num) < min_value:
        raise ProfileError(f"control.tou.{field} must be an integer >= {min_value}, got {raw!r}")
    return int(num)


def resolve_tou_config(
    hass: HomeAssistant,
    profile: Profile,
    options: Mapping[str, Any],
    render_fn: Callable[[HomeAssistant, Any, dict[str, Any]], Any],
) -> TouCompileConfig | None:
    """Render and validate ``profile.control['tou']`` against user options."""
    raw_cfg = profile.control.get("tou")
    if not raw_cfg:
        return None
    variables = {"options": dict(options), "profile": profile.key}
    rendered = render_fn(hass, raw_cfg, variables)
    if not isinstance(rendered, Mapping):
        raise ProfileError(f"Profile '{profile.key}' control.tou must be a mapping")
    dst_policy = str(rendered.get("dst_policy", TOU_DST_CLAMP))
    if dst_policy not in TOU_DST_POLICIES:
        raise ProfileError(f"Invalid control.tou.dst_policy: {dst_policy!r}")
    midnight_end = str(rendered.get("midnight_end", "24:00"))
    if midnight_end not in ("24:00", "23:59"):
        raise ProfileError(f"Invalid control.tou.midnight_end: {midnight_end!r}")
    return TouCompileConfig(
        horizon_hours=_coerce_float(
            rendered.get("horizon_hours", 24.0), "horizon_hours", min_value=1.0, max_value=168.0
        ),
        charge_threshold_w=_coerce_float(
            rendered.get("charge_threshold_w", 100.0), "charge_threshold_w", min_value=0.0
        ),
        discharge_threshold_w=_coerce_float(
            rendered.get("discharge_threshold_w", 100.0), "discharge_threshold_w", min_value=0.0
        ),
        grid_charge_threshold_w=_coerce_float(
            rendered.get("grid_charge_threshold_w", 100.0),
            "grid_charge_threshold_w",
            min_value=0.0,
        ),
        max_windows=_coerce_optional_int(rendered.get("max_windows"), "max_windows", min_value=1),
        split_at_midnight=bool(rendered.get("split_at_midnight", True)),
        midnight_end=midnight_end,
        include_idle=bool(rendered.get("include_idle", False)),
        merge_adjacent=bool(rendered.get("merge_adjacent", True)),
        dst_policy=dst_policy,
    )


def _round_power(raw: float, step: float, *, floor_mode: bool = False) -> int | float:
    magnitude = max(0.0, float(raw))
    if step <= 0:
        rounded = round(magnitude)
        return int(rounded) if rounded == int(rounded) else rounded
    if floor_mode:
        value = math.floor(magnitude / step + 1e-9) * step
    else:
        value = round(magnitude / step) * step
    return int(value) if step >= 1 and value == int(value) else value


def _fmt_hm(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def _row_grid_charge(row: Any, threshold_w: float) -> bool:
    """Whether charging in ``row`` draws from the grid rather than DC PV only."""
    if row.p_hybrid_inverter is not None:
        return -row.p_hybrid_inverter >= threshold_w
    if row.p_grid is not None:
        return row.p_grid >= threshold_w
    return True


def _split_forward_dst_jump(
    row_start: datetime, row_end: datetime, tz: tzinfo
) -> list[tuple[datetime, datetime]]:
    """Split a UTC interval at any spring-forward offset increase inside it."""
    start_offset = row_start.astimezone(tz).utcoffset()
    end_offset = (row_end - _ONE_US).astimezone(tz).utcoffset()
    if start_offset is None or end_offset is None or end_offset <= start_offset:
        return [(row_start, row_end)]

    total_s = math.ceil((row_end - row_start).total_seconds())
    lo = 1
    hi = max(1, total_s)
    while lo < hi:
        mid = (lo + hi) // 2
        candidate = row_start + timedelta(seconds=mid)
        if candidate >= row_end:
            hi = mid
            continue
        if candidate.astimezone(tz).utcoffset() != start_offset:
            hi = mid
        else:
            lo = mid + 1
    jump_utc = row_start + timedelta(seconds=lo)
    if jump_utc <= row_start or jump_utc >= row_end:
        return [(row_start, row_end)]
    return [
        (row_start, jump_utc),
        *_split_forward_dst_jump(jump_utc, row_end, tz),
    ]


def _split_local_segment(
    row_start_utc: datetime,
    row_end_utc: datetime,
    local_start: datetime,
    end_wall_naive: datetime,
    tz: tzinfo,
    *,
    split_at_midnight: bool,
    midnight_end: str,
) -> list[tuple[date, str, str, datetime, datetime]]:
    """Split a single unambiguous UTC interval into local date segments."""
    start_date = local_start.date()
    start_hm = _fmt_hm(local_start.time())
    end_date = end_wall_naive.date()
    end_time = end_wall_naive.time()
    end_hm = _fmt_hm(end_time)

    if not split_at_midnight:
        if end_date == start_date + timedelta(days=1) and end_time == time(0, 0):
            return [(start_date, start_hm, midnight_end, row_start_utc, row_end_utc)]
        return [(start_date, start_hm, end_hm, row_start_utc, row_end_utc)]

    if end_date == start_date:
        if end_hm == start_hm:
            return []
        return [(start_date, start_hm, end_hm, row_start_utc, row_end_utc)]

    if end_date == start_date + timedelta(days=1) and end_time == time(0, 0):
        return [(start_date, start_hm, midnight_end, row_start_utc, row_end_utc)]

    # Split at each local midnight crossed by the slot.
    segments: list[tuple[date, str, str, datetime, datetime]] = []
    cur_start_utc = row_start_utc
    cur_date = start_date
    cur_start_hm = start_hm
    while cur_date < end_date:
        next_day = cur_date + timedelta(days=1)
        midnight_utc = datetime.combine(next_day, time(0, 0), tzinfo=tz).astimezone(UTC)
        if midnight_utc > cur_start_utc:
            segments.append((cur_date, cur_start_hm, midnight_end, cur_start_utc, midnight_utc))
        cur_start_utc = midnight_utc
        cur_date = next_day
        cur_start_hm = "00:00"
    if row_end_utc > cur_start_utc and end_hm != "00:00":
        segments.append((end_date, cur_start_hm, end_hm, cur_start_utc, row_end_utc))
    return segments


def compile_tou_schedule(
    plan: Plan | None,
    now: datetime,
    config: TouCompileConfig,
    *,
    tz: tzinfo,
    fallback_step_minutes: int = 15,
    round_to: float = 1.0,
    ceiling_w: float | None = None,
    battery_id: str | None = None,
    current_override_mode: str | None = None,
    current_override_w: float | None = None,
    current_only: bool = False,
    valid_plan: bool = True,
) -> dict[str, Any]:
    """Compile a plan into merged, cadence-safe, DST-safe local TOU windows."""
    if not valid_plan or plan is None or not plan.rows:
        return empty_tou_schedule()

    now_utc = now.astimezone(UTC)
    step_td = plan.step or timedelta(minutes=max(1, fallback_step_minutes))
    step_minutes = max(1, round(step_td.total_seconds() / 60))

    current_row = plan.row_at(now_utc)
    if current_row is None:
        return empty_tou_schedule(step_minutes=step_minutes)

    start_idx = next(
        (idx for idx, candidate in enumerate(plan.rows) if candidate is current_row),
        None,
    )
    if start_idx is None:
        return empty_tou_schedule(step_minutes=step_minutes)

    horizon_end = plan.rows[start_idx].timestamp.astimezone(UTC) + timedelta(
        hours=config.horizon_hours
    )
    today_local = now_utc.astimezone(tz).date()

    first_local = plan.rows[start_idx].timestamp.astimezone(UTC).astimezone(tz)
    started_in_fold = first_local.fold == 1
    prev_local_date: date | None = None
    prev_local_end_time: time | None = None
    dst_clamped = False

    merged: list[dict[str, Any]] = []
    for idx in range(start_idx, len(plan.rows)):
        if current_only and idx > start_idx:
            break
        row = plan.rows[idx]
        row_start = row.timestamp.astimezone(UTC)
        if row_start >= horizon_end:
            break
        next_start = (
            plan.rows[idx + 1].timestamp.astimezone(UTC)
            if idx + 1 < len(plan.rows)
            else row_start + step_td
        )
        row_end = min(next_start, horizon_end)
        if row_end <= row_start:
            continue

        # Classify mode, magnitude, and grid-charge permission for this row once.
        if idx == start_idx and current_override_mode is not None:
            mode = current_override_mode
            raw_mag = abs(float(current_override_w or 0.0))
            is_capped = ceiling_w is not None and mode in ("charge", "discharge")
            if is_capped:
                raw_mag = min(raw_mag, max(float(ceiling_w), 0.0))
            power_w = _round_power(raw_mag, round_to, floor_mode=is_capped) if mode != "idle" else 0
            grid_charge = (
                _row_grid_charge(row, config.grid_charge_threshold_w) if mode == "charge" else False
            )
        else:
            p_batt = (
                row.fleet.battery_power_w.get(battery_id)
                if battery_id is not None and row.fleet is not None
                else row.p_batt
            )
            if p_batt is None:
                mode = "idle"
                power_w = 0
                grid_charge = False
            elif p_batt <= -config.charge_threshold_w:
                mode = "charge"
                raw_mag = abs(p_batt)
                is_capped = idx == start_idx and ceiling_w is not None
                if is_capped:
                    raw_mag = min(raw_mag, max(float(ceiling_w), 0.0))
                power_w = _round_power(raw_mag, round_to, floor_mode=is_capped)
                grid_charge = _row_grid_charge(row, config.grid_charge_threshold_w)
            elif p_batt >= config.discharge_threshold_w:
                mode = "discharge"
                raw_mag = abs(p_batt)
                is_capped = idx == start_idx and ceiling_w is not None
                if is_capped:
                    raw_mag = min(raw_mag, max(float(ceiling_w), 0.0))
                power_w = _round_power(raw_mag, round_to, floor_mode=is_capped)
                grid_charge = False
            else:
                mode = "idle"
                power_w = 0
                grid_charge = False

        is_current_row = idx == start_idx
        row_is_capped = is_current_row and ceiling_w is not None and mode in ("charge", "discharge")
        stop_for_dst = False
        for part_start, part_end in _split_forward_dst_jump(row_start, row_end, tz):
            local_start = part_start.astimezone(tz)
            end_minus_eps = (part_end - _ONE_US).astimezone(tz)

            start_offset = local_start.utcoffset()
            end_offset = end_minus_eps.utcoffset()
            straddles_rollback = (
                start_offset is not None and end_offset is not None and end_offset < start_offset
            )
            entered_fold = local_start.fold == 1 and not started_in_fold
            wall_went_back = (
                prev_local_date is not None
                and local_start.date() == prev_local_date
                and prev_local_end_time is not None
                and local_start.time() < prev_local_end_time
            )
            if straddles_rollback or entered_fold or wall_went_back:
                dst_clamped = True
                if config.dst_policy == TOU_DST_REJECT:
                    return empty_tou_schedule(step_minutes=step_minutes, dst_clamped=True)
                if config.dst_policy == TOU_DST_CLAMP:
                    stop_for_dst = True
                    break
                if config.dst_policy == TOU_DST_DROP_AMBIGUOUS:
                    continue

            # Track wall-clock monotonicity using the true end before any rollback instant.
            end_wall_naive = end_minus_eps.replace(tzinfo=None) + _ONE_US
            prev_local_date = end_wall_naive.date()
            prev_local_end_time = end_wall_naive.time()

            if mode == "idle" and not config.include_idle:
                continue

            segments = _split_local_segment(
                part_start,
                part_end,
                local_start,
                end_wall_naive,
                tz,
                split_at_midnight=config.split_at_midnight,
                midnight_end=config.midnight_end,
            )
            for seg_date, seg_start_hm, seg_end_hm, seg_start_utc, seg_end_utc in segments:
                dur_s = max(0.0, (seg_end_utc - seg_start_utc).total_seconds())
                if dur_s <= 0:
                    continue
                can_merge = (
                    config.merge_adjacent
                    and bool(merged)
                    and not merged[-1]["_capped"]
                    and not row_is_capped
                    and merged[-1]["mode"] == mode
                    and merged[-1]["grid_charge"] == grid_charge
                    and (not config.split_at_midnight or merged[-1]["_date"] == seg_date)
                    and merged[-1]["_end_utc"] == seg_start_utc
                    and merged[-1]["end"] == seg_start_hm
                )
                if can_merge:
                    prev = merged[-1]
                    prev["end"] = seg_end_hm
                    prev["_end_utc"] = seg_end_utc
                    prev["_weighted_sum"] += float(power_w) * dur_s
                    prev["_duration_s"] += dur_s
                    prev["max_power_w"] = max(prev["max_power_w"], power_w)
                    prev["is_current"] = bool(prev["is_current"] or is_current_row)
                else:
                    merged.append(
                        {
                            "_date": seg_date,
                            "_start_utc": seg_start_utc,
                            "_end_utc": seg_end_utc,
                            "_weighted_sum": float(power_w) * dur_s,
                            "_duration_s": dur_s,
                            "_capped": row_is_capped,
                            "date": seg_date.isoformat(),
                            "weekday": seg_date.isoweekday(),
                            "day_offset": (seg_date - today_local).days,
                            "start": seg_start_hm,
                            "end": seg_end_hm,
                            "mode": mode,
                            "flag": _FLAG_BY_MODE[mode],
                            "power_w": power_w,
                            "max_power_w": power_w,
                            "grid_charge": grid_charge,
                            "is_current": is_current_row,
                        }
                    )
        if stop_for_dst:
            break

    truncated = False
    if config.max_windows is not None and len(merged) > config.max_windows:
        truncated = True
        merged = merged[: config.max_windows]

    windows: list[dict[str, Any]] = []
    for entry in merged:
        dur_s = entry["_duration_s"]
        avg_power = _round_power(entry["_weighted_sum"] / dur_s, round_to) if dur_s > 0 else 0
        windows.append(
            {
                "date": entry["date"],
                "weekday": entry["weekday"],
                "day_offset": entry["day_offset"],
                "start": entry["start"],
                "end": entry["end"],
                "start_utc": entry["_start_utc"].isoformat(),
                "end_utc": entry["_end_utc"].isoformat(),
                "duration_s": round(dur_s),
                "mode": entry["mode"],
                "flag": entry["flag"],
                "power_w": avg_power,
                "max_power_w": entry["max_power_w"],
                "grid_charge": entry["grid_charge"],
                "is_current": entry["is_current"],
            }
        )

    current_window = next((w for w in windows if w["is_current"]), None)
    next_window = next(
        (
            w
            for w in windows
            if not w["is_current"] and datetime.fromisoformat(w["start_utc"]) >= now_utc
        ),
        None,
    )
    current_charge_w = (
        current_window["power_w"]
        if current_window is not None and current_window["mode"] == "charge"
        else 0
    )
    current_discharge_w = (
        current_window["power_w"]
        if current_window is not None and current_window["mode"] == "discharge"
        else 0
    )
    return {
        "valid": True,
        "step_minutes": step_minutes,
        "dst_clamped": dst_clamped,
        "truncated": truncated,
        "windows": windows,
        "current_window": current_window,
        "next_window": next_window,
        "has_charge_window": any(w["mode"] == "charge" for w in windows),
        "has_discharge_window": any(w["mode"] == "discharge" for w in windows),
        "has_grid_charge_window": any(w["grid_charge"] for w in windows),
        "current_charge_w": current_charge_w,
        "current_discharge_w": current_discharge_w,
    }
