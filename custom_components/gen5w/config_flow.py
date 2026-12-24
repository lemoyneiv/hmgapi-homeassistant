"""Config flow & Wireless ADB bootstrap wizard for Hyundai / Kia / Genesis Gen5W."""

from __future__ import annotations

import json
import secrets
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.network import get_url

from .adb_manager import (
    bootstrap_vehicle_over_adb,
    download_url_bytes_sync,
    fetch_latest_github_release_sync,
)
from .const import (
    BATTERY_12V_TYPES,
    CONF_ADB_PORT,
    CONF_AUTO_INSTALL_STAGED,
    CONF_BATTERY_12V_TYPE,
    CONF_CAR_IP,
    CONF_DISABLE_OPENLINK_ON_BOOTSTRAP,
    CONF_ELECTRICITY_DELIVERY_CENTS,
    CONF_ENABLE_DEV_ADB,
    CONF_EVSE_ENERGY_ENTITY,
    CONF_GITHUB_LOGS_BRANCH,
    CONF_GITHUB_LOGS_PREFIX,
    CONF_GITHUB_LOGS_REPO,
    CONF_GITHUB_LOGS_SCRUB,
    CONF_GITHUB_LOGS_TOKEN,
    CONF_HA_URL,
    CONF_INCLUDE_PRERELEASES,
    CONF_PRICE_ENTITY,
    CONF_QUICK_ACTIONS,
    CONF_SCOPED_TOKEN,
    CONF_SECONDARY_EVSE_ENERGY_ENTITY,
    CONF_UNLOCK_PIN,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_NAME,
    DEFAULT_ADB_PORT,
    DEFAULT_BATTERY_12V_TYPE,
    DEFAULT_ELECTRICITY_DELIVERY_CENTS,
    DEFAULT_EVSE_ENERGY_ENTITY,
    DEFAULT_GITHUB_LOGS_BRANCH,
    DEFAULT_GITHUB_LOGS_PREFIX,
    DEFAULT_PRICE_ENTITY,
    DEFAULT_SECONDARY_EVSE_ENERGY_ENTITY,
    DEFAULT_VEHICLE_NAME,
    DOMAIN,
)


def _slugify_vid(name: str) -> str:
    base = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")
    while "--" in base:
        base = base.replace("--", "-")
    base = (base or "gen5w")[:18]
    return f"{base}-{secrets.token_hex(3)}"


def _detect_default_ha_url(hass: Any) -> str:
    for kw in ({"allow_external": True, "prefer_external": True}, {"allow_internal": True}):
        try:
            url = get_url(hass, **kw)
            if url:
                return str(url).rstrip("/")
        except Exception:
            pass
    return "http://homeassistant.local:8123"


