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

from custom_components.gen5w import adb_manager, analytics, battery_12v, coordinator, scrub, statistics, store  # noqa: E402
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
                                elif "SIZE=$SZ MD5=$MD" in sh_cmd:
                                    import hashlib as _hl
                                    last_data = next(reversed(pushed_files.values()), b"")
                                    out = f"SIZE={len(last_data)} MD5={_hl.md5(last_data).hexdigest()}\n".encode("utf-8")
                                elif ".md" in sh_cmd and "echo YES" in sh_cmd:
                                    out = b"\n"
                                elif "version" in sh_cmd:
                                    out = b"hmgapid 2.0.0-alpha.8\n"
                                else:
                                    out = b"OK\n"
                                if "__GEN5W_RC__=" in sh_cmd:
                                    out += b"__GEN5W_RC__=0\n"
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

        # Corrupt / non-zip bytes must be rejected before touching ADB
        fb_nem = adb_manager.detect_mod_package_format("foo-nemesis-package.zip", b"not-a-zip")
        self.assertFalse(fb_nem["valid"])
        self.assertEqual(fb_nem["format"], "invalid")
        fb_mod = adb_manager.detect_mod_package_format("foo.hmgapi.zip", b"not-a-zip")
        self.assertFalse(fb_mod["valid"])
        self.assertEqual(fb_mod["format"], "invalid")

    def test_install_mod_zip_routes_nemesis_vs_hmgapi(self) -> None:
        import zipfile
        from unittest import mock
        from custom_components.gen5w import adb_manager

        nem_buf = io.BytesIO()
        with zipfile.ZipFile(nem_buf, "w") as zf:
            zf.writestr("NEMESIS.data", "[nemesis]\nid=hmgapi.light-vibes\npackage-version=0.8.0\n")

        mod_buf = io.BytesIO()
        with zipfile.ZipFile(mod_buf, "w") as zf:
            zf.writestr("mod.json", json.dumps({"id": "eq-engine", "version": "0.8.6"}))

        core_buf = io.BytesIO()
        with zipfile.ZipFile(core_buf, "w") as zf:
            zf.writestr("NEMESIS.data", "[nemesis]\nid=hmgapi\npackage-version=1.97.8\n")
            zf.writestr("payload/VERSION", "2.0.0-alpha.8\n")
            zf.writestr("payload/BUILD", "3138d6b4 2026-12-17\n")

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
                if "journal.json" in cmd:
                    return "OK\n"
                if "__GEN5W_RC__=" in cmd:
                    return "ok installed\n__GEN5W_RC__=0\n"
                return "ok installed\n"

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

        self.assertTrue(res_nem["ok"])
        self.assertEqual(res_nem["package_format"], "nemesis")
        self.assertEqual(res_nem["package_id"], "hmgapi.light-vibes")
        self.assertFalse(res_nem["reboot_recommended"])
        nem_cmd = next(c for c in ran_cmds if "nemesis" in c and "HMGAPI_WITH_NEMESIS" not in c)
        self.assertIn("hmgapid", nem_cmd)
        self.assertIn("--update --force --accept-risk", nem_cmd)
        self.assertIn("nemesis-d root -c", nem_cmd)

        self.assertTrue(res_mod["ok"])
        self.assertEqual(res_mod["package_format"], "hmgapi")
        self.assertEqual(res_mod["package_id"], "eq-engine")
        self.assertTrue(any("journal.json" in c for c in ran_cmds))
        self.assertTrue(any("engine install" in c for c in ran_cmds))
        self.assertTrue(any("engine apply --gear-unknown-ok" in c for c in ran_cmds))

        self.assertTrue(res_core["ok"])
        self.assertEqual(res_core["package_format"], "nemesis")
        self.assertEqual(res_core["package_id"], "hmgapi")
        self.assertEqual(res_core["package_version"], "2.0.0-alpha.8 (3138d6b4)")
        self.assertTrue(res_core["reboot_recommended"])
        core_cmd = next(c for c in ran_cmds if "HMGAPI_WITH_NEMESIS=1" in c)
        self.assertIn("HMGAPI_SOURCE=adb", core_cmd)
        self.assertIn('"$H" sh', core_cmd)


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


