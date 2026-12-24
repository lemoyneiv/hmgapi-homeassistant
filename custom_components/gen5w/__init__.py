"""Hyundai / Kia / Genesis Gen5W (HMG-API) Home Assistant integration."""

from __future__ import annotations

import logging
from pathlib import Path
import posixpath
from typing import TYPE_CHECKING, Any
import urllib.parse

from .adb_manager import (
    AsyncGen5wAdbClient,
    Gen5wAdbError,
    bootstrap_vehicle_over_adb,
    download_url_bytes_sync,
    fetch_latest_github_release_sync,
    get_live_mods_and_status_over_adb,
    install_mod_zip_over_adb,
    version_is_newer,
)
from .const import DOMAIN, MAX_MOD_UPLOAD_BYTES, PLATFORMS, VERSION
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
        coord.invalidate_battery_12v_cache()
        await coord.push_quick_actions_update()
        coord.notify_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
        coordinators.pop(entry.entry_id, None)
    return unload_ok


async def _async_register_panel_once(hass: HomeAssistant) -> None:
    import asyncio
    from homeassistant.components import panel_custom

    domain_data = hass.data.setdefault(DOMAIN, {})
    lock = domain_data.get("panel_lock")
    if lock is None:
        lock = asyncio.Lock()
        domain_data["panel_lock"] = lock

    async with lock:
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

        analytics_file = Path(panel_dir) / "gen5w-analytics-card.js"
        analytics_ver = (
            f"{VERSION}-{int(analytics_file.stat().st_mtime)}" if analytics_file.is_file() else VERSION
        )
        echarts_card_file = Path(panel_dir) / "gen5w-echarts-card.js"
        echarts_card_ver = (
            f"{VERSION}-{int(echarts_card_file.stat().st_mtime)}" if echarts_card_file.is_file() else VERSION
        )
        try:
            from homeassistant.components.frontend import add_extra_js_url

            add_extra_js_url(hass, f"/gen5w_static/gen5w-analytics-card.js?v={analytics_ver}")
            if echarts_card_file.is_file():
                add_extra_js_url(hass, f"/gen5w_static/gen5w-echarts-card.js?v={echarts_card_ver}")
        except Exception:
            pass

        try:
            await panel_custom.async_register_panel(
                hass,
                webcomponent_name="gen5w-garage-panel",
                frontend_url_path="gen5w",
                sidebar_title="Gen5W",
                sidebar_icon="mdi:car-electric",
                module_url=f"/gen5w_static/gen5w-panel.js?v={panel_ver}",
                require_admin=False,
            )
        except ValueError as err:
            if "Overwriting panel" not in str(err):
                raise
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

    try:
        from homeassistant.core import SupportsResponse

        opt_response: Any = SupportsResponse.OPTIONAL
    except Exception:
        opt_response = None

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

    async def _handle_adb_bootstrap(call: ServiceCall) -> dict[str, Any]:
        coord = _resolve_target_coordinator(hass, call)
        host = str(call.data.get("car_ip") or coord.car_ip).strip()
        if not host:
            raise RuntimeError("Car Home Wi-Fi IP is required for Wireless ADB bootstrap")
        include_pre = bool(call.data.get("include_prereleases", coord.include_prereleases))
        allow_downgrade = bool(call.data.get("allow_downgrade", False))
        zip_bytes = None
        rel = await hass.async_add_executor_job(
            lambda: fetch_latest_github_release_sync(
                include_prereleases=include_pre,
                token=coord.github_logs_token,
            )
        )
        if rel and rel.get("asset_url"):
            installed_ver = str(coord.state.get("mod_version") or "").strip()
            target_ver = str(rel.get("version") or "").strip()
            if installed_ver and target_ver and not allow_downgrade and not version_is_newer(target_ver, installed_ver):
                raise RuntimeError(
                    f"Refusing to bootstrap v{target_ver} over installed v{installed_ver} without allow_downgrade=true"
                )
            zip_bytes = await hass.async_add_executor_job(download_url_bytes_sync, rel["asset_url"])
        async with coord._adb_lock:
            res = await bootstrap_vehicle_over_adb(
                host,
                coord.adb_port,
                coord.build_car_config_payload(),
                mod_zip_bytes=zip_bytes,
                disable_openlink=bool(call.data.get("disable_openlink", True)),
            )
        await coord.async_log_activity(
            "adb",
            "HA",
            "bootstrap",
            f"Wireless ADB Bootstrap ({host}:{coord.adb_port})",
            status="ok" if res.get("ok") else "error",
            detail=str(res.get("error") or f"{len(res.get('steps') or [])} steps")[:200],
        )
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "Wireless ADB bootstrap failed"))
        return res

    async def _handle_adb_install_zip(call: ServiceCall) -> dict[str, Any]:
        coord = _resolve_target_coordinator(hass, call)
        local_path = str(call.data.get("path") or "").strip()
        url = str(call.data.get("url") or "").strip()
        if bool(local_path) == bool(url):
            raise RuntimeError("Provide exactly one of 'path' or 'url'")

        force = bool(call.data.get("force", False))
        any_car = bool(call.data.get("any_car", False))
        restart_services = bool(call.data.get("restart_services", True))
        queue_if_asleep = bool(call.data.get("queue_if_asleep", False))
        stage_only = bool(call.data.get("stage_only", False))

        if local_path:
            def _read_local() -> tuple[str, bytes]:
                p = Path(local_path)
                if not p.is_file():
                    raise RuntimeError(f"File not found: {local_path}")
                st = p.stat()
                if st.st_size > MAX_MOD_UPLOAD_BYTES:
                    raise RuntimeError(f"File exceeds maximum allowed size ({MAX_MOD_UPLOAD_BYTES // (1024 * 1024)} MiB)")
                return p.name, p.read_bytes()

            default_name, raw_bytes = await hass.async_add_executor_job(_read_local)
        else:
            raw_bytes = await hass.async_add_executor_job(download_url_bytes_sync, url)
            default_name = posixpath.basename(urllib.parse.urlparse(url).path) or "mod.zip"

        filename = str(call.data.get("filename") or default_name).strip() or default_name
        host = str(call.data.get("car_ip") or coord.car_ip).strip()

        if stage_only or (queue_if_asleep and (not host or not coord.online)):
            rec = await coord.async_stage_package(
                filename,
                raw_bytes,
                force=force,
                any_car=any_car,
                restart_services=restart_services,
                source="HA",
            )
            return {"ok": True, "staged": True, "package": rec}

        if not host:
            raise RuntimeError("Car Home Wi-Fi IP is required (or pass queue_if_asleep: true)")

        try:
            await coord.async_request_short_keep_awake(10)
            async with coord._adb_lock:
                res = await install_mod_zip_over_adb(
                    host,
                    coord.adb_port,
                    filename,
                    raw_bytes,
                    force=force,
                    any_car=any_car,
                    restart_services=restart_services,
                )
        except Gen5wAdbError as err:
            if queue_if_asleep:
                rec = await coord.async_stage_package(
                    filename,
                    raw_bytes,
                    force=force,
                    any_car=any_car,
                    restart_services=restart_services,
                    source="HA",
                )
                return {"ok": True, "staged": True, "reason": str(err), "package": rec}
            raise RuntimeError(str(err)) from err

        pkg_label = " ".join(p for p in (res.get("package_id") or filename, res.get("package_version")) if p)
        await coord.async_log_activity(
            "adb",
            "HA",
            "install_zip",
            f"{'Installed' if res.get('ok') else 'Failed installing'} {pkg_label}",
            status="ok" if res.get("ok") else "error",
            detail=str(res.get("error") or res.get("package_format") or "mod")[:200],
        )
        if res.get("ok"):
            try:
                live = await get_live_mods_and_status_over_adb(host, coord.adb_port)
                if live.get("installed_mods"):
                    await coord.async_update_installed_mods_cache(live["installed_mods"])
            except Exception:
                pass
        else:
            raise RuntimeError(str(res.get("error") or f"Install failed for {filename}"))
        return res

    async def _handle_adb_command(call: ServiceCall) -> dict[str, Any]:
        coord = _resolve_target_coordinator(hass, call)
        if not coord.dev_adb_enabled:
            raise RuntimeError("Enable Developer ADB Shell in Gen5W integration options first")
        host = coord.car_ip
        if not host:
            raise RuntimeError("Car Home Wi-Fi IP is unknown")
        cmd = str(call.data["command"]).strip()
        async with AsyncGen5wAdbClient(host, coord.adb_port, timeout=30.0) as adb:
            rc, out = await adb.shell_checked(cmd, timeout=30.0)
        _LOGGER.info("Gen5W ADB (%s) `%s` (rc=%d) -> %s", coord.vehicle_id, cmd, rc, out.strip()[:400])
        return {"ok": rc == 0, "exit_code": rc, "output": out}

    async def _handle_shift_bvm02_history(call: ServiceCall) -> dict[str, Any]:
        from datetime import datetime, timezone

        coord = _resolve_target_coordinator(hass, call)
        before_iso = str(call.data.get("before_iso") or "").strip()
        if not before_iso:
            raise RuntimeError("before_iso is required (e.g. 2026-12-22T22:00:00Z)")
        parsed = datetime.fromisoformat(before_iso.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        before_ms = int(parsed.timestamp() * 1000)
        offset_hours = float(call.data["offset_hours"])
        if abs(offset_hours) > 14.0 or offset_hours == 0.0:
            raise RuntimeError("offset_hours must be non-zero and within [-14, 14]")
        return await coord.async_shift_bvm02_history(before_ms, offset_hours)

    hass.services.async_register(DOMAIN, "send_command", _handle_send_command)
    hass.services.async_register(DOMAIN, "schedule_wake", _handle_schedule_wake)
    if opt_response is not None:
        hass.services.async_register(DOMAIN, "adb_bootstrap", _handle_adb_bootstrap, supports_response=opt_response)
        hass.services.async_register(DOMAIN, "adb_install_zip", _handle_adb_install_zip, supports_response=opt_response)
        hass.services.async_register(DOMAIN, "adb_command", _handle_adb_command, supports_response=opt_response)
        hass.services.async_register(
            DOMAIN, "shift_bvm02_history", _handle_shift_bvm02_history, supports_response=opt_response
        )
    else:
        hass.services.async_register(DOMAIN, "adb_bootstrap", _handle_adb_bootstrap)
        hass.services.async_register(DOMAIN, "adb_install_zip", _handle_adb_install_zip)
        hass.services.async_register(DOMAIN, "adb_command", _handle_adb_command)
        hass.services.async_register(DOMAIN, "shift_bvm02_history", _handle_shift_bvm02_history)
    domain_data["services_registered"] = True
