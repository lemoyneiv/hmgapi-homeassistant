"""GPS Device Tracker entity for Hyundai / Kia / Genesis Gen5W."""

from __future__ import annotations

from homeassistant.components.device_tracker import SourceType
from homeassistant.components.device_tracker.config_entry import TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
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
    async_add_entities([Gen5wDeviceTrackerEntity(coord)])


class Gen5wDeviceTrackerEntity(Gen5wBaseEntity, TrackerEntity):
    """Local-only GPS location tracker (never sent to external clouds)."""

    _attr_icon = "mdi:car-connected"

    def __init__(self, coordinator: Gen5wVehicleCoordinator) -> None:
        super().__init__(coordinator, "location", "Location")

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        gps = self.coordinator.state.get("gps") or {}
        lat = gps.get("lat")
        return float(lat) if isinstance(lat, (int, float)) else None

    @property
    def longitude(self) -> float | None:
        gps = self.coordinator.state.get("gps") or {}
        lon = gps.get("lon")
        return float(lon) if isinstance(lon, (int, float)) else None

    @property
    def location_accuracy(self) -> int:
        gps = self.coordinator.state.get("gps") or {}
        acc = gps.get("accuracy_m")
        return int(acc) if isinstance(acc, (int, float)) else 15