class TestAdbModManagerTier1And2(unittest.TestCase):
    @staticmethod
    def _make_zip(entries: dict[str, bytes | str]) -> bytes:
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
        return buf.getvalue()

    def test_shell_rc_sentinel_and_mod_app_warnings(self) -> None:
        self.assertEqual(adb_manager.parse_shell_rc("hello\r\n__GEN5W_RC__=0\r\n"), (0, "hello"))
        self.assertEqual(adb_manager.parse_shell_rc("refused: not in P\n__GEN5W_RC__=75\n"), (75, "refused: not in P"))
        self.assertEqual(adb_manager.parse_shell_rc("inline__GEN5W_RC__=2"), (2, "inline"))
        self.assertEqual(adb_manager.parse_shell_rc("truncated output"), (None, "truncated output"))

        out = "apps: ok\napps: WARNING: dev.foo didn't install: INSTALL_FAILED_VERSION_DOWNGRADE\ndone\n"
        warns = adb_manager.extract_mod_app_warnings(out)
        self.assertEqual(len(warns), 1)
        self.assertIn("INSTALL_FAILED_VERSION_DOWNGRADE", warns[0])

    def test_version_comparison_and_prereleases(self) -> None:
        self.assertTrue(adb_manager.version_is_newer("0.1.14", "0.1.13"))
        self.assertFalse(adb_manager.version_is_newer("0.1.12", "0.1.14"))
        self.assertFalse(adb_manager.version_is_newer("0.1.14", "0.1.14"))
        self.assertTrue(adb_manager.version_is_newer("2.0.0", "2.0.0-alpha.8"))
        self.assertTrue(adb_manager.version_is_newer("2.0.0-beta.1", "2.0.0-alpha.8 (3138d6b4)"))
        self.assertEqual(adb_manager.compare_versions("v2.0.0-alpha.8 (abc)", "2.0.0-alpha.8"), 0)

    def test_inspect_unwrap_and_reject_matrix(self) -> None:
        inner_mod = self._make_zip(
            {
                "mod.json": json.dumps(
                    {
                        "id": "synesthesia",
                        "name": "Synesthesia",
                        "version": "0.9.2",
                        "services": [
                            {"name": "lights", "start": "boot", "restart": True},
                            {"name": "cleanup", "start": "boot", "restart": False},
                            {"name": "screenshot", "start": "manual", "restart": False},
                        ],
                    }
                ),
                "META-HMGAPI/manifest.json": json.dumps({"uuid": "5aa22839-7070-8177-9660-14941b7463c5"}),
                "META-HMGAPI/signature": b"sig",
            }
        )
        # Single-package HMGAPI USB wrapper preserves outer filename and only lists restart=true services
        hmg_usb = self._make_zip({"HMGAPI/updates/synesthesia-v0.9.2.zip": inner_mod})
        m_usb = adb_manager.inspect_mod_package("synesthesia-v0.9.2-hmgapi-usb.zip", hmg_usb)
        self.assertTrue(m_usb["valid"])
        self.assertEqual(m_usb["format"], "hmgapi")
        self.assertEqual(m_usb["filename"], "synesthesia-v0.9.2-hmgapi-usb.zip")
        self.assertEqual(m_usb["unwrapped_from"], ["hmgapi-usb"])
        self.assertEqual(m_usb["restart_services"], ["lights"])
        self.assertTrue(m_usb["signed"])
        self.assertFalse(m_usb["reboot_recommended"])

        # Double-wrapped NEMESIS USB -> stock NEMESIS wrapper -> unwraps straight to hmgapi
        stock_pre = "\n".join(adb_manager._STOCK_PREINSTALL_LINES) + "\n"
        nem_pkg = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nid=hmgapi.synesthesia\npackage-version=0.9.2\n",
                "mod/id": "synesthesia\n",
                "mod/package.zip": inner_mod,
                "scripts/preinstall.sh": stock_pre,
            }
        )
        nem_usb = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\ntype=install\npath=packages/hmgapi.synesthesia.zip\n",
                "packages/hmgapi.synesthesia.zip": nem_pkg,
            }
        )
        m_dbl = adb_manager.detect_mod_package_format("syn-nemesis-usb.zip", nem_usb)
        self.assertTrue(m_dbl["valid"])
        self.assertEqual(m_dbl["format"], "hmgapi")
        self.assertEqual(m_dbl["unwrapped_from"], ["nemesis-usb", "nemesis-wrapper"])

        # Custom preinstall.sh (e.g. Synesthesia vault/key migration) must NOT be unwrapped past NEMESIS
        custom_pkg = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nid=hmgapi.synesthesia\npackage-version=0.9.2\n",
                "mod/id": "synesthesia\n",
                "mod/package.zip": inner_mod,
                "scripts/preinstall.sh": stock_pre + "echo migrating\n",
            }
        )
        m_custom = adb_manager.detect_mod_package_format("syn-custom.zip", custom_pkg)
        self.assertTrue(m_custom["valid"])
        self.assertEqual(m_custom["format"], "nemesis")
        self.assertTrue(m_custom["has_custom_preinstall"])
        self.assertEqual(m_custom["restart_services"], ["lights"])

        # HMG-API core USB folder archive ALSO containing HMGAPI/updates/aa-dpi.zip must be rejected as core folder
        core_usb = self._make_zip(
            {
                "HMGAPI/install/payload/VERSION": "2.0.0-alpha.8\n",
                "HMGAPI/install/payload/install.sh": "#!/bin/sh\n",
                "HMGAPI/updates/aa-dpi-0.3.0.zip": inner_mod,
            }
        )
        m_core_usb = adb_manager.detect_mod_package_format("hmgapi-2.0.0-alpha.8-usb.zip", core_usb)
        self.assertFalse(m_core_usb["valid"])
        self.assertEqual(m_core_usb["format"], "hmgapi-core-folder")

        # NEMESIS list, execute, and SDK zips rejected before ADB
        nem_list = self._make_zip({"NEMESIS.data": "[nemesis]\ntype=list\n[package.0]\npath=packages/hmgapi.zip\n"})
        self.assertEqual(adb_manager.detect_mod_package_format("store.zip", nem_list)["format"], "nemesis-list")
        nem_exec = self._make_zip({"NEMESIS.data": "[nemesis]\ntype=execute\n"})
        self.assertEqual(adb_manager.detect_mod_package_format("suite.zip", nem_exec)["format"], "nemesis-execute")
        sdk_zip = self._make_zip({"bin/mkmodpkg.sh": "#!/bin/sh\n"})
        self.assertFalse(adb_manager.detect_mod_package_format("sdk.zip", sdk_zip)["valid"])

        # eq-engine/boot & hooks trigger reboot_recommended
        eq_zip = self._make_zip(
            {
                "mod.json": json.dumps(
                    {
                        "id": "eq-engine",
                        "version": "0.8.6",
                        "services": [{"name": "boot", "start": "boot", "restart": True}],
                    }
                )
            }
        )
        m_eq = adb_manager.detect_mod_package_format("eq.hmgapi.zip", eq_zip)
        self.assertEqual(m_eq["restart_services"], [])
        self.assertTrue(m_eq["reboot_recommended"])

        hook_zip = self._make_zip({"mod.json": json.dumps({"id": "aa-dpi", "version": "0.3.0", "hooks": [{"x": 1}]})})
        self.assertTrue(adb_manager.detect_mod_package_format("aa.hmgapi.zip", hook_zip)["reboot_recommended"])

        # Annotation against installed_mods
        ann = adb_manager.annotate_package_with_installed(
            m_eq, {"mods": {"eq-engine": {"version": "0.8.5", "enabled": True}}}
        )
        self.assertEqual(ann["version_relation"], "upgrade")
        self.assertEqual(ann["installed_version"], "0.8.5")

    def test_batch_install_single_apply_failures_and_journal_block(self) -> None:
        from unittest import mock

        mod_a = self._make_zip(
            {
                "mod.json": json.dumps(
                    {
                        "id": "synesthesia",
                        "version": "0.9.2",
                        "services": [{"name": "lights", "start": "boot", "restart": True}],
                    }
                )
            }
        )
        mod_b = self._make_zip(
            {
                "mod.json": json.dumps(
                    {
                        "id": "hmgapi-homeassistant",
                        "version": "0.1.15",
                        "services": [{"name": "daemon", "start": "boot", "restart": True}],
                    }
                )
            }
        )

        # 1. Batch success: 1 shared engine apply, --force/--any-car after zip, both services restarted
        cmds: list[str] = []

        class OkAdb:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return None
            async def push_bytes(self, *a, **kw): return None
            async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                cmds.append(cmd)
                if "journal.json" in cmd:
                    return "OK\n"
                if "engine apply" in cmd:
                    return "applied\napps: WARNING: dev.x didn't install: INSTALL_FAILED_VERSION_DOWNGRADE\n__GEN5W_RC__=0\n"
                return "ok\n__GEN5W_RC__=0\n"

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", OkAdb):
            res = asyncio.run(
                adb_manager.install_mod_zips_batch_over_adb(
                    "192.168.1.44", 5555, [("syn.hmgapi.zip", mod_a), ("mod-update.zip", mod_b)],
                    force=True, any_car=True,
                )
            )
        self.assertTrue(res["ok"])
        apply_cmds = [c for c in cmds if "engine apply" in c]
        self.assertEqual(len(apply_cmds), 1)
        self.assertIn("--gear-unknown-ok", apply_cmds[0])
        self.assertIn("--force", apply_cmds[0])
        inst_cmds = [c for c in cmds if "engine install" in c]
        self.assertEqual(len(inst_cmds), 2)
        self.assertTrue(all("--force --any-car" in c for c in inst_cmds))
        self.assertEqual(set(res["restarted_services"]), {"synesthesia/lights", "hmgapi-homeassistant/daemon"})
        self.assertTrue(any("INSTALL_FAILED_VERSION_DOWNGRADE" in w for w in res["warnings"]))
        self.assertTrue(any("META-HMGAPI signature" in w for w in res["warnings"]))

        # 2. Failed apply must return ok=False (not silent false-success)
        class FailApplyAdb(OkAdb):
            async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                if "journal.json" in cmd:
                    return "OK\n"
                if "engine apply" in cmd:
                    return "refused: not in P\n__GEN5W_RC__=75\n"
                return "ok\n__GEN5W_RC__=0\n"

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", FailApplyAdb):
            bad = asyncio.run(adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "syn.hmgapi.zip", mod_a))
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["exit_code"], 75)
        self.assertIn("Park", bad["error"])

        # 3. Missing sentinel must return ok=False
        class NoSentinelAdb(OkAdb):
            async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                return "OK\n" if "journal.json" in cmd else "partial output without sentinel"

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", NoSentinelAdb):
            nosent = asyncio.run(adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "syn.hmgapi.zip", mod_a))
        self.assertFalse(nosent["ok"])
        self.assertEqual(nosent["exit_code"], -1)

        # 4. Pending journal.json blocks install before push
        pushed: list[str] = []

        class JournalAdb(OkAdb):
            async def push_bytes(self, rp: str, *a, **kw):
                pushed.append(rp)
            async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                return "PENDING\n" if "journal.json" in cmd else "ok\n__GEN5W_RC__=0\n"

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", JournalAdb):
            jres = asyncio.run(adb_manager.install_mod_zip_over_adb("192.168.1.44", 5555, "syn.hmgapi.zip", mod_a))
        self.assertFalse(jres["ok"])
        self.assertEqual(jres["stage"], "preflight")
        self.assertEqual(pushed, [])

    def test_push_and_verify_mismatch_and_reboot_and_screenshots_and_services(self) -> None:
        from unittest import mock

        client = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555)
        removed: list[str] = []

        async def _fake_push(*a, **kw): return None

        async def _bad_md5_shell(cmd: str, timeout: float = 30.0) -> str:
            if cmd.startswith("rm -f"):
                removed.append(cmd)
                return ""
            return "SIZE=4 MD5=00000000000000000000000000000000\n"

        with mock.patch.object(client, "push_bytes", _fake_push), mock.patch.object(client, "shell", _bad_md5_shell):
            with self.assertRaises(adb_manager.Gen5wAdbError):
                asyncio.run(client.push_and_verify("/data/local/tmp/x.zip", b"abcd"))
        self.assertTrue(removed)

        # Reboot exit 75 / 76 / mid-reboot disconnect
        for mode, expect_ok, expect_key in (("75", False, "not_in_park"), ("76", False, "gear_unknown"), ("drop", True, None)):
            class RebAdb:
                def __init__(self, *a, **kw): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return None
                async def shell_checked(self, cmd: str, timeout: float = 15.0):
                    if mode == "drop":
                        raise ConnectionResetError("peer reset")
                    return int(mode), "not restarting: the car isn't in P"

            with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", RebAdb):
                rr = asyncio.run(adb_manager.reboot_headunit_over_adb("127.0.0.1", 5555))
            self.assertEqual(rr["ok"], expect_ok)
            if expect_key:
                self.assertTrue(rr.get(expect_key))

        # Screenshot path allowlist
        self.assertTrue(adb_manager.is_allowed_screenshot_path("/dev/synesthesia-screenshots/shot_1.png"))
        self.assertTrue(adb_manager.is_allowed_screenshot_path("/storage/usb0/DashcamFootage/fitcamx_1.PNG"))
        self.assertFalse(adb_manager.is_allowed_screenshot_path("/dev/synesthesia-screenshots/../etc/passwd.png"))
        self.assertFalse(adb_manager.is_allowed_screenshot_path("/dev/synesthesia-screenshots/.part.png"))
        self.assertFalse(adb_manager.is_allowed_screenshot_path("/data/hmgapi/config.json"))
        self.assertFalse(adb_manager.is_allowed_screenshot_path("/dev/synesthesia-screenshots/sub/a.png"))

        # Services output parser handles UTF-8 BOM and CRLF
        svcs = adb_manager.parse_services_output("\ufeffhmgapi-homeassistant daemon running 285 0\r\neq-engine boot running 196 1\r\n")
        self.assertEqual(len(svcs), 2)
        self.assertEqual(svcs[0], {"mod": "hmgapi-homeassistant", "name": "daemon", "state": "running", "pid": 285, "restarts": 0})
        self.assertEqual(svcs[1]["restarts"], 1)

        # Diagnostic log pull prefers hmgapid sh over hardcoded nemesis root -c
        diag_cmds: list[str] = []

        class DiagAdb:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return None
            async def shell(self, cmd: str, timeout: float = 20.0) -> str:
                diag_cmds.append(cmd)
                return ""

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", DiagAdb):
            asyncio.run(adb_manager.pull_diagnostic_logs_over_adb("127.0.0.1", 5555))
        self.assertTrue(any('"$H" sh' in c for c in diag_cmds))
        self.assertFalse(any(c.startswith("nemesis root -c") for c in diag_cmds))

    def test_github_release_prerelease_selection(self) -> None:
        from unittest import mock

        releases_payload = [
            {"tag_name": "v0.1.15-draft", "draft": True, "prerelease": True, "assets": []},
            {
                "tag_name": "v0.1.13",
                "draft": False,
                "prerelease": True,
                "html_url": "https://github.com/lemoyneiv/hmgapi-homeassistant/releases/tag/v0.1.13",
                "assets": [{"name": "hmgapi-homeassistant-v0.1.13.hmgapi.zip", "browser_download_url": "https://example/0.1.13.zip"}],
            },
        ]
        latest_payload = {
            "tag_name": "v0.1.12",
            "draft": False,
            "prerelease": False,
            "assets": [{"name": "hmgapi-homeassistant-v0.1.12.hmgapi.zip", "browser_download_url": "https://example/0.1.12.zip"}],
        }

        class _Resp:
            def __init__(self, obj): self._obj = obj
            def __enter__(self): return self
            def __exit__(self, *a): return None
            def read(self): return json.dumps(self._obj).encode("utf-8")

        def _fake_urlopen(req, timeout=10):
            return _Resp(latest_payload if req.full_url.endswith("/latest") else releases_payload)

        with mock.patch("urllib.request.urlopen", _fake_urlopen):
            r_pre = adb_manager.fetch_latest_github_release_sync(include_prereleases=True)
            r_stable = adb_manager.fetch_latest_github_release_sync(include_prereleases=False)
        self.assertEqual(r_pre["version"], "0.1.13")
        self.assertTrue(r_pre["prerelease"])
        self.assertEqual(r_stable["version"], "0.1.12")
        self.assertFalse(r_stable["prerelease"])

    def test_coordinator_staging_queue_and_auto_wake_and_panel_contracts(self) -> None:
        from unittest import mock

        mod_ok = self._make_zip({"mod.json": json.dumps({"id": "synesthesia", "version": "0.9.2"})})
        mod_usb = self._make_zip({"HMGAPI/updates/synesthesia-v0.9.2.zip": mod_ok})
        mod_fail = self._make_zip({"mod.json": json.dumps({"id": "other-mod", "version": "1.0.0"})})

        async def _scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                hass = _FakeHass()
                entry = _FakeEntry(
                    {
                        CONF_VEHICLE_ID: "ev-stage",
                        CONF_VEHICLE_NAME: "Ioniq 5",
                        CONF_HA_URL: "https://ha.local",
                        CONF_SCOPED_TOKEN: "tok",
                    },
                    options={"car_ip": "192.168.1.44", "auto_install_staged": True},
                )
                coord = coordinator.Gen5wVehicleCoordinator(hass, entry, Path(tmp), defer_io=True)
                await coord.async_initialize()
                # Staging dir not created until something is staged
                self.assertFalse(coord.staging_dir.exists())

                # Stage v0.9.1 then v0.9.2 (wrapped in hmgapi-usb) -> deduplicates by id
                mod_old = self._make_zip({"mod.json": json.dumps({"id": "synesthesia", "version": "0.9.1"})})
                await coord.async_stage_package("syn-0.9.1.hmgapi.zip", mod_old)
                await coord.async_stage_package("syn-0.9.2-hmgapi-usb.zip", mod_usb)
                # Drop a second zip straight into the staging directory (Neon folder workflow)
                (coord.staging_dir / "other-1.0.0.hmgapi.zip").write_bytes(mod_fail)
                items = await coord.async_refresh_staged_packages()
                self.assertEqual(len(items), 2)
                self.assertEqual({i["id"] for i in items}, {"synesthesia", "other-mod"})
                syn_item = next(i for i in items if i["id"] == "synesthesia")
                self.assertEqual(syn_item["version"], "0.9.2")

                # Auto-wake trigger fires only when adb_active=True and not driving
                scheduled: list = []
                hass.async_create_task = lambda coro: (scheduled.append(coro), coro.close())
                coord._maybe_schedule_auto_staged_install({"network": {"adb_active": False}, "vehicle": {"power_mode": "parked"}})
                self.assertEqual(len(scheduled), 0)
                coord._maybe_schedule_auto_staged_install({"network": {"adb_active": True}, "vehicle": {"power_mode": "driving"}})
                self.assertEqual(len(scheduled), 0)
                coord._maybe_schedule_auto_staged_install({"network": {"adb_active": True}, "vehicle": {"power_mode": "dark_standby"}})
                self.assertEqual(len(scheduled), 1)

                # Partial install: synesthesia (unwrapped from USB wrapper) succeeds and is removed; other-mod fails and stays
                async def _fake_batch(host, port, payloads, **kw):
                    results = []
                    for fn, _raw in payloads:
                        if "syn" in fn:
                            results.append({"ok": True, "filename": fn, "package_id": "synesthesia", "package_version": "0.9.2"})
                        else:
                            results.append({"ok": False, "filename": fn, "package_id": "other-mod", "error": "wrong key"})
                    return {"ok": False, "stage": "install", "results": results, "reboot_recommended": False, "reboot_reasons": [], "restarted_services": []}

                with mock.patch.object(coordinator, "install_mod_zips_batch_over_adb", _fake_batch):
                    inst_res = await coord.async_install_staged_packages()
                self.assertEqual(inst_res["installed_count"], 1)
                self.assertEqual(inst_res["failed_count"], 1)
                remaining = await coord.async_refresh_staged_packages()
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0]["id"], "other-mod")
                self.assertIn("wrong key", remaining[0]["last_error"])

                # Remove remaining staged package
                self.assertTrue(await coord.async_remove_staged_package(remaining[0]["staged_id"]))
                self.assertEqual(await coord.async_refresh_staged_packages(), [])

        asyncio.run(_scenario())

        panel_js = (REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-panel.js").read_text(encoding="utf-8")
        for needle in (
            "/api/gen5w/admin/adb_upload/",
            "new FormData()",
            "_readJsonSafe(",
            "_adbIpDraft",
            "installed_mods",
            "_isAdmin(",
            'ev.target.value = ""',
            "adb_screenshot",
            "Gen5W Suite (core +",
            "[SKIP]",
            "gen5w-suite-*-usb.zip",
        ):
            self.assertIn(needle, panel_js)

    def test_universal_usb_custom_postinstall_and_incremental_suite(self) -> None:
        import hashlib
        from unittest import mock

        inner_mod = self._make_zip(
            {
                "mod.json": json.dumps(
                    {
                        "id": "fitcamx-gen5w",
                        "name": "FITCAMX",
                        "version": "1.1.3",
                        "services": [{"name": "rearcam", "start": "boot", "restart": True}],
                    }
                ),
                "META-HMGAPI/manifest.json": json.dumps({"uuid": "7abe7eda-b784-851a-bb6e-91cb0294bdf1"}),
                "META-HMGAPI/signature": b"sig",
            }
        )
        standalone_nem = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nid=fitcamx.gen5w\nname=FITCAMX\npackage-version=1.1.3\n",
                "mod/id": "fitcamx-gen5w\n",
                "mod/package.zip": inner_mod,
            }
        )
        # 1. Universal dual-mode USB zip prefers HMGAPI/updates/*.zip over NEMESIS.data (type=install)
        univ_usb = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nversion=1.1\ntype=install\npath=packages/fitcamx.gen5w.zip\n",
                "packages/fitcamx.gen5w.zip": standalone_nem,
                "HMGAPI/updates/fitcamx-gen5w-v1.1.3.zip": inner_mod,
            }
        )
        m_univ = adb_manager.detect_mod_package_format("fitcamx-gen5w-v1.1.3-usb.zip", univ_usb)
        self.assertTrue(m_univ["valid"])
        self.assertEqual(m_univ["format"], "hmgapi")
        self.assertEqual(m_univ["id"], "fitcamx-gen5w")
        self.assertEqual(m_univ["unwrapped_from"], ["universal-usb"])
        self.assertEqual(m_univ["filename"], "fitcamx-gen5w-v1.1.3-usb.zip")

        # Standalone *-nemesis-package.zip stays on nemesis install
        m_standalone = adb_manager.detect_mod_package_format("fitcamx-gen5w-v1.1.3-nemesis-package.zip", standalone_nem)
        self.assertTrue(m_standalone["valid"])
        self.assertEqual(m_standalone["format"], "nemesis")
        self.assertEqual(m_standalone["id"], "fitcamx.gen5w")

        # 2. Custom scripts/postinstall.sh prevents unwrapping hmgapi.<id> wrapper (while stock SDK 1.x/2.0 unwrap)
        stock_pre = "\n".join(adb_manager._STOCK_PREINSTALL_LINES) + "\n"
        stock_post_v2 = "\n".join(
            adb_manager._STOCK_POSTINSTALL_HEAD
            + (
                'if ! r=$("$H" engine apply --gear-unknown-ok 2>&1); then',
                'echo "$r"',
                'case $r in *"the car isn\'t in P"*) toast "HMG-API: shift to P, then install $ID again in NEMESIS Manager" ;; esac',
            )
            + adb_manager._STOCK_POSTINSTALL_TAIL
        ) + "\n"
        stock_post_v1 = "\n".join(
            adb_manager._STOCK_POSTINSTALL_HEAD
            + ('if ! r=$("$H" engine apply 2>&1); then', 'echo "$r"')
            + adb_manager._STOCK_POSTINSTALL_TAIL
        ).replace('"$H" daemon >/dev/null 2>&1', '"$H" daemon >/dev/null 2>&1   # the engine runs through it') + "\n"

        for post_txt in (stock_post_v1, stock_post_v2):
            pkg = self._make_zip(
                {
                    "NEMESIS.data": "[nemesis]\nid=hmgapi.fitcamx-gen5w\npackage-version=1.1.3\n",
                    "mod/id": "fitcamx-gen5w\n",
                    "mod/package.zip": inner_mod,
                    "scripts/preinstall.sh": stock_pre,
                    "scripts/postinstall.sh": post_txt,
                }
            )
            mp = adb_manager.detect_mod_package_format("stock.zip", pkg)
            self.assertEqual(mp["format"], "hmgapi")
            self.assertEqual(mp["unwrapped_from"], ["nemesis-wrapper"])

        custom_post_pkg = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nid=hmgapi.fitcamx-gen5w\npackage-version=1.1.3\n",
                "mod/id": "fitcamx-gen5w\n",
                "mod/package.zip": inner_mod,
                "scripts/preinstall.sh": stock_pre,
                "scripts/postinstall.sh": stock_post_v1 + "echo backup_vault\n",
            }
        )
        mc = adb_manager.detect_mod_package_format("custom-post.zip", custom_post_pkg)
        self.assertTrue(mc["valid"])
        self.assertEqual(mc["format"], "nemesis")
        self.assertFalse(mc["has_custom_preinstall"])
        self.assertTrue(mc["has_custom_postinstall"])
        self.assertTrue(any("postinstall.sh" in w for w in mc["warnings"]))

        # 3. Stamped gen5w-suite detection vs generic type=execute rejection
        core_zip = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nid=hmgapi\nname=HMG-API\npackage-version=1.97.8\n",
                "payload/VERSION": "2.0.0-alpha.8\n",
                "payload/BUILD": "abc12345 2026-12-17\n",
            }
        )
        man_a = json.dumps({"uuid": adb_manager._SUITE_V2_UUID, "v": 1}).encode()
        man_b = json.dumps({"uuid": adb_manager._SUITE_V2_UUID, "v": 2}).encode()
        man_c = json.dumps({"uuid": adb_manager._SUITE_V2_UUID, "v": 3}).encode()
        md5_a = hashlib.md5(man_a).hexdigest()
        md5_b = hashlib.md5(man_b).hexdigest()
        md5_c = hashlib.md5(man_c).hexdigest()
        mod_a = self._make_zip(
            {
                "mod.json": json.dumps({"id": "mod-a", "name": "Mod A", "version": "1.0.0", "services": [{"name": "svc", "start": "boot"}]}),
                "META-HMGAPI/manifest.json": man_a,
                "META-HMGAPI/signature": b"s",
            }
        )
        mod_b = self._make_zip(
            {
                "mod.json": json.dumps({"id": "mod-b", "name": "Mod B", "version": "2.0.0", "services": [{"name": "bg", "start": "boot"}]}),
                "META-HMGAPI/manifest.json": man_b,
                "META-HMGAPI/signature": b"s",
            }
        )
        # Drop-in mod not listed in MOD_STAMPS (uses manifest.json MD5 directly)
        mod_c = self._make_zip(
            {
                "mod.json": json.dumps({"id": "mod-c", "name": "Mod C", "version": "3.0.0"}),
                "META-HMGAPI/manifest.json": man_c,
                "META-HMGAPI/signature": b"s",
            }
        )
        h_bin = "1" * 32
        h_ap = "2" * 32
        core_stamp = (
            f"version 2.0.0-alpha.8\n"
            f"hmgapid {h_bin}\n"
            f"lpatch {h_bin}\n"
            f"app_process {h_ap}\n"
            f"libhmgapi_hook.so {h_bin}\n"
            f"hmgapi-hook.jar {h_bin}\n"
            f"HmgApi.apk {h_bin}\n"
        )
        mod_stamps = f"mod-a {md5_a}\nmod-b {md5_b}\n"
        suite_zip = self._make_zip(
            {
                "NEMESIS.data": "[nemesis]\nversion=1.0\ntype=execute\npath=NEMESIS.sh\n",
                "NEMESIS.sh": '#!/system/bin/sh\nSUITE_VER="1.1.45"\n',
                "HMGAPI/CORE_STAMP": core_stamp,
                "HMGAPI/MOD_STAMPS": mod_stamps,
                "packages/hmgapi.zip": core_zip,
                "HMGAPI/updates/01-mod-a.hmgapi.zip": mod_a,
                "HMGAPI/updates/02-mod-b.hmgapi.zip": mod_b,
                "HMGAPI/updates/mod-c-v3.0.0.hmgapi.zip": mod_c,
            }
        )
        ms = adb_manager.detect_mod_package_format("gen5w-suite-v1.1.45-usb.zip", suite_zip)
        self.assertTrue(ms["valid"])
        self.assertEqual(ms["format"], "gen5w-suite")
        self.assertEqual(ms["suite_version"], "1.1.45")
        self.assertEqual(ms["core_version"], "2.0.0-alpha.8 (abc12345)")
        self.assertEqual([m["id"] for m in ms["suite_mods"]], ["mod-a", "mod-b", "mod-c"])
        self.assertEqual(ms["suite_mods"][2]["stamp_md5"], md5_c)
        self.assertEqual(adb_manager.annotate_package_with_installed(ms, {})["version_relation"], "incremental")

        # 4. Incremental deploy: all unchanged -> 0 pushes, 0 applies
        def _run_suite(probe_out: str, force: bool = False):
            pushed: list[str] = []
            cmds: list[str] = []

            class SuiteAdb:
                def __init__(self, *a, **kw): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return None
                async def push_bytes(self, rp: str, *a, **kw):
                    pushed.append(rp)
                async def shell(self, cmd: str, timeout: float = 90.0) -> str:
                    cmds.append(cmd)
                    if "===STAMP===" in cmd:
                        return probe_out + "\n__GEN5W_RC__=0\n"
                    if "journal.json" in cmd:
                        return "OK\n"
                    return "ok\n__GEN5W_RC__=0\n"

            with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", SuiteAdb):
                res = asyncio.run(
                    adb_manager.install_mod_zip_over_adb(
                        "192.168.1.44", 5555, "gen5w-suite-v1.1.45-usb.zip", suite_zip, force=force
                    )
                )
            return res, pushed, cmds

        probe_all_match = (
            "===STAMP===\n" + core_stamp
            + "===INSTALLED===\nversion 2.0.0-alpha.8\n"
            + "===FLAGS===\nHAS_NEM_CORE=1\nPENDING_APK=0\nJOURNAL=0\n"
            + f"===BINS===\nhmgapid {h_bin}\nlpatch {h_bin}\napp_process.real {h_ap}\n"
            + f"libhmgapi_hook.so {h_bin}\nhmgapi-hook.jar {h_bin}\nHmgApi.apk {h_bin}\n"
            + f"===MODS===\nmod-a {md5_a} 0\nmod-b {md5_b} 1\nmod-c {md5_c} 0\n===END==="
        )
        r_same, p_same, c_same = _run_suite(probe_all_match, force=False)
        self.assertTrue(r_same["ok"])
        self.assertEqual(r_same["installed_count"], 0)
        self.assertEqual(r_same["skipped_count"], 4)
        self.assertEqual(p_same, [])
        self.assertFalse(any("engine apply" in c for c in c_same))
        self.assertFalse(r_same["reboot_recommended"])

        # 5. Partial update: only mod-b changed (and disabled -> .disabled preserved, no service restart)
        probe_partial = probe_all_match.replace(f"mod-b {md5_b} 1", f"mod-b {'f' * 32} 1")
        r_part, p_part, c_part = _run_suite(probe_partial, force=False)
        self.assertTrue(r_part["ok"])
        self.assertEqual(r_part["installed_count"], 1)
        self.assertEqual(r_part["skipped_count"], 3)
        self.assertEqual(p_part, ["/data/local/tmp/02-mod-b.hmgapi.zip"])
        self.assertTrue(any("engine install" in c and "--force --any-car" in c for c in c_part))
        self.assertTrue(any("/data/hmgapi/mods/mod-b/.disabled" in c for c in c_part))
        self.assertEqual(len([c for c in c_part if "engine apply --gear-unknown-ok" in c]), 1)
        self.assertEqual(r_part["restarted_services"], [])

        # 6. force=True reinstalls core (writing .suite-core-stamp) and all 3 mods; restarts enabled mod-a/svc only
        r_force, p_force, c_force = _run_suite(probe_all_match, force=True)
        self.assertTrue(r_force["ok"])
        self.assertEqual(r_force["installed_count"], 4)
        self.assertEqual(r_force["skipped_count"], 0)
        self.assertEqual(len(p_force), 4)
        self.assertTrue(any(".suite-core-stamp" in c and "chmod 600" in c for c in c_force))
        self.assertEqual(r_force["restarted_services"], ["mod-a/svc"])
        self.assertTrue(r_force["reboot_recommended"])

    def test_kitkat_shell_compat_and_micom_update_reboot(self) -> None:
        from unittest import mock
        import inspect

        # 1. No KitKat-missing utilities (printf, stat -c, wc -c, head, tail -n, tr -d) in non-docstring code strings
        import ast, subprocess
        tree = ast.parse(inspect.getsource(adb_manager))
        doc_nodes = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                    doc_nodes.add(first.value)
        bad_hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in doc_nodes:
                for bad in ("printf ", "stat -c", "wc -c", "| head", "tail -n", "tr -d"):
                    if bad in node.value:
                        bad_hits.append((getattr(node, "lineno", 0), bad, node.value[:80]))
        self.assertEqual(bad_hits, [], f"Unexpected non-KitKat shell command(s): {bad_hits}")

        # 1b. Verify the ls -l size snippet works on both KitKat toolbox and GNU ls -l formats
        for sample, want in (
            ("-rw-r--r-- shell shell 12345 2026-12-18 03:00 /f", "12345"),
            ("-rw-r--r-- 1 0 0 6789 2026-12-18 03:00 /f", "6789"),
            ("-rw-r--r-- 1 root root 42 Dec 18 03:00 /f", "42"),
        ):
            sn = (
                f'set -- {sample}; SZ=""; '
                'case "$5" in *-*) case "$4" in \'\'|*[!0-9]*) ;; *) SZ=$4 ;; esac ;; '
                '*) case "$5" in \'\'|*[!0-9]*) ;; *) SZ=$5 ;; esac ;; esac; echo "$SZ"'
            )
            got = subprocess.check_output(["sh", "-c", sn], text=True).strip()
            self.assertEqual(got, want, f"ls -l parser failed for {sample!r}")

        # 2. shell_checked uses echo sentinel instead of printf and parses exit code
        client = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555)
        seen_cmds: list[str] = []

        async def _fake_shell(cmd: str, timeout: float | None = None) -> str:
            seen_cmds.append(cmd)
            return "hello\n\n__GEN5W_RC__=0\n"

        with mock.patch.object(client, "shell", _fake_shell):
            rc, out = asyncio.run(client.shell_checked("echo hello"))
        self.assertEqual(rc, 0)
        self.assertEqual(out, "hello")
        self.assertNotIn("printf", seen_cmds[-1])
        self.assertIn("echo __GEN5W_RC__=", seen_cmds[-1])

        # 3. _run_checked fallback (without shell_checked) also uses echo, not printf
        fallback_cmds: list[str] = []

        class _ShellOnly:
            async def shell(self, cmd: str, timeout: float | None = None) -> str:
                fallback_cmds.append(cmd)
                return "out\n__GEN5W_RC__=75\n"

        rc_fb, out_fb = asyncio.run(adb_manager._run_checked(_ShellOnly(), "true"))
        self.assertEqual((rc_fb, out_fb), (75, "out"))
        self.assertNotIn("printf", fallback_cmds[-1])

        # 4. connect() wraps _recv_packet TimeoutError into Gen5wAdbError with non-empty message
        class _DummyWriter:
            def write(self, data: bytes) -> None: pass
            async def drain(self) -> None: pass
            def close(self) -> None: pass
            async def wait_closed(self) -> None: pass

        async def _fake_open(*a, **kw):
            return object(), _DummyWriter()

        async def _hang_recv(self):
            raise asyncio.TimeoutError()

        c2 = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555, timeout=2.0)
        with mock.patch.object(asyncio, "open_connection", _fake_open), mock.patch.object(
            adb_manager.AsyncGen5wAdbClient, "_recv_packet", _hang_recv
        ):
            with self.assertRaises(adb_manager.Gen5wAdbError) as ctx:
                asyncio.run(c2.connect())
        self.assertIn("handshake timed out", str(ctx.exception))

        # 5. reboot_headunit_over_adb uses park-gated 0x0173 (tx 21), falls back to hmgapid reboot, and catches TimeoutError
        reb_cmds: list[str] = []
        for mode, expect_ok, expect_sub in (
            ("micom", True, "0x0173"),
            ("timeout", True, "dropped ADB connection"),
            ("oserr", True, "dropped ADB connection"),
        ):
            class _RebAdb:
                def __init__(self, *a, **kw): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return None
                async def shell_checked(self, cmd: str, timeout: float = 15.0):
                    reb_cmds.append(cmd)
                    if mode == "timeout":
                        raise asyncio.TimeoutError()
                    if mode == "oserr":
                        raise OSError("network unreachable")
                    return 0, "Result: Parcel(00000000    '....')\nREBOOT_VIA=micom_reset_for_update"

            with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", _RebAdb):
                rr = asyncio.run(adb_manager.reboot_headunit_over_adb("127.0.0.1", 5555))
            self.assertEqual(rr["ok"], expect_ok)
            self.assertIn(expect_sub, rr["output"])

        self.assertTrue(any("service call com.hkmc.micom.power 21 s16 hmgapi" in c for c in reb_cmds))
        self.assertTrue(any("vehicle gear.park" in c for c in reb_cmds))
        self.assertTrue(any('"$H" reboot' in c for c in reb_cmds))

        # 6. pull_diagnostic_logs_over_adb captures installed.txt and install.log
        diag_cmds: list[str] = []

        class _DiagAdb:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return None
            async def shell(self, cmd: str, timeout: float = 20.0) -> str:
                diag_cmds.append(cmd)
                if "installed.txt" in cmd:
                    return "version 2.0.0-alpha.8\nbuild 4c98c3ff 2026-12-18\n"
                if "install.log" in cmd:
                    return "HMG-API 2.0.0-alpha.8 installed.\n"
                if "/data/eqengine/state/output;" in cmd:
                    return "48000\n"
                if "/data/eqengine/state/output.log" in cmd:
                    return "ok\n"
                if "/data/eqengine/state/output.prev.log" in cmd:
                    return "prev\n"
                if "/dev/eqengine/resampler.log" in cmd:
                    return "resampler\n"
                if "/data/hmgapi/logs/synesthesia/synesthesiad.log" in cmd:
                    return "synesthesiad 0.9.3 starting\n"
                return ""

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", _DiagAdb):
            logs = asyncio.run(adb_manager.pull_diagnostic_logs_over_adb("127.0.0.1", 5555))
        self.assertIn("installed.txt", logs)
        self.assertIn("install.log", logs)
        for key in (
            "eq_engine_output.txt",
            "eq_engine_output.log",
            "eq_engine_output.prev.log",
            "eq_engine_resampler.log",
            "synesthesiad.log",
        ):
            self.assertIn(key, logs)

    def test_diagnostic_log_pull_tails_on_device_and_reconnects_after_timeout(self) -> None:
        from unittest import mock

        # 1. KitKat-safe tail helper uses dd skip instead of tail/head/stat/wc
        snippet = adb_manager._build_kitkat_tail_cat("/data/nemesis/nemesis.log", 262_144)
        self.assertIn("dd if=", snippet)
        self.assertIn("bs=1024 skip=", snippet)
        self.assertNotIn("tail ", snippet)

        # 2. Mid-pull TimeoutError tears down the tainted socket and reconnects for subsequent commands
        sessions_opened = 0
        sessions_closed = 0
        cmd_order: list[str] = []

        class _FlakyDiagAdb:
            def __init__(self, *a, **kw):
                self._poisoned = False

            async def __aenter__(self):
                nonlocal sessions_opened
                sessions_opened += 1
                return self

            async def __aexit__(self, *a):
                nonlocal sessions_closed
                sessions_closed += 1
                return None

            async def shell(self, cmd: str, timeout: float = 20.0) -> str:
                if self._poisoned:
                    raise adb_manager.Gen5wAdbError("Oversized ADB packet: 1852796205")
                cmd_order.append(cmd)
                if "nemesis.log" in cmd:
                    self._poisoned = True
                    raise asyncio.TimeoutError()
                if "installed.txt" in cmd:
                    return "version 2.0.0-alpha.8\n"
                if "logcat" in cmd:
                    return "12-17 22:40:00.000 I/Test: ok\n"
                if cmd == "ps":
                    return "root 1 0 /init\n"
                return ""

        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", _FlakyDiagAdb):
            logs = asyncio.run(adb_manager.pull_diagnostic_logs_over_adb("127.0.0.1", 5555))

        self.assertEqual(sessions_opened, 2)
        self.assertEqual(sessions_closed, 2)
        self.assertIn("installed.txt", logs)
        self.assertIn("ps.txt", logs)
        self.assertNotIn("nemesis.log", logs)
        self.assertIn("logcat_main.txt", logs)
        # Fast snapshot commands run before nemesis.log
        ps_idx = next(i for i, c in enumerate(cmd_order) if c == "ps")
        nem_idx = next(i for i, c in enumerate(cmd_order) if "nemesis.log" in c)
        self.assertLess(ps_idx, nem_idx)

        # 3. _run_stream closes socket on mid-stream TimeoutError
        closed_flag = False
        c = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555, timeout=1.0)

        async def _fake_open(dest: bytes):
            return 1, 2

        async def _fake_recv():
            raise asyncio.TimeoutError()

        async def _fake_close():
            nonlocal closed_flag
            closed_flag = True

        with (
            mock.patch.object(c, "_open_stream", _fake_open),
            mock.patch.object(c, "_recv_packet", _fake_recv),
            mock.patch.object(c, "close", _fake_close),
        ):
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(c._run_stream(b"shell:echo hi\x00", timeout=1.0))
        self.assertTrue(closed_flag)

    def test_wrap_root_sh_and_suite_probe_stay_under_kitkat_max_payload(self) -> None:
        # 1. _wrap_root_sh stores inner once in __c instead of triplicating it
        payload = "echo " + ("x" * 1500)
        wrapped = adb_manager._wrap_root_sh(payload)
        self.assertEqual(wrapped.count("x" * 1500), 1)
        self.assertLess(len(wrapped.encode("utf-8")), 2200)

        # 2. _probe_suite_state_on_adb shell_checked CMD_OPEN fits well under KITKAT_SAFE_MAXDATA (4096)
        sent_dests: list[bytes] = []

        class _CaptureClient(adb_manager.AsyncGen5wAdbClient):
            async def _run_stream(self, destination: bytes, timeout: float | None = None) -> bytes:
                sent_dests.append(destination)
                return b"===STAMP===\n===INSTALLED===\n===FLAGS===\n===BINS===\n===MODS===\n===END===\n__GEN5W_RC__=0\n"

        client = _CaptureClient("127.0.0.1", 5555)
        asyncio.run(adb_manager._probe_suite_state_on_adb(client))
        self.assertEqual(len(sent_dests), 1)
        self.assertLess(len(sent_dests[0]), adb_manager.KITKAT_SAFE_MAXDATA)

        # 3. _open_stream refuses commands larger than _maxdata with Gen5wAdbError
        c = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555)
        with self.assertRaises(adb_manager.Gen5wAdbError):
            asyncio.run(c._open_stream(b"shell:" + (b"a" * 5000) + b"\x00"))

    def test_diagnostic_log_pull_gzip_bundle_and_fallback_and_wall_clock_timeout(self) -> None:
        import gzip
        import re
        from unittest import mock

        # 1. Single-pass chunked gzip staging command fits comfortably under KitKat 4096-byte CMD_OPEN limit
        file_specs, cmd_specs = adb_manager._diagnostic_log_specs()
        stage_cmd = adb_manager._wrap_root_sh(
            adb_manager._build_kitkat_gzip_diag_cmd(
                "/data/local/tmp/gen5w_diag_a1b2c3d4e5f6",
                "__GEN5W_DIAG_a1b2c3d4e5f6__",
                file_specs,
                cmd_specs,
            )
        )
        self.assertLess(len(f"shell:{stage_cmd}\x00".encode("utf-8")), adb_manager.KITKAT_SAFE_MAXDATA)

        # 2. Fast path: stages chunked gzip on-device, retries a timed-out chunk via reconnect,
        # reassembles + decompresses all files, and cleans up remote temp chunks.
        shell_cmds: list[str] = []
        pulled_paths: list[str] = []
        chunk1_failures = 0
        shared_chunks: dict[str, bytes] = {}
        shared_prefix = ""

        class _GzipFastAdb:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def shell(self, cmd: str, timeout: float = 20.0) -> str:
                nonlocal shared_prefix
                shell_cmds.append(cmd)
                m_mk = re.search(r"M=[^A-Za-z0-9_]*(__GEN5W_DIAG_[0-9a-f]+__)", cmd)
                m_b = re.search(r"B=([^;\s]+)", cmd)
                if m_mk and m_b:
                    mk = m_mk.group(1)
                    shared_prefix = m_b.group(1).strip("'\"")
                    stream = (
                        f"\n{mk}:installed.txt\nversion 2.0.0-alpha.8\n"
                        f"\n{mk}:eq_engine_boot.log\nline1\nline2\n"
                        f"\n{mk}:empty.log\n"
                        f"\n{mk}:logcat_main.txt\n12-20 00:30:00.000 I/Test: ok\n"
                        f"\n{mk}:__END__\n"
                    ).encode("utf-8")
                    gz = gzip.compress(stream)
                    mid = len(gz) // 2
                    shared_chunks[f"{shared_prefix}.0"] = gz[:mid]
                    shared_chunks[f"{shared_prefix}.1"] = gz[mid:]
                    return f"CHUNK:0:{mid}\nCHUNK:1:{len(gz) - mid}\nOK\n"
                return ""

            async def pull_bytes(
                self, remote_path: str, timeout: float | None = None, *, idle_timeout: float | None = None
            ) -> bytes:
                nonlocal chunk1_failures
                pulled_paths.append(remote_path)
                if remote_path.endswith(".1") and chunk1_failures == 0:
                    chunk1_failures += 1
                    raise asyncio.TimeoutError()
                return shared_chunks[remote_path]

        skipped_fast: list[str] = []
        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", _GzipFastAdb):
            logs = asyncio.run(
                adb_manager.pull_diagnostic_logs_over_adb("127.0.0.1", 5555, skipped_out=skipped_fast)
            )

        self.assertEqual(chunk1_failures, 1)
        self.assertEqual(len(pulled_paths), 3)  # chunk 0, chunk 1 (timeout), chunk 1 (retry ok)
        self.assertTrue(all(p.startswith("/data/local/tmp/gen5w_diag_") for p in pulled_paths))
        self.assertEqual(logs["installed.txt"], b"version 2.0.0-alpha.8\n")
        self.assertEqual(logs["eq_engine_boot.log"], b"line1\nline2\n")
        self.assertEqual(logs["logcat_main.txt"], b"12-20 00:30:00.000 I/Test: ok\n")
        self.assertNotIn("empty.log", logs)
        self.assertEqual(skipped_fast, [])
        self.assertTrue(any("rm -f" in c and shared_prefix in c for c in shell_cmds))

        # 3. Fallback when NO_GZIP is returned populates skipped_out on timed-out files
        class _NoGzipFallbackAdb:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def shell(self, cmd: str, timeout: float = 20.0) -> str:
                if "NO_GZIP" in cmd:
                    return "NO_GZIP\n"
                if "rm -f" in cmd:
                    return ""
                if "eq-engine/boot.log" in cmd:
                    raise asyncio.TimeoutError()
                if "installed.txt" in cmd:
                    return "version 2.0.0-alpha.8\n"
                return ""

            async def pull_bytes(
                self, remote_path: str, timeout: float | None = None, *, idle_timeout: float | None = None
            ) -> bytes:
                raise AssertionError("pull_bytes must not be called when NO_GZIP")

        skipped_fb: list[str] = []
        with mock.patch.object(adb_manager, "AsyncGen5wAdbClient", _NoGzipFallbackAdb):
            fb_logs = asyncio.run(
                adb_manager.pull_diagnostic_logs_over_adb("127.0.0.1", 5555, skipped_out=skipped_fb)
            )
        self.assertIn("installed.txt", fb_logs)
        self.assertEqual(skipped_fb, ["eq_engine_boot.log"])

        # 4. _run_stream enforces a total wall-clock deadline even when packets trickle continuously
        c = adb_manager.AsyncGen5wAdbClient("127.0.0.1", 5555, timeout=5.0)
        closed_wall = False

        async def _fake_open2(dest: bytes):
            return 1, 2

        async def _slow_trickle():
            await asyncio.sleep(0.08)
            return adb_manager.CMD_WRTE, 2, 1, b"x" * 16

        async def _fake_send(*a):
            return None

        async def _fake_close2():
            nonlocal closed_wall
            closed_wall = True

        with (
            mock.patch.object(c, "_open_stream", _fake_open2),
            mock.patch.object(c, "_recv_packet", _slow_trickle),
            mock.patch.object(c, "_send", _fake_send),
            mock.patch.object(c, "close", _fake_close2),
        ):
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(c._run_stream(b"shell:cat big\x00", timeout=0.22))
        self.assertTrue(closed_wall)

    def test_battery_12v_ibs_heuristics(self) -> None:
        base_day_ms = 1_795_000_000_000  # late 2026
        day_ms = 86_400_000

        def _make_drive_rec(
            day_offset: float,
            dur_min: int,
            soc_seq: list[tuple[int, int]],
            *,
            hv_soc: float = 70.0,
            sensor_error: bool = False,
            sensor_invalid: bool = False,
        ) -> dict:
            s_ms = int(base_day_ms + day_offset * day_ms)
            e_ms = s_ms + dur_min * 60_000
            samples_1m = [[s_ms + m * 60_000, pct] for m, pct in soc_seq]
            socs = [pct for _, pct in soc_seq]
            jumps = sum(1 for a, b in zip(socs, socs[1:]) if abs(b - a) >= 8)
            return {
                "id": f"drv-{day_offset:.2f}",
                "kind": "drive",
                "started_ms": s_ms,
                "ended_ms": e_ms,
                "duration_sec": dur_min * 60,
                "distance_km": 18.0,
                "distance_mi": 11.2,
                "hv_soc_start": hv_soc,
                "hv_soc_end": max(10.0, hv_soc - 5.0),
                "min_12v_soc": min(socs),
                "avg_outside_temp_c": 18.0,
                "b12": {
                    "b12_v": 1,
                    "soc_12v_start": socs[0],
                    "soc_12v_end": socs[-1],
                    "soc_12v_min": min(socs),
                    "soc_12v_max": max(socs),
                    "soc_12v_jumps": jumps,
                    "b12_sensor_error": sensor_error,
                    "b12_sensor_invalid": sensor_invalid,
                    "b12_sensor_state": 0,
                    "samples_1m": samples_1m,
                },
            }

        # 1. Healthy 21-day baseline + normal recent week (IBS-only vehicle like Luna)
        healthy_recs = []
        for d in range(22):
            # 35-min daily drive: starts 84%, rises quickly over first 15m (+6 pts), tops at 94%
            seq = [(0, 84), (3, 86), (6, 88), (10, 90), (15, 92), (25, 94), (35, 93)]
            healthy_recs.append(_make_drive_rec(float(d), 35, seq))
        res_ok = battery_12v.analyze_12v_health(
            healthy_recs,
            {"vehicle": {"soc_12v": 90, "b12_sensor_error": 0, "b12_sensor_invalid": 0}},
            now_ts=(base_day_ms + 22 * day_ms) / 1000.0,
        )
        self.assertEqual(res_ok["verdict"], "Normal")
        self.assertFalse(res_ok["alert"])
        self.assertFalse(res_ok["ibs_fault"])
        self.assertFalse(res_ok["provisional"])
        self.assertFalse(res_ok["bvm02_available"])
        self.assertGreater(res_ok["ibs"]["acceptance_7d_pts_10m"], 4.0)
        self.assertEqual(res_ok["ibs"]["ceiling_7d_pct"], 94.0)
        self.assertIn("zpoon/gen5w-BatteryWatchdog", res_ok["attribution"])

        # 2. Brief stop (< 10 min) merges two segments into one logical drive
        seg_a = _make_drive_rec(1.0, 10, [(0, 82), (5, 85), (10, 88)])
        seg_b = _make_drive_rec(1.0 + (15.0 / 1440.0), 25, [(0, 88), (10, 92), (25, 94)])  # 5m gap
        drives_merged, _ = battery_12v._build_ibs_drives_and_parks([seg_a, seg_b])
        self.assertEqual(len(drives_merged), 1)
        self.assertEqual(drives_merged[0]["ceiling"], 94.0)

        # 3. Degraded week: slow acceptance + ceiling drop >= 6 pts + ICCU non-recovery + parked recharge rate
        degraded_recs = list(healthy_recs[:15])  # 15-day healthy baseline
        for d in range(16, 22):
            # Starts much lower (70%), barely recovers or loses SoC over 35m (ceiling 70% vs 94% baseline)
            seq = [(0, 70), (3, 70), (6, 69), (10, 69), (15, 68), (25, 68), (35, 67)]
            degraded_recs.append(_make_drive_rec(float(d), 35, seq))
        res_bad = battery_12v.analyze_12v_health(
            degraded_recs,
            {"vehicle": {"soc_12v": 67}},
            now_ts=(base_day_ms + 22 * day_ms) / 1000.0,
        )
        self.assertEqual(res_bad["verdict"], "Check battery")
        self.assertTrue(res_bad["alert"])
        joined = " | ".join(res_bad["reasons"]).lower()
        self.assertIn("ended lower than they started", joined)
        self.assertIn("recovers much more slowly", joined)
        self.assertIn("tops out", joined)
        self.assertIn("recharging the 12v more often while parked", joined)

        # 3b. High parked drain week: drives finish at 93%, next morning start at 71% (+22%/day vs usual 9%/day)
        drain_recs = list(healthy_recs[:15])
        for d in range(16, 22):
            seq = [(0, 71), (3, 75), (6, 80), (10, 85), (15, 90), (25, 93), (35, 93)]
            drain_recs.append(_make_drive_rec(float(d), 35, seq))
        res_drain = battery_12v.analyze_12v_health(
            drain_recs,
            {"vehicle": {"soc_12v": 90}},
            now_ts=(base_day_ms + 22 * day_ms) / 1000.0,
        )
        self.assertEqual(res_drain["verdict"], "Check battery")
        self.assertIn("parked drain is high", " | ".join(res_drain["reasons"]).lower())

        # 4. Parks with HV SoC < 20% are excluded from parked drain calculation
        low_hv_recs = list(healthy_recs[:15])
        for d in range(16, 22):
            # Same healthy drive recovery, but huge overnight drop while HV < 20%
            seq = [(0, 62), (3, 66), (6, 70), (10, 75), (15, 80), (25, 92), (35, 94)]
            low_hv_recs.append(_make_drive_rec(float(d), 35, seq, hv_soc=15.0))
        res_low_hv = battery_12v.analyze_12v_health(
            low_hv_recs,
            {"vehicle": {"soc_12v": 90}},
            now_ts=(base_day_ms + 22 * day_ms) / 1000.0,
        )
        self.assertIsNone(res_low_hv["ibs"]["parked_drain_7d_pct_day"])

        # 5. IBS jump >= 8 pts excludes drive from non-recovery count & emits note; IBS error escalates fault
        jump_recs = list(healthy_recs[:15])
        jump_recs.append(_make_drive_rec(18.0, 25, [(0, 90), (5, 76), (15, 78), (25, 80)]))  # 14-pt jump
        jump_recs.append(_make_drive_rec(19.0, 25, [(0, 90), (5, 76), (15, 78), (25, 80)]))  # 14-pt jump
        res_jump = battery_12v.analyze_12v_health(
            jump_recs,
            {"vehicle": {"soc_12v": 80, "b12_sensor_error": 1, "b12_sensor_invalid": 0}},
            now_ts=(base_day_ms + 20 * day_ms) / 1000.0,
        )
        self.assertEqual(res_jump["ibs"]["non_recovery_drives_7d"], 0)
        self.assertGreaterEqual(res_jump["ibs"]["jumps_7d"], 2)
        self.assertTrue(res_jump["ibs_fault"])
        self.assertEqual(res_jump["verdict"], "Check battery")

        # 6. Parked collapse (< 20% SoC) in last 30d triggers Check battery
        collapse_recs = list(healthy_recs[:15])
        collapse_recs.append(_make_drive_rec(18.0, 25, [(0, 18), (5, 24), (15, 32), (25, 45)]))
        res_col = battery_12v.analyze_12v_health(
            collapse_recs,
            {"vehicle": {"soc_12v": 45}},
            now_ts=(base_day_ms + 19 * day_ms) / 1000.0,
        )
        self.assertEqual(res_col["ibs"]["collapses_30d"], 1)
        self.assertEqual(res_col["verdict"], "Check battery")

    def test_battery_12v_bvm02_combined_and_store_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Legacy archive backfill: ingest archive, strip "b12", verify lazy backfill restores it
            st = store.Gen5wTelemetryStore(Path(tmp), "ioniq5")
            st.ingest_archive("2026-12-12__drive.tar.gz", "drive", _make_sample_drive_tar_gz())
            self.assertIn("b12", st._index[0])
            self.assertEqual(st._index[0]["b12"]["soc_12v_start"], 92)
            self.assertEqual(st._index[0]["b12"]["soc_12v_end"], 90)
            del st._index[0]["b12"]
            st._save_index()

            st_reloaded = store.Gen5wTelemetryStore(Path(tmp), "ioniq5")
            self.assertNotIn("b12", st_reloaded._index[0])
            backfilled = st_reloaded.ensure_12v_features_backfilled_sync()
            self.assertEqual(backfilled, 1)
            self.assertEqual(st_reloaded._index[0]["b12"]["b12_v"], 1)
            self.assertEqual(st_reloaded._index[0]["b12"]["soc_12v_start"], 92)

            # 2. BVM02 store persistence, dedup by minute, temp enrichment, and LTS bucketing
            t0 = 1_797_900_000_000  # anchor timestamp
            drive_start = t0 + 12 * 3_600_000
            drive_end = drive_start + 30 * 60_000
            bvm_samples = []
            # 12 hours parked before drive with low 12.05V resting floor + 4 discrete parked ICCU top-up pulses (>= 13.8V)
            for m in range(0, 720, 2):
                ts = t0 + m * 60_000
                v = 12.05
                # 4 parked ICCU top-up pulses at h=2, 4, 6, 8 (each 10 min @ 14.42V)
                if any(p <= m < p + 10 for p in (120, 240, 360, 480)):
                    v = 14.42
                bvm_samples.append({"t": ts, "v": v, "temp_c": 18})
            # During the 30-min drive (14.50V) -> MUST NOT count as parked top-up!
            for m in range(0, 30, 2):
                bvm_samples.append({"t": drive_start + m * 60_000, "v": 14.50, "eng": 1, "temp_c": 21})
            # Cold-soak overnight drop to 11.75V starting 2h after drive ends
            for m in range(120, 360, 2):
                bvm_samples.append({"t": drive_end + m * 60_000, "v": 11.75 if m >= 240 else 12.05, "temp_c": 12})

            ing = st_reloaded.ingest_bvm02_history(
                bvm_samples,
                meta={"mac": "AA:BB:CC:DD:EE:FF", "volts": 11.75, "has_temp": True, "temp_c": 12, "fw_version": 1.14},
            )
            self.assertEqual(ing["added"], len(bvm_samples))
            self.assertEqual(ing["total"], len(bvm_samples))

            # Verify LTS hourly buckets include bvm02_voltage_v & bvm02_temp_c
            lts = statistics.bucket_hourly_statistics(ing["stat_samples"])
            self.assertIn("bvm02_voltage_v", lts)
            self.assertIn("bvm02_temp_c", lts)

            # Re-ingesting duplicates adds 0
            ing_dup = st_reloaded.ingest_bvm02_history(bvm_samples[:10])
            self.assertEqual(ing_dup["added"], 0)

            # 3. Combined analysis detects 4 parked top-ups (ignoring drive window), low resting OCV 11.75V, IBS drift
            drive_rec = {
                "id": "drv-bvm",
                "kind": "drive",
                "started_ms": drive_start,
                "ended_ms": drive_end,
                "duration_sec": 1800,
                "min_12v_soc": 88,
                "b12": {
                    "b12_v": 1,
                    "soc_12v_start": 88,
                    "soc_12v_end": 92,
                    "samples_1m": [[drive_start, 88], [drive_end, 92]],
                },
            }
            now_after_ms = drive_end + 360 * 60_000
            res = battery_12v.analyze_12v_health(
                [drive_rec],
                {"vehicle": {"soc_12v": 88, "bvm02_voltage_v": 11.75, "bvm02_temp_c": 12}},
                bvm02_samples=st_reloaded.get_bvm02_samples(),
                bvm02_meta=st_reloaded.get_bvm02_meta(),
                now_ts=now_after_ms / 1000.0,
                range_days=7,
            )
            self.assertTrue(res["bvm02_available"])
            bvm = res["bvm02"]
            self.assertEqual(bvm["topups_24h"], 4)
            self.assertEqual(bvm["topups_7d"], 4)
            self.assertEqual(bvm["resting_ocv_min_7d_v"], 11.75)
            self.assertEqual(bvm["drive_charge_v_median"], 14.50)
            self.assertEqual(res["verdict"], "Check battery")
            self.assertTrue(res["alert"])
            # IBS says 88% while 7d resting OCV (~12.05V -> ~47.5%) is much lower -> drift warning present
            self.assertIsNotNone(bvm["ibs_vs_ocv_drift_pts"])
            self.assertGreaterEqual(abs(bvm["ibs_vs_ocv_drift_pts"]), 15.0)
            # Min/max downsampling keeps <= 450 points AND preserves both 14.50V peak and 11.75V trough
            vs = bvm["voltage_series"]
            self.assertLessEqual(len(vs), 450)
            self.assertGreaterEqual(max(p["v"] for p in vs), 14.42)
            self.assertLessEqual(min(p["v"] for p in vs), 11.75)

            # 4. Coordinator handle_bvm02_history + async_build_analytics_payload end-to-end
            async def _run_coord() -> None:
                entry = _FakeEntry(
                    {
                        CONF_VEHICLE_ID: "ioniq5-bvm",
                        CONF_VEHICLE_NAME: "Ioniq 5",
                        CONF_HA_URL: "http://ha.local:8123",
                        CONF_SCOPED_TOKEN: "tok-bvm",
                    }
                )
                coord = coordinator.Gen5wVehicleCoordinator(None, entry, Path(tmp), defer_io=False)
                r = await coord.handle_bvm02_history(
                    {
                        "samples": bvm_samples[:50],
                        "latest": {
                            "volts": 12.56,
                            "has_temp": True,
                            "temp_c": 18,
                            "status": "HEALTHY",
                            "protocol": "leagend_bm7",
                            "protocol_label": "Ancel BM300 Pro (BM7)",
                        },
                    }
                )
                self.assertEqual(r["added"], 50)
                self.assertEqual(coord.state["vehicle"]["bvm02_voltage_v"], 12.56)
                self.assertEqual(coord.state["vehicle"]["bvm02_temp_c"], 18)
                self.assertEqual(coord.state["vehicle"]["bvm02_protocol"], "leagend_bm7")
                self.assertEqual(coord.state["vehicle"]["bvm02_protocol_label"], "Ancel BM300 Pro (BM7)")
                self.assertEqual(coord.store.get_bvm02_meta().get("protocol"), "leagend_bm7")
                self.assertEqual(coord.store.get_bvm02_meta().get("protocol_label"), "Ancel BM300 Pro (BM7)")
                log_msgs = [e.get("summary", "") for e in coord.action_log]
                self.assertTrue(
                    any("Uploaded 50 Ancel BM300 Pro (BM7) voltage sample(s)" in m for m in log_msgs),
                    f"Expected dynamic BLE monitor label in activity log, got: {log_msgs}",
                )
                self.assertFalse(
                    any("BVM02" in m for m in log_msgs),
                    f"Activity log should not hardcode BVM02, got: {log_msgs}",
                )
                summary = coord.battery_12v_summary(now_ts=(t0 + 200 * 60_000) / 1000.0)
                self.assertTrue(summary["bvm02_available"])
                self.assertEqual(summary["bvm02"]["protocol"], "leagend_bm7")
                self.assertEqual(summary["bvm02"]["protocol_label"], "Ancel BM300 Pro (BM7)")
                sl = battery_12v.slice_bvm02_window(
                    coord.store.list_sessions(),
                    coord.store.get_bvm02_samples(),
                    coord.store.get_bvm02_meta(),
                    coord.state,
                )
                self.assertEqual(sl["protocol"], "leagend_bm7")
                self.assertEqual(sl["protocol_label"], "Ancel BM300 Pro (BM7)")

                payload = await analytics.async_build_analytics_payload(
                    None, coord, range_key="7d"
                )
                self.assertIn("battery_12v", payload)
                self.assertTrue(payload["battery_12v"]["bvm02_available"])
                self.assertEqual(payload["kpis"]["bvm02_voltage_v"], 12.56)

            asyncio.run(_run_coord())

        card_js = (
            REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-analytics-card.js"
        ).read_text(encoding="utf-8")
        for needle in (
            "12V Battery Health &amp; Diagnostics",
            "_render12vHealthCard(",
            "_renderBvm02VoltageSvg(",
            "data-b12mode",
            "Parked ICCU Top-Ups",
            "Resting OCV (BLE 7d)",
        ):
            self.assertIn(needle, card_js)

    def test_version_parity_and_bvm02_diag_capture(self) -> None:
        from custom_components.gen5w import const

        manifest = json.loads(
            (REPO_ROOT / "custom_components" / "gen5w" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            const.VERSION,
            manifest["version"],
            "const.VERSION must always match manifest.json version",
        )
        mod_json = json.loads(
            (REPO_ROOT / "hmgapi-homeassistant" / "mod.json").read_text(encoding="utf-8")
        )
        daemon_src = (
            REPO_ROOT / "hmgapi-homeassistant" / "app" / "java" / "dev" / "lemoyne" / "homeassistant" / "HaDaemon.java"
        ).read_text(encoding="utf-8")
        self.assertIn(f'VERSION = "{mod_json["version"]}"', daemon_src)

        file_specs, cmd_specs = adb_manager._diagnostic_log_specs()
        names = [n for n, _ in file_specs]
        self.assertIn("ble_battery_latest.json", names)
        self.assertIn("ble_battery_sync.log", names)
        self.assertIn("bvm02_latest.json", names)
        self.assertIn("bvm02_sync.log", names)
        wrapped = adb_manager._wrap_root_sh(
            adb_manager._build_kitkat_gzip_diag_cmd(
                "/data/local/tmp/gen5w_diag_test",
                "__GEN5W_DIAG__",
                file_specs,
                cmd_specs,
            )
        )
        self.assertLess(
            len(wrapped.encode("utf-8")),
            adb_manager.KITKAT_SAFE_MAXDATA - 128,
            f"Wrapped KitKat diagnostic command too large ({len(wrapped.encode('utf-8'))} bytes)",
        )
        init_src = (REPO_ROOT / "custom_components" / "gen5w" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("add_extra_js_url", init_src)
        self.assertIn("gen5w-analytics-card.js?v=", init_src)
        self.assertIn("shift_bvm02_history", init_src)

    def test_bvm02_egmp_thresholds_sustained_trough_and_utc_realignment(self) -> None:
        # 1. Sustained 15-min cold-soak resting trough ignores brief 1-3 min wake dips (12.04V)
        #    while E-GMP 13.05V smart-float driving stays Normal (12.58V -> Watch, 12.30V -> Check).
        base_ms = 1_797_800_000_000
        base_ms -= base_ms % 3_600_000  # align to exact UTC hour boundary
        drive_s = base_ms + 3 * 3_600_000
        drive_e = drive_s + 30 * 60_000

        samples = []
        # 3h resting @ 12.63V with a 3-min door/wake dip to 12.04V at min 60..62
        for m in range(0, 180):
            v = 12.04 if 60 <= m <= 62 else 12.63
            samples.append({"t": base_ms + m * 60_000, "v": v})
        # 30-min E-GMP drive floating at 13.05V (normal smart-float when 12V is full)
        for m in range(0, 30):
            samples.append({"t": drive_s + m * 60_000, "v": 13.05, "eng": 1})
        # 3h post-drive cold soak @ 12.62V
        for m in range(0, 180):
            samples.append({"t": drive_e + m * 60_000, "v": 12.62})

        drive_rec = {
            "id": "drv-egmp",
            "kind": "drive",
            "started_ms": drive_s,
            "ended_ms": drive_e,
            "duration_sec": 1800,
            "min_12v_soc": 94,
            "b12": {
                "b12_v": 1,
                "soc_12v_start": 94,
                "soc_12v_end": 95,
                "samples_1m": [[drive_s, 94], [drive_e, 95]],
            },
        }
        now_ms = drive_e + 180 * 60_000
        res_ok = battery_12v.analyze_12v_health(
            [drive_rec],
            {"vehicle": {"soc_12v": 95, "bvm02_voltage_v": 12.62}},
            bvm02_samples=samples,
            now_ts=now_ms / 1000.0,
            range_days=7,
        )
        self.assertEqual(res_ok["verdict"], "Normal")
        self.assertEqual(res_ok["bvm02"]["resting_ocv_min_7d_v"], 12.62)
        self.assertEqual(res_ok["bvm02"]["drive_charge_v_median"], 13.05)

        # Low E-GMP drive voltage: 12.58V -> Watch, 12.30V -> Check battery
        watch_samples = [
            ({**s, "v": 12.58} if drive_s <= s["t"] < drive_e else s) for s in samples
        ]
        res_watch = battery_12v.analyze_12v_health(
            [drive_rec],
            {"vehicle": {"soc_12v": 95, "bvm02_voltage_v": 12.62}},
            bvm02_samples=watch_samples,
            now_ts=now_ms / 1000.0,
            range_days=7,
        )
        self.assertEqual(res_watch["verdict"], "Watch")

        check_samples = [
            ({**s, "v": 12.30} if drive_s <= s["t"] < drive_e else s) for s in samples
        ]
        res_check = battery_12v.analyze_12v_health(
            [drive_rec],
            {"vehicle": {"soc_12v": 95, "bvm02_voltage_v": 12.62}},
            bvm02_samples=check_samples,
            now_ts=now_ms / 1000.0,
            range_days=7,
        )
        self.assertEqual(res_check["verdict"], "Check battery")

        # 2. Automatic one-time pre-UTC CST(-6h) -> UTC clock-jump realignment:
        #    Simulate 24 dense pre-gap hours shifted -6h behind HA's UTC drive/charge windows,
        #    a 6h gap containing 2 isolated true-UTC live samples, and 1 dense post-gap UTC hour.
        with tempfile.TemporaryDirectory() as tmp:
            entry = _FakeEntry(
                {
                    CONF_VEHICLE_ID: "ioniq5-realign",
                    CONF_VEHICLE_NAME: "Ioniq 5",
                    CONF_HA_URL: "http://ha.local:8123",
                    CONF_SCOPED_TOKEN: "tok-realign",
                }
            )
            coord = coordinator.Gen5wVehicleCoordinator(None, entry, Path(tmp), defer_io=False)
            shift_ms = 6 * 3_600_000
            start_utc = base_ms
            # 4 real UTC drive/charge sessions inside [start_utc + 8h .. start_utc + 26h]
            active_starts = [start_utc + h * 3_600_000 for h in (8, 13, 18, 25)]
            for idx, as_ms in enumerate(active_starts):
                ae_ms = as_ms + 30 * 60_000
                coord.store._index.append(
                    {
                        "id": f"sess-{idx}",
                        "kind": "drive" if idx % 2 == 0 else "charge",
                        "started_ms": as_ms,
                        "ended_ms": ae_ms,
                        "duration_sec": 1800,
                        "min_12v_soc": 92,
                        "b12": {
                            "b12_v": 1,
                            "soc_12v_start": 92,
                            "soc_12v_end": 95,
                            "samples_1m": [[as_ms, 92], [ae_ms, 95]],
                        },
                    }
                )
            coord.store._save_index()

            # Build 24h of pre-UTC flash samples stamped 6h early: [start_utc .. start_utc + 24h)
            # (which represent real UTC [start_utc + 6h .. start_utc + 30h))
            shifted_bvm = []
            for m in range(0, 24 * 60):
                real_t = start_utc + shift_ms + m * 60_000
                recorded_t = real_t - shift_ms  # stamped in CST (-6h)
                in_real_act = any(as_ms <= real_t < as_ms + 30 * 60_000 for as_ms in active_starts)
                shifted_bvm.append({"t": recorded_t, "v": 14.50 if in_real_act else 12.63})
            # 2 isolated true-UTC live samples inside the 6h gap (at start_utc + 28h24m & 28h55m)
            live_gap_1 = start_utc + 28 * 3_600_000 + 24 * 60_000
            live_gap_2 = start_utc + 28 * 3_600_000 + 55 * 60_000
            shifted_bvm.append({"t": live_gap_1, "v": 12.64})
            shifted_bvm.append({"t": live_gap_2, "v": 12.64})
            # 1 dense true-UTC post-gap hour starting at start_utc + 30h (6h after last pre-gap hour 23Z)
            post_gap_start = start_utc + 30 * 3_600_000
            for m in range(0, 59):
                shifted_bvm.append({"t": post_gap_start + m * 60_000, "v": 12.64})

            coord.store.ingest_bvm02_history(shifted_bvm, meta={"volts": 12.64, "mac": "AA:BB:CC:DD:EE:FF"})

            # Before realignment: the 4 drives/charges show up as fake parked top-ups -> Watch/Check
            pre_summary = coord.battery_12v_summary(now_ts=(post_gap_start + 60 * 60_000) / 1000.0)
            self.assertEqual(pre_summary["bvm02"]["topups_7d"], 4)
            self.assertNotEqual(pre_summary["verdict"], "Normal")

            # Run auto-realignment with CST (-6.0h)
            realigned = asyncio.run(coord.async_auto_realign_bvm02_if_needed(local_utc_offset_hours=-6.0))
            self.assertIsNotNone(realigned)
            self.assertEqual(realigned["shift_hours"], 6)
            self.assertEqual(realigned["shifted"], 24 * 60)
            self.assertEqual(realigned["hits_before"], 0)
            self.assertEqual(realigned["hits_after"], 120)

            # After realignment: drives/charges align 1:1 with HA windows -> 0 fake top-ups, 14.50V drive, Normal
            post_summary = coord.battery_12v_summary(now_ts=(post_gap_start + 60 * 60_000) / 1000.0)
            self.assertEqual(post_summary["bvm02"]["drive_charge_v_median"], 14.50)
            self.assertEqual(post_summary["bvm02"]["topups_7d"], 0)
            self.assertEqual(post_summary["verdict"], "Normal")

            # Strictly idempotent: second run returns None and does not re-shift
            self.assertIsNone(asyncio.run(coord.async_auto_realign_bvm02_if_needed(local_utc_offset_hours=-6.0)))
            # Even if flag were stripped, already-UTC data never false-triggers clock shift detection
            self.assertIsNone(
                battery_12v.detect_bvm02_clock_shift(
                    coord.store.list_sessions(limit=500), coord.store.get_bvm02_samples(), -6.0
                )
            )

    def test_interactive_modal_bvm02_slice_and_ranges(self) -> None:
        self.assertEqual(analytics._range_to_days("24h"), 1)
        self.assertEqual(analytics._range_to_days("1d"), 1)
        self.assertEqual(analytics._range_to_days("3d"), 3)
        self.assertEqual(analytics._range_to_days("14d"), 14)

        base_ms = 1_797_900_000_000
        # 6 hours of 1-min samples with one 10-min parked ICCU top-up at hour 3
        samples = []
        for m in range(360):
            v = 14.35 if 180 <= m < 190 else (12.58 if m % 15 else 12.42)
            samples.append({"t": base_ms + m * 60_000, "v": v, "temp_c": 2})

        sl_full = battery_12v.slice_bvm02_window([], samples, {"volts": 12.58}, max_points=1000)
        self.assertTrue(sl_full["ok"])
        self.assertEqual(sl_full["total_samples"], 360)
        self.assertEqual(sl_full["window_samples"], 360)
        self.assertEqual(sl_full["returned_points"], 360)
        self.assertEqual(sl_full["stats"]["topup_count"], 1)
        self.assertEqual(sl_full["stats"]["max_v"], 14.35)
        self.assertEqual(sl_full["stats"]["min_v"], 12.42)

        # Zoom into 1-hour slice excluding the top-up
        sl_zoom = battery_12v.slice_bvm02_window(
            [], samples, {"volts": 12.58}, start_ms=base_ms, end_ms=base_ms + 60 * 60_000, max_points=500
        )
        self.assertEqual(sl_zoom["window_samples"], 61)
        self.assertEqual(sl_zoom["stats"]["topup_count"], 0)
        self.assertEqual(sl_zoom["all_min_ms"], base_ms)

        # Verify modal hooks exist in frontend card
        js = (REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-analytics-card.js").read_text(encoding="utf-8")
        self.assertIn("id=\"chart-modal\"", js)
        self.assertIn("/bvm02?", js)
        self.assertIn("data-expand-chart=\"battery_12v\"", js)
        self.assertIn("id=\"cm-chk-default\"", js)

        # Verify ±5-min active padding & >=6m / >=3-sample minimum pulse filter drop brief post-drive blips
        drv_s = base_ms + 60 * 60_000
        drv_e = drv_s + 20 * 60_000
        drv_rec = {
            "id": "drv-pad",
            "kind": "drive",
            "started_ms": drv_s,
            "ended_ms": drv_e,
            "duration_sec": 1200,
            "min_12v_soc": 92,
            "b12": {"b12_v": 1, "soc_12v_start": 92, "soc_12v_end": 94, "samples_1m": [[drv_s, 92], [drv_e, 94]]},
        }
        blip_samples = []
        for m in range(0, 360):
            ts = base_ms + m * 60_000
            v = 12.64
            if drv_s <= ts <= drv_e + 3 * 60_000:
                v = 14.30  # drive + 3-min post-drive RTC skew spillover (must be ignored by ±5m pad)
            elif base_ms + 150 * 60_000 <= ts <= base_ms + 151 * 60_000:
                v = 14.20  # isolated 2-sample (3m) parked blip (must be ignored by min-duration filter)
            elif base_ms + 240 * 60_000 <= ts < base_ms + 260 * 60_000:
                v = 14.65  # genuine 20-min parked ICCU top-up (must count as 1)
            blip_samples.append({"t": ts, "v": v})
        res_pad = battery_12v.analyze_12v_health(
            [drv_rec],
            {"vehicle": {"soc_12v": 94, "bvm02_voltage_v": 12.64}},
            bvm02_samples=blip_samples,
            now_ts=(base_ms + 360 * 60_000) / 1000.0,
            range_days=7,
        )
        self.assertEqual(res_pad["bvm02"]["topups_7d"], 1)
        self.assertEqual(res_pad["verdict"], "Normal")
        sl_pad = battery_12v.slice_bvm02_window([drv_rec], blip_samples, max_points=1000)
        self.assertEqual(sl_pad["stats"]["topup_count"], 1)

    def test_ev_lab_deep_analytics_and_stitched_trip_telemetry(self) -> None:
        from custom_components.gen5w import deep_analytics

        with tempfile.TemporaryDirectory() as tmp:
            entry = _FakeEntry(
                {
                    CONF_VEHICLE_ID: "ioniq5-lab",
                    CONF_VEHICLE_NAME: "Ioniq 5",
                    CONF_HA_URL: "http://ha.local:8123",
                    CONF_SCOPED_TOKEN: "tok-lab",
                }
            )
            coord = coordinator.Gen5wVehicleCoordinator(None, entry, Path(tmp), defer_io=False)
            ing_res = coord.store.ingest_archive("2026-12-20__drive.tar.gz", "drive", _make_sample_drive_tar_gz())
            t_start = int(ing_res["record"]["started_ms"])
            coord.store.ingest_bvm02_history(
                [{"t": t_start + m * 60_000, "v": 14.35 if m < 15 else 12.64, "temp_c": 4} for m in range(60)],
                meta={"volts": 12.64, "mac": "AA:BB:CC:DD:EE:FF"},
            )

            payload = asyncio.run(
                deep_analytics.async_build_deep_analytics_payload(None, coord, range_key="all", bvm_range_key="all")
            )
            self.assertTrue(payload["ok"])
            self.assertIn("bvm02_timeline", payload)
            self.assertTrue(payload["bvm02_timeline"]["available"])
            self.assertGreaterEqual(len(payload["bvm02_timeline"]["event_bands"]), 1)
            self.assertIn("b12_longitudinal", payload)
            self.assertIn("efficiency_matrix", payload)
            self.assertEqual(len(payload["efficiency_matrix"]["temp_labels_f"]), 6)
            self.assertIn("comed_charging_lab", payload)
            self.assertEqual(len(payload["comed_charging_lab"]["hourly_profile"]), 24)
            self.assertGreaterEqual(len(payload["scope_trips"]), 1)

            trip_id = payload["scope_trips"][0]["id"]
            telem = deep_analytics.load_stitched_trip_telemetry_sync(coord.store, trip_id)
            self.assertIsNotNone(telem)
            self.assertTrue(telem["ok"])
            self.assertGreater(len(telem["points"]), 0)
            self.assertIn("peak_drive_kw", telem["stats"])

        # Verify vendored ECharts and EV Lab card exist and auto-register
        echarts_min = REPO_ROOT / "custom_components" / "gen5w" / "panel" / "vendor" / "echarts.min.js"
        lab_card = REPO_ROOT / "custom_components" / "gen5w" / "panel" / "gen5w-echarts-card.js"
        self.assertTrue(echarts_min.is_file() and echarts_min.stat().st_size > 200_000)
        self.assertTrue(lab_card.is_file())
        self.assertIn("gen5w-echarts-card", lab_card.read_text(encoding="utf-8"))
        self.assertIn("gen5w-echarts-card.js", (REPO_ROOT / "custom_components" / "gen5w" / "__init__.py").read_text(encoding="utf-8"))

        # Verify AGM vs Flooded vs LiFePO4 12V OCV curves (12.66V -> ~98% flooded vs ~87% AGM)
        self.assertGreaterEqual(battery_12v.estimate_soc_from_ocv(12.66, battery_type="flooded"), 97.0)
        agm_soc = battery_12v.estimate_soc_from_ocv(12.66, battery_type="agm")
        self.assertTrue(85.0 <= agm_soc <= 89.0, f"Expected AGM 12.66V ~87%, got {agm_soc}")
        lfp_soc = battery_12v.estimate_soc_from_ocv(13.25, battery_type="lifepo4")
        self.assertTrue(75.0 <= lfp_soc <= 85.0, f"Expected LiFePO4 13.25V ~80%, got {lfp_soc}")


if __name__ == "__main__":
    unittest.main()
