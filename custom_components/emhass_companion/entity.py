"""Shared entity base classes."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRuntime

# via_device is deprecated in favour of via_device_id; fall back on a Home
# Assistant too old to know the new key.
_HAS_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__


def _main_device_info(coordinator: EmhassCoordinator) -> DeviceInfo:
    entry = coordinator.config_entry
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="EMHASS Companion",
        manufacturer="EMHASS",
        configuration_url=coordinator.client.base_url,
    )


def _main_device_id(hass: HomeAssistant, coordinator: EmhassCoordinator) -> str:
    """Id of the main device, registering it if no entity has yet."""
    entry = coordinator.config_entry
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name="EMHASS Companion",
            manufacturer="EMHASS",
        )
        .id
    )


class EmhassEntity(CoordinatorEntity[EmhassCoordinator]):
    """Base for entities on the main EMHASS Companion device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EmhassCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = _main_device_info(coordinator)

    @property
    def available(self) -> bool:
        # Deliberately not gated on coordinator.last_update_success: a failed
        # optimisation should leave the previous plan visible and the
        # diagnostic entities readable, which is exactly when they are needed.
        return True


class EmhassLoadEntity(CoordinatorEntity[EmhassCoordinator]):
    """Base for entities belonging to one deferrable load.

    Each load is a config subentry with its own device, hung off the main
    EMHASS Companion device.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self.load = load
        self._attr_unique_id = f"{entry.entry_id}_{load.subentry_id}_{key}"
        # Parent link passed to the constructor: HA 2026.12 made DeviceInfo a
        # dataclass and deprecated item assignment (removed in 2027.12), while
        # keyword arguments work on both the old TypedDict and the dataclass.
        via: dict[str, Any] = (
            {"via_device_id": _main_device_id(coordinator.hass, coordinator)}
            if _HAS_VIA_DEVICE_ID
            else {"via_device": (DOMAIN, entry.entry_id)}
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{load.subentry_id}")},
            name=load.name,
            manufacturer="EMHASS",
            model="Thermal load" if load.is_thermal else "Deferrable load",
            **via,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Registry changes (a power sensor moving, the midnight reset) are not
        # coordinator updates, so entities subscribe to them separately.
        self.async_on_remove(self.load.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return True

    @property
    def plan_index(self) -> int | None:
        """Which column of *the current plan* belongs to this load.

        Resolved from the order recorded when that payload was built, which is
        the only thing that can safely index into a plan already in hand -- a
        load added or removed since would otherwise shift the reading of every
        column after it.
        """
        if not self.coordinator.data:
            return None
        return self.coordinator.data.deferrable_index(self.load.subentry_id)

    @property
    def deferrable_number(self) -> int | None:
        """This load's ``P_deferrable{k}`` number, for people to read.

        Taken from the registry rather than from the last plan, so it is an
        answer even before the first optimisation of a restart. The two agree,
        because every configured load is sent on every run.
        """
        return self.coordinator.loads.index_of(self.load.subentry_id)
