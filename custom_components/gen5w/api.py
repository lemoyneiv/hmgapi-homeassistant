"""HTTP & WebSocket views for car-to-HA push telemetry and the built-in Gen5W Sidebar Panel."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import posixpath
import time
import urllib.parse
from typing import Any

from aiohttp import WSMsgType, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .adb_manager import (
    AsyncGen5wAdbClient,
    Gen5wAdbError,
    annotate_package_with_installed,
    bootstrap_vehicle_over_adb,
    control_service_over_adb,
    detect_mod_package_format,
    download_url_bytes_sync,
    engine_action_over_adb,
    fetch_github_releases_sync,
    fetch_latest_github_release_sync,
    get_live_mods_and_status_over_adb,
    install_mod_zip_over_adb,
    install_mod_zips_batch_over_adb,
    list_screenshots_over_adb,
    pull_car_report_over_adb,
    pull_diagnostic_logs_over_adb,
    pull_persistent_log_over_adb,
    pull_screenshot_over_adb,
    reboot_headunit_over_adb,
    toggle_mod_over_adb,
    version_is_newer,
)
from .analytics import async_build_analytics_payload
from .battery_12v import slice_bvm02_window
from .deep_analytics import async_build_deep_analytics_payload, load_stitched_trip_telemetry_sync
from .const import DOMAIN, MAX_MOD_UPLOAD_BYTES, MOD_ID
from .coordinator import Gen5wVehicleCoordinator
from .github_upload import (
    Gen5wGithubUploadError,
    select_archives_for_upload,
    upload_diagnostic_bundle_to_github_sync,
)
from .scrub import build_scrubbed_diagnostic_bundle

_LOGGER = logging.getLogger(__name__)


def _resolve_car_coordinator(hass: HomeAssistant, request: web.Request) -> Gen5wVehicleCoordinator | None:
    """Authenticate a car request strictly against its per-vehicle scoped bearer token."""
    auth_hdr = request.headers.get("Authorization", "")
    if not auth_hdr.startswith("Bearer "):
        return None
    token = auth_hdr[7:].strip()
    hint_vid = request.headers.get("X-Gen5W-Vehicle", "").strip()
    coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})

    if hint_vid:
        for coord in coordinators.values():
            if coord.vehicle_id == hint_vid and coord.verify_token(token):
                return coord
    for coord in coordinators.values():
        if coord.verify_token(token):
            return coord
    return None


def _get_coordinator_by_vid(hass: HomeAssistant, vehicle_id: str) -> Gen5wVehicleCoordinator | None:
    coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
    for coord in coordinators.values():
        if coord.vehicle_id == vehicle_id:
            return coord
    return None


class Gen5wCarWebSocketView(HomeAssistantView):
    """Scoped-token WebSocket endpoint (/api/gen5w/ws) for real-time car state & command push."""

    url = "/api/gen5w/ws"
    name = "api:gen5w:ws"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        coord = _resolve_car_coordinator(hass, request)
        if coord is None:
            return web.json_response({"ok": False, "error": "invalid_scoped_token"}, status=401)

        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=2 * 1024 * 1024)
        await ws.prepare(request)
        await coord.attach_websocket(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                        if isinstance(payload, dict):
                            await coord.handle_ws_message(payload)
                    except ValueError:
                        pass
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            coord.detach_websocket(ws)
        return ws


class Gen5wCarUploadView(HomeAssistantView):
    """Scoped-token HTTP POST endpoint (/api/gen5w/upload) for binary .tar.gz telemetry archives."""

    url = "/api/gen5w/upload"
    name = "api:gen5w:upload"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _resolve_car_coordinator(hass, request)
        if coord is None:
            return web.json_response({"ok": False, "error": "invalid_scoped_token"}, status=401)

        body = await request.read()
        if not body or len(body) > 16 * 1024 * 1024:
            return web.json_response({"ok": False, "error": "invalid_archive_size"}, status=400)

        filename = request.headers.get("X-Gen5W-Filename", f"gen5w-{int(time.time())}.tar.gz")
        kind = request.headers.get("X-Gen5W-Kind", "telemetry")
        try:
            record = await coord.handle_uploaded_archive(filename, kind, body)
            return web.json_response({"ok": True, "record": record})
        except Exception as err:
            _LOGGER.warning("Gen5W archive upload parse error (%s): %s", filename, err)
            return web.json_response({"ok": False, "error": str(err)}, status=400)


class Gen5wCarEventView(HomeAssistantView):
    """Scoped-token HTTP fallback (/api/gen5w/event) for CONNECT button & quick-action presses."""

    url = "/api/gen5w/event"
    name = "api:gen5w:event"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _resolve_car_coordinator(hass, request)
        if coord is None:
            return web.json_response({"ok": False, "error": "invalid_scoped_token"}, status=401)
        try:
            payload = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        await coord.handle_car_button_event(payload)
        return web.json_response({"ok": True})


class Gen5wCarBvm02HistoryView(HomeAssistantView):
    """Scoped-token HTTP POST endpoint (/api/gen5w/bvm02/history) for 24/7 BVM02 voltage history."""

    url = "/api/gen5w/bvm02/history"
    name = "api:gen5w:bvm02_history"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _resolve_car_coordinator(hass, request)
        if coord is None:
            return web.json_response({"ok": False, "error": "invalid_scoped_token"}, status=401)
        body = await request.read()
        if not body or len(body) > 2 * 1024 * 1024:
            return web.json_response({"ok": False, "error": "invalid_payload_size"}, status=400)
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "expected_json_object"}, status=400)
        try:
            res = await coord.handle_bvm02_history(payload)
            return web.json_response({"ok": True, **res})
        except Exception as err:
            _LOGGER.warning("Gen5W BVM02 history ingest error: %s", err)
            return web.json_response({"ok": False, "error": str(err)}, status=400)


class Gen5wAdminVehiclesView(HomeAssistantView):
    """HA-authenticated endpoint returning all configured Gen5W vehicles & live state for the sidebar panel."""

    url = "/api/gen5w/admin/vehicles"
    name = "api:gen5w:admin_vehicles"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        user = request.get("hass_user")
        is_admin = bool(user.is_admin) if user is not None else True
        coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
        vehicles: list[dict[str, Any]] = []
        now = time.time()
        for coord in coordinators.values():
            keep_until = coord.keep_awake_until_ts if coord.keep_awake_until_ts > now else 0.0
            staged = await coord.async_refresh_staged_packages() if is_admin else []
            vehicles.append(
                {
                    "vehicle_id": coord.vehicle_id,
                    "vehicle_name": coord.vehicle_name,
                    "is_admin": is_admin,
                    "online": coord.online,
                    "last_seen_ts": coord.last_seen_ts,
                    "keep_awake_until_ts": keep_until,
                    "car_ip": coord.car_ip,
                    "adb_port": coord.adb_port,
                    "dev_adb_enabled": coord.dev_adb_enabled,
                    "include_prereleases": coord.include_prereleases,
                    "auto_install_staged": coord.auto_install_staged,
                    "staging_dir": str(coord.staging_dir) if is_admin else "",
                    "staged_packages": staged,
                    "github_upload": {
                        "configured": coord.github_logs_configured,
                        "repo": coord.github_logs_repo,
                        "branch": coord.github_logs_branch,
                        "prefix": coord.github_logs_prefix,
                        "scrub_default": coord.github_logs_scrub,
                    },
                    "state": coord.state,
                    "queued_commands": coord.queued_commands,
                    "action_log": list(reversed(coord.action_log[-80:])),
                    "last_command_result": coord.last_command_result,
                    "sessions": coord.store.list_sessions(limit=40),
                }
            )
        return web.json_response({"ok": True, "is_admin": is_admin, "vehicles": vehicles})


class Gen5wAdminSessionDetailView(HomeAssistantView):
    """HA-authenticated endpoint returning 1 Hz curves, GPS track, logcat, & crashes for one session."""

    url = "/api/gen5w/admin/session/{vehicle_id}/{session_id}"
    name = "api:gen5w:admin_session"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str, session_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        detail = await hass.async_add_executor_job(coord.store.get_session_detail, session_id)
        if detail is None:
            return web.json_response({"ok": False, "error": "session_not_found"}, status=404)
        return web.json_response({"ok": True, "detail": detail})


class Gen5wAdminCommandView(HomeAssistantView):
    """HA-authenticated endpoint allowing the sidebar panel to send or queue vehicle commands."""

    url = "/api/gen5w/admin/command/{vehicle_id}"
    name = "api:gen5w:admin_command"
    requires_auth = True

    async def post(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        body = await request.json()
        cmd = str(body.get("command") or "").strip()
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        if cmd == "unlock" and coord.unlock_pin:
            if str(body.get("pin") or "") != coord.unlock_pin:
                return web.json_response({"ok": False, "error": "Invalid unlock PIN"}, status=403)
        res = await coord.async_send_or_queue_command(cmd, params=params, source="Sidebar")
        return web.json_response({"ok": True, **res})


class Gen5wAdminQueueCancelView(HomeAssistantView):
    """HA-authenticated endpoint to cancel a pending wake-queued command."""

    url = "/api/gen5w/admin/queue/{vehicle_id}/{command_id}"
    name = "api:gen5w:admin_queue_cancel"
    requires_auth = True

    async def delete(self, request: web.Request, vehicle_id: str, command_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        cancelled = await coord.async_cancel_queued_command(command_id)
        if not cancelled:
            return web.json_response({"ok": False, "error": "queued_command_not_found"}, status=404)
        return web.json_response({"ok": True, "cancelled_id": command_id})


class Gen5wAdminActionLogClearView(HomeAssistantView):
    """HA-authenticated endpoint to clear a vehicle's persisted Activity Log."""

    url = "/api/gen5w/admin/action_log/{vehicle_id}"
    name = "api:gen5w:admin_action_log_clear"
    requires_auth = True

    async def delete(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        await coord.async_clear_action_log()
        return web.json_response({"ok": True})


class Gen5wAdminSessionDownloadView(HomeAssistantView):
    """HA-authenticated endpoint downloading the raw .tar.gz archive for a single session."""

    url = "/api/gen5w/admin/session_download/{vehicle_id}/{session_id}"
    name = "api:gen5w:admin_session_download"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str, session_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        found = await hass.async_add_executor_job(coord.store.get_session_archive_path, session_id)
        if found is None:
            return web.json_response({"ok": False, "error": "session_not_found"}, status=404)
        path, fname = found
        raw = await hass.async_add_executor_job(path.read_bytes)
        return web.Response(
            body=raw,
            content_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )


class Gen5wAdminScrubbedExportView(HomeAssistantView):
    """HA-authenticated endpoint generating a PII/GPS-scrubbed .tar.gz bundle for external sharing."""

    url = "/api/gen5w/admin/export_scrubbed/{vehicle_id}"
    name = "api:gen5w:admin_export_scrubbed"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        def _build_sync() -> bytes:
            paths = coord.store.list_archive_paths_sync()
            return build_scrubbed_diagnostic_bundle(paths, coord.state, 10)

        bundle = await hass.async_add_executor_job(_build_sync)
        fname = f"gen5w-scrubbed-{vehicle_id}-{int(time.time())}.tar.gz"
        return web.Response(
            body=bundle,
            content_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _check_admin_request(request: web.Request) -> web.Response | None:
    user = request.get("hass_user")
    if user is not None and not user.is_admin:
        return web.json_response({"ok": False, "error": "Admin privileges required for Wireless ADB"}, status=403)
    return None


async def _read_part_capped(part: Any, remaining: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await part.read_chunk(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > remaining:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_MOD_UPLOAD_BYTES, actual_size=MAX_MOD_UPLOAD_BYTES + 1)
    return bytes(buf)


async def _read_body_stream_capped(request: web.Request, max_bytes: int = MAX_MOD_UPLOAD_BYTES) -> bytes:
    buf = bytearray()
    async for chunk in request.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=len(buf))
    return bytes(buf)


async def _refresh_live_mods_best_effort(coord: Gen5wVehicleCoordinator, host: str, port: int) -> None:
    try:
        status = await get_live_mods_and_status_over_adb(host, port)
        if status.get("installed_mods"):
            await coord.async_update_installed_mods_cache(status["installed_mods"])
    except Exception:
        pass


async def _log_batch_install(coord: Gen5wVehicleCoordinator, res: dict[str, Any], source: str = "ADB") -> None:
    items = res.get("results") or []
    labels = [
        " ".join(p for p in (r.get("package_id") or r.get("filename"), r.get("package_version")) if p)
        for r in items
    ]
    if len(labels) == 1:
        summary = f"{'Installed' if res.get('ok') else 'Failed installing'} {labels[0]}"
    elif labels:
        skipped = sum(1 for r in items if r.get("skipped"))
        installed = sum(1 for r in items if r.get("ok") and not r.get("skipped"))
        if res.get("ok") and skipped > 0 and installed == 0:
            summary = f"Already up to date ({skipped} skipped)"
        elif res.get("ok") and skipped > 0:
            summary = f"Installed {installed}, skipped {skipped} unchanged"
        else:
            summary = f"{'Installed' if res.get('ok') else 'Batch install failed'} {len(labels)} package(s): {', '.join(labels[:3])}"
    else:
        summary = "Mod install failed"
    parts: list[str] = []
    if len(items) == 1 and items[0].get("package_format"):
        parts.append(str(items[0]["package_format"]))
    if res.get("restarted_services"):
        parts.append(f"restarted {', '.join(res['restarted_services'][:3])}")
    if res.get("reboot_recommended"):
        parts.append("reboot recommended")
    if res.get("warnings"):
        parts.append(f"{len(res['warnings'])} warning(s)")
    if not res.get("ok") and res.get("error"):
        parts.append(str(res["error"])[:140])
    await coord.async_log_activity(
        "adb",
        source,
        "install_zip",
        summary,
        status="ok" if res.get("ok") else "error",
        detail=" • ".join(parts),
    )


class Gen5wAdminAdbView(HomeAssistantView):
    """HA-authenticated Wireless ADB (:5555) toolkit endpoint (bootstrap, mod manager, logs, staging, shell)."""

    url = "/api/gen5w/admin/adb/{vehicle_id}"
    name = "api:gen5w:admin_adb"
    requires_auth = True

    async def post(self, request: web.Request, vehicle_id: str) -> web.Response:
        denied = _check_admin_request(request)
        if denied is not None:
            return denied

        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "Invalid JSON request body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Expected JSON object"}, status=400)

        action = str(body.get("action") or "").strip()
        host = str(body.get("car_ip") or coord.car_ip).strip()
        port = int(body.get("adb_port") or coord.adb_port)

        # Actions that do not require an ADB connection / car IP.
        if action == "github_releases":
            repo = str(body.get("repo") or "").strip()
            include_pre = _parse_bool(body.get("include_prereleases"), coord.include_prereleases)
            try:
                releases = await hass.async_add_executor_job(
                    lambda: fetch_github_releases_sync(
                        repo=repo or "lemoyneiv/hmgapi-homeassistant",
                        include_prereleases=include_pre,
                        limit=12,
                        token=coord.github_logs_token,
                    )
                )
                return web.json_response({"ok": True, "repo": repo or "lemoyneiv/hmgapi-homeassistant", "releases": releases})
            except Exception as err:
                return web.json_response({"ok": False, "error": f"Failed fetching releases: {err}"}, status=400)

        if action == "staged_list":
            items = await coord.async_refresh_staged_packages()
            return web.json_response({"ok": True, "staged_packages": items, "staging_dir": str(coord.staging_dir)})

        if action == "staged_remove":
            staged_id = str(body.get("staged_id") or "").strip()
            if not staged_id:
                return web.json_response({"ok": False, "error": "Missing staged_id"}, status=400)
            removed = await coord.async_remove_staged_package(staged_id)
            if not removed:
                return web.json_response({"ok": False, "error": "Staged package not found"}, status=404)
            return web.json_response({"ok": True, "staged_packages": coord.staged_packages})

        if action == "install_url" and _parse_bool(body.get("stage"), False):
            url = str(body.get("url") or "").strip()
            if not url:
                return web.json_response({"ok": False, "error": "Missing download URL"}, status=400)
            try:
                raw = await hass.async_add_executor_job(download_url_bytes_sync, url)
                fname = str(body.get("filename") or posixpath.basename(urllib.parse.urlparse(url).path) or "mod.zip")
                rec = await coord.async_stage_package(
                    fname,
                    raw,
                    force=_parse_bool(body.get("force"), False),
                    any_car=_parse_bool(body.get("any_car"), False),
                    restart_services=_parse_bool(body.get("restart_services"), True),
                    source="Sidebar",
                )
                return web.json_response({"ok": True, "staged": True, "package": rec, "staged_packages": coord.staged_packages})
            except Exception as err:
                return web.json_response({"ok": False, "error": str(err)}, status=400)

        if not host:
            return web.json_response({"ok": False, "error": "No Car Home Wi-Fi IP known yet"}, status=400)

        try:
            if action == "bootstrap":
                zip_bytes: bytes | None = None
                include_pre = _parse_bool(body.get("include_prereleases"), coord.include_prereleases)
                allow_downgrade = _parse_bool(body.get("allow_downgrade"), False)
                installed_ver = str(coord.state.get("mod_version") or "").strip()
                if not installed_ver:
                    mods_map = (coord.state.get("installed_mods") or {}).get("mods") or {}
                    if isinstance(mods_map, dict) and isinstance(mods_map.get(MOD_ID), dict):
                        installed_ver = str(mods_map[MOD_ID].get("version") or "").strip()

                if body.get("zip_b64"):
                    try:
                        zip_bytes = base64.b64decode(body["zip_b64"])
                    except (ValueError, binascii.Error) as err:
                        return web.json_response({"ok": False, "error": f"Invalid base64 payload: {err}"}, status=400)
                elif _parse_bool(body.get("fetch_github_latest"), True):
                    rel = await hass.async_add_executor_job(
                        lambda: fetch_latest_github_release_sync(
                            include_prereleases=include_pre,
                            token=coord.github_logs_token,
                        )
                    )
                    if rel and rel.get("asset_url"):
                        target_ver = str(rel.get("version") or "").strip()
                        if installed_ver and target_ver and not allow_downgrade and not version_is_newer(target_ver, installed_ver):
                            return web.json_response(
                                {
                                    "ok": False,
                                    "downgrade_blocked": True,
                                    "installed_version": installed_ver,
                                    "target_version": target_ver,
                                    "prerelease": bool(rel.get("prerelease")),
                                    "error": (
                                        f"Latest matching GitHub release is v{target_ver}"
                                        f"{' (pre-release)' if rel.get('prerelease') else ''}, "
                                        f"which is not newer than installed v{installed_ver}. "
                                        "Confirm again to force overwrite or re-pair."
                                    ),
                                },
                                status=409,
                            )
                        zip_bytes = await hass.async_add_executor_job(download_url_bytes_sync, rel["asset_url"])
                async with coord._adb_lock:
                    res = await bootstrap_vehicle_over_adb(
                        host,
                        port,
                        coord.build_car_config_payload(),
                        mod_zip_bytes=zip_bytes,
                        disable_openlink=_parse_bool(body.get("disable_openlink"), True),
                    )
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "bootstrap",
                    f"Wireless ADB Bootstrap ({host}:{port})",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("error") or f"{len(res.get('steps') or [])} steps completed")[:200],
                )
                return web.json_response(res)

            if action == "install_zip":
                zip_b64 = str(body.get("zip_b64") or "")
                filename = str(body.get("filename") or "mod-update.zip")
                if not zip_b64:
                    return web.json_response({"ok": False, "error": "Missing zip_b64 payload"}, status=400)
                try:
                    raw_bytes = base64.b64decode(zip_b64)
                except (ValueError, binascii.Error) as err:
                    return web.json_response({"ok": False, "error": f"Invalid base64 payload: {err}"}, status=400)
                await coord.async_request_short_keep_awake(10)
                async with coord._adb_lock:
                    res = await install_mod_zip_over_adb(
                        host,
                        port,
                        filename,
                        raw_bytes,
                        force=_parse_bool(body.get("force"), False),
                        any_car=_parse_bool(body.get("any_car"), False),
                        restart_services=_parse_bool(body.get("restart_services"), True),
                    )
                await _log_batch_install(coord, res if isinstance(res.get("results"), list) else {**res, "results": [res]}, source="ADB")
                if res.get("ok"):
                    await _refresh_live_mods_best_effort(coord, host, port)
                return web.json_response(res, status=400 if res.get("stage") == "inspect" else 200)

            if action == "install_url":
                url = str(body.get("url") or "").strip()
                if not url:
                    return web.json_response({"ok": False, "error": "Missing download URL"}, status=400)
                try:
                    raw_bytes = await hass.async_add_executor_job(download_url_bytes_sync, url)
                except Exception as err:
                    return web.json_response({"ok": False, "error": f"Download failed: {err}"}, status=400)
                filename = str(body.get("filename") or posixpath.basename(urllib.parse.urlparse(url).path) or "mod.zip")
                await coord.async_request_short_keep_awake(10)
                async with coord._adb_lock:
                    res = await install_mod_zip_over_adb(
                        host,
                        port,
                        filename,
                        raw_bytes,
                        force=_parse_bool(body.get("force"), False),
                        any_car=_parse_bool(body.get("any_car"), False),
                        restart_services=_parse_bool(body.get("restart_services"), True),
                    )
                await _log_batch_install(coord, res if isinstance(res.get("results"), list) else {**res, "results": [res]}, source="ADB")
                if res.get("ok"):
                    await _refresh_live_mods_best_effort(coord, host, port)
                return web.json_response(res, status=400 if res.get("stage") == "inspect" else 200)

            if action == "staged_install":
                staged_ids = body.get("staged_ids")
                if staged_ids is not None and not isinstance(staged_ids, list):
                    return web.json_response({"ok": False, "error": "staged_ids must be a list"}, status=400)
                res = await coord.async_install_staged_packages(
                    host=host,
                    port=port,
                    staged_ids=[str(s) for s in staged_ids] if staged_ids else None,
                    source="Sidebar",
                )
                if res.get("installed_count"):
                    await _refresh_live_mods_best_effort(coord, host, port)
                return web.json_response(res)

            if action == "mods_status":
                res = await get_live_mods_and_status_over_adb(host, port)
                if res.get("installed_mods"):
                    await coord.async_update_installed_mods_cache(res["installed_mods"])
                return web.json_response(res)

            if action == "mod_toggle":
                mod_id = str(body.get("mod_id") or "").strip()
                enable = _parse_bool(body.get("enable"), True)
                apply_now = _parse_bool(body.get("apply"), True)
                async with coord._adb_lock:
                    res = await toggle_mod_over_adb(host, port, mod_id, enable, apply=apply_now)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "mod_toggle",
                    f"{'Enabled' if enable else 'Disabled'} {mod_id}",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("error") or ("applied" if apply_now else "not applied"))[:200],
                )
                if res.get("ok"):
                    await _refresh_live_mods_best_effort(coord, host, port)
                return web.json_response(res)

            if action == "service_ctl":
                mod_id = str(body.get("mod_id") or "").strip()
                service = str(body.get("service") or "").strip()
                svc_action = str(body.get("service_action") or "restart").strip().lower()
                async with coord._adb_lock:
                    res = await control_service_over_adb(host, port, mod_id, service, svc_action)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "service_ctl",
                    f"Service {svc_action}: {mod_id}/{service}",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("error") or "")[:200],
                )
                return web.json_response(res)

            if action == "engine_action":
                subcmd = str(body.get("subcmd") or "status").strip().lower()
                async with coord._adb_lock:
                    res = await engine_action_over_adb(host, port, subcmd)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    f"engine_{subcmd}",
                    f"HMG-API engine {subcmd}",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("error") or "")[:200],
                )
                if res.get("ok") and subcmd in ("apply", "recover", "safe_on", "safe_off"):
                    await _refresh_live_mods_best_effort(coord, host, port)
                return web.json_response(res)

            if action == "reboot":
                gear_unknown_ok = _parse_bool(body.get("gear_unknown_ok"), False)
                async with coord._adb_lock:
                    res = await reboot_headunit_over_adb(host, port, gear_unknown_ok=gear_unknown_ok)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "reboot",
                    "Reboot Head Unit over ADB",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("error") or res.get("output") or "")[:200],
                )
                return web.json_response(res)

            if action == "car_report":
                res = await pull_car_report_over_adb(host, port)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "car_report",
                    "Pulled HMG-API Car Report",
                    status="ok" if res.get("ok") else "error",
                    detail=str(res.get("filename") or ""),
                )
                return web.json_response(res)

            if action in ("logcat", "pull_log"):
                source = str(body.get("source") or "logcat").strip().lower()
                lines = int(body.get("lines") or 500)
                mod_id = str(body.get("mod_id") or "").strip()
                service = str(body.get("service") or "").strip()
                res = await pull_persistent_log_over_adb(host, port, source, lines, mod_id=mod_id, service=service)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "pull_log",
                    f"Pulled {res['label']} over ADB",
                    status="ok",
                    detail=f"{res['line_count']} lines from {host}:{port}",
                )
                return web.json_response({**res, "logcat": res["text"]})

            if action == "screenshots_list":
                shots = await list_screenshots_over_adb(host, port)
                return web.json_response({"ok": True, "screenshots": shots})

            if action == "shell":
                if not coord.dev_adb_enabled:
                    return web.json_response(
                        {"ok": False, "error": "Developer ADB shell is disabled in Gen5W integration options"},
                        status=403,
                    )
                cmd = str(body.get("command") or "").strip()
                if not cmd:
                    return web.json_response({"ok": False, "error": "Empty command"}, status=400)
                async with AsyncGen5wAdbClient(host, port, timeout=30.0) as adb:
                    rc, out = await adb.shell_checked(cmd, timeout=30.0)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "shell",
                    f"ADB shell: {cmd[:60]}",
                    status="ok" if rc == 0 else "error",
                    detail=f"exit {rc}",
                )
                return web.json_response(
                    {
                        "ok": rc == 0,
                        "exit_code": rc,
                        "output": out,
                        "error": "" if rc == 0 else f"Command exited with status {rc}",
                    }
                )

            return web.json_response({"ok": False, "error": f"Unknown ADB action: {action}"}, status=400)
        except Gen5wAdbError as err:
            err_msg = str(err) or type(err).__name__
            await coord.async_log_activity(
                "adb",
                "ADB",
                action or "adb",
                f"Wireless ADB {action} failed",
                status="error",
                detail=err_msg[:200],
            )
            return web.json_response({"ok": False, "error": err_msg}, status=502)
        except Exception as err:
            err_msg = str(err) or type(err).__name__
            _LOGGER.exception("Gen5W Wireless ADB action '%s' failed", action)
            await coord.async_log_activity(
                "adb",
                "ADB",
                action or "adb",
                f"Wireless ADB {action} failed",
                status="error",
                detail=err_msg[:200],
            )
            return web.json_response({"ok": False, "error": err_msg}, status=500)


