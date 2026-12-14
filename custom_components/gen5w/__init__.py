"""Hyundai / Kia / Genesis Gen5W (HMG-API) Home Assistant integration."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .adb_manager import (
    AsyncGen5wAdbClient,
    bootstrap_vehicle_over_adb,
    download_url_bytes_sync,
    fetch_latest_github_release_sync,
)
from .const import DOMAIN, PLATFORMS, VERSION
from .coordinator import Gen5wVehicleCoordinator

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    hass.data.setdefault(DOMAIN, {"coordinators": {}})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a Gen5W vehicle entry, HTTP/WS endpoints, services, and the Gen5W Sidebar Panel."""
    from .api import async_register_http_views

    domain_data = hass.data.setdefault(DOMAIN, {"coordinators": {}})
    async_register_http_views(hass)
    await _async_register_panel_once(hass)
    _async_register_services_once(hass)

    data_root = Path(hass.config.path("gen5w_data"))
    coord = Gen5wVehicleCoordinator(hass, entry, data_root, defer_io=True)
    await coord.async_initialize()
    domain_data["coordinators"][entry.entry_id] = coord

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    coord: Gen5wVehicleCoordinator | None = hass.data.get(DOMAIN, {}).get("coordinators", {}).get(entry.entry_id)
    if coord is not None:
        await coord.push_quick_actions_update()
        coord.notify_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
        coordinators.pop(entry.entry_id, None)
    return unload_ok


async def _async_register_panel_once(hass: HomeAssistant) -> None:
    from homeassistant.components import panel_custom

    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("panel_registered"):
        return

    panel_dir = str(Path(__file__).parent / "panel")
    try:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig("/gen5w_static", panel_dir, cache_headers=False)]
        )
    except Exception:
        hass.http.register_static_path("/gen5w_static", panel_dir, cache_headers=False)

    panel_file = Path(panel_dir) / "gen5w-panel.js"
    panel_ver = f"{VERSION}-{int(panel_file.stat().st_mtime)}" if panel_file.is_file() else VERSION

    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="gen5w-garage-panel",
        frontend_url_path="gen5w",
        sidebar_title="Gen5W",
        sidebar_icon="mdi:car-electric",
        module_url=f"/gen5w_static/gen5w-panel.js?v={panel_ver}",
        require_admin=False,
    )
    domain_data["panel_registered"] = True


def _resolve_target_coordinator(hass: HomeAssistant, call: ServiceCall) -> Gen5wVehicleCoordinator:
    coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
    if not coordinators:
        raise RuntimeError("No Gen5W vehicle configured")
    vid = str(call.data.get("vehicle_id") or "").strip()
    if vid:
        for coord in coordinators.values():
            if coord.vehicle_id == vid:
                return coord
        raise RuntimeError(f"Unknown vehicle_id: {vid}")
    return next(iter(coordinators.values()))


def _async_register_services_once(hass: HomeAssistant) -> None:
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("services_registered"):
        return

    async def _handle_send_command(call: ServiceCall) -> None:
        coord = _resolve_target_coordinator(hass, call)
        cmd = str(call.data["command"]).strip()
        params = dict(call.data.get("params") or {})
        await coord.async_send_or_queue_command(cmd, params)

    async def _handle_schedule_wake(call: ServiceCall) -> None:
        coord = _resolve_target_coordinator(hass, call)
        await coord.async_send_or_queue_command(
            "schedule_wake",
            {
                "enable": bool(call.data.get("enable", True)),
                "hour": int(call.data["hour"]),
                "minute": int(call.data["minute"]),
            },
        )

    async def _handle_adb_bootstrap(call: ServiceCall) -> None:
        coord = _resolve_target_coordinator(hass, call)
        host = str(call.data.get("car_ip") or coord.car_ip).strip()
        if not host:
            raise RuntimeError("Car Home Wi-Fi IP is required for Wireless ADB bootstrap")
        zip_bytes = None
        rel = await hass.async_add_executor_job(fetch_latest_github_release_sync)
        if rel and rel.get("asset_url"):
            zip_bytes = await hass.async_add_executor_job(download_url_bytes_sync, rel["asset_url"])
        await bootstrap_vehicle_over_adb(
            host,
            coord.adb_port,
            coord.build_car_config_payload(),
            mod_zip_bytes=zip_bytes,
            disable_openlink=bool(call.data.get("disable_openlink", True)),
        )

    async def _handle_adb_command(call: ServiceCall) -> None:
        coord = _resolve_target_coordinator(hass, call)
        if not coord.dev_adb_enabled:
            raise RuntimeError("Enable Developer ADB Shell in Gen5W integration options first")
        host = coord.car_ip
        if not host:
            raise RuntimeError("Car Home Wi-Fi IP is unknown")
        cmd = str(call.data["command"]).strip()
        async with AsyncGen5wAdbClient(host, coord.adb_port, timeout=30.0) as adb:
            out = await adb.shell(cmd, timeout=30.0)
        _LOGGER.info("Gen5W ADB (%s) `%s` -> %s", coord.vehicle_id, cmd, out.strip()[:400])

    hass.services.async_register(DOMAIN, "send_command", _handle_send_command)
    hass.services.async_register(DOMAIN, "schedule_wake", _handle_schedule_wake)
    hass.services.async_register(DOMAIN, "adb_bootstrap", _handle_adb_bootstrap)
    hass.services.async_register(DOMAIN, "adb_command", _handle_adb_command)
    domain_data["services_registered"] = True
