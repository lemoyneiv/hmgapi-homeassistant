"""Cabin Climate entity (immediate + queued check-in HVAC & defrost) for Gen5W."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity

PRESET_COMFORT = "comfort"
PRESET_DEFROST = "defrost"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wCabinClimateEntity(coord)])


class Gen5wCabinClimateEntity(Gen5wBaseEntity, ClimateEntity):
    """Gen5W cabin HVAC control via tm_hscan_service & Micom TMU."""

    _attr_icon = "mdi:car-seat-heater"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
    _attr_preset_modes = [PRESET_COMFORT, PRESET_DEFROST]
    _attr_min_temp = 17.0
    _attr_max_temp = 27.0
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: Gen5wVehicleCoordinator) -> None:
        super().__init__(coordinator, "cabin_climate", "Cabin Climate")
        self._target_temp_c: float = 21.5
        self._preset: str = PRESET_COMFORT

    @property
    def native_current_temperature(self) -> float | None:
        val = self.vehicle_data.get("cabin_temp_c")
        return float(val) if isinstance(val, (int, float)) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        out_c = self.vehicle_data.get("outside_temp_c")
        return {"outside_temp_c": out_c} if isinstance(out_c, (int, float)) else None

    @property
    def native_target_temperature(self) -> float:
        raw = self.vehicle_data.get("cabin_set_temp_raw")
        if isinstance(raw, int) and 6 <= raw <= 30:
            return round(14.0 + (raw * 0.5), 1)
        return self._target_temp_c

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.HEAT_COOL if self.vehicle_data.get("hvac_on") else HVACMode.OFF

    @property
    def preset_mode(self) -> str:
        return self._preset

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.async_send_or_queue_command("climate_stop")
        else:
            await self.coordinator.async_send_or_queue_command(
                "climate_start",
                {
                    "temp_c": self._target_temp_c,
                    "defrost": self._preset == PRESET_DEFROST,
                },
            )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        if isinstance(temp, (int, float)):
            self._target_temp_c = max(17.0, min(27.0, float(temp)))
        self.async_write_ha_state()
        if self.hvac_mode != HVACMode.OFF:
            await self.coordinator.async_send_or_queue_command(
                "climate_start",
                {
                    "temp_c": self._target_temp_c,
                    "defrost": self._preset == PRESET_DEFROST,
                },
            )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._preset = PRESET_DEFROST if preset_mode == PRESET_DEFROST else PRESET_COMFORT
        self.async_write_ha_state()
        if self.hvac_mode != HVACMode.OFF:
            await self.coordinator.async_send_or_queue_command(
                "climate_start",
                {
                    "temp_c": self._target_temp_c,
                    "defrost": self._preset == PRESET_DEFROST,
                },
            )

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT_COOL)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)