class Gen5wAdminAdbUploadView(HomeAssistantView):
    """Streaming binary upload endpoint (multipart/form-data or application/octet-stream) for mod zips.

    Streams directly from aiohttp's StreamReader to bypass HA's default 16 MiB client_max_size
    (enforcing MAX_MOD_UPLOAD_BYTES = 128 MiB instead) and eliminates base64 overhead.
    """

    url = "/api/gen5w/admin/adb_upload/{vehicle_id}"
    name = "api:gen5w:admin_adb_upload"
    requires_auth = True

    async def post(self, request: web.Request, vehicle_id: str) -> web.Response:
        denied = _check_admin_request(request)
        if denied is not None:
            return denied

        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        fields: dict[str, str] = {k: str(v) for k, v in request.query.items()}
        files: list[tuple[str, bytes]] = []
        total_bytes = 0
        ctype = (request.content_type or "").lower()

        try:
            if ctype.startswith("multipart/"):
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if part.filename:
                        data = await _read_part_capped(part, MAX_MOD_UPLOAD_BYTES - total_bytes)
                        total_bytes += len(data)
                        files.append((str(part.filename), data))
                    elif part.name:
                        val_bytes = await _read_part_capped(part, 64 * 1024)
                        fields[str(part.name)] = val_bytes.decode("utf-8", errors="replace").strip()
            else:
                data = await _read_body_stream_capped(request, MAX_MOD_UPLOAD_BYTES)
                fname = request.headers.get("X-Gen5W-Filename") or fields.get("filename") or "mod-update.zip"
                if data:
                    files.append((fname, data))
        except web.HTTPRequestEntityTooLarge:
            return web.json_response(
                {
                    "ok": False,
                    "error": f"Upload exceeds maximum allowed size ({MAX_MOD_UPLOAD_BYTES // (1024 * 1024)} MiB)",
                },
                status=413,
            )
        except Exception as err:
            return web.json_response({"ok": False, "error": f"Upload read failed: {err}"}, status=400)

        if not files:
            return web.json_response({"ok": False, "error": "No .zip file uploaded"}, status=400)

        mode = str(fields.get("mode") or "install").strip().lower()
        force = _parse_bool(fields.get("force"), False)
        any_car = _parse_bool(fields.get("any_car"), False)
        restart_services = _parse_bool(fields.get("restart_services"), True)

        if mode == "inspect":
            def _inspect_all() -> list[dict[str, Any]]:
                inst = coord.state.get("installed_mods")
                return [annotate_package_with_installed(detect_mod_package_format(fn, raw), inst) for fn, raw in files]

            packages = await hass.async_add_executor_job(_inspect_all)
            return web.json_response({"ok": True, "packages": packages})

        if mode == "stage":
            staged_out: list[dict[str, Any]] = []
            errors: list[str] = []
            for fn, raw in files:
                try:
                    rec = await coord.async_stage_package(
                        fn,
                        raw,
                        force=force,
                        any_car=any_car,
                        restart_services=restart_services,
                        source="Sidebar",
                    )
                    staged_out.append(rec)
                except Exception as err:
                    errors.append(f"{fn}: {err}")
            return web.json_response(
                {
                    "ok": len(errors) == 0,
                    "staged": staged_out,
                    "error": "; ".join(errors),
                    "staged_packages": coord.staged_packages,
                },
                status=400 if errors and not staged_out else 200,
            )

        if mode != "install":
            return web.json_response({"ok": False, "error": f"Unsupported upload mode: {mode}"}, status=400)

        host = str(fields.get("car_ip") or coord.car_ip).strip()
        port = int(fields.get("adb_port") or coord.adb_port)
        if not host:
            return web.json_response({"ok": False, "error": "No Car Home Wi-Fi IP known yet"}, status=400)

        try:
            await coord.async_request_short_keep_awake(10)
            async with coord._adb_lock:
                res = await install_mod_zips_batch_over_adb(
                    host,
                    port,
                    files,
                    force=force,
                    any_car=any_car,
                    restart_services=restart_services,
                )
            await _log_batch_install(coord, res, source="ADB")
            if res.get("ok"):
                await _refresh_live_mods_best_effort(coord, host, port)
            return web.json_response(res, status=400 if res.get("stage") == "inspect" else 200)
        except Gen5wAdbError as err:
            await coord.async_log_activity(
                "adb",
                "ADB",
                "install_zip",
                "Wireless ADB install failed",
                status="error",
                detail=str(err)[:200],
            )
            return web.json_response({"ok": False, "error": str(err)}, status=502)
        except Exception as err:
            _LOGGER.exception("Gen5W binary ADB upload/install failed")
            detail = str(err) or type(err).__name__
            await coord.async_log_activity(
                "adb",
                "ADB",
                "install_zip",
                "Wireless ADB install failed",
                status="error",
                detail=detail[:200],
            )
            return web.json_response({"ok": False, "error": detail}, status=500)


