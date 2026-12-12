"""Door Lock entity with optional PIN-protected unlock for Gen5W."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wDoorLockEntity(coord)])


class Gen5wDoorLockEntity(Gen5wBaseEntity, LockEntity):
    """Vehicle door lock with optional unlock PIN verification."""

    _attr_icon = "mdi:car-door-lock"

    def __init__(self, coordinator: Gen5wVehicleCoordinator) -> None:
        super().__init__(coordinator, "doors_lock", "Door Locks")

    @property
    def code_format(self) -> str | None:
        pin = self.coordinator.unlock_pin
        if not pin:
            return None
        return r"^\d+$" if pin.isdigit() else r"^.+$"

    @property
    def is_locked(self) -> bool | None:
        val = self.vehicle_data.get("doors_locked")
        return bool(val) if isinstance(val, bool) else None

    async def async_lock(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_or_queue_command("lock")

    async def async_unlock(self, **kwargs: Any) -> None:
        expected = self.coordinator.unlock_pin
        if expected:
            supplied = str(kwargs.get("code") or "").strip()
            if supplied != expected:
                raise HomeAssistantError("Invalid Door Unlock PIN")
        await self.coordinator.async_send_or_queue_command("unlock")
