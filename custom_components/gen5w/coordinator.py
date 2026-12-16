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

        self.state: dict[str, Any] = {}
        self.queued_commands: list[dict[str, Any]] = []
        self.online: bool = False
        self.last_seen_ts: float = 0.0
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
        self.last_seen_ts = float(self.state.get("last_seen_ts") or 0.0)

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
        self.notify_listeners()

    def detach_websocket(self, ws: Any) -> None:
        if self._active_ws is ws:
            self._active_ws = None
            self.online = False
            veh = self.state.setdefault("vehicle", {})
            if veh.get("power_mode") != "driving":
                veh["power_mode"] = "asleep"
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
            self.state = payload
            await self._save_json_async(self._state_file, self.state)
            self.notify_listeners()

        elif msg_type == "command_ack":
            cmd_id = str(payload.get("id") or "")
            if cmd_id:
                self.queued_commands = [c for c in self.queued_commands if c.get("id") != cmd_id]
                await self._save_json_async(self._queue_file, self.queued_commands)
            self.last_command_result = payload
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
                return
            await self._invoke_allowlisted_entity(action_id)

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
    ) -> dict[str, Any]:
        """Dispatch command immediately over WebSocket if online, else enqueue for next check-in."""
        cmd_entry = {
            "type": "command",
            "id": uuid.uuid4().hex[:12],
            "command": command,
            "params": params or {},
            "queued_at": int(time.time()),
        }
        if self.online and self._active_ws is not None:
            try:
                await self._active_ws.send_str(json.dumps(cmd_entry))
                return {"dispatched": "live", "id": cmd_entry["id"]}
            except Exception:
                self.online = False

        if not queue_if_asleep:
            raise RuntimeError(f"{self.vehicle_name} is currently asleep / offline")

        self._prune_expired_commands()
        # Deduplicate pending command of the same type so latest intent wins
        self.queued_commands = [c for c in self.queued_commands if c.get("command") != command]
        self.queued_commands.append(cmd_entry)
        if len(self.queued_commands) > MAX_QUEUED_COMMANDS:
            self.queued_commands = self.queued_commands[-MAX_QUEUED_COMMANDS:]
        await self._save_json_async(self._queue_file, self.queued_commands)
        self.notify_listeners()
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
