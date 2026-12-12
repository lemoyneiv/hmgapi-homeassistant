"""Number entities for AC & DC target charge limits on Gen5W EVs."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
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
    async_add_entities(
        [
            Gen5wTargetSocNumber(coord, "ac_target_soc", "AC Charge Limit", "mdi:ev-plug-type2"),
            Gen5wTargetSocNumber(coord, "dc_target_soc", "DC Fast Charge Limit", "mdi:ev-plug-ccs1"),
        ]
    )


class Gen5wTargetSocNumber(Gen5wBaseEntity, NumberEntity):
    """AC / DC target SoC limit (50-100%, 10% increments)."""

    _attr_native_min_value = 50
    _attr_native_max_value = 100
    _attr_native_step = 10
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: Gen5wVehicleCoordinator, key: str, name: str, icon: str) -> None:
        super().__init__(coordinator, key, name)
        self._attr_icon = icon
        self._optimistic: float | None = None

    @property
    def native_value(self) -> float | None:
        val = self.vehicle_data.get(self._key)
        if isinstance(val, (int, float)) and 50 <= val <= 100:
            return float(val)
        return self._optimistic

    async def async_set_native_value(self, value: float) -> None:
        rounded = int(round(value / 10.0) * 10)
        self._optimistic = float(rounded)
        await self.coordinator.async_send_or_queue_command(
            "set_charge_limit",
            {"kind": "ac" if "ac_" in self._key else "dc", "target_soc": rounded},
        )
        self.async_write_ha_state()
