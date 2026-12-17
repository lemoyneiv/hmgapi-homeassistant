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
                self.assertTrue(any("service-restart hmgapi-homeassistant daemon" in c for c in shell_commands))

                rep = await adb_manager.pull_car_report_over_adb("127.0.0.1", port)
                self.assertEqual(rep["report"]["model"], "NEEV")
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(_adb_scenario())

    def test_ha_2026_12_statistic_metadata_and_legacy_fallback(self) -> None:
        class _FakeMeanType:
            ARITHMETIC = "arithmetic"

        # Strict HA 2026.12+ StatisticMetaData simulator: requires mean_type & unit_class, rejects has_mean
        class _StrictHa202612Meta(dict):
            __required_keys__ = frozenset(
                {"has_sum", "mean_type", "name", "source", "statistic_id", "unit_class", "unit_of_measurement"}
            )
            __optional_keys__ = frozenset()

            def __init__(self, **kwargs):
                if "has_mean" in kwargs:
                    raise TypeError("StatisticMetaData no longer accepts has_mean in HA 2026.12.0")
                missing = self.__required_keys__ - set(kwargs.keys())
                if missing:
                    raise TypeError(f"Missing required keys: {missing}")
                super().__init__(**kwargs)

        pct_meta = statistics.build_statistic_metadata(
            _StrictHa202612Meta,
            _FakeMeanType,
            statistic_id="gen5w:ioniq5_hv_soc",
            name="Ioniq 5 HV Battery History",
            unit="%",
            unit_class=None,
            has_sum=False,
        )
        self.assertEqual(pct_meta["mean_type"], "arithmetic")
        self.assertIsNone(pct_meta["unit_class"])
        self.assertNotIn("has_mean", pct_meta)

        temp_meta = statistics.build_statistic_metadata(
            _StrictHa202612Meta,
            _FakeMeanType,
            statistic_id="gen5w:ioniq5_pack_temp_c",
            name="Ioniq 5 HV Pack Min Temp History",
            unit="°C",
            unit_class="temperature",
            has_sum=False,
        )
        self.assertEqual(temp_meta["mean_type"], "arithmetic")
        self.assertEqual(temp_meta["unit_class"], "temperature")
        self.assertNotIn("has_mean", temp_meta)

        # Legacy HA (< 2025.11) simulator where StatisticMeanType does not exist
        class _LegacyHaMeta(dict):
            __required_keys__ = frozenset(
                {"has_mean", "has_sum", "name", "source", "statistic_id", "unit_of_measurement"}
            )

            def __init__(self, **kwargs):
                if "mean_type" in kwargs:
                    raise TypeError("Legacy StatisticMetaData does not accept mean_type")
                super().__init__(**kwargs)

        legacy_meta = statistics.build_statistic_metadata(
            _LegacyHaMeta,
            None,
            statistic_id="gen5w:ioniq5_hv_soc",
            name="Ioniq 5 HV Battery History",
            unit="%",
            unit_class=None,
            has_sum=False,
        )
        self.assertTrue(legacy_meta["has_mean"])
        self.assertNotIn("mean_type", legacy_meta)

    def test_store_disk_retention_prunes_evicted_archives_orphans_and_empty_dirs(self) -> None:
        archive = _make_sample_drive_tar_gz()
        with tempfile.TemporaryDirectory() as tmp:
            st = store.Gen5wTelemetryStore(Path(tmp), "ioniq5-prune", max_sessions=3)
            # Ingest 5 sessions across 5 distinct day folders
            for day_idx in range(1, 6):
                fname = f"2026-12-0{day_idx}__neev__gen5w-drive-0{day_idx}0000.tar.gz"
                st.ingest_archive(fname, "drive", archive)

            # Plant an unreferenced orphan archive on disk
            orphan_dir = st.archives_dir / "2026-11-30"
            orphan_dir.mkdir(parents=True, exist_ok=True)
            orphan_file = orphan_dir / "2026-11-30__neev__orphan.tar.gz"
            orphan_file.write_bytes(archive)
            st._prune_retention_and_orphans()

            sessions = st.list_sessions(limit=10)
            self.assertEqual(len(sessions), 3)
            disk_files = sorted(p.name for p in st.archives_dir.rglob("*.tar.gz"))
            self.assertEqual(len(disk_files), 3)
            self.assertFalse((st.archives_dir / "2026-12-01").exists())
            self.assertFalse((st.archives_dir / "2026-12-02").exists())
            self.assertFalse(orphan_file.exists())
            self.assertFalse(orphan_dir.exists())

            # Byte-budget cap also evicts oldest .tar.gz files down to budget
            st_bytes = store.Gen5wTelemetryStore(
                Path(tmp), "ioniq5-bytes", max_sessions=50, max_total_bytes=len(archive) * 2
            )
            for idx in range(1, 5):
                st_bytes.ingest_archive(f"2026-12-1{idx}__neev__gen5w-drive-0{idx}.tar.gz", "drive", archive)
            self.assertEqual(len(st_bytes.list_sessions(limit=50)), 2)
            self.assertEqual(len(list(st_bytes.archives_dir.rglob("*.tar.gz"))), 2)

    def test_deferred_startup_io_and_panel_ux_guards(self) -> None:
        async def _deferred_scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                hass = _FakeHass()
                entry = _FakeEntry(
                    {
                        CONF_VEHICLE_ID: "ev-white",
                        CONF_VEHICLE_NAME: "White Ioniq 5",
                        CONF_HA_URL: "https://ha.home.example.com",
                        CONF_SCOPED_TOKEN: "gha1_whitetoken123",
                    }
                )
                coord = coordinator.Gen5wVehicleCoordinator(hass, entry, Path(tmp), defer_io=True)
                # Zero filesystem creation during synchronous __init__ on event loop!
                self.assertFalse(coord.store.vehicle_dir.exists())
                await coord.async_initialize()
                self.assertTrue(coord.store.archives_dir.is_dir())

        asyncio.run(_deferred_scenario())

        # Verify UX & entity review items directly
        number_src = (REPO_ROOT / "custom_components" / "gen5w" / "number.py").read_text(encoding="utf-8")
        self.assertIn("NumberMode.BOX", number_src)
        self.assertNotIn("NumberMode.SLIDER", number_src)

        climate_src = (REPO_ROOT / "custom_components" / "gen5w" / "climate.py").read_text(encoding="utf-8")
        self.assertIn('"cabin_temp_c"', climate_src)
        self.assertIn("extra_state_attributes", climate_src)
        self.assertIn("_attr_native_temperature_unit", climate_src)
        self.assertIn("def native_current_temperature", climate_src)
        self.assertIn("def native_target_temperature", climate_src)
        self.assertNotIn("_attr_temperature_unit", climate_src)

        tracker_src = (REPO_ROOT / "custom_components" / "gen5w" / "device_tracker.py").read_text(encoding="utf-8")
        self.assertIn("from homeassistant.components.device_tracker import SourceType, TrackerEntity", tracker_src)
        self.assertNotIn("device_tracker.config_entry", tracker_src)

        sensor_src = (REPO_ROOT / "custom_components" / "gen5w" / "sensor.py").read_text(encoding="utf-8")
        self.assertIn("_attr_suggested_display_precision", sensor_src)
        self.assertIn('"hv_capacity_kwh"', sensor_src)

        panel_js = (REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-panel.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("data-vid=", panel_js)
        self.assertIn("_selectVehicle(", panel_js)
        self.assertIn("_useImperialLength()", panel_js)
        self.assertIn("_useFahrenheit()", panel_js)

    def test_store_parses_charging_sessions_and_outside_temp(self) -> None:
        buf = io.BytesIO()
        summary = {
            "segmentId": "20261212-050000-chg1",
            "kind": "park",
            "startedWallMs": 1797048000000,
            "endedWallMs": 1797055200000,
            "durationSec": 7200,
        }
        lines = [
            json.dumps({"t": 1797048000000, "k": "ev", "hvSoc": 45.0, "kwhSum": 27.8, "obcKw": 4.7, "hvTMin": 6.0, "outC": 3.5, "soc12v": 82}),
            json.dumps({"t": 1797055200000, "k": "ev", "hvSoc": 57.5, "kwhSum": 36.4, "obcKw": 4.8, "hvTMin": 7.5, "outC": 4.5, "soc12v": 95}),
        ]
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, content in (("summary.json", json.dumps(summary)), ("driving.ndjson", "\n".join(lines) + "\n")):
                raw = content.encode("utf-8")
                ti = tarfile.TarInfo(name=name)
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

        with tempfile.TemporaryDirectory() as tmp:
            st = store.Gen5wTelemetryStore(Path(tmp), "ioniq5-chg")
            res = st.ingest_archive("2026-12-12__neev__gen5w-park-050000.tar.gz", "park", buf.getvalue())
            rec = res["record"]
            self.assertEqual(rec["kind"], "charge")
            self.assertAlmostEqual(rec["energy_added_kwh"], 8.6, places=2)
            self.assertEqual(rec["energy_used_kwh"], 0.0)
            self.assertAlmostEqual(rec["max_charge_kw"], 4.8, places=2)
            self.assertAlmostEqual(rec["avg_outside_temp_c"], 4.0, places=1)
            self.assertIsNotNone(st.latest_charge())
            self.assertEqual(st.latest_charge()["id"], "20261212-050000-chg1")


class TestGithubDiagnosticUpload(unittest.TestCase):
    def test_normalize_repo_and_prefix(self) -> None:
        from custom_components.gen5w import github_upload

        self.assertEqual(github_upload.normalize_repo("lemoyneiv/openlink-logs"), "lemoyneiv/openlink-logs")
        self.assertEqual(
            github_upload.normalize_repo("https://github.com/lemoyneiv/openlink-logs/tree/main/probes"),
            "lemoyneiv/openlink-logs",
        )
        self.assertEqual(github_upload.normalize_prefix(" /probes/custom/ "), "probes/custom")
        self.assertEqual(github_upload.normalize_prefix(""), "probes")
        with self.assertRaises(github_upload.Gen5wGithubUploadError):
            github_upload.normalize_repo("not-a-valid-repo")

    def test_build_bundle_and_mock_github_upload(self) -> None:
        import base64
        from unittest import mock
        from custom_components.gen5w import github_upload, store

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            summary = json.dumps({"segmentId": "20261213-210917-test", "kind": "drive", "tripKm": 8.0, "durationSec": 600}).encode()
            ti = tarfile.TarInfo("summary.json")
            ti.size = len(summary)
            tf.addfile(ti, io.BytesIO(summary))
            driving = (json.dumps({"k": "ev", "lat": 42.3951, "lon": -88.1609, "hvSoc": 74.0}) + "\n").encode()
            ti2 = tarfile.TarInfo("driving.ndjson")
            ti2.size = len(driving)
            tf.addfile(ti2, io.BytesIO(driving))

        with tempfile.TemporaryDirectory() as tmp:
            st = store.Gen5wTelemetryStore(Path(tmp), "ioniq-5-d4eb0d")
            st.ingest_archive("2026-12-13__neev__gen5w-drive-20261213-210917.tar.gz", "drive", buf.getvalue())

            sessions, paths = github_upload.select_archives_for_upload(st, scope="selected", session_id="20261213-210917-test")
            self.assertEqual(len(sessions), 1)
            self.assertEqual(len(paths), 1)

            live_state = {
                "mod_version": "0.1.9",
                "vehicle": {"hv_soc": 80, "soc_12v": 95, "power_mode": "dark_standby"},
                "network": {"wifi_ip": "192.168.1.44", "wifi_rssi": -64, "adb_active": True},
                "installed_mods": {"mods": {"hmgapi-homeassistant": {"enabled": True, "version": "0.1.9"}}},
            }
            adb_logs = {"hmgapi_wifi.log": b"12-13 15:09:34 connected 192.168.1.44 AA:BB:CC:DD:EE:FF\n"}

            # Unscrubbed bundle keeps full IP/MAC/GPS
            raw_bundle, readme = github_upload.build_github_diagnostic_bundle(
                vehicle_id="ioniq-5-d4eb0d",
                vehicle_name="Ioniq 5",
                bundle_filename="gen5w-bundle-20261213-184000.tar.gz",
                sessions=sessions,
                archive_paths=paths,
                live_state=live_state,
                note="Test drive note",
                adb_logs=adb_logs,
                adb_status="captured 1 live file(s)",
                scrub_pii=False,
                now_ts=1797208800,
            )
            self.assertIn("Test drive note", readme)
            self.assertIn("hmgapi-homeassistant@0.1.9", readme)
            with tarfile.open(fileobj=io.BytesIO(raw_bundle), mode="r:gz") as tf:
                names = set(tf.getnames())
                self.assertIn("README.md", names)
                self.assertIn("latest_state.json", names)
                self.assertIn("archives/2026-12-13__neev__gen5w-drive-20261213-210917.tar.gz", names)
                self.assertIn("headunit-logs/hmgapi_wifi.log", names)
                wifi_raw = tf.extractfile("headunit-logs/hmgapi_wifi.log").read().decode("utf-8")
                self.assertIn("192.168.1.44", wifi_raw)

            # Scrubbed bundle strips IPs, MACs, and GPS
            scrub_bundle, _ = github_upload.build_github_diagnostic_bundle(
                vehicle_id="ioniq-5-d4eb0d",
                vehicle_name="Ioniq 5",
                bundle_filename="gen5w-bundle-20261213-184000.tar.gz",
                sessions=sessions,
                archive_paths=paths,
                live_state=live_state,
                adb_logs=adb_logs,
                scrub_pii=True,
                now_ts=1797208800,
            )
            with tarfile.open(fileobj=io.BytesIO(scrub_bundle), mode="r:gz") as tf:
                wifi_clean = tf.extractfile("headunit-logs/hmgapi_wifi.log").read().decode("utf-8")
                self.assertNotIn("192.168.1.44", wifi_clean)
                self.assertNotIn("AA:BB:CC:DD:EE:FF", wifi_clean)

            calls: list[tuple[str, str, dict | None]] = []

            def fake_req(method: str, url: str, token: str, body: dict | None = None, timeout: float = 30.0):
                calls.append((method, url, body))
                if method == "GET":
                    return 200, {"sha": "oldreadme123"}
                return 201, {
                    "content": {"html_url": "https://github.com/lemoyneiv/openlink-logs/blob/main/mock"},
                    "commit": {"sha": "abc123456789deadbeef"},
                }

            with mock.patch.object(github_upload, "_github_request_json", side_effect=fake_req):
                res = github_upload.upload_diagnostic_bundle_to_github_sync(
                    repo="lemoyneiv/openlink-logs",
                    branch="main",
                    prefix="probes",
                    token="ghp_testtoken123",
                    vehicle_id="ioniq-5-d4eb0d",
                    vehicle_name="Ioniq 5",
                    sessions=sessions,
                    archive_paths=paths,
                    live_state=live_state,
                    note="Check Park 2",
                    adb_logs=adb_logs,
                    adb_status="captured 1 live file(s)",
                    scrub_pii=False,
                    now_ts=1797208800,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["archive_count"], 1)
            self.assertEqual(res["adb_file_count"], 1)
            self.assertEqual(res["commit_sha"], "abc123456789")
            # 1 PUT for bundle + 1 GET sha + 1 PUT for README.md
            self.assertEqual([c[0] for c in calls], ["PUT", "GET", "PUT"])
            self.assertEqual(calls[2][2]["sha"], "oldreadme123")
            decoded_readme = base64.b64decode(calls[2][2]["content"]).decode("utf-8")
            self.assertIn("Check Park 2", decoded_readme)


class TestPackageAutoDetection(unittest.TestCase):
    def test_detect_nemesis_and_hmgapi_zips(self) -> None:
        import zipfile
        from custom_components.gen5w import adb_manager

        nem_buf = io.BytesIO()
        with zipfile.ZipFile(nem_buf, "w") as zf:
            zf.writestr(
                "NEMESIS.data",
                "[nemesis]\nversion=1.1\nid=hmgapi.light-vibes\nname=Light Vibes\npackage-version=0.8.0\n",
            )
            zf.writestr("scripts/postinstall.sh", "#!/bin/sh\necho ok\n")
        nem_meta = adb_manager.detect_mod_package_format("any-name.zip", nem_buf.getvalue())
        self.assertEqual(nem_meta["format"], "nemesis")
        self.assertEqual(nem_meta["id"], "hmgapi.light-vibes")
        self.assertEqual(nem_meta["name"], "Light Vibes")
        self.assertEqual(nem_meta["version"], "0.8.0")

        mod_buf = io.BytesIO()
        with zipfile.ZipFile(mod_buf, "w") as zf:
            zf.writestr(
                "mod.json",
                json.dumps({"id": "hmgapi-homeassistant", "name": "Home Assistant Bridge", "version": "0.1.13"}),
            )
        mod_meta = adb_manager.detect_mod_package_format("ha.zip", mod_buf.getvalue())
        self.assertEqual(mod_meta["format"], "hmgapi")
        self.assertEqual(mod_meta["id"], "hmgapi-homeassistant")
        self.assertEqual(mod_meta["version"], "0.1.13")

        # Fallback when zip bytes aren't a valid zip archive
        fb_nem = adb_manager.detect_mod_package_format("foo-nemesis-package.zip", b"not-a-zip")
        self.assertEqual(fb_nem["format"], "nemesis")
        fb_mod = adb_manager.detect_mod_package_format("foo.hmgapi.zip", b"not-a-zip")
        self.assertEqual(fb_mod["format"], "hmgapi")

    def test_install_mod_zip_routes_nemesis_vs_hmgapi(self) -> None:
        import zipfile
        from unittest import mock
        from custom_components.gen5w import adb_manager

        nem_buf = io.BytesIO()
        with zipfile.ZipFile(nem_buf, "w") as zf:
            zf.writestr("NEMESIS.data", "[nemesis]\nid=hmgapi.light-vibes\npackage-version=0.8.0\n")

        mod_buf = io.BytesIO()
        with zipfile.ZipFile(mod_buf, "w") as zf:
            zf.writestr("mod.json", json.dumps({"id": "eq-engine", "version": "0.8.5"}))

        core_buf = io.BytesIO()
        with zipfile.ZipFile(core_buf, "w") as zf:
            zf.writestr("NEMESIS.data", "[nemesis]\nid=hmgapi\npackage-version=1.97.8\n")

        ran_cmds: list[str] = []

        class FakeAdb:
            def __init__(self, host: str, port: int, timeout: float = 60.0) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def push_bytes(self, remote_path: str, content: bytes, mode: int = 0o644) -> None:
                return None

            async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                ran_cmds.append(cmd)
                return "ok installed"

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", FakeAdb):
            res_nem = asyncio.run(
                adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "light-vibes.zip", nem_buf.getvalue())
            )
            res_mod = asyncio.run(
                adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "eq-engine.hmgapi.zip", mod_buf.getvalue())
            )
            res_core = asyncio.run(
                adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "hmgapi-2.0.0-alpha.8-nemesis.zip", core_buf.getvalue())
            )

        self.assertEqual(res_nem["package_format"], "nemesis")
        self.assertEqual(res_nem["package_id"], "hmgapi.light-vibes")
        self.assertFalse(res_nem["reboot_recommended"])
        self.assertIn("hmgapid", ran_cmds[0])
        self.assertIn("nemesis", ran_cmds[0])
        self.assertIn("--update", ran_cmds[0])
        self.assertNotIn("HMGAPI_WITH_NEMESIS=1", ran_cmds[0])

        self.assertEqual(res_mod["package_format"], "hmgapi")
        self.assertEqual(res_mod["package_id"], "eq-engine")
        self.assertIn("engine install", ran_cmds[1])

        self.assertEqual(res_core["package_format"], "nemesis")
        self.assertEqual(res_core["package_id"], "hmgapi")
        self.assertTrue(res_core["reboot_recommended"])
        self.assertIn("HMGAPI_WITH_NEMESIS=1", ran_cmds[2])
        self.assertIn('"$H" sh', ran_cmds[2])


