"""Wireless ADB (:5555) OTA Update entity for hmgapi-homeassistant car mod."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .adb_manager import (
    download_url_bytes_sync,
    fetch_latest_github_release_sync,
    install_mod_zip_over_adb,
    version_is_newer,
)
from .const import DOMAIN, MOD_ID, VERSION
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity

SCAN_INTERVAL = timedelta(hours=6)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    ent = Gen5wModUpdateEntity(coord)
    async_add_entities([ent], update_before_add=True)


class Gen5wModUpdateEntity(Gen5wBaseEntity, UpdateEntity):
    """Checks GitHub Releases and installs signed mod updates over Home Wi-Fi ADB (:5555)."""

    _attr_should_poll = True
    _attr_icon = "mdi:package-up"
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES

    def __init__(self, coordinator: Gen5wVehicleCoordinator) -> None:
        super().__init__(coordinator, "car_mod_ota", "Head Unit Mod Firmware")

    @property
    def installed_version(self) -> str:
        return str(self.coordinator.state.get("mod_version") or VERSION)

    @property
    def latest_version(self) -> str:
        rel = self.coordinator.latest_github_release
        if rel and rel.get("version"):
            return str(rel["version"])
        return self.installed_version

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        return version_is_newer(latest_version, installed_version)

    @property
    def release_url(self) -> str | None:
        rel = self.coordinator.latest_github_release
        return str(rel["html_url"]) if rel and rel.get("html_url") else None

    async def async_release_notes(self) -> str | None:
        rel = self.coordinator.latest_github_release
        return str(rel.get("body") or "") if rel else None

    async def async_update(self) -> None:
        rel = await self.hass.async_add_executor_job(
            lambda: fetch_latest_github_release_sync(
                include_prereleases=self.coordinator.include_prereleases,
                token=self.coordinator.github_logs_token,
            )
        )
        if rel:
            self.coordinator.latest_github_release = rel

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        host = self.coordinator.car_ip
        if not host:
            raise HomeAssistantError("Car Home Wi-Fi IP is unknown; wait for Home Wi-Fi connection first")
        rel = self.coordinator.latest_github_release or await self.hass.async_add_executor_job(
            lambda: fetch_latest_github_release_sync(
                include_prereleases=self.coordinator.include_prereleases,
                token=self.coordinator.github_logs_token,
            )
        )
        if not rel or not rel.get("asset_url"):
            raise HomeAssistantError("No signed mod .zip found on latest GitHub Release")
        ver = str(rel.get("version") or "latest")
        if ver != "latest" and version is None and not version_is_newer(ver, self.installed_version):
            raise HomeAssistantError(
                f"Refusing to overwrite {self.installed_version} with {ver} (not newer)"
            )
        zip_bytes = await self.hass.async_add_executor_job(download_url_bytes_sync, rel["asset_url"])
        res = await install_mod_zip_over_adb(
            host,
            self.coordinator.adb_port,
            f"{MOD_ID}-v{ver}.hmgapi.zip",
            zip_bytes,
            force=bool(version),
        )
        if not res.get("ok"):
            raise HomeAssistantError(str(res.get("error") or res.get("output") or "ADB mod install failed"))