class Gen5wAdminAdbScreenshotView(HomeAssistantView):
    """HA-authenticated endpoint serving a single allowlisted screenshot PNG from the head unit over ADB."""

    url = "/api/gen5w/admin/adb_screenshot/{vehicle_id}"
    name = "api:gen5w:admin_adb_screenshot"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str) -> web.Response:
        denied = _check_admin_request(request)
        if denied is not None:
            return denied

        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        remote_path = str(request.query.get("path") or "").strip()
        host = str(request.query.get("car_ip") or coord.car_ip).strip()
        port = int(request.query.get("adb_port") or coord.adb_port)
        if not remote_path:
            return web.json_response({"ok": False, "error": "Missing path query parameter"}, status=400)
        if not host:
            return web.json_response({"ok": False, "error": "No Car Home Wi-Fi IP known yet"}, status=400)

        try:
            png = await pull_screenshot_over_adb(host, port, remote_path)
        except Gen5wAdbError as err:
            status = 400 if "allowlisted" in str(err).lower() else 502
            return web.json_response({"ok": False, "error": str(err)}, status=status)

        fname = posixpath.basename(remote_path).replace('"', "")
        return web.Response(
            body=png,
            content_type="image/png",
            headers={"Content-Disposition": f'inline; filename="{fname}"', "Cache-Control": "no-store"},
        )


