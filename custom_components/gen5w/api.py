"""HTTP & WebSocket views for car-to-HA push telemetry and the built-in Gen5W Sidebar Panel."""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

from aiohttp import WSMsgType, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .adb_manager import (
    AsyncGen5wAdbClient,
    Gen5wAdbError,
    bootstrap_vehicle_over_adb,
    download_url_bytes_sync,
    fetch_latest_github_release_sync,
    install_mod_zip_over_adb,
    pull_car_report_over_adb,
    pull_diagnostic_logs_over_adb,
    pull_live_logcat_over_adb,
)
from .analytics import async_build_analytics_payload
from .const import DOMAIN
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


class Gen5wAdminVehiclesView(HomeAssistantView):
    """HA-authenticated endpoint returning all configured Gen5W vehicles & live state for the sidebar panel."""

    url = "/api/gen5w/admin/vehicles"
    name = "api:gen5w:admin_vehicles"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        coordinators: dict[str, Gen5wVehicleCoordinator] = hass.data.get(DOMAIN, {}).get("coordinators", {})
        vehicles: list[dict[str, Any]] = []
        now = time.time()
        for coord in coordinators.values():
            keep_until = coord.keep_awake_until_ts if coord.keep_awake_until_ts > now else 0.0
            vehicles.append(
                {
                    "vehicle_id": coord.vehicle_id,
                    "vehicle_name": coord.vehicle_name,
                    "online": coord.online,
                    "last_seen_ts": coord.last_seen_ts,
                    "keep_awake_until_ts": keep_until,
                    "car_ip": coord.car_ip,
                    "adb_port": coord.adb_port,
                    "dev_adb_enabled": coord.dev_adb_enabled,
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
        return web.json_response({"ok": True, "vehicles": vehicles})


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


class Gen5wAdminAdbView(HomeAssistantView):
    """HA-authenticated Wireless ADB (:5555) toolkit endpoint (bootstrap, mod OTA .zip, Car Report, logcat)."""

    url = "/api/gen5w/admin/adb/{vehicle_id}"
    name = "api:gen5w:admin_adb"
    requires_auth = True

    async def post(self, request: web.Request, vehicle_id: str) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not user.is_admin:
            return web.json_response({"ok": False, "error": "Admin privileges required for Wireless ADB"}, status=403)

        hass: HomeAssistant = request.app["hass"]
        coord = _get_coordinator_by_vid(hass, vehicle_id)
        if coord is None:
            return web.json_response({"ok": False, "error": "unknown_vehicle"}, status=404)

        body = await request.json()
        action = str(body.get("action") or "").strip()
        host = str(body.get("car_ip") or coord.car_ip).strip()
        port = int(body.get("adb_port") or coord.adb_port)
        if not host:
            return web.json_response({"ok": False, "error": "No Car Home Wi-Fi IP known yet"}, status=400)

        try:
            if action == "bootstrap":
                zip_bytes: bytes | None = None
                if body.get("zip_b64"):
                    zip_bytes = base64.b64decode(body["zip_b64"])
                elif body.get("fetch_github_latest", True):
                    rel = await hass.async_add_executor_job(fetch_latest_github_release_sync)
                    if rel and rel.get("asset_url"):
                        zip_bytes = await hass.async_add_executor_job(download_url_bytes_sync, rel["asset_url"])
                res = await bootstrap_vehicle_over_adb(
                    host,
                    port,
                    coord.build_car_config_payload(),
                    mod_zip_bytes=zip_bytes,
                    disable_openlink=bool(body.get("disable_openlink", True)),
                )
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "bootstrap",
                    f"Wireless ADB Bootstrap ({host}:{port})",
                    status="ok" if res.get("ok") else "error",
                    detail=f"{len(res.get('steps') or [])} steps completed",
                )
                return web.json_response(res)

            if action == "install_zip":
                zip_b64 = str(body.get("zip_b64") or "")
                filename = str(body.get("filename") or "mod-update.zip")
                if not zip_b64:
                    return web.json_response({"ok": False, "error": "Missing zip_b64 payload"}, status=400)
                res = await install_mod_zip_over_adb(host, port, filename, base64.b64decode(zip_b64))
                pkg_label = " ".join(
                    p for p in (res.get("package_id") or filename, res.get("package_version")) if p
                )
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "install_zip",
                    f"Installed {pkg_label}",
                    status="ok" if res.get("ok") else "error",
                    detail=(
                        f"{res.get('package_format', 'mod')} • reboot recommended"
                        if res.get("reboot_recommended")
                        else str(res.get("package_format") or "mod")
                    ),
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

            if action == "logcat":
                text = await pull_live_logcat_over_adb(host, port, int(body.get("lines") or 500))
                line_cnt = len(text.splitlines()) if text else 0
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "logcat",
                    "Pulled Live Logcat over ADB",
                    status="ok",
                    detail=f"{line_cnt} lines from {host}:{port}",
                )
                return web.json_response({"ok": True, "logcat": text})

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
                    out = await adb.shell(cmd, timeout=30.0)
                await coord.async_log_activity(
                    "adb",
                    "ADB",
                    "shell",
                    f"ADB shell: {cmd[:60]}",
                    status="ok",
                )
                return web.json_response({"ok": True, "output": out})

            return web.json_response({"ok": False, "error": f"Unknown ADB action: {action}"}, status=400)
        except Gen5wAdbError as err:
            await coord.async_log_activity(
                "adb",
                "ADB",
                action or "adb",
                f"Wireless ADB {action} failed",
                status="error",
                detail=str(err)[:200],
            )
            return web.json_response({"ok": False, "error": str(err)}, status=502)
        except Exception as err:
            _LOGGER.exception("Gen5W Wireless ADB action '%s' failed", action)
            await coord.async_log_activity(
                "adb",
                "ADB",
                action or "adb",
                f"Wireless ADB {action} failed",
                status="error",
                detail=str(err)[:200],
            )
            return web.json_response({"ok": False, "error": str(err)}, status=500)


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
                    adb_logs = await pull_diagnostic_logs_over_adb(host, port)
                    adb_status = f"captured {len(adb_logs)} live file(s) from {host}:{port}"
                except Exception as err:
                    adb_status = f"skipped (head unit asleep/unreachable over ADB: {err})"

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
        Gen5wAdminVehiclesView(),
        Gen5wAdminSessionDetailView(),
        Gen5wAdminSessionDownloadView(),
        Gen5wAdminCommandView(),
        Gen5wAdminQueueCancelView(),
        Gen5wAdminActionLogClearView(),
        Gen5wAdminScrubbedExportView(),
        Gen5wAdminAdbView(),
        Gen5wAdminAnalyticsView(),
        Gen5wAdminGithubUploadView(),
    ):
        hass.http.register_view(view)
    domain_data["views_registered"] = True
