"""Base Home Assistant entity for Hyundai / Kia / Genesis Gen5W vehicles."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, VERSION
from .coordinator import Gen5wVehicleCoordinator


class Gen5wBaseEntity(Entity):
    """Shared push-updated entity base keeping last-known state available while the car sleeps."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: Gen5wVehicleCoordinator, key: str, name: str) -> None:
        self.coordinator = coordinator
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{coordinator.vehicle_id}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        mods_meta = self.coordinator.state.get("installed_mods") or {}
        hmg_ver = mods_meta.get("hmgapi_version") or ""
        mod_ver = self.coordinator.state.get("mod_version") or VERSION
        sw = f"Mod {mod_ver}" + (f" • HMG-API {hmg_ver}" if hmg_ver else "")
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.vehicle_id)},
            name=self.coordinator.vehicle_name,
            manufacturer="Hyundai / Kia / Genesis (HMG-API)",
            model="Gen5W Infotainment & EV Bridge",
            sw_version=sw,
        )

    @property
    def vehicle_data(self) -> dict[str, Any]:
        return self.coordinator.state.get("vehicle") or {}

    @property
    def network_data(self) -> dict[str, Any]:
        return self.coordinator.state.get("network") or {}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.coordinator.async_add_listener(self.async_write_ha_state))
