"""Button entities for one-tap Gen5W vehicle & diagnostic actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity


@dataclass(frozen=True)
class Gen5wButtonSpec:
    key: str
    name: str
    icon: str
    command: str
    params: dict[str, Any]


BUTTON_SPECS: tuple[Gen5wButtonSpec, ...] = (
    Gen5wButtonSpec("sync_now", "Flush & Sync Telemetry Now", "mdi:cloud-upload-outline", "sync_now", {}),
    Gen5wButtonSpec("keep_awake_30m", "Keep Awake +30m", "mdi:timer-plus-outline", "keep_awake", {"minutes": 30}),
    Gen5wButtonSpec("sleep_now", "Release Keep-Awake (Allow Sleep)", "mdi:power-sleep", "sleep_now", {}),
    Gen5wButtonSpec("charge_door_open", "Open Charge Port Door", "mdi:ev-station", "charge_door", {"state": "open"}),
    Gen5wButtonSpec("charge_door_close", "Close Charge Port Door", "mdi:door-closed", "charge_door", {"state": "close"}),
    Gen5wButtonSpec("inspect_hscan", "Inspect HSCAN Binder APIs", "mdi:magnify-scan", "inspect_hscan", {}),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wButtonEntity(coord, spec) for spec in BUTTON_SPECS])


class Gen5wButtonEntity(Gen5wBaseEntity, ButtonEntity):
    """Push/queued action button for Gen5W."""

    def __init__(self, coordinator: Gen5wVehicleCoordinator, spec: Gen5wButtonSpec) -> None:
        super().__init__(coordinator, spec.key, spec.name)
        self._spec = spec
        self._attr_icon = spec.icon

    async def async_press(self) -> None:
        await self.coordinator.async_send_or_queue_command(self._spec.command, dict(self._spec.params))
