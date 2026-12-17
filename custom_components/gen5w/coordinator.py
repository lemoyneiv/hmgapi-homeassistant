"""Per-vehicle live state, WebSocket session, and queued command coordinator for Gen5W."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path
import time
import uuid
from typing import Any, Callable

from .const import (
    COMMAND_QUEUE_TTL_SEC,
    CONF_ADB_PORT,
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
    CONF_PRICE_ENTITY,
    CONF_QUICK_ACTIONS,
    CONF_SCOPED_TOKEN,
    CONF_SECONDARY_EVSE_ENERGY_ENTITY,
    CONF_UNLOCK_PIN,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_NAME,
    DEFAULT_ADB_PORT,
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
)
from .analytics import compute_rollup_metrics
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

        self.state: dict[str, Any] = {}
        self.queued_commands: list[dict[str, Any]] = []
        self.action_log: list[dict[str, Any]] = []
        self.online: bool = False
        self.last_seen_ts: float = 0.0
        self.keep_awake_until_ts: float = 0.0
        self._keep_awake_set_at: float = 0.0
        self.last_command_result: dict[str, Any] = {}
        self.latest_github_release: dict[str, Any] | None = None

        self._active_ws: Any | None = None
        self._listeners: list[Callable[[], None]] = []

        if not defer_io:
            self._load_from_disk_sync()

    def _load_from_disk_sync(self) -> None:
        self.store.load_from_disk_sync()
        loaded_state = self._load_json(self._state_file, {})
        self.state = loaded_state if isinstance(loaded_state, dict) else {}
        loaded_queue = self._load_json(self._queue_file, [])
        self.queued_commands = loaded_queue if isinstance(loaded_queue, list) else []
        loaded_log = self._load_json(self._action_log_file, [])
        self.action_log = loaded_log[-MAX_ACTION_LOG_ENTRIES:] if isinstance(loaded_log, list) else []
        self.last_seen_ts = float(self.state.get("last_seen_ts") or 0.0)
        saved_until = float(self.state.get("_keep_awake_until_ts") or 0.0)
        self.keep_awake_until_ts = saved_until if saved_until > time.time() else 0.0

    async def async_initialize(self) -> None:
        """Load persisted state, command queue, and archive index on an executor thread."""
        if self.hass is not None:
            await self.hass.async_add_executor_job(self._load_from_disk_sync)
        else:
            self._load_from_disk_sync()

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
            await self._save_json_async(self._state_file, self.state)
            self.notify_listeners()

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
        self.hass.bus.async_fire(
            EVENT_TRIP_UPLOADED,
            {"vehicle_id": self.vehicle_id, "vehicle_name": self.vehicle_name, **rec},
        )
        self.notify_listeners()
        return rec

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
