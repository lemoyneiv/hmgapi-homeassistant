"""Binary sensor entities for Hyundai / Kia / Genesis Gen5W."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity


@dataclass(frozen=True)
class Gen5wBinarySpec:
    key: str
    name: str
    icon: str | None
    device_class: BinarySensorDeviceClass | None
    is_on_fn: Callable[[Gen5wVehicleCoordinator], bool | None]


BINARY_SPECS: tuple[Gen5wBinarySpec, ...] = (
    Gen5wBinarySpec(
        "home_wifi_online",
        "Home Wi-Fi Connected",
        "mdi:car-wireless",
        BinarySensorDeviceClass.CONNECTIVITY,
        lambda c: c.online,
    ),
    Gen5wBinarySpec(
        "plugged_in",
        "EVSE Plugged In",
        "mdi:ev-plug-type1",
        BinarySensorDeviceClass.PLUG,
        lambda c: (c.state.get("vehicle") or {}).get("plugged_in"),
    ),
    Gen5wBinarySpec(
        "charging",
        "HV Charging",
        "mdi:battery-charging-80",
        BinarySensorDeviceClass.BATTERY_CHARGING,
        lambda c: (c.state.get("vehicle") or {}).get("charging"),
    ),
    Gen5wBinarySpec(
        "hv_ready",
        "HV Ready (Ignition)",
        "mdi:car-electric",
        BinarySensorDeviceClass.RUNNING,
        lambda c: (c.state.get("vehicle") or {}).get("hv_ready"),
    ),
    Gen5wBinarySpec(
        "conditioning_active",
        "Battery Conditioning",
        "mdi:heat-wave",
        BinarySensorDeviceClass.HEAT,
        lambda c: (c.state.get("vehicle") or {}).get("conditioning_active"),
    ),
    Gen5wBinarySpec(
        "parked",
        "Gear in Park",
        "mdi:car-brake-parking",
        None,
        lambda c: (c.state.get("vehicle") or {}).get("parked"),
    ),
    Gen5wBinarySpec(
        "saver_12v",
        "12V Battery Saver Active",
        "mdi:car-battery",
        None,
        lambda c: (c.state.get("vehicle") or {}).get("saver_12v"),
    ),
    Gen5wBinarySpec(
        "ldc_12v_charging",
        "12V Auxiliary Charging",
        "mdi:battery-charging",
        BinarySensorDeviceClass.BATTERY_CHARGING,
        lambda c: (c.state.get("vehicle") or {}).get("ldc_12v_charging"),
    ),
    Gen5wBinarySpec(
        "adb_ready",
        "Wireless ADB (:5555) Ready",
        "mdi:console",
        BinarySensorDeviceClass.CONNECTIVITY,
        lambda c: bool(c.online and (c.state.get("network") or {}).get("adb_active")),
    ),
    Gen5wBinarySpec(
        "valet_paused",
        "Valet Pause",
        "mdi:shield-lock-outline",
        None,
        lambda c: bool(c.state.get("valet_paused")),
    ),
    Gen5wBinarySpec(
        "battery_12v_alert",
        "12V Battery Health Alert",
        "mdi:battery-alert",
        BinarySensorDeviceClass.PROBLEM,
        lambda c: bool(c.battery_12v_summary().get("alert")),
    ),
    Gen5wBinarySpec(
        "battery_12v_ibs_fault",
        "12V IBS Sensor Fault",
        "mdi:alert-circle-outline",
        BinarySensorDeviceClass.PROBLEM,
        lambda c: bool(c.battery_12v_summary().get("ibs_fault")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wBinarySensorEntity(coord, spec) for spec in BINARY_SPECS])


class Gen5wBinarySensorEntity(Gen5wBaseEntity, BinarySensorEntity):
    """Push-updated Gen5W binary sensor."""

    def __init__(self, coordinator: Gen5wVehicleCoordinator, spec: Gen5wBinarySpec) -> None:
        super().__init__(coordinator, spec.key, spec.name)
        self._spec = spec
        self._attr_icon = spec.icon
        self._attr_device_class = spec.device_class

    @property
    def is_on(self) -> bool | None:
        return self._spec.is_on_fn(self.coordinator)