class TestEvAnalyticsAndDataCleanup(unittest.TestCase):
    def test_gps_outlier_filter_and_minus40_sentinel(self) -> None:
        from custom_components.gen5w import store

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            summary = json.dumps({"segmentId": "20261216-130537-test", "kind": "drive", "tripKm": 21.0, "durationSec": 1200}).encode()
            ti = tarfile.TarInfo("summary.json")
            ti.size = len(summary)
            tf.addfile(ti, io.BytesIO(summary))

            rows = [
                # Cold-boot Fountain Valley CA default HQ + -40C CAN sentinel
                {"k": "ev", "t": 1797424967000, "lat": 33.69, "lon": -117.8833, "outC": -40.0, "hvSoc": 80.0, "kwhSum": 50.0, "soc12v": 85},
                # Real Illinois route points + real outside temp
                {"k": "ev", "t": 1797424973000, "lat": 42.3951, "lon": -88.1609, "outC": -7.0, "hvSoc": 79.0, "kwhSum": 49.0, "soc12v": 83},
                {"k": "ev", "t": 1797425000000, "lat": 42.4050, "lon": -88.1400, "outC": -6.0, "hvSoc": 77.0, "kwhSum": 47.5, "soc12v": 84},
                {"k": "ev", "t": 1797425060000, "lat": 42.4688, "lon": -87.9993, "outC": -5.0, "hvSoc": 73.5, "kwhSum": 45.2, "soc12v": 83},
            ]
            nd = ("\n".join(json.dumps(r) for r in rows) + "\n").encode()
            ti2 = tarfile.TarInfo("driving.ndjson")
            ti2.size = len(nd)
            tf.addfile(ti2, io.BytesIO(nd))

        parsed = store.parse_telemetry_archive(buf.getvalue(), include_full_logs=False)
        self.assertEqual(len(parsed["gps_track"]), 3)
        self.assertAlmostEqual(parsed["gps_track"][0]["lat"], 42.3951, places=3)
        self.assertAlmostEqual(parsed["avg_outside_temp_c"], -6.0, places=1)

    def test_pre_rtc_timestamp_backfill_and_gen3_power_series(self) -> None:
        from custom_components.gen5w import store

        pre_rtc_2015 = 1420104604000  # 2015-01-01 cold boot before RTC sync
        ended_2026 = 1797510600000  # 2026-12-17
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            summary = json.dumps(
                {
                    "segmentId": "20150101-093004-abcd",
                    "kind": "drive",
                    "startedWallMs": pre_rtc_2015,
                    "endedWallMs": ended_2026,
                    "durationSec": 600,
                    "driveDigest": {
                        "tripKm": 12.5,
                        "energyUsedKwh": 2.5,
                        "hvSocStart": 78.0,
                        "hvSocEnd": 74.5,
                        "maxSpeedKmh": 88.4,
                    },
                }
            ).encode()
            ti = tarfile.TarInfo("summary.json")
            ti.size = len(summary)
            tf.addfile(ti, io.BytesIO(summary))

            events_nd = (json.dumps({"t": pre_rtc_2015, "ev": "SEGMENT_START"}) + "\n").encode()
            ti_ev = tarfile.TarInfo("events.ndjson")
            ti_ev.size = len(events_nd)
            tf.addfile(ti_ev, io.BytesIO(events_nd))

            rows = [
                # Early pre-RTC sample must NOT pollute HA Long-Term Statistics with 2015 timestamp
                {"k": "ev", "t": pre_rtc_2015 + 1000, "hvSoc": 78.0, "soc12v": 89, "drvKw": 14.2, "acW": 840, "htrW": 0, "auxW": 230},
                # Post-RTC synced sample
                {"k": "ev", "t": ended_2026 - 5000, "hvSoc": 74.5, "soc12v": 91, "drvKw": -8.4, "acW": 620, "htrW": 350, "auxW": 240},
            ]
            nd = ("\n".join(json.dumps(r) for r in rows) + "\n").encode()
            ti2 = tarfile.TarInfo("driving.ndjson")
            ti2.size = len(nd)
            tf.addfile(ti2, io.BytesIO(nd))

        parsed = store.parse_telemetry_archive(buf.getvalue(), include_full_logs=False)
        self.assertEqual(parsed["started_ms"], ended_2026 - 600_000)
        self.assertEqual(parsed["ended_ms"], ended_2026)
        self.assertAlmostEqual(parsed["distance_km"], 12.5, places=2)
        self.assertAlmostEqual(parsed["energy_used_kwh"], 2.5, places=2)
        self.assertEqual(len(parsed["stat_samples"]), 1)
        self.assertEqual(parsed["stat_samples"][0]["timestamp_ms"], ended_2026 - 5000)
        self.assertEqual(parsed["series"][0]["kw"], 14.2)
        self.assertEqual(parsed["series"][0]["ac_w"], 840.0)
        self.assertEqual(parsed["series"][0]["aux_w"], 230.0)
        self.assertEqual(parsed["series"][1]["kw"], -8.4)
        self.assertEqual(parsed["series"][1]["htr_w"], 350.0)

    def test_stitching_midnight_meter_and_rollups(self) -> None:
        from custom_components.gen5w import analytics, store

        now_s = 1797440000.0
        base_ms = int((now_s - 3600 * 10) * 1000)
        records = [
            {
                "id": "drv-1",
                "kind": "drive",
                "started_ms": base_ms,
                "ended_ms": base_ms + 1800_000,
                "duration_sec": 1800,
                "distance_km": 16.0,
                "distance_mi": 9.94,
                "energy_used_kwh": 4.0,
                "hv_soc_start": 80.0,
                "hv_soc_end": 72.0,
                "max_speed_kmh": 100.0,
                "avg_outside_temp_c": 2.0,
                "pack_temp_min_c": 4.0,
                "min_12v_soc": 84,
            },
            {
                "id": "drv-2",
                "kind": "drive",
                "started_ms": base_ms + 1805_000,
                "ended_ms": base_ms + 2205_000,
                "duration_sec": 400,
                "distance_km": 4.0,
                "distance_mi": 2.49,
                "energy_used_kwh": 1.0,
                "hv_soc_start": 72.0,
                "hv_soc_end": 70.0,
                "max_speed_kmh": 70.0,
                "avg_outside_temp_c": 2.0,
                "pack_temp_min_c": 5.0,
                "min_12v_soc": 86,
            },
            {
                "id": "chg-1",
                "kind": "charge",
                "started_ms": base_ms + 5000_000,
                "ended_ms": base_ms + 12200_000,
                "duration_sec": 7200,
                "energy_added_kwh": 15.0,
                "max_charge_kw": 9.5,
                "hv_soc_start": 40.0,
                "hv_soc_end": 60.0,
                "avg_outside_temp_c": -2.0,
                "min_12v_soc": 86,
            },
            {
                "id": "chg-2",
                "kind": "charge",
                "started_ms": base_ms + 12210_000,
                "ended_ms": base_ms + 15810_000,
                "duration_sec": 3600,
                "energy_added_kwh": 10.0,
                "max_charge_kw": 9.5,
                "hv_soc_start": 60.0,
                "hv_soc_end": 75.0,
                "avg_outside_temp_c": -2.0,
                "min_12v_soc": 88,
            },
        ]

        trips = analytics.stitch_drive_sessions(records)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["segment_count"], 2)
        self.assertAlmostEqual(trips[0]["distance_km"], 20.0, places=2)
        self.assertAlmostEqual(trips[0]["energy_used_kwh"], 5.0, places=2)
        self.assertEqual(trips[0]["hv_soc_start"], 80.0)
        self.assertEqual(trips[0]["hv_soc_end"], 70.0)
        self.assertEqual(trips[0]["speed_class"], "highway")

        charges = analytics.stitch_charge_sessions(records)
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["segment_count"], 2)
        self.assertAlmostEqual(charges[0]["energy_added_kwh"], 25.0, places=2)
        self.assertEqual(charges[0]["hv_soc_start"], 40.0)
        self.assertEqual(charges[0]["hv_soc_end"], 75.0)

        # Midnight reset + Emporia rounding jitter: 5.0 -> 12.0 -> 11.98 (jitter ignored) -> 0.0 -> 8.5 = 15.5 kWh
        pts = [(100.0, 5.0), (200.0, 12.0), (250.0, 11.98), (300.0, 0.0), (400.0, 8.5)]
        delta = analytics._integrate_monotonic_energy_delta(pts, 100.0, 400.0)
        self.assertAlmostEqual(delta, 15.5, places=2)

        class FakeStore:
            def list_sessions(self, limit: int = 500):
                return list(reversed(records))

        rm = analytics.compute_rollup_metrics(
            FakeStore(),
            {"vehicle": {"soc_12v": 81}},
            delivery_cents=7.5,
            current_supply_cents=2.5,
            now_ts=now_s,
        )
        self.assertAlmostEqual(rm["distance_30d_mi"], 12.4, places=1)
        self.assertAlmostEqual(rm["avg_efficiency_30d_mi_kwh"], 2.49, places=2)
        self.assertEqual(rm["effective_rate_cents"], 10.0)
        self.assertEqual(rm["min_12v_7d_pct"], 81)
        self.assertGreater(rm["est_driving_cost_30d_usd"], 0.5)

    def test_keep_awake_timer_and_persistent_action_log(self) -> None:
        import time

        async def _scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                hass = _FakeHass()
                entry = _FakeEntry(
                    {
                        CONF_VEHICLE_ID: "ioniq5-polish",
                        CONF_VEHICLE_NAME: "Ioniq 5",
                        CONF_HA_URL: "https://ha.home.example.com",
                        CONF_SCOPED_TOKEN: "gha1_polishtok",
                    }
                )
                coord = coordinator.Gen5wVehicleCoordinator(hass, entry, Path(tmp))

                # Queue a command while asleep, then cancel it
                q1 = await coord.async_send_or_queue_command("lock", source="Sidebar")
                self.assertEqual(q1["dispatched"], "queued_for_next_wake")
                self.assertEqual(len(coord.queued_commands), 1)
                self.assertTrue(await coord.async_cancel_queued_command(q1["id"]))
                self.assertEqual(len(coord.queued_commands), 0)
                self.assertEqual(coord.action_log[-1]["status"], "cancelled")

                # Queue keep_awake(45m), connect car, receive ACK -> starts keep_awake_until_ts
                q2 = await coord.async_send_or_queue_command("keep_awake", {"minutes": 45}, source="Sidebar")
                ws = _FakeWs()
                await coord.attach_websocket(ws)
                self.assertTrue(any(e["action"] == "wifi_connected" for e in coord.action_log))

                await coord.handle_ws_message({"type": "command_ack", "id": q2["id"], "ok": True, "message": "Held 45m"})
                self.assertGreater(coord.keep_awake_until_ts, time.time() + 40 * 60)
                matched = [e for e in coord.action_log if e.get("command_id") == q2["id"]]
                self.assertEqual(matched[-1]["status"], "ok")
                self.assertEqual(matched[-1]["detail"], "Held 45m")

                # Reload coordinator from disk -> persists action_log & keep_awake_until_ts
                coord2 = coordinator.Gen5wVehicleCoordinator(hass, entry, Path(tmp))
                self.assertGreater(coord2.keep_awake_until_ts, time.time() + 40 * 60)
                self.assertGreaterEqual(len(coord2.action_log), 3)

                # sleep_now clears timer live
                await coord.async_send_or_queue_command("sleep_now", source="Sidebar")
                self.assertEqual(coord.keep_awake_until_ts, 0.0)

                # Disconnect logs wifi_disconnected
                coord.detach_websocket(ws)
                self.assertEqual(coord.action_log[-1]["action"], "wifi_disconnected")

        asyncio.run(_scenario())

        panel_js = (REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-panel.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("keep-awake-pill", panel_js)
        self.assertIn("_bindChartHover", panel_js)
        self.assertIn("btn-soc-zoom", panel_js)
        self.assertIn("data-cancel-qid", panel_js)


if __name__ == "__main__":
    unittest.main()
