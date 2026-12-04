"""EMHASS refusing a trained mlforecaster over gaps in the load history.

Since 0.18.8 EMHASS answers ``naive-mpc-optim`` with a 400 when the load sensor
was unavailable or unknown during any timestep of the window the model reads,
rather than interpolate over it -- and keeps refusing until that gap has aged
out of the window, up to two days later. The coordinator recognises that
refusal, runs again at once on its own load series so the cycle still gets a
fresh plan, and raises a repair that says why the forecast changed and clears
once EMHASS forecasts by itself again.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import (
    EmhassApiError,
    EmhassClient,
    EmhassConnectionError,
)
from custom_components.emhass_companion.const import (
    ACTION_MPC,
    CONF_LOAD,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    DOMAIN,
    ISSUE_ML_HISTORY_GAP,
    ISSUE_RUN_FAILED,
)
from custom_components.emhass_companion.coordinator import (
    EmhassCoordinator,
    MlHistoryGap,
    ml_history_gap,
)
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.profiles import async_load_profiles

LOAD_SENSOR = "sensor.net_house_load"
# Verbatim from a live EMHASS 0.19.0 add-on.
REFUSAL = (
    "POST /action/naive-mpc-optim returned 400: ML load history is missing, stale or "
    f"irregular: {LOAD_SENSOR} was unavailable or unknown during 1 of the last 192 "
    "samples, which would be interpolated into the model's input. Refusing to "
    "forecast from invented observations."
)


async def _coordinator(hass: HomeAssistant, *, method: str = "mlforecaster") -> EmhassCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_LOAD: {
                CONF_PROFILE: "load/sensor",
                CONF_PROFILE_OPTIONS: {"entity": LOAD_SENSOR, "method": method},
            },
        },
    )
    entry.add_to_hass(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = (await async_load_profiles(hass)).profiles
    return coordinator


def _issue(hass: HomeAssistant, issue_id: str = ISSUE_ML_HISTORY_GAP) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _runs(coordinator: EmhassCoordinator, *outcomes: tuple[bool, Exception | None]) -> AsyncMock:
    """A stand-in for ``_run``: each call sets whether it sent a load series,
    then raises or returns the current data."""
    remaining = list(outcomes)

    async def _run(_action: str):
        sent_list, error = remaining.pop(0)
        coordinator._sent_load_list = sent_list
        if error is not None:
            raise error
        return coordinator.data

    return AsyncMock(side_effect=_run)


def test_the_live_refusal_is_recognised() -> None:
    assert ml_history_gap(REFUSAL) == MlHistoryGap(LOAD_SENSOR, 192)


def test_a_reworded_refusal_is_still_recognised_without_details() -> None:
    assert ml_history_gap(
        "ML load history is missing, stale or irregular: the newest sample is too old"
    ) == MlHistoryGap(None, None)


def test_other_errors_are_not_a_history_gap() -> None:
    assert ml_history_gap("POST /action/naive-mpc-optim returned 400: bad horizon") is None


async def test_a_refusal_reruns_at_once_on_the_in_house_series(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    run = _runs(coordinator, (False, EmhassApiError(REFUSAL, status=400)), (True, None))

    with patch.object(coordinator, "_run", run):
        data = await coordinator.async_run(ACTION_MPC, notify=False)

    assert data is coordinator.data
    assert run.await_count == 2
    # Armed before the second run, which is what makes it send its own series.
    assert coordinator._no_list_run_failed_at is not None
    assert _issue(hass, ISSUE_RUN_FAILED) is None
    issue = _issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders == {"sensor": LOAD_SENSOR, "hours": "48"}


async def test_the_window_is_reported_in_hours_of_the_configured_step(
    hass: HomeAssistant,
) -> None:
    coordinator = await _coordinator(hass)
    refusal = REFUSAL.replace("192", "96")
    run = _runs(coordinator, (False, EmhassApiError(refusal, status=400)), (True, None))

    with patch.object(coordinator, "_run", run):
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert _issue(hass).translation_placeholders["hours"] == "24"


async def test_a_refusal_without_details_gets_neutral_placeholders(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    refusal = "ML load history is missing, stale or irregular: the newest sample is too old"
    run = _runs(coordinator, (False, EmhassApiError(refusal, status=400)), (True, None))

    with patch.object(coordinator, "_run", run):
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert _issue(hass).translation_placeholders == {
        "sensor": "sensor_power_load",
        "hours": "48",
    }


async def test_a_failing_rerun_is_reported_as_the_run_failure(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    run = _runs(
        coordinator,
        (False, EmhassApiError(REFUSAL, status=400)),
        (True, EmhassApiError("POST /action/naive-mpc-optim returned 400: bad", status=400)),
    )

    with patch.object(coordinator, "_run", run), pytest.raises(UpdateFailed, match="bad"):
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert run.await_count == 2
    # The gap repair promises runs keep succeeding; this one did not.
    assert _issue(hass) is None
    assert _issue(hass, ISSUE_RUN_FAILED) is not None


@pytest.mark.parametrize(
    "error",
    [
        EmhassApiError("POST /action/naive-mpc-optim returned 400: bad horizon", status=400),
        EmhassConnectionError("connection refused"),
    ],
)
async def test_other_failures_are_not_retried(hass: HomeAssistant, error: Exception) -> None:
    """Retrying them would only hide a fault that may have nothing to do
    with the load forecast; the hourly cooldown already covers them."""
    coordinator = await _coordinator(hass)
    run = _runs(coordinator, (False, error))

    with patch.object(coordinator, "_run", run), pytest.raises(UpdateFailed):
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert run.await_count == 1
    assert coordinator._no_list_run_failed_at is not None
    assert _issue(hass) is None


async def test_a_run_that_sent_its_own_series_is_not_retried(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    run = _runs(coordinator, (True, EmhassApiError(REFUSAL, status=400)))

    with patch.object(coordinator, "_run", run), pytest.raises(UpdateFailed):
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert run.await_count == 1
    assert _issue(hass) is None


async def test_the_repair_stays_while_runs_carry_the_in_house_series(
    hass: HomeAssistant,
) -> None:
    coordinator = await _coordinator(hass)
    run = _runs(
        coordinator, (False, EmhassApiError(REFUSAL, status=400)), (True, None), (True, None)
    )

    with patch.object(coordinator, "_run", run):
        await coordinator.async_run(ACTION_MPC, notify=False)
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert _issue(hass) is not None


async def test_the_repair_clears_once_emhass_forecasts_by_itself(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    run = _runs(
        coordinator, (False, EmhassApiError(REFUSAL, status=400)), (True, None), (False, None)
    )

    with patch.object(coordinator, "_run", run):
        await coordinator.async_run(ACTION_MPC, notify=False)
        await coordinator.async_run(ACTION_MPC, notify=False)

    assert _issue(hass) is None


@pytest.mark.parametrize("method", ["typical", "naive"])
async def test_the_repair_clears_when_mlforecaster_is_switched_off(
    hass: HomeAssistant, method: str
) -> None:
    coordinator = await _coordinator(hass, method=method)
    coordinator._track_ml_history_gap_issue(MlHistoryGap(LOAD_SENSOR, 192))
    now = dt_util.utcnow()

    with patch.object(
        coordinator, "_load_forecast_fallback", AsyncMock(return_value=("list", None))
    ):
        await coordinator._resolve_load_forecast_method(
            coordinator.load_forecast_settings(), now, now
        )

    assert _issue(hass) is None