class Gen5wAdminAnalyticsView(HomeAssistantView):
    """HA-authenticated endpoint returning stitched trips, charge efficiency, cost, and health analytics."""

    url = "/api/gen5w/admin/analytics/{vehicle_id}"
    name = "api:gen5w:admin_analytics"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        range_key = str(request.query.get("range") or "30d").strip().lower()
        include_short = str(request.query.get("include_short") or "0").strip().lower() in ("1", "true", "yes")
        payload = await async_build_analytics_payload(
            hass,
            coord,
            range_key=range_key,
            include_short=include_short,
        )
        return web.json_response(payload)


class Gen5wAdminBvm02SeriesView(HomeAssistantView):
    """HA-authenticated endpoint returning a high-resolution windowed BVM02 voltage slice for interactive zoom."""

    url = "/api/gen5w/admin/analytics/{vehicle_id}/bvm02"
    name = "api:gen5w:admin_analytics_bvm02"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        def _parse_int_q(name: str) -> int | None:
            raw = request.query.get(name)
            if raw in (None, ""):
                return None
            try:
                return int(float(raw))
            except (TypeError, ValueError):
                return None

        start_ms = _parse_int_q("start_ms")
        end_ms = _parse_int_q("end_ms")
        max_points = _parse_int_q("max_points") or 900

        def _slice_sync() -> dict[str, Any]:
            records = coord.store.list_sessions(limit=500)
            samples = coord.store.get_bvm02_samples() if hasattr(coord.store, "get_bvm02_samples") else []
            meta = coord.store.get_bvm02_meta() if hasattr(coord.store, "get_bvm02_meta") else {}
            return slice_bvm02_window(
                records,
                samples,
                meta,
                coord.state,
                start_ms=start_ms,
                end_ms=end_ms,
                max_points=max_points,
            )

        payload = await hass.async_add_executor_job(_slice_sync)
        return web.json_response(payload)


