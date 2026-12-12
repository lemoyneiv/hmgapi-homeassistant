"""Unit & protocol test suite for custom_components/gen5w."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import struct
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from custom_components.gen5w import adb_manager, coordinator, scrub, statistics, store  # noqa: E402
from custom_components.gen5w.const import (  # noqa: E402
    CONF_HA_URL,
    CONF_QUICK_ACTIONS,
    CONF_SCOPED_TOKEN,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_NAME,
    DOMAIN,
)


def _make_sample_drive_tar_gz() -> bytes:
    buf = io.BytesIO()
    summary = {
        "segmentId": "20261212-010000-9ef6",
        "kind": "drive",
        "startedWallMs": 1797037200000,
        "endedWallMs": 1797039000000,
        "durationSec": 1800,
    }
    driving_lines = [
        json.dumps({"t": 1797037200000, "k": "dyn", "spd": 0.0, "ped": 0.0, "brk": 12.0}),
        json.dumps(
            {
                "t": 1797037205000,
                "k": "ev",
                "hvSoc": 80.0,
                "kwhSum": 58.40,
                "odoKm": 18500.0,
                "soc12v": 92,
                "hvTMin": 14.5,
                "lat": 41.878113,
                "lon": -87.629799,
            }
        ),
        json.dumps({"t": 1797038100000, "k": "dyn", "spd": 104.5, "ped": 28.0, "brk": 0.0}),
        json.dumps(
            {
                "t": 1797039000000,
                "k": "ev",
                "hvSoc": 72.5,
                "kwhSum": 53.40,
                "odoKm": 18525.75,
                "soc12v": 90,
                "hvTMin": 18.0,
                "lat": 42.045072,
                "lon": -87.687697,
            }
        ),
    ]
    logcat = (
        '12-11 19:00:01.000 I/HmgHa( 2400): connected to 192.168.1.42 ssid="MySecretGarage" '
        "bt=0C:C4:13:AA:BB:CC token=gha1_supersecrettoken123456 vin=KM8KRDAF1PU123456\n"
    )

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in (
            ("summary.json", json.dumps(summary)),
            ("summary.md", "# Test Drive\n"),
            ("driving.ndjson", "\n".join(driving_lines) + "\n"),
            ("events.ndjson", json.dumps({"t": 1797037200000, "ev": "SEGMENT_START"}) + "\n"),
            ("system-logcat.txt", logcat),
            ("crashes/data_app_crash@1.txt", "Exception at 192.168.1.88\n"),
        ):
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=name)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


class _FakeEntry:
    def __init__(self, data: dict, options: dict | None = None) -> None:
        self.entry_id = "entry_1"
        self.data = data
        self.options = options or {}


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def async_fire(self, event_type: str, event_data: dict) -> None:
        self.events.append((event_type, event_data))


class _FakeServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = False) -> None:
        self.calls.append((domain, service, data))


class _FakeHass:
    def __init__(self) -> None:
        self.bus = _FakeBus()
        self.services = _FakeServices()

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send_str(self, s: str) -> None:
        self.sent.append(json.loads(s))

    async def close(self) -> None:
        self.closed = True


class Gen5wIntegrationTest(unittest.TestCase):
    def test_manifests_and_python_syntax(self) -> None:
        hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertIn("Hyundai", hacs["name"])
        manifest = json.loads(
            (REPO_ROOT / "custom_components" / "gen5w" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["domain"], DOMAIN)
        self.assertEqual(manifest["requirements"], [])

        strings = json.loads(
            (REPO_ROOT / "custom_components" / "gen5w" / "strings.json").read_text(encoding="utf-8")
        )
        en = json.loads(
            (REPO_ROOT / "custom_components" / "gen5w" / "translations" / "en.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(strings, en)

        for py_file in (REPO_ROOT / "custom_components" / "gen5w").glob("*.py"):
            compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec")

    def test_store_ingest_efficiency_and_statistics_bucketing(self) -> None:
        archive = _make_sample_drive_tar_gz()
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Gen5wTelemetryStore(Path(tmp), "ioniq5-test")
            res = st.ingest_archive("2026-12-12__neev__gen5w-drive-010000.tar.gz", "drive", archive)
            rec = res["record"]
            self.assertEqual(rec["kind"], "drive")
            self.assertAlmostEqual(rec["distance_km"], 25.75, places=2)
            self.assertAlmostEqual(rec["energy_used_kwh"], 5.0, places=2)
            self.assertAlmostEqual(rec["mi_per_kwh"], 3.2, places=1)
            self.assertEqual(rec["gps_points"], 2)
            self.assertEqual(rec["crash_count"], 1)

            detail = st.get_session_detail(rec["id"])
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(len(detail["gps_track"]), 2)
            self.assertAlmostEqual(detail["gps_track"][0]["lat"], 41.878113, places=5)

            buckets = statistics.bucket_hourly_statistics(res["stat_samples"])
            self.assertIn("hv_soc", buckets)
            self.assertEqual(buckets["hv_soc"][0]["min"], 72.5)
            self.assertEqual(buckets["hv_soc"][0]["max"], 80.0)

    def test_scrubbed_bundle_strips_gps_ips_macs_ssids_and_tokens(self) -> None:
        archive = _make_sample_drive_tar_gz()
        with tempfile.TemporaryDirectory() as tmp:
            arc_path = Path(tmp) / "2026-12-12__neev__gen5w-drive-010000.tar.gz"
            arc_path.write_bytes(archive)
            live_state = {
                "vehicle_id": "ioniq5-test",
                "scoped_token": "gha1_supersecrettoken123456",
                "network": {"wifi_ip": "192.168.1.88"},
                "gps": {"lat": 41.878113, "lon": -87.629799},
            }
            bundle_bytes = scrub.build_scrubbed_diagnostic_bundle([arc_path], live_state)

            with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as outer:
                live_scrubbed = outer.extractfile("live-state-scrubbed.json").read().decode("utf-8")
                self.assertNotIn("41.878113", live_scrubbed)
                self.assertNotIn("-87.629799", live_scrubbed)
                self.assertNotIn("192.168.1.88", live_scrubbed)
                self.assertNotIn("gha1_supersecrettoken123456", live_scrubbed)

                inner_gz = outer.extractfile(f"archives/{arc_path.name}").read()
                with tarfile.open(fileobj=io.BytesIO(inner_gz), mode="r:gz") as inner:
                    drv = inner.extractfile("driving.ndjson").read().decode("utf-8")
                    logs = inner.extractfile("system-logcat.txt").read().decode("utf-8")
                    self.assertNotIn("41.878113", drv)
                    self.assertNotIn("-87.629799", drv)
                    self.assertNotIn("MySecretGarage", logs)
                    self.assertNotIn("0C:C4:13:AA:BB:CC", logs)
                    self.assertNotIn("192.168.1.42", logs)
                    self.assertNotIn("KM8KRDAF1PU123456", logs)
                    self.assertNotIn("gha1_supersecrettoken123456", logs)

    def test_coordinator_scoped_auth_queue_and_quick_action_allowlist(self) -> None:
        async def _scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                hass = _FakeHass()
                entry = _FakeEntry(
                    {
                        CONF_VEHICLE_ID: "neev-c88b2d",
                        CONF_VEHICLE_NAME: "Ioniq 5",
                        CONF_HA_URL: "https://ha.home.example.com",
                        CONF_SCOPED_TOKEN: "gha1_validtoken987654321",
                    },
                    {
                        CONF_QUICK_ACTIONS: "cover.garage_door|Garage Door|Toggle\nlight.driveway|Driveway|Toggle"
                    },
                )
                coord = coordinator.Gen5wVehicleCoordinator(hass, entry, Path(tmp))
                self.assertTrue(coord.verify_token("gha1_validtoken987654321"))
                self.assertFalse(coord.verify_token("gha1_wrongtoken"))

                # Queue command while car is asleep
                qres = await coord.async_send_or_queue_command("climate_start", {"temp_c": 22.0})
                self.assertEqual(qres["dispatched"], "queued_for_next_wake")
                self.assertEqual(len(coord.queued_commands), 1)

                # Car connects on ~30-min check-in wake -> immediately receives queued command + quick actions
                ws = _FakeWs()
                await coord.attach_websocket(ws)
                self.assertTrue(coord.online)
                welcome = ws.sent[0]
                self.assertEqual(welcome["type"], "welcome")
                self.assertEqual(len(welcome["queued_commands"]), 1)
                self.assertEqual(len(welcome["quick_actions"]), 2)

                # Car ACKs command -> removed from queue
                await coord.handle_ws_message(
                    {"type": "command_ack", "id": qres["id"], "command": "climate_start", "ok": True}
                )
                self.assertEqual(len(coord.queued_commands), 0)

                # Allowlisted quick action invokes cover.toggle
                await coord.handle_car_button_event(
                    {"event_kind": "quick_action", "action_id": "cover.garage_door"}
                )
                self.assertEqual(len(hass.services.calls), 1)
                self.assertEqual(hass.services.calls[0][0:2], ("cover", "toggle"))

                # Non-allowlisted entity MUST be blocked (zero smart-home privilege escalation!)
                await coord.handle_car_button_event(
                    {"event_kind": "quick_action", "action_id": "lock.front_house_door"}
                )
                self.assertEqual(len(hass.services.calls), 1)

        asyncio.run(_scenario())

    def test_pure_python_wireless_adb_bootstrap_and_pull(self) -> None:
        async def _adb_scenario() -> None:
            pushed_files: dict[str, bytes] = {}
            shell_commands: list[str] = []
            sample_report = json.dumps({"model": "NEEV", "firmware": "260507"}).encode("utf-8")

            async def _mock_adbd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                try:
                    while True:
                        try:
                            hdr = await reader.readexactly(24)
                        except asyncio.IncompleteReadError:
                            break
                        cmd, arg0, arg1, dlen, _chk, _mag = struct.unpack("<6I", hdr)
                        payload = await reader.readexactly(dlen) if dlen else b""

                        if cmd == adb_manager.CMD_CNXN:
                            writer.write(
                                adb_manager._pack_adb_packet(
                                    adb_manager.CMD_CNXN,
                                    adb_manager.ADB_VERSION,
                                    4096,
                                    b"device::ro.product.name=neev\x00",
                                )
                            )
                            await writer.drain()

                        elif cmd == adb_manager.CMD_OPEN:
                            local_id = arg0
                            remote_id = 42
                            dest = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                            writer.write(adb_manager._pack_adb_packet(adb_manager.CMD_OKAY, remote_id, local_id))
                            await writer.drain()

                            if dest.startswith("shell:"):
                                sh_cmd = dest[6:]
                                shell_commands.append(sh_cmd)
                                if "car-report-" in sh_cmd:
                                    out = b"/data/hmgapi/public/reports/car-report-test.json\n"
                                elif "version" in sh_cmd:
                                    out = b"hmgapid 2.0.0-alpha.6\n"
                                else:
                                    out = b"OK\n"
                                writer.write(
                                    adb_manager._pack_adb_packet(adb_manager.CMD_WRTE, remote_id, local_id, out)
                                )
                                await writer.drain()
                                # Wait client OKAY
                                await reader.readexactly(24)
                                writer.write(adb_manager._pack_adb_packet(adb_manager.CMD_CLSE, remote_id, local_id))
                                await writer.drain()

                            elif dest == "sync:":
                                sync_buf = bytearray()
                                while True:
                                    shdr = await reader.readexactly(24)
                                    scmd, _sa0, _sa1, slen, _, _ = struct.unpack("<6I", shdr)
                                    spay = await reader.readexactly(slen) if slen else b""
                                    if scmd == adb_manager.CMD_CLSE:
                                        break
                                    if scmd == adb_manager.CMD_WRTE:
                                        writer.write(
                                            adb_manager._pack_adb_packet(adb_manager.CMD_OKAY, remote_id, local_id)
                                        )
                                        await writer.drain()
                                        sync_buf.extend(spay)

                                        if sync_buf[:4] == b"RECV" and len(sync_buf) >= 8:
                                            plen = struct.unpack("<I", sync_buf[4:8])[0]
                                            if len(sync_buf) >= 8 + plen:
                                                sync_buf.clear()
                                                reply = (
                                                    struct.pack("<4sI", b"DATA", len(sample_report))
                                                    + sample_report
                                                    + struct.pack("<4sI", b"DONE", 0)
                                                )
                                                writer.write(
                                                    adb_manager._pack_adb_packet(
                                                        adb_manager.CMD_WRTE, remote_id, local_id, reply
                                                    )
                                                )
                                                await writer.drain()
                                                await reader.readexactly(24)  # client OKAY

                                        elif sync_buf[:4] == b"SEND" and b"DONE" in sync_buf:
                                            # Parse SEND + DATA* + DONE
                                            pos = 0
                                            slen0 = struct.unpack("<I", sync_buf[4:8])[0]
                                            spec = sync_buf[8 : 8 + slen0].decode("utf-8")
                                            rpath = spec.split(",", 1)[0]
                                            pos = 8 + slen0
                                            fdata = bytearray()
                                            while pos + 8 <= len(sync_buf):
                                                tag = bytes(sync_buf[pos : pos + 4])
                                                clen = struct.unpack("<I", sync_buf[pos + 4 : pos + 8])[0]
                                                pos += 8
                                                if tag == b"DATA":
                                                    fdata.extend(sync_buf[pos : pos + clen])
                                                    pos += clen
                                                elif tag == b"DONE":
                                                    pushed_files[rpath] = bytes(fdata)
                                                    sync_buf.clear()
                                                    writer.write(
                                                        adb_manager._pack_adb_packet(
                                                            adb_manager.CMD_WRTE,
                                                            remote_id,
                                                            local_id,
                                                            struct.pack("<4sI", b"OKAY", 0),
                                                        )
                                                    )
                                                    await writer.drain()
                                                    await reader.readexactly(24)  # client OKAY
                                                    break
                finally:
                    writer.close()

            srv = await asyncio.start_server(_mock_adbd, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                fake_zip = b"PK\x03\x04" + (b"A" * 6000)  # Multi-chunk > 4096 bytes!
                cfg = {
                    "version": 1,
                    "ha_url": "https://ha.home.example.com",
                    "vehicle_id": "neev-c88b2d",
                    "scoped_token": "gha1_bootstrap_tok",
                }
                res = await adb_manager.bootstrap_vehicle_over_adb(
                    "127.0.0.1", port, cfg, mod_zip_bytes=fake_zip, disable_openlink=True
                )
                self.assertTrue(res["ok"])
                self.assertEqual(pushed_files["/data/local/tmp/hmgapi-homeassistant-bootstrap.zip"], fake_zip)
                pushed_cfg = json.loads(pushed_files["/data/local/tmp/gen5w-ha-config.json"].decode("utf-8"))
                self.assertEqual(pushed_cfg["scoped_token"], "gha1_bootstrap_tok")
                self.assertTrue(any("disable hmgapi-openlink" in c for c in shell_commands))
                self.assertTrue(any("engine install" in c for c in shell_commands))

                rep = await adb_manager.pull_car_report_over_adb("127.0.0.1", port)
                self.assertEqual(rep["report"]["model"], "NEEV")
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(_adb_scenario())


if __name__ == "__main__":
    unittest.main()