class Gen5wConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle setup and optional zero-USB Wireless ADB bootstrap of a Gen5W vehicle."""

    VERSION = 1

    def __init__(self) -> None:
        self._pending_data: dict[str, Any] = {}
        self._bootstrap_summary: str = ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is not None:
            vehicle_name = str(user_input[CONF_VEHICLE_NAME]).strip() or DEFAULT_VEHICLE_NAME
            vehicle_id = _slugify_vid(vehicle_name)
            scoped_token = f"gha1_{secrets.token_urlsafe(28)}"
            ha_url = str(user_input[CONF_HA_URL]).strip().rstrip("/")
            car_ip = str(user_input.get(CONF_CAR_IP) or "").strip()
            adb_port = int(user_input.get(CONF_ADB_PORT) or DEFAULT_ADB_PORT)
            unlock_pin = str(user_input.get(CONF_UNLOCK_PIN) or "").strip()
            do_bootstrap = bool(user_input.get("bootstrap_now", bool(car_ip)))
            disable_openlink = bool(user_input.get(CONF_DISABLE_OPENLINK_ON_BOOTSTRAP, True))

            await self.async_set_unique_id(vehicle_id)
            self._abort_if_unique_id_configured()

            self._pending_data = {
                CONF_VEHICLE_ID: vehicle_id,
                CONF_VEHICLE_NAME: vehicle_name,
                CONF_HA_URL: ha_url,
                CONF_SCOPED_TOKEN: scoped_token,
                CONF_CAR_IP: car_ip,
                CONF_ADB_PORT: adb_port,
                CONF_UNLOCK_PIN: unlock_pin,
            }

            if do_bootstrap and car_ip:
                cfg_payload = {
                    "version": 1,
                    "ha_url": ha_url,
                    "vehicle_id": vehicle_id,
                    "vehicle_name": vehicle_name,
                    "scoped_token": scoped_token,
                    "quick_actions": [],
                }
                try:
                    zip_bytes = None
                    rel = await self.hass.async_add_executor_job(fetch_latest_github_release_sync)
                    if rel and rel.get("asset_url"):
                        zip_bytes = await self.hass.async_add_executor_job(
                            download_url_bytes_sync, rel["asset_url"]
                        )
                    res = await bootstrap_vehicle_over_adb(
                        car_ip,
                        adb_port,
                        cfg_payload,
                        mod_zip_bytes=zip_bytes,
                        disable_openlink=disable_openlink,
                    )
                    if not res.get("ok"):
                        raise RuntimeError(str(res.get("error") or "; ".join(res.get("steps", [])) or "Bootstrap failed"))
                    self._bootstrap_summary = "Wireless ADB bootstrap succeeded:\n• " + "\n• ".join(
                        res.get("steps", [])
                    )
                    return self.async_create_entry(title=vehicle_name, data=self._pending_data)
                except Exception as err:
                    self._bootstrap_summary = (
                        f"Car not currently reachable at {car_ip}:{adb_port} ({err}). "
                        "You can trigger Wireless ADB Bootstrap from the Gen5W sidebar panel next time "
                        "the car parks on Home Wi-Fi, or save the USB config below."
                    )
                    return await self.async_step_finish()

            self._bootstrap_summary = (
                "Integration created! You can bootstrap wirelessly over ADB from the Gen5W sidebar panel "
                "when the car connects to Home Wi-Fi, or place the JSON below at HomeAssistant/config.json on a USB stick."
            )
            return await self.async_step_finish()

        default_url = _detect_default_ha_url(self.hass)
        schema = vol.Schema(
            {
                vol.Required(CONF_VEHICLE_NAME, default=DEFAULT_VEHICLE_NAME): str,
                vol.Required(CONF_HA_URL, default=default_url): str,
                vol.Optional(CONF_CAR_IP, default=""): str,
                vol.Optional(CONF_ADB_PORT, default=DEFAULT_ADB_PORT): int,
                vol.Optional(CONF_UNLOCK_PIN, default=""): str,
                vol.Optional("bootstrap_now", default=True): bool,
                vol.Optional(CONF_DISABLE_OPENLINK_ON_BOOTSTRAP, default=True): bool,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is not None:
            return self.async_create_entry(
                title=self._pending_data[CONF_VEHICLE_NAME],
                data=self._pending_data,
            )

        usb_json = json.dumps(
            {
                "version": 1,
                "ha_url": self._pending_data[CONF_HA_URL],
                "vehicle_id": self._pending_data[CONF_VEHICLE_ID],
                "vehicle_name": self._pending_data[CONF_VEHICLE_NAME],
                "scoped_token": self._pending_data[CONF_SCOPED_TOKEN],
            },
            indent=2,
        )
        return self.async_show_form(
            step_id="finish",
            data_schema=vol.Schema({}),
            description_placeholders={
                "summary": self._bootstrap_summary,
                "usb_config": usb_json,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> Gen5wOptionsFlow:
        return Gen5wOptionsFlow(config_entry)


class Gen5wOptionsFlow(config_entries.OptionsFlow):
    """Configure car IP, unlock PIN, in-car Quick Actions, and Developer ADB access."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        cur = {**self._entry.data, **self._entry.options}
        if user_input is not None:
            merged = dict(user_input)
            raw_token = str(merged.get(CONF_GITHUB_LOGS_TOKEN) or "").strip()
            if raw_token.upper() == "CLEAR":
                merged[CONF_GITHUB_LOGS_TOKEN] = ""
            elif not raw_token:
                merged[CONF_GITHUB_LOGS_TOKEN] = str(cur.get(CONF_GITHUB_LOGS_TOKEN, "") or "")
            else:
                merged[CONF_GITHUB_LOGS_TOKEN] = raw_token
            merged[CONF_GITHUB_LOGS_REPO] = str(merged.get(CONF_GITHUB_LOGS_REPO) or "").strip()
            merged[CONF_GITHUB_LOGS_BRANCH] = (
                str(merged.get(CONF_GITHUB_LOGS_BRANCH) or DEFAULT_GITHUB_LOGS_BRANCH).strip()
                or DEFAULT_GITHUB_LOGS_BRANCH
            )
            merged[CONF_GITHUB_LOGS_PREFIX] = (
                str(merged.get(CONF_GITHUB_LOGS_PREFIX) or DEFAULT_GITHUB_LOGS_PREFIX).strip()
                or DEFAULT_GITHUB_LOGS_PREFIX
            )
            try:
                merged[CONF_ELECTRICITY_DELIVERY_CENTS] = max(
                    0.0, float(merged.get(CONF_ELECTRICITY_DELIVERY_CENTS, DEFAULT_ELECTRICITY_DELIVERY_CENTS))
                )
            except (TypeError, ValueError):
                merged[CONF_ELECTRICITY_DELIVERY_CENTS] = DEFAULT_ELECTRICITY_DELIVERY_CENTS
            merged[CONF_PRICE_ENTITY] = str(merged.get(CONF_PRICE_ENTITY) or "").strip()
            merged[CONF_EVSE_ENERGY_ENTITY] = str(merged.get(CONF_EVSE_ENERGY_ENTITY) or "").strip()
            merged[CONF_SECONDARY_EVSE_ENERGY_ENTITY] = str(
                merged.get(CONF_SECONDARY_EVSE_ENERGY_ENTITY) or ""
            ).strip()
            b12_type = str(merged.get(CONF_BATTERY_12V_TYPE) or DEFAULT_BATTERY_12V_TYPE).strip().lower()
            merged[CONF_BATTERY_12V_TYPE] = b12_type if b12_type in BATTERY_12V_TYPES else DEFAULT_BATTERY_12V_TYPE
            return self.async_create_entry(title="", data=merged)

        schema = vol.Schema(
            {
                vol.Required(CONF_HA_URL, default=str(cur.get(CONF_HA_URL, ""))): str,
                vol.Optional(CONF_CAR_IP, default=str(cur.get(CONF_CAR_IP, ""))): str,
                vol.Optional(CONF_ADB_PORT, default=int(cur.get(CONF_ADB_PORT, DEFAULT_ADB_PORT))): int,
                vol.Optional(CONF_UNLOCK_PIN, default=str(cur.get(CONF_UNLOCK_PIN, ""))): str,
                vol.Optional(CONF_QUICK_ACTIONS, default=str(cur.get(CONF_QUICK_ACTIONS, ""))): str,
                vol.Optional(CONF_ENABLE_DEV_ADB, default=bool(cur.get(CONF_ENABLE_DEV_ADB, False))): bool,
                vol.Optional(
                    CONF_INCLUDE_PRERELEASES, default=bool(cur.get(CONF_INCLUDE_PRERELEASES, False))
                ): bool,
                vol.Optional(
                    CONF_AUTO_INSTALL_STAGED, default=bool(cur.get(CONF_AUTO_INSTALL_STAGED, False))
                ): bool,
                vol.Optional(CONF_GITHUB_LOGS_REPO, default=str(cur.get(CONF_GITHUB_LOGS_REPO, ""))): str,
                vol.Optional(
                    CONF_GITHUB_LOGS_BRANCH,
                    default=str(cur.get(CONF_GITHUB_LOGS_BRANCH, DEFAULT_GITHUB_LOGS_BRANCH)),
                ): str,
                vol.Optional(
                    CONF_GITHUB_LOGS_PREFIX,
                    default=str(cur.get(CONF_GITHUB_LOGS_PREFIX, DEFAULT_GITHUB_LOGS_PREFIX)),
                ): str,
                vol.Optional(CONF_GITHUB_LOGS_TOKEN, default=""): str,
                vol.Optional(CONF_GITHUB_LOGS_SCRUB, default=bool(cur.get(CONF_GITHUB_LOGS_SCRUB, False))): bool,
                vol.Optional(
                    CONF_ELECTRICITY_DELIVERY_CENTS,
                    default=float(cur.get(CONF_ELECTRICITY_DELIVERY_CENTS, DEFAULT_ELECTRICITY_DELIVERY_CENTS)),
                ): vol.Coerce(float),
                vol.Optional(
                    CONF_PRICE_ENTITY,
                    default=str(cur.get(CONF_PRICE_ENTITY, DEFAULT_PRICE_ENTITY)),
                ): str,
                vol.Optional(
                    CONF_EVSE_ENERGY_ENTITY,
                    default=str(cur.get(CONF_EVSE_ENERGY_ENTITY, DEFAULT_EVSE_ENERGY_ENTITY)),
                ): str,
                vol.Optional(
                    CONF_SECONDARY_EVSE_ENERGY_ENTITY,
                    default=str(
                        cur.get(CONF_SECONDARY_EVSE_ENERGY_ENTITY, DEFAULT_SECONDARY_EVSE_ENERGY_ENTITY)
                    ),
                ): str,
                vol.Optional(
                    CONF_BATTERY_12V_TYPE,
                    default=str(cur.get(CONF_BATTERY_12V_TYPE, DEFAULT_BATTERY_12V_TYPE)),
                ): vol.In(
                    {
                        "flooded": "Flooded Lead-Acid (OEM Stock)",
                        "agm": "AGM (Absorbent Glass Mat)",
                        "lifepo4": "LiFePO4 (Lithium Iron Phosphate)",
                    }
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