class Gen5wAdminDeepAnalyticsView(HomeAssistantView):
    """HA-authenticated endpoint returning rich ECharts datasets for the EV Lab tab."""

    url = "/api/gen5w/admin/deep_analytics/{vehicle_id}"
    name = "api:gen5w:admin_deep_analytics"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        range_key = str(request.query.get("range") or "30d").strip().lower()
        bvm_range = str(request.query.get("bvm_range") or "7d").strip().lower()
        include_short = str(request.query.get("include_short") or "0").strip().lower() in ("1", "true", "yes")
        payload = await async_build_deep_analytics_payload(
            hass,
            coord,
            range_key=range_key,
            bvm_range_key=bvm_range,
            include_short=include_short,
        )
        return web.json_response(payload)


class Gen5wAdminTripTelemetryView(HomeAssistantView):
    """HA-authenticated endpoint returning stitched 1 Hz trip waveforms for the ECharts oscilloscope."""

    url = "/api/gen5w/admin/trip_telemetry/{vehicle_id}/{session_id}"
    name = "api:gen5w:admin_trip_telemetry"
    requires_auth = True

    async def get(self, request: web.Request, vehicle_id: str, session_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)
        try:
            max_points = int(request.query.get("max_points") or 1200)
        except (TypeError, ValueError):
            max_points = 1200
        res = await hass.async_add_executor_job(
            lambda: load_stitched_trip_telemetry_sync(coord.store, session_id, max_points=max_points)
        )
        if res is None:
            return web.json_response({"ok": False, "error": "trip_telemetry_not_found"}, status=404)
        return web.json_response(res)


