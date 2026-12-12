"""Switch entities (wheel heat, seat heat/vent, battery conditioning, stay-awake) for Gen5W."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity


@dataclass(frozen=True)
class Gen5wSwitchSpec:
    key: str
    name: str
    icon: str
    is_on_fn: Callable[[dict[str, Any]], bool]
    turn_on_cmd: tuple[str, dict[str, Any]]
    turn_off_cmd: tuple[str, dict[str, Any]]


def _truthy_level(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    return s not in ("", "-", "0", "off", "false", "none")


SWITCH_SPECS: tuple[Gen5wSwitchSpec, ...] = (
    Gen5wSwitchSpec(
        "wheel_heat",
        "Steering Wheel Heat",
        "mdi:steering",
        lambda v: _truthy_level(v.get("wheel_heat")),
        ("wheel_heat", {"on": True}),
        ("wheel_heat", {"on": False}),
    ),
    Gen5wSwitchSpec(
        "seat_heat_driver",
        "Driver Seat Heater",
        "mdi:car-seat-heater",
        lambda v: _truthy_level(v.get("seat_heat_driver")),
        ("seat_heat", {"seat": "driver", "level": "high"}),
        ("seat_heat", {"seat": "driver", "level": "off"}),
    ),
    Gen5wSwitchSpec(
        "seat_heat_passenger",
        "Passenger Seat Heater",
        "mdi:car-seat-heater",
        lambda v: _truthy_level(v.get("seat_heat_passenger")),
        ("seat_heat", {"seat": "passenger", "level": "high"}),
        ("seat_heat", {"seat": "passenger", "level": "off"}),
    ),
    Gen5wSwitchSpec(
        "seat_vent_driver",
        "Driver Seat Ventilation",
        "mdi:car-seat-cooler",
        lambda v: _truthy_level(v.get("seat_vent_driver")),
        ("seat_vent", {"seat": "driver", "level": "high"}),
        ("seat_vent", {"seat": "driver", "level": "off"}),
    ),
    Gen5wSwitchSpec(
        "battery_conditioning",
        "HV Battery Preconditioning",
        "mdi:battery-heart-variant",
        lambda v: bool(v.get("conditioning_active")),
        ("conditioning", {"on": True}),
        ("conditioning", {"on": False}),
    ),
    Gen5wSwitchSpec(
        "stay_awake",
        "Parked Stay-Awake Hold",
        "mdi:coffee-outline",
        lambda v: bool(v.get("pwrkeep_held")),
        ("keep_awake", {"minutes": 60}),
        ("sleep_now", {}),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wSwitchEntity(coord, spec) for spec in SWITCH_SPECS])


class Gen5wSwitchEntity(Gen5wBaseEntity, SwitchEntity):
    """Actuatable Gen5W comfort or power switch."""

    def __init__(self, coordinator: Gen5wVehicleCoordinator, spec: Gen5wSwitchSpec) -> None:
        super().__init__(coordinator, spec.key, spec.name)
        self._spec = spec
        self._attr_icon = spec.icon

    @property
    def is_on(self) -> bool:
        return self._spec.is_on_fn(self.vehicle_data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        cmd, params = self._spec.turn_on_cmd
        await self.coordinator.async_send_or_queue_command(cmd, params)

    async def async_turn_off(self, **kwargs: Any) -> None:
        cmd, params = self._spec.turn_off_cmd
        await self.coordinator.async_send_or_queue_command(cmd, params)
