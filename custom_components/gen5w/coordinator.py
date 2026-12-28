"""Per-vehicle live state, WebSocket session, and queued command coordinator for Gen5W."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hmac
import json
import logging
from pathlib import Path
import time
import uuid
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .const import (
    COMMAND_QUEUE_TTL_SEC,
    CONF_ADB_PORT,
    CONF_AUTO_INSTALL_STAGED,
    CONF_BATTERY_12V_TYPE,
    CONF_CAR_IP,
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
    DOMAIN,
    EVENT_BUTTON_PRESSED,
    EVENT_COMMAND_ACK,
    EVENT_TRIP_UPLOADED,
    MAX_QUEUED_COMMANDS,
    STAGING_SUBDIR,
)
from .adb_manager import (
    annotate_package_with_installed,
    inspect_mod_package,
    install_mod_zips_batch_over_adb,
)
from .analytics import compute_rollup_metrics
from .battery_12v import analyze_12v_health, detect_bvm02_clock_shift
from .statistics import async_backfill_trip_statistics
from .store import Gen5wTelemetryStore

_LOGGER = logging.getLogger(__name__)

MAX_ACTION_LOG_ENTRIES = 100


def _format_command_summary(command: str, params: dict[str, Any] | None = None) -> str:
    """Build a concise human-readable label for a vehicle command in the Activity Log."""
    p = params or {}
    if command == "keep_awake":
        mins = int(p.get("minutes") or 30)
        if mins >= 60 and mins % 60 == 0:
            dur = f"{mins // 60}h"
        elif mins > 60:
            dur = f"{mins // 60}h {mins % 60}m"
        else:
            dur = f"{mins}m"
        return f"Keep Awake ({dur})"
    if command == "sleep_now":
        return "Allow Sleep (release wake hold)"
    if command == "climate_start":
        temp_c = p.get("temp_c")
        defrost = bool(p.get("defrost"))
        temp_str = f"{temp_c}°C" if temp_c is not None else ""
        if temp_c is not None:
            try:
                tf = round(float(temp_c) * 9.0 / 5.0 + 32.0)
                temp_str = f"{tf}°F / {temp_c}°C"
            except (TypeError, ValueError):
                pass
        label = "Start Climate + Defrost" if defrost else "Start Climate"
        return f"{label} ({temp_str})" if temp_str else label
    if command == "climate_stop":
        return "Stop Climate"
    if command == "lock":
        return "Lock Doors"
    if command == "unlock":
        return "Unlock Doors"
    if command == "wheel_heat":
        return f"Steering Wheel Heat {'On' if p.get('on', True) else 'Off'}"
    if command == "seat_heat":
        seat = str(p.get("seat") or "driver").title()
        lvl = p.get("level")
        return f"{seat} Seat Heat → {lvl}" if lvl is not None else f"{seat} Seat Heat"
    if command == "seat_vent":
        seat = str(p.get("seat") or "driver").title()
        lvl = p.get("level")
        return f"{seat} Seat Vent → {lvl}" if lvl is not None else f"{seat} Seat Vent"
    if command == "sync_now":
        return "Flush & Sync Logs"
    if p:
        parts = ", ".join(f"{k}={v}" for k, v in list(p.items())[:3])
        return f"{command} ({parts})"
    return command


def parse_quick_actions_text(raw: str) -> list[dict[str, str]]:
    """Parse newline-separated 'entity_id|Label|Subtitle' quick-action lines (max 4)."""
    if not raw:
        return []
    out: list[dict[str, str]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in s.split("|")]
        entity_id = parts[0]
        if "." not in entity_id:
            continue
        label = parts[1] if len(parts) >= 2 and parts[1] else entity_id.split(".", 1)[-1].replace("_", " ").title()
        subtitle = parts[2] if len(parts) >= 3 else ""
        out.append({"id": entity_id, "label": label, "subtitle": subtitle})
        if len(out) >= 4:
            break
    return out


class Gen5wVehicleCoordinator:
    """Manages live state, persistent command queue, archive store, and entity callbacks for one car."""

    def __init__(self, hass: Any, entry: Any, data_root: Path, *, defer_io: bool = False) -> None:
        self.hass = hass
        self.entry = entry
        self.vehicle_id: str = entry.data[CONF_VEHICLE_ID]
        self.vehicle_name: str = entry.data[CONF_VEHICLE_NAME]
        self.scoped_token: str = entry.data[CONF_SCOPED_TOKEN]
        self.store = Gen5wTelemetryStore(data_root, self.vehicle_id, defer_io=defer_io)

        self._state_file = self.store.vehicle_dir / "latest_state.json"
        self._queue_file = self.store.vehicle_dir / "command_queue.json"
        self._action_log_file = self.store.vehicle_dir / "action_log.json"
        self.staging_dir = self.store.vehicle_dir / STAGING_SUBDIR
        self._staged_meta_file = self.staging_dir / "queue.json"

        self.state: dict[str, Any] = {}
        self.queued_commands: list[dict[str, Any]] = []
        self.staged_packages: list[dict[str, Any]] = []
        self.action_log: list[dict[str, Any]] = []
        self.online: bool = False
        self.last_seen_ts: float = 0.0
        self.keep_awake_until_ts: float = 0.0
        self._keep_awake_set_at: float = 0.0
        self.last_command_result: dict[str, Any] = {}
        self.latest_github_release: dict[str, Any] | None = None

        self._active_ws: Any | None = None
        self._listeners: list[Callable[[], None]] = []
        self._adb_lock = asyncio.Lock()
        self._last_auto_stage_attempt: float = 0.0
        self._battery_12v_cache: dict[str, Any] | None = None
        self._battery_12v_cache_ts: float = 0.0

        if not defer_io:
            self._load_from_disk_sync()

    def _load_from_disk_sync(self) -> None:
        self.store.load_from_disk_sync()
        self.store.ensure_12v_features_backfilled_sync()
        loaded_state = self._load_json(self._state_file, {})
        self.state = loaded_state if isinstance(loaded_state, dict) else {}
        loaded_queue = self._load_json(self._queue_file, [])
        self.queued_commands = loaded_queue if isinstance(loaded_queue, list) else []
        loaded_log = self._load_json(self._action_log_file, [])
        self.action_log = loaded_log[-MAX_ACTION_LOG_ENTRIES:] if isinstance(loaded_log, list) else []
        self.last_seen_ts = float(self.state.get("last_seen_ts") or 0.0)
        saved_until = float(self.state.get("_keep_awake_until_ts") or 0.0)
        self.keep_awake_until_ts = saved_until if saved_until > time.time() else 0.0
        self.staged_packages = self.list_staged_packages_sync()
        self._battery_12v_cache = None

    async def async_initialize(self) -> None:
        """Load persisted state, command queue, and archive index on an executor thread."""
        if self.hass is not None:
            await self.hass.async_add_executor_job(self._load_from_disk_sync)
        else:
            self._load_from_disk_sync()
        await self.async_auto_realign_bvm02_if_needed()

    @property
    def ha_url(self) -> str:
        return str(self.entry.options.get(CONF_HA_URL) or self.entry.data.get(CONF_HA_URL) or "")

    @property
    def car_ip(self) -> str:
        opt_ip = str(self.entry.options.get(CONF_CAR_IP) or self.entry.data.get(CONF_CAR_IP) or "").strip()
        live_ip = str((self.state.get("network") or {}).get("wifi_ip") or "").strip()
        return live_ip or opt_ip

    @property
    def adb_port(self) -> int:
        return int(self.entry.options.get(CONF_ADB_PORT) or self.entry.data.get(CONF_ADB_PORT) or DEFAULT_ADB_PORT)

    @property
    def unlock_pin(self) -> str:
        return str(self.entry.options.get(CONF_UNLOCK_PIN, self.entry.data.get(CONF_UNLOCK_PIN, "")) or "").strip()

    @property
    def dev_adb_enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_ENABLE_DEV_ADB, False))

    @property
    def include_prereleases(self) -> bool:
        return bool(self.entry.options.get(CONF_INCLUDE_PRERELEASES, False))

    @property
    def auto_install_staged(self) -> bool:
        return bool(self.entry.options.get(CONF_AUTO_INSTALL_STAGED, False))

    @property
    def github_logs_repo(self) -> str:
        return str(self.entry.options.get(CONF_GITHUB_LOGS_REPO, "") or "").strip()

    @property
    def github_logs_branch(self) -> str:
        return (
            str(self.entry.options.get(CONF_GITHUB_LOGS_BRANCH, DEFAULT_GITHUB_LOGS_BRANCH) or "").strip()
            or DEFAULT_GITHUB_LOGS_BRANCH
        )

    @property
    def github_logs_prefix(self) -> str:
        return (
            str(self.entry.options.get(CONF_GITHUB_LOGS_PREFIX, DEFAULT_GITHUB_LOGS_PREFIX) or "").strip()
            or DEFAULT_GITHUB_LOGS_PREFIX
        )

    @property
    def github_logs_token(self) -> str:
        return str(self.entry.options.get(CONF_GITHUB_LOGS_TOKEN, "") or "").strip()

    @property
    def github_logs_scrub(self) -> bool:
        return bool(self.entry.options.get(CONF_GITHUB_LOGS_SCRUB, False))

    @property
    def github_logs_configured(self) -> bool:
        return bool(self.github_logs_repo and self.github_logs_token)

    @property
    def electricity_delivery_cents(self) -> float:
        raw = self.entry.options.get(CONF_ELECTRICITY_DELIVERY_CENTS, DEFAULT_ELECTRICITY_DELIVERY_CENTS)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return DEFAULT_ELECTRICITY_DELIVERY_CENTS

    @property
    def price_entity(self) -> str:
        return str(self.entry.options.get(CONF_PRICE_ENTITY, DEFAULT_PRICE_ENTITY) or "").strip()

    @property
    def evse_energy_entity(self) -> str:
        return str(self.entry.options.get(CONF_EVSE_ENERGY_ENTITY, DEFAULT_EVSE_ENERGY_ENTITY) or "").strip()

    @property
    def secondary_evse_energy_entity(self) -> str:
        return str(
            self.entry.options.get(CONF_SECONDARY_EVSE_ENERGY_ENTITY, DEFAULT_SECONDARY_EVSE_ENERGY_ENTITY) or ""
        ).strip()

    @property
    def battery_12v_type(self) -> str:
        raw = str(self.entry.options.get(CONF_BATTERY_12V_TYPE, DEFAULT_BATTERY_12V_TYPE) or "").strip().lower()
        return raw if raw in ("flooded", "agm", "lifepo4") else DEFAULT_BATTERY_12V_TYPE

    def rollup_metrics(self) -> dict[str, Any]:
        """Compute lightweight 30d/7d EV analytics rollups for HA rollup sensors."""
        cur_supply: float | None = None
        if self.hass is not None and self.price_entity:
            st = self.hass.states.get(self.price_entity)
            if st is not None and st.state not in (None, "", "unknown", "unavailable"):
                try:
                    cur_supply = float(st.state)
                except (TypeError, ValueError):
                    cur_supply = None
        return compute_rollup_metrics(
            self.store,
            self.state,
            delivery_cents=self.electricity_delivery_cents,
            current_supply_cents=cur_supply,
        )

    def invalidate_battery_12v_cache(self) -> None:
        self._battery_12v_cache = None
        self._battery_12v_cache_ts = 0.0

    def battery_12v_summary(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Compute cached IBS + optional BVM02 12V battery health summary for native HA entities."""
        now = time.time() if now_ts is None else float(now_ts)
        if now_ts is None and self._battery_12v_cache is not None and (now - self._battery_12v_cache_ts) < 60.0:
            return self._battery_12v_cache
        summary = analyze_12v_health(
            self.store.list_sessions(limit=500),
            self.state,
            bvm02_samples=self.store.get_bvm02_samples(),
            bvm02_meta=self.store.get_bvm02_meta(),
            now_ts=now,
            battery_type=self.battery_12v_type,
        )
        if now_ts is None:
            self._battery_12v_cache = summary
            self._battery_12v_cache_ts = now
        return summary

    @property
    def quick_actions(self) -> list[dict[str, str]]:
        raw = str(self.entry.options.get(CONF_QUICK_ACTIONS, "") or "")
        return parse_quick_actions_text(raw)

    def build_car_config_payload(self) -> dict[str, Any]:
        """Generate the exact JSON written to HomeAssistant/config.json or Wireless ADB vault."""
        return {
            "version": 1,
            "ha_url": self.ha_url,
            "vehicle_id": self.vehicle_id,
            "vehicle_name": self.vehicle_name,
            "scoped_token": self.scoped_token,
            "quick_actions": self.quick_actions,
        }

    def verify_token(self, bearer_token: str) -> bool:
        if not bearer_token or not self.scoped_token:
            return False
        return hmac.compare_digest(bearer_token.encode("utf-8"), self.scoped_token.encode("utf-8"))

    def async_add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def _remove() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return _remove

    def notify_listeners(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception as err:
                _LOGGER.debug("Gen5W entity listener error: %s", err)

    async def attach_websocket(self, ws: Any) -> None:
        """Bind a newly authenticated car WebSocket and immediately deliver welcome + queued jobs."""
        old = self._active_ws
        self._active_ws = ws
        if old is not None and old is not ws:
            try:
                await old.close()
            except Exception:
                pass
        self.online = True
        self.last_seen_ts = time.time()
        self._prune_expired_commands()

        welcome = {
            "type": "welcome",
            "server_time_ms": int(time.time() * 1000),
            "quick_actions": self.quick_actions,
            "queued_commands": list(self.queued_commands),
        }
        await ws.send_str(json.dumps(welcome))
        q_cnt = len(self.queued_commands)
        detail = f"Delivering {q_cnt} queued job(s)" if q_cnt else (self.car_ip or "")
        await self.async_log_activity(
            "car",
            "Car",
            "wifi_connected",
            "Connected on Home Wi-Fi",
            status="info",
            detail=detail,
            notify=False,
        )
        self.notify_listeners()

    def detach_websocket(self, ws: Any) -> None:
        if self._active_ws is ws:
            self._active_ws = None
            self.online = False
            self.keep_awake_until_ts = 0.0
            self.state.pop("_keep_awake_until_ts", None)
            veh = self.state.setdefault("vehicle", {})
            if veh.get("power_mode") != "driving":
                veh["power_mode"] = "asleep"
            entry = self._append_action_log_entry(
                "car",
                "Car",
                "wifi_disconnected",
                "Disconnected / Asleep",
                status="info",
                detail="",
            )
            if self.hass is not None and hasattr(self.hass, "async_create_task"):
                self.hass.async_create_task(self._save_json_async(self._action_log_file, self.action_log))
            else:
                try:
                    self._write_atomic_sync(self._action_log_file, json.dumps(self.action_log, indent=2))
                except Exception:
                    pass
            _ = entry
            self.notify_listeners()

    def _append_action_log_entry(
        self,
        category: str,
        source: str,
        action: str,
        summary: str,
        *,
        status: str = "info",
        detail: str = "",
        params: dict[str, Any] | None = None,
        command_id: str = "",
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": uuid.uuid4().hex[:10],
            "ts": int(time.time() * 1000),
            "category": category,
            "source": source,
            "action": action,
            "summary": summary,
            "status": status,
            "detail": detail,
        }
        if params:
            entry["params"] = params
        if command_id:
            entry["command_id"] = command_id
        self.action_log.append(entry)
        if len(self.action_log) > MAX_ACTION_LOG_ENTRIES:
            self.action_log = self.action_log[-MAX_ACTION_LOG_ENTRIES:]
        return entry

    async def async_log_activity(
        self,
        category: str,
        source: str,
        action: str,
        summary: str,
        *,
        status: str = "info",
        detail: str = "",
        params: dict[str, Any] | None = None,
        command_id: str = "",
        notify: bool = True,
    ) -> dict[str, Any]:
        """Append a persistent entry to the per-vehicle Activity Log."""
        entry = self._append_action_log_entry(
            category,
            source,
            action,
            summary,
            status=status,
            detail=detail,
            params=params,
            command_id=command_id,
        )
        await self._save_json_async(self._action_log_file, self.action_log)
        if notify:
            self.notify_listeners()
        return entry

    async def async_cancel_queued_command(self, cmd_id: str) -> bool:
        """Cancel a pending wake-queued command before it executes."""
        before = len(self.queued_commands)
        removed = next((c for c in self.queued_commands if c.get("id") == cmd_id), None)
        if removed is None:
            return False
        self.queued_commands = [c for c in self.queued_commands if c.get("id") != cmd_id]
        if len(self.queued_commands) == before:
            return False
        await self._save_json_async(self._queue_file, self.queued_commands)
        updated = False
        for item in reversed(self.action_log):
            if item.get("command_id") == cmd_id:
                item["status"] = "cancelled"
                item["detail"] = "Cancelled before wake"
                updated = True
                break
        if not updated:
            self._append_action_log_entry(
                "command",
                "Sidebar",
                str(removed.get("command") or "command"),
                _format_command_summary(str(removed.get("command") or ""), removed.get("params")),
                status="cancelled",
                detail="Cancelled before wake",
                command_id=cmd_id,
            )
        await self._save_json_async(self._action_log_file, self.action_log)
        self.notify_listeners()
        return True

    async def async_clear_action_log(self) -> None:
        """Clear the persisted Activity Log."""
        self.action_log = []
        await self._save_json_async(self._action_log_file, self.action_log)
        self.notify_listeners()

    async def push_quick_actions_update(self) -> None:
        if self._active_ws is not None and self.online:
            try:
                await self._active_ws.send_str(
                    json.dumps({"type": "config_update", "quick_actions": self.quick_actions})
                )
            except Exception:
                pass

    async def handle_ws_message(self, payload: dict[str, Any]) -> None:
        msg_type = str(payload.get("type") or "")
        self.last_seen_ts = time.time()

        if msg_type == "state":
            payload["last_seen_ts"] = self.last_seen_ts
            # Preserve last known GPS when parked indoors without fresh fix
            prev_gps = self.state.get("gps")
            if "gps" not in payload and prev_gps:
                payload["gps"] = prev_gps
            # Reconcile tracked keep-awake timer with car's live pwrkeep_held flag
            veh = payload.get("vehicle") if isinstance(payload.get("vehicle"), dict) else {}
            if self.keep_awake_until_ts > 0:
                if self.keep_awake_until_ts <= self.last_seen_ts:
                    self.keep_awake_until_ts = 0.0
                elif (
                    veh.get("pwrkeep_held") is False
                    and (self.last_seen_ts - self._keep_awake_set_at) > 8.0
                ):
                    self.keep_awake_until_ts = 0.0
            if self.keep_awake_until_ts > self.last_seen_ts:
                payload["_keep_awake_until_ts"] = self.keep_awake_until_ts
            self.state = payload
            self.invalidate_battery_12v_cache()
            await self._save_json_async(self._state_file, self.state)
            self.notify_listeners()
            self._maybe_schedule_auto_staged_install(payload)

        elif msg_type == "command_ack":
            cmd_id = str(payload.get("id") or "")
            matched_queued = next((c for c in self.queued_commands if c.get("id") == cmd_id), None)
            if cmd_id:
                self.queued_commands = [c for c in self.queued_commands if c.get("id") != cmd_id]
                await self._save_json_async(self._queue_file, self.queued_commands)
            self.last_command_result = payload

            ack_ok = payload.get("ok")
            if ack_ok is None:
                ack_ok = str(payload.get("status") or "").lower() not in ("error", "failed", "denied")
            ack_ok = bool(ack_ok)
            ack_msg = str(
                payload.get("message")
                or payload.get("error")
                or payload.get("detail")
                or payload.get("result")
                or ("Acknowledged by car" if ack_ok else "Command failed on car")
            )

            matched_log = None
            if cmd_id:
                for item in reversed(self.action_log):
                    if item.get("command_id") == cmd_id:
                        matched_log = item
                        break

            ack_cmd = str(
                payload.get("command")
                or (matched_queued or {}).get("command")
                or (matched_log or {}).get("action")
                or ""
            )
            ack_params = (matched_queued or {}).get("params") or (matched_log or {}).get("params") or {}
            if ack_ok and ack_cmd == "keep_awake":
                mins = max(1, min(240, int(ack_params.get("minutes") or 30)))
                self.keep_awake_until_ts = time.time() + mins * 60.0
                self._keep_awake_set_at = time.time()
                self.state["_keep_awake_until_ts"] = self.keep_awake_until_ts
                await self._save_json_async(self._state_file, self.state)
            elif ack_ok and ack_cmd == "sleep_now":
                self.keep_awake_until_ts = 0.0
                self.state.pop("_keep_awake_until_ts", None)
                await self._save_json_async(self._state_file, self.state)

            if matched_log is not None:
                matched_log["status"] = "ok" if ack_ok else "error"
                matched_log["detail"] = ack_msg
                matched_log["ack_ts"] = int(time.time() * 1000)
            else:
                self._append_action_log_entry(
                    "command",
                    "Car",
                    ack_cmd or "command_ack",
                    _format_command_summary(ack_cmd or "command_ack", ack_params),
                    status="ok" if ack_ok else "error",
                    detail=ack_msg,
                    command_id=cmd_id,
                )
            await self._save_json_async(self._action_log_file, self.action_log)

            if self.hass is not None:
                self.hass.bus.async_fire(
                    EVENT_COMMAND_ACK,
                    {"vehicle_id": self.vehicle_id, **payload},
                )
            self.notify_listeners()

        elif msg_type == "button_event":
            await self.handle_car_button_event(payload)

    async def handle_car_button_event(self, payload: dict[str, Any]) -> None:
        """Handle CONNECT button holds and strictly-allowlisted in-car quick-action taps."""
        event_kind = str(payload.get("event_kind") or "connect_hold")
        action_id = str(payload.get("action_id") or "").strip()

        if self.hass is not None:
            self.hass.bus.async_fire(
                EVENT_BUTTON_PRESSED,
                {
                    "vehicle_id": self.vehicle_id,
                    "vehicle_name": self.vehicle_name,
                    "event_kind": event_kind,
                    "action_id": action_id,
                },
            )

        if event_kind == "quick_action" and action_id and self.hass is not None:
            allowed_ids = {qa["id"] for qa in self.quick_actions}
            if action_id not in allowed_ids:
                _LOGGER.warning(
                    "Blocked unallowlisted quick_action '%s' from vehicle %s",
                    action_id,
                    self.vehicle_id,
                )
                await self.async_log_activity(
                    "car",
                    "Car",
                    "quick_action",
                    f"Blocked quick action ({action_id})",
                    status="error",
                    detail="Not on allowlist",
                )
                return
            await self._invoke_allowlisted_entity(action_id)
            await self.async_log_activity(
                "car",
                "Car",
                "quick_action",
                f"In-car quick action: {action_id}",
                status="ok",
            )
        else:
            await self.async_log_activity(
                "car",
                "Car",
                event_kind,
                "In-car CONNECT button pressed" if event_kind == "connect_hold" else f"Car button: {event_kind}",
                status="info",
                detail=action_id,
            )

    async def _invoke_allowlisted_entity(self, entity_id: str) -> None:
        domain = entity_id.split(".", 1)[0]
        service_map = {
            "cover": ("cover", "toggle"),
            "switch": ("switch", "toggle"),
            "light": ("light", "toggle"),
            "input_boolean": ("input_boolean", "toggle"),
            "script": ("script", "turn_on"),
            "scene": ("scene", "turn_on"),
            "button": ("button", "press"),
            "input_button": ("input_button", "press"),
            "automation": ("automation", "trigger"),
            "lock": ("lock", "lock"),  # Never auto-unlock house locks from car screen; lock-only or use script
        }
        svc_domain, svc_name = service_map.get(domain, ("homeassistant", "toggle"))
        await self.hass.services.async_call(
            svc_domain,
            svc_name,
            {"entity_id": entity_id},
            blocking=False,
        )

    async def async_send_or_queue_command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
        queue_if_asleep: bool = True,
        source: str = "HA",
    ) -> dict[str, Any]:
        """Dispatch command immediately over WebSocket if online, else enqueue for next check-in."""
        cmd_params = dict(params or {})
        cmd_entry = {
            "type": "command",
            "id": uuid.uuid4().hex[:12],
            "command": command,
            "params": cmd_params,
            "queued_at": int(time.time()),
        }
        summary = _format_command_summary(command, cmd_params)
        if self.online and self._active_ws is not None:
            try:
                await self._active_ws.send_str(json.dumps(cmd_entry))
                now = time.time()
                if command == "keep_awake":
                    mins = max(1, min(240, int(cmd_params.get("minutes") or 30)))
                    self.keep_awake_until_ts = now + mins * 60.0
                    self._keep_awake_set_at = now
                    self.state["_keep_awake_until_ts"] = self.keep_awake_until_ts
                    await self._save_json_async(self._state_file, self.state)
                elif command == "sleep_now":
                    self.keep_awake_until_ts = 0.0
                    self.state.pop("_keep_awake_until_ts", None)
                    await self._save_json_async(self._state_file, self.state)
                await self.async_log_activity(
                    "command",
                    source,
                    command,
                    summary,
                    status="sent",
                    detail="Sent live over Home Wi-Fi",
                    params=cmd_params,
                    command_id=cmd_entry["id"],
                )
                return {"dispatched": "live", "id": cmd_entry["id"]}
            except Exception:
                self.online = False

        if not queue_if_asleep:
            await self.async_log_activity(
                "command",
                source,
                command,
                summary,
                status="error",
                detail="Vehicle asleep / offline",
                params=cmd_params,
            )
            raise RuntimeError(f"{self.vehicle_name} is currently asleep / offline")

        self._prune_expired_commands()
        # Deduplicate pending command of the same type so latest intent wins
        self.queued_commands = [c for c in self.queued_commands if c.get("command") != command]
        self.queued_commands.append(cmd_entry)
        if len(self.queued_commands) > MAX_QUEUED_COMMANDS:
            self.queued_commands = self.queued_commands[-MAX_QUEUED_COMMANDS:]
        await self._save_json_async(self._queue_file, self.queued_commands)
        await self.async_log_activity(
            "command",
            source,
            command,
            summary,
            status="queued",
            detail="Queued for next Home Wi-Fi wake",
            params=cmd_params,
            command_id=cmd_entry["id"],
        )
        return {"dispatched": "queued_for_next_wake", "id": cmd_entry["id"]}

    async def handle_uploaded_archive(self, filename: str, kind: str, body: bytes) -> dict[str, Any]:
        """Ingest uploaded .tar.gz archive in executor, update GPS/trip sensors, and backfill statistics."""
        ingested = await self.hass.async_add_executor_job(
            self.store.ingest_archive, filename, kind, body
        )
        last_gps = ingested.get("last_gps")
        if last_gps and "gps" not in self.state:
            self.state["gps"] = {"lat": last_gps["lat"], "lon": last_gps["lon"]}
            await self._save_json_async(self._state_file, self.state)

        stat_samples = ingested.get("stat_samples") or []
        if stat_samples:
            await async_backfill_trip_statistics(
                self.hass, self.vehicle_id, self.vehicle_name, stat_samples
            )

        rec = ingested["record"]
        rec_kind = str(rec.get("kind") or "session")
        if rec_kind == "drive":
            eff = f", {rec['mi_per_kwh']} mi/kWh" if rec.get("mi_per_kwh") else ""
            sum_txt = f"Uploaded drive — {rec.get('distance_mi', 0):.1f} mi{eff}"
        elif rec_kind == "charge":
            soc_txt = (
                f" ({rec['hv_soc_start']}%→{rec['hv_soc_end']}%)"
                if rec.get("hv_soc_start") is not None and rec.get("hv_soc_end") is not None
                else ""
            )
            sum_txt = f"Uploaded charge — +{float(rec.get('energy_added_kwh') or 0):.1f} kWh{soc_txt}"
        else:
            mins = max(1, round(int(rec.get("duration_sec") or 0) / 60))
            sum_txt = f"Uploaded {rec_kind} segment ({mins}m)"
        crashes = int(rec.get("crash_count") or 0)
        await self.async_log_activity(
            "car",
            "Car",
            "archive_uploaded",
            sum_txt,
            status="error" if crashes > 0 else "info",
            detail=f"{crashes} crash(es) • {filename}" if crashes else filename,
            notify=False,
        )
        self.invalidate_battery_12v_cache()
        self.hass.bus.async_fire(
            EVENT_TRIP_UPLOADED,
            {"vehicle_id": self.vehicle_id, "vehicle_name": self.vehicle_name, **rec},
        )
        self.notify_listeners()
        return rec

    def _ble_battery_label(self, meta: dict[str, Any] | None = None) -> str:
        """Resolve a human-friendly BLE battery monitor name for activity logs."""
        veh = self.state.get("vehicle") if isinstance(self.state, dict) else {}
        if not isinstance(veh, dict):
            veh = {}
        stored = self.store.get_bvm02_meta() if hasattr(self, "store") else {}
        for candidate in (
            (meta or {}).get("protocol_label"),
            (meta or {}).get("name"),
            veh.get("bvm02_protocol_label"),
            veh.get("bvm02_name"),
            stored.get("protocol_label") if isinstance(stored, dict) else None,
            stored.get("name") if isinstance(stored, dict) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return "BLE battery"

    async def handle_bvm02_history(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ingest incremental BLE 12V battery monitor voltage samples from car, backfill LTS, and update live sensors."""
        samples = payload.get("samples")
        if not isinstance(samples, list):
            samples = []
        latest = payload.get("latest")
        meta = latest if isinstance(latest, dict) else None

        if self.hass is not None:
            ingested = await self.hass.async_add_executor_job(
                self.store.ingest_bvm02_history, samples, meta
            )
        else:
            ingested = self.store.ingest_bvm02_history(samples, meta)

        stat_samples = ingested.get("stat_samples") or []
        if stat_samples and self.hass is not None:
            await async_backfill_trip_statistics(
                self.hass, self.vehicle_id, self.vehicle_name, stat_samples
            )

        # Mirror latest BVM02 snapshot fields into live vehicle state so entities update immediately
        if meta:
            veh = self.state.setdefault("vehicle", {})
            if isinstance(veh, dict):
                volts = meta.get("volts")
                if not isinstance(volts, (int, float)) and isinstance(meta.get("centivolts"), (int, float)):
                    volts = round(float(meta["centivolts"]) / 100.0, 2)
                if isinstance(volts, (int, float)) and 6.0 <= float(volts) <= 36.0:
                    veh["bvm02_voltage_v"] = round(float(volts), 2)
                if meta.get("has_temp") and isinstance(meta.get("temp_c"), (int, float)):
                    veh["bvm02_temp_c"] = int(round(float(meta["temp_c"])))
                if isinstance(meta.get("soc_pct"), (int, float)):
                    veh["bvm02_soc_pct"] = int(round(float(meta["soc_pct"])))
                if meta.get("status"):
                    veh["bvm02_status"] = str(meta["status"])
                if meta.get("mac"):
                    veh["bvm02_mac"] = str(meta["mac"])
                if meta.get("name"):
                    veh["bvm02_name"] = str(meta["name"])
                if meta.get("protocol"):
                    veh["bvm02_protocol"] = str(meta["protocol"])
                if meta.get("protocol_label"):
                    veh["bvm02_protocol_label"] = str(meta["protocol_label"])
                if meta.get("fw_version") is not None:
                    veh["bvm02_fw"] = meta["fw_version"]
                if meta.get("synced_at_ms"):
                    veh["bvm02_synced_at_ms"] = int(meta["synced_at_ms"])
                if meta.get("is_24v") is not None:
                    veh["bvm02_is_24v"] = bool(meta["is_24v"])
                await self._save_json_async(self._state_file, self.state)

        self.invalidate_battery_12v_cache()
        if ingested.get("added", 0) > 0:
            mon_label = self._ble_battery_label(meta)
            await self.async_log_activity(
                "car",
                "Car",
                "bvm02_history_uploaded",
                f"Uploaded {ingested['added']} {mon_label} voltage sample(s)",
                status="info",
                detail=f"{ingested['total']} total stored",
                notify=False,
            )
            await self.async_auto_realign_bvm02_if_needed()
        self.notify_listeners()
        return {"added": int(ingested.get("added") or 0), "total": int(ingested.get("total") or 0)}

    def _resolve_local_utc_offset_hours(self, ref_ms: int | None = None) -> float:
        """Resolve Home Assistant's configured local UTC offset in hours (e.g. -6.0 for CST)."""
        tz_name = ""
        if self.hass is not None and getattr(self.hass, "config", None) is not None:
            tz_name = str(getattr(self.hass.config, "time_zone", "") or "").strip()
        ref_dt: datetime
        if ref_ms is not None and ref_ms > 0:
            ref_dt = datetime.fromtimestamp(ref_ms / 1000.0, tz=timezone.utc)
        else:
            ref_dt = datetime.now(timezone.utc)
        if tz_name:
            try:
                off = ref_dt.astimezone(ZoneInfo(tz_name)).utcoffset()
                if off is not None:
                    return off.total_seconds() / 3600.0
            except Exception:
                pass
        try:
            off = ref_dt.astimezone().utcoffset()
            if off is not None:
                return off.total_seconds() / 3600.0
        except Exception:
            pass
        return 0.0

    async def async_auto_realign_bvm02_if_needed(
        self,
        *,
        local_utc_offset_hours: float | None = None,
    ) -> dict[str, Any] | None:
        """Detect and auto-realign a one-time local-time -> UTC RTC jump in stored BVM02 history."""
        meta = self.store.get_bvm02_meta()
        if meta.get("utc_gap_realigned"):
            return None
        samples = self.store.get_bvm02_samples()
        if len(samples) < 500:
            return None

        ref_ms = int(samples[-1].get("t") or 0)
        offset_h = (
            float(local_utc_offset_hours)
            if local_utc_offset_hours is not None
            else self._resolve_local_utc_offset_hours(ref_ms)
        )
        veh = self.state.get("vehicle") if isinstance(self.state, dict) else {}
        is_24v = bool(meta.get("is_24v") or (isinstance(veh, dict) and veh.get("bvm02_is_24v")))

        def _detect_and_shift() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            match = detect_bvm02_clock_shift(
                self.store.list_sessions(limit=500),
                samples,
                offset_h,
                is_24v=is_24v,
            )
            if match is None:
                return None, None
            shifted = self.store.shift_bvm02_history(
                match["cutoff_ms"],
                int(match["shift_hours"]) * 3_600_000,
                reason="auto_utc_gap",
                mark_utc_realigned=True,
                hits_before=match["hits_before"],
                hits_after=match["hits_after"],
            )
            return match, shifted

        if self.hass is not None:
            match, shifted = await self.hass.async_add_executor_job(_detect_and_shift)
        else:
            match, shifted = _detect_and_shift()

        if match is None or not shifted or shifted.get("shifted", 0) <= 0:
            return None

        stat_samples = shifted.get("stat_samples") or []
        if stat_samples and self.hass is not None:
            await async_backfill_trip_statistics(
                self.hass, self.vehicle_id, self.vehicle_name, stat_samples
            )
        self.invalidate_battery_12v_cache()
        shift_h = int(match["shift_hours"])
        sign = "+" if shift_h >= 0 else ""
        _LOGGER.info(
            "Gen5W (%s): auto-realigned %d pre-UTC BVM02 samples by %s%dh (active-window hits %d -> %d)",
            self.vehicle_id,
            shifted["shifted"],
            sign,
            shift_h,
            match["hits_before"],
            match["hits_after"],
        )
        await self.async_log_activity(
            "car",
            "HA",
            "bvm02_clock_realigned",
            f"Realigned {shifted['shifted']} pre-UTC {self._ble_battery_label(meta)} sample(s) by {sign}{shift_h}h",
            status="ok",
            detail=f"Active-window matches {match['hits_before']}→{match['hits_after']} ({shifted['total']} stored)",
            notify=False,
        )
        self.notify_listeners()
        return {
            "shifted": int(shifted["shifted"]),
            "total": int(shifted["total"]),
            "shift_hours": shift_h,
            "cutoff_ms": int(match["cutoff_ms"]),
            "hits_before": int(match["hits_before"]),
            "hits_after": int(match["hits_after"]),
        }

    async def async_shift_bvm02_history(self, before_ms: int, offset_hours: float) -> dict[str, Any]:
        """Manually shift stored BVM02 samples older than before_ms by offset_hours."""
        offset_ms = int(round(float(offset_hours) * 3_600_000.0))
        if offset_ms == 0:
            raise ValueError("offset_hours must be non-zero")
        if self.hass is not None:
            res = await self.hass.async_add_executor_job(
                lambda: self.store.shift_bvm02_history(before_ms, offset_ms, reason="manual")
            )
        else:
            res = self.store.shift_bvm02_history(before_ms, offset_ms, reason="manual")

        stat_samples = res.get("stat_samples") or []
        if stat_samples and self.hass is not None:
            await async_backfill_trip_statistics(
                self.hass, self.vehicle_id, self.vehicle_name, stat_samples
            )
        self.invalidate_battery_12v_cache()
        if res.get("shifted", 0) > 0:
            sign = "+" if offset_hours >= 0 else ""
            await self.async_log_activity(
                "car",
                "HA",
                "bvm02_clock_realigned",
                f"Shifted {res['shifted']} {self._ble_battery_label()} sample(s) by {sign}{offset_hours:g}h",
                status="ok",
                detail=f"{res['total']} total stored",
                notify=False,
            )
            self.notify_listeners()
        return {"ok": True, "shifted": int(res.get("shifted") or 0), "total": int(res.get("total") or 0)}

    async def async_request_short_keep_awake(self, minutes: int = 10) -> None:
        """Best-effort live keep-awake bump before large ADB installs so the car stays awake mid-transfer."""
        if not self.online or self._active_ws is None:
            return
        if self.keep_awake_until_ts >= time.time() + minutes * 60:
            return
        try:
            await self.async_send_or_queue_command(
                "keep_awake",
                {"minutes": minutes},
                queue_if_asleep=False,
                source="ADB",
            )
        except Exception as err:
            _LOGGER.debug("Best-effort ADB keep-awake skipped: %s", err)

    async def async_update_installed_mods_cache(self, installed_mods: dict[str, Any]) -> None:
        """Refresh the cached installed_mods map inside latest_state.json after a live ADB query or install."""
        if not isinstance(installed_mods, dict):
            return
        self.state["installed_mods"] = installed_mods
        mods_map = installed_mods.get("mods") if isinstance(installed_mods.get("mods"), dict) else {}
        self_entry = mods_map.get("hmgapi-homeassistant") if isinstance(mods_map, dict) else None
        if isinstance(self_entry, dict) and self_entry.get("version"):
            self.state["mod_version"] = str(self_entry["version"])
        await self._save_json_async(self._state_file, self.state)
        self.notify_listeners()

    def list_staged_packages_sync(self) -> list[dict[str, Any]]:
        """List staged .zip packages (including any dropped directly into the vehicle staging folder)."""
        if not self.staging_dir.is_dir():
            return []
        saved_raw = self._load_json(self._staged_meta_file, [])
        by_file: dict[str, dict[str, Any]] = {}
        if isinstance(saved_raw, list):
            for rec in saved_raw:
                if isinstance(rec, dict) and rec.get("stored_filename"):
                    by_file[str(rec["stored_filename"])] = dict(rec)

        discovered: list[dict[str, Any]] = []
        changed = False
        zip_files = sorted(self.staging_dir.glob("*.zip"))
        present_names = {p.name for p in zip_files}
        if any(k not in present_names for k in by_file):
            changed = True

        for zpath in zip_files:
            try:
                st = zpath.stat()
            except OSError:
                continue
            existing = by_file.get(zpath.name)
            if existing and int(existing.get("disk_size") or 0) == st.st_size and existing.get("staged_id"):
                rec = dict(existing)
            else:
                try:
                    raw = zpath.read_bytes()
                    info = inspect_mod_package(zpath.name, raw)
                    info.pop("payload_bytes", None)
                except Exception as err:
                    info = {"valid": False, "error": str(err), "format": "invalid", "id": "", "version": ""}
                rec = {
                    **info,
                    "staged_id": uuid.uuid4().hex[:10],
                    "stored_filename": zpath.name,
                    "filename": zpath.name,
                    "disk_size": st.st_size,
                    "force": False,
                    "any_car": False,
                    "restart_services_opt": True,
                    "source": "Folder",
                    "staged_at": int(st.st_mtime),
                    "last_error": "",
                }
                changed = True
            discovered.append(rec)

        discovered.sort(key=lambda r: (int(r.get("staged_at") or 0), str(r.get("stored_filename") or "")))
        if changed:
            try:
                self._write_atomic_sync(self._staged_meta_file, json.dumps(discovered, indent=2))
            except Exception as err:
                _LOGGER.debug("Failed saving staging metadata: %s", err)

        installed_mods = self.state.get("installed_mods")
        return [annotate_package_with_installed(r, installed_mods) for r in discovered]

    async def async_refresh_staged_packages(self) -> list[dict[str, Any]]:
        if self.hass is not None:
            items = await self.hass.async_add_executor_job(self.list_staged_packages_sync)
        else:
            items = self.list_staged_packages_sync()
        self.staged_packages = items
        return items

    async def async_stage_package(
        self,
        filename: str,
        zip_bytes: bytes,
        *,
        force: bool = False,
        any_car: bool = False,
        restart_services: bool = True,
        source: str = "Sidebar",
    ) -> dict[str, Any]:
        """Validate and save a .zip package into the per-vehicle staging folder (deduplicating by package id)."""
        if self.hass is not None:
            info = await self.hass.async_add_executor_job(inspect_mod_package, filename, zip_bytes)
        else:
            info = inspect_mod_package(filename, zip_bytes)
        if not info.get("valid"):
            raise ValueError(str(info.get("error") or "Invalid package archive"))
        info.pop("payload_bytes", None)

        safe_base = "".join(c for c in Path(filename).name if c.isalnum() or c in "._-").lstrip(".") or "mod.zip"
        if not safe_base.lower().endswith(".zip"):
            safe_base += ".zip"
        pkg_id = str(info.get("id") or "")
        staged_id = uuid.uuid4().hex[:10]
        stored_name = f"{staged_id}__{safe_base}"

        def _write_sync() -> list[dict[str, Any]]:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            saved_raw = self._load_json(self._staged_meta_file, [])
            kept: list[dict[str, Any]] = []
            if isinstance(saved_raw, list):
                for rec in saved_raw:
                    if not isinstance(rec, dict):
                        continue
                    old_file = str(rec.get("stored_filename") or "")
                    if pkg_id and rec.get("id") == pkg_id and old_file:
                        try:
                            (self.staging_dir / old_file).unlink(missing_ok=True)
                        except OSError:
                            pass
                        continue
                    kept.append(rec)
            dest = self.staging_dir / stored_name
            tmp = dest.with_suffix(".zip.tmp")
            tmp.write_bytes(zip_bytes)
            tmp.replace(dest)
            new_rec = {
                **info,
                "staged_id": staged_id,
                "stored_filename": stored_name,
                "filename": Path(filename).name,
                "disk_size": len(zip_bytes),
                "force": bool(force),
                "any_car": bool(any_car),
                "restart_services_opt": bool(restart_services),
                "source": source,
                "staged_at": int(time.time()),
                "last_error": "",
            }
            kept.append(new_rec)
            self._write_atomic_sync(self._staged_meta_file, json.dumps(kept, indent=2))
            return self.list_staged_packages_sync()

        if self.hass is not None:
            self.staged_packages = await self.hass.async_add_executor_job(_write_sync)
        else:
            self.staged_packages = _write_sync()

        created = next((r for r in self.staged_packages if r.get("staged_id") == staged_id), info)
        label = " ".join(p for p in (pkg_id or safe_base, info.get("version")) if p)
        await self.async_log_activity(
            "adb",
            source,
            "stage_zip",
            f"Staged {label} for next wake",
            status="queued",
            detail=str(info.get("format") or "mod"),
        )
        return created

    async def async_remove_staged_package(self, staged_id: str) -> bool:
        """Delete a staged package from disk and remove it from queue.json."""
        def _remove_sync() -> tuple[bool, list[dict[str, Any]]]:
            if not self.staging_dir.is_dir():
                return False, []
            saved_raw = self._load_json(self._staged_meta_file, [])
            removed = False
            kept: list[dict[str, Any]] = []
            if isinstance(saved_raw, list):
                for rec in saved_raw:
                    if isinstance(rec, dict) and rec.get("staged_id") == staged_id:
                        fname = str(rec.get("stored_filename") or "")
                        if fname:
                            try:
                                (self.staging_dir / fname).unlink(missing_ok=True)
                            except OSError:
                                pass
                        removed = True
                        continue
                    kept.append(rec)
            if removed:
                self._write_atomic_sync(self._staged_meta_file, json.dumps(kept, indent=2))
            return removed, self.list_staged_packages_sync()

        if self.hass is not None:
            removed, items = await self.hass.async_add_executor_job(_remove_sync)
        else:
            removed, items = _remove_sync()
        self.staged_packages = items
        if removed:
            self.notify_listeners()
        return removed

    async def async_install_staged_packages(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        staged_ids: list[str] | None = None,
        source: str = "Sidebar",
    ) -> dict[str, Any]:
        """Install staged .zip packages over ADB; removes succeeded files and preserves failed ones with last_error."""
        target_host = str(host or self.car_ip).strip()
        target_port = int(port or self.adb_port)
        if not target_host:
            return {"ok": False, "error": "No Car Home Wi-Fi IP known yet", "results": []}

        async with self._adb_lock:
            items = await self.async_refresh_staged_packages()
            id_filter = set(staged_ids) if staged_ids else None
            selected = [r for r in items if (id_filter is None or r.get("staged_id") in id_filter)]
            if not selected:
                return {"ok": True, "error": "", "results": [], "installed_count": 0, "failed_count": 0}

            await self.async_request_short_keep_awake(10)

            # Group by (force, any_car, restart_services_opt) so compatible packages share one `engine apply`.
            groups: dict[tuple[bool, bool, bool], list[dict[str, Any]]] = {}
            for rec in selected:
                key = (
                    bool(rec.get("force", False)),
                    bool(rec.get("any_car", False)),
                    bool(rec.get("restart_services_opt", True)),
                )
                groups.setdefault(key, []).append(rec)

            all_results: list[dict[str, Any]] = []
            succeeded_ids: set[str] = set()
            errors_by_id: dict[str, str] = {}
            reboot_recommended = False
            reboot_reasons: list[str] = []
            restarted_services: list[str] = []

            for (force, any_car, restart_svc), recs in groups.items():
                payloads: list[tuple[str, bytes]] = []
                rec_by_name: dict[str, dict[str, Any]] = {}
                for rec in recs:
                    zpath = self.staging_dir / str(rec["stored_filename"])
                    if not zpath.is_file():
                        errors_by_id[str(rec["staged_id"])] = "Staged file missing on disk"
                        continue
                    raw = (
                        await self.hass.async_add_executor_job(zpath.read_bytes)
                        if self.hass is not None
                        else zpath.read_bytes()
                    )
                    tag_name = str(rec["stored_filename"])
                    payloads.append((tag_name, raw))
                    rec_by_name[tag_name] = rec
                if not payloads:
                    continue
                try:
                    batch = await install_mod_zips_batch_over_adb(
                        target_host,
                        target_port,
                        payloads,
                        force=force,
                        any_car=any_car,
                        restart_services=restart_svc,
                    )
                except Exception as err:
                    for rec in recs:
                        errors_by_id[str(rec["staged_id"])] = str(err)
                    all_results.append({"ok": False, "error": str(err)})
                    continue

                reboot_recommended = reboot_recommended or bool(batch.get("reboot_recommended"))
                reboot_reasons.extend(batch.get("reboot_reasons") or [])
                restarted_services.extend(batch.get("restarted_services") or [])
                batch_apply_failed = not batch.get("ok") and batch.get("stage") == "apply"

                for res in batch.get("results") or []:
                    all_results.append(res)
                    rec = rec_by_name.get(str(res.get("filename") or ""))
                    if rec is None:
                        continue
                    sid = str(rec["staged_id"])
                    if res.get("ok") and not batch_apply_failed and sid not in errors_by_id:
                        succeeded_ids.add(sid)
                    else:
                        succeeded_ids.discard(sid)
                        errors_by_id[sid] = str(res.get("error") or batch.get("error") or "Install failed")

            def _finalize_sync() -> list[dict[str, Any]]:
                saved_raw = self._load_json(self._staged_meta_file, [])
                kept: list[dict[str, Any]] = []
                if isinstance(saved_raw, list):
                    for rec in saved_raw:
                        if not isinstance(rec, dict):
                            continue
                        sid = str(rec.get("staged_id") or "")
                        if sid in succeeded_ids:
                            fname = str(rec.get("stored_filename") or "")
                            if fname:
                                try:
                                    (self.staging_dir / fname).unlink(missing_ok=True)
                                except OSError:
                                    pass
                            continue
                        if sid in errors_by_id:
                            rec["last_error"] = errors_by_id[sid][:300]
                        kept.append(rec)
                if self.staging_dir.is_dir():
                    self._write_atomic_sync(self._staged_meta_file, json.dumps(kept, indent=2))
                return self.list_staged_packages_sync()

            if self.hass is not None:
                self.staged_packages = await self.hass.async_add_executor_job(_finalize_sync)
            else:
                self.staged_packages = _finalize_sync()

            ok = len(errors_by_id) == 0
            detail = f"{len(succeeded_ids)} installed, {len(errors_by_id)} failed"
            if reboot_recommended:
                detail += " • reboot recommended"
            await self.async_log_activity(
                "adb",
                source,
                "staged_install",
                f"Installed staged package(s) ({len(succeeded_ids)}/{len(selected)})",
                status="ok" if ok else "error",
                detail=detail,
            )
            return {
                "ok": ok,
                "error": "" if ok else "; ".join(errors_by_id.values())[:300],
                "installed_count": len(succeeded_ids),
                "failed_count": len(errors_by_id),
                "results": all_results,
                "restarted_services": list(dict.fromkeys(restarted_services)),
                "reboot_recommended": reboot_recommended,
                "reboot_reasons": list(dict.fromkeys(reboot_reasons)),
                "staged_packages": self.staged_packages,
            }

    def _maybe_schedule_auto_staged_install(self, payload: dict[str, Any]) -> None:
        if not self.auto_install_staged or self._adb_lock.locked():
            return
        if not self.staged_packages or not self.car_ip:
            return
        net = payload.get("network") if isinstance(payload.get("network"), dict) else {}
        veh = payload.get("vehicle") if isinstance(payload.get("vehicle"), dict) else {}
        if not net.get("adb_active"):
            return
        if str(veh.get("power_mode") or "").lower() == "driving":
            return
        pending = [r for r in self.staged_packages if r.get("valid") and not r.get("last_error")]
        if not pending:
            return
        now = time.time()
        if now - self._last_auto_stage_attempt < 300.0:
            return
        self._last_auto_stage_attempt = now
        if self.hass is not None and hasattr(self.hass, "async_create_task"):
            self.hass.async_create_task(self._async_auto_drain_staged([str(r["staged_id"]) for r in pending]))

    async def _async_auto_drain_staged(self, staged_ids: list[str]) -> None:
        try:
            await self.async_install_staged_packages(staged_ids=staged_ids, source="AutoWake")
        except Exception as err:
            _LOGGER.warning("Gen5W auto-install of staged packages failed: %s", err)

    def _prune_expired_commands(self) -> None:
        cutoff = int(time.time()) - COMMAND_QUEUE_TTL_SEC
        self.queued_commands = [
            c for c in self.queued_commands if int(c.get("queued_at") or 0) >= cutoff
        ]

    def _load_json(self, path: Path, fallback: Any) -> Any:
        if not path.is_file():
            return fallback
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return fallback

    async def _save_json_async(self, path: Path, data: Any) -> None:
        text = json.dumps(data, indent=2)
        if self.hass is not None:
            await self.hass.async_add_executor_job(self._write_atomic_sync, path, text)
        else:
            self._write_atomic_sync(path, text)

    @staticmethod
    def _write_atomic_sync(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