class Gen5wAdminGithubUploadView(HomeAssistantView):
    """HA-authenticated endpoint packaging telemetry & optional ADB logs and uploading to GitHub."""

    url = "/api/gen5w/admin/upload_github/{vehicle_id}"
    name = "api:gen5w:admin_upload_github"
    requires_auth = True

    async def post(self, request: web.Request, vehicle_id: str) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not user.is_admin:
            return web.json_response(
                {"ok": False, "error": "Admin privileges required to upload diagnostic bundles"},
                status=403,
            )

        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        if not coord.github_logs_configured:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "GitHub upload is not configured yet. Open Settings -> Devices & Services -> "
                        "Gen5W -> Configure and enter your GitHub Logs Repository and Personal Access Token."
                    ),
                },
                status=400,
            )

        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}

        scope = str(body.get("scope") or "24h").strip()
        session_id = str(body.get("session_id") or "").strip() or None
        note = str(body.get("note") or "").strip()
        include_adb = bool(body.get("include_adb", False))
        scrub_pii = bool(body.get("scrub_pii", coord.github_logs_scrub))

        adb_logs: dict[str, bytes] = {}
        adb_status = "not requested"
        if include_adb:
            host = str(body.get("car_ip") or coord.car_ip).strip()
            port = int(body.get("adb_port") or coord.adb_port)
            if not host:
                adb_status = "skipped (no Car IP configured)"
            else:
                try:
                    skipped_adb: list[str] = []
                    adb_logs = await pull_diagnostic_logs_over_adb(host, port, skipped_out=skipped_adb)
                    adb_status = f"captured {len(adb_logs)} live file(s) from {host}:{port}"
                    if skipped_adb:
                        adb_status += f" (skipped {len(skipped_adb)}: {', '.join(skipped_adb)})"
                except Exception as err:
                    err_msg = str(err) or type(err).__name__
                    adb_status = f"skipped (head unit asleep/unreachable over ADB: {err_msg})"

        def _package_and_upload_sync() -> dict[str, Any]:
            sessions, archive_paths = select_archives_for_upload(coord.store, scope=scope, session_id=session_id)
            if not archive_paths and not adb_logs and not coord.state:
                raise Gen5wGithubUploadError("No telemetry archives, live state, or ADB logs available to upload.")
            return upload_diagnostic_bundle_to_github_sync(
                repo=coord.github_logs_repo,
                branch=coord.github_logs_branch,
                prefix=coord.github_logs_prefix,
                token=coord.github_logs_token,
                vehicle_id=coord.vehicle_id,
                vehicle_name=coord.vehicle_name,
                sessions=sessions,
                archive_paths=archive_paths,
                live_state=coord.state,
                note=note,
                adb_logs=adb_logs,
                adb_status=adb_status,
                scrub_pii=scrub_pii,
            )

        try:
            res = await hass.async_add_executor_job(_package_and_upload_sync)
            await coord.async_log_activity(
                "github",
                "GitHub",
                "upload_github",
                f"Uploaded {scope} logs to {coord.github_logs_repo}",
                status="ok",
                detail=f"{res.get('archive_count', 0)} archive(s), {res.get('adb_file_count', 0)} ADB file(s) • {res.get('commit_sha', '')}",
            )
            return web.json_response(res)
        except Gen5wGithubUploadError as err:
            await coord.async_log_activity(
                "github",
                "GitHub",
                "upload_github",
                f"GitHub log upload ({scope}) failed",
                status="error",
                detail=str(err)[:200],
            )
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            _LOGGER.exception("Gen5W GitHub diagnostic upload failed")
            await coord.async_log_activity(
                "github",
                "GitHub",
                "upload_github",
                f"GitHub log upload ({scope}) failed",
                status="error",
                detail=str(err)[:200],
            )
            return web.json_response({"ok": False, "error": str(err)}, status=500)


def async_register_http_views(hass: HomeAssistant) -> None:
    """Register all Gen5W HTTP & WebSocket endpoints once per Home Assistant process."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("views_registered"):
        return
    for view in (
        Gen5wCarWebSocketView(),
        Gen5wCarUploadView(),
        Gen5wCarEventView(),
        Gen5wCarBvm02HistoryView(),
        Gen5wAdminVehiclesView(),
        Gen5wAdminSessionDetailView(),
        Gen5wAdminSessionDownloadView(),
        Gen5wAdminCommandView(),
        Gen5wAdminQueueCancelView(),
        Gen5wAdminActionLogClearView(),
        Gen5wAdminScrubbedExportView(),
        Gen5wAdminAdbView(),
        Gen5wAdminAdbUploadView(),
        Gen5wAdminAdbScreenshotView(),
        Gen5wAdminAnalyticsView(),
        Gen5wAdminBvm02SeriesView(),
        Gen5wAdminDeepAnalyticsView(),
        Gen5wAdminTripTelemetryView(),
        Gen5wAdminGithubUploadView(),
    ):
        hass.http.register_view(view)
    domain_data["views_registered"] = True
