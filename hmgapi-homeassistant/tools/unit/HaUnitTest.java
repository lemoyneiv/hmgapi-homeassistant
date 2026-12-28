package dev.lemoyne.homeassistant;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.zip.GZIPInputStream;

/**
 * Host unit test suite for {@code hmgapi-homeassistant} core components.
 */
public final class HaUnitTest {

    private static int passed = 0;
    private static int failed = 0;

    private static void check(String label, boolean cond) {
        if (cond) {
            passed++;
        } else {
            failed++;
            System.err.println("FAIL: " + label);
        }
    }

    private static void checkEq(String label, Object want, Object got) {
        boolean eq = (want == null) ? (got == null) : want.equals(got);
        if (eq) {
            passed++;
        } else {
            failed++;
            System.err.println("FAIL: " + label + " (wanted [" + want + "], got [" + got + "])");
        }
    }

    public static void main(String[] args) throws Exception {
        testHaConfigAndUsbProvisioning();
        testHomeWifiRouteAndSplitDns();
        testWebSocketAndArchiveUploadRoundTrip();
        testTelemetryRecorderPreservesLocalGps();
        testBinderClassResolverAndGen3Decoders();
        testKeepAwakePeerLeaseAndServiceWakeThrottle();
        testTelemetryShutdownFlushAndColdBootRecovery();
        testBvm02HandoffReaderAndWatermarking();
        testIg3ClimateController();

        System.out.println("HaUnitTest: " + passed + " passed, " + failed + " failed");
        if (failed > 0) {
            System.exit(1);
        }
    }

    private static void testHaConfigAndUsbProvisioning() throws Exception {
        HaConfig.ParsedEndpoint lan = HaConfig.parseEndpointUrl("http://192.168.1.42:8123/");
        check("lan endpoint parsed", lan != null);
        checkEq("lan tls=false", Boolean.FALSE, Boolean.valueOf(lan.useTls));
        checkEq("lan host", "192.168.1.42", lan.host);
        checkEq("lan port", Integer.valueOf(8123), Integer.valueOf(lan.port));
        checkEq("lan ws path", "/api/gen5w/ws", lan.apiPath("/api/gen5w/ws"));

        HaConfig.ParsedEndpoint caddy = HaConfig.parseEndpointUrl("https://ha.home.example.com");
        check("caddy split-dns endpoint parsed", caddy != null);
        checkEq("caddy tls=true", Boolean.TRUE, Boolean.valueOf(caddy.useTls));
        checkEq("caddy host", "ha.home.example.com", caddy.host);
        checkEq("caddy port 443", Integer.valueOf(443), Integer.valueOf(caddy.port));

        File tmp = createTempDir("haconfig");
        try {
            File usbStick = new File(tmp, "usb0");
            File haFolder = new File(usbStick, "HomeAssistant");
            haFolder.mkdirs();
            File usbCfg = new File(haFolder, "config.json");
            String raw = "{\"ha_url\":\"https://ha.home.example.com\",\"vehicle_id\":\"neev-c88b2d\","
                    + "\"vehicle_name\":\"Ioniq 5\",\"scoped_token\":\"gha1_testsecret123\","
                    + "\"quick_actions\":[{\"id\":\"cover.garage_door\",\"label\":\"Garage Door\",\"subtitle\":\"Toggle\"}]}";
            writeUtf8(usbCfg, raw);

            File vault = new File(tmp, "vault/config.json");
            HaConfig.UsbImportResult imp = HaConfig.tryImportFromUsbRoots(new String[]{usbStick.getPath()}, vault);
            check("usb config imported", imp.imported);
            check("usb plaintext config deleted after import", !usbCfg.exists());

            HaConfig loaded = HaConfig.loadFromFile(vault);
            check("vault config valid", loaded.isConfigured());
            checkEq("vault vehicleId", "neev-c88b2d", loaded.vehicleId);
            checkEq("vault token", "gha1_testsecret123", loaded.scopedToken);
            checkEq("vault quick actions count", Integer.valueOf(1), Integer.valueOf(loaded.quickActions.size()));
            checkEq("vault quick action id", "cover.garage_door", loaded.quickActions.get(0).id);
        } finally {
            deleteRec(tmp);
        }
    }

    private static void testHomeWifiRouteAndSplitDns() throws Exception {
        File tmp = createTempDir("wifi");
        DatagramSocket mockDns = new DatagramSocket(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0));
        final int dnsPort = mockDns.getLocalPort();
        try {
            File wifiJson = new File(tmp, "wifi.json");
            writeUtf8(wifiJson, "{\"state\":\"up\",\"ip\":\"192.168.1.88\",\"rssi\":-68,"
                    + "\"adbActive\":true,\"adbEndpoint\":\"192.168.1.88:5555\",\"dns1\":\"192.168.1.1\"}");
            HomeWifiRoute.Snapshot snap = HomeWifiRoute.sampleFromFiles(wifiJson);
            check("wifi up detected", snap.homeWifiUp);
            checkEq("wifi rssi", Integer.valueOf(-68), Integer.valueOf(snap.rssiDbm));
            check("adb active detected", snap.adbActive);
            checkEq("adb endpoint", "192.168.1.88:5555", snap.adbEndpoint);
            check("dns server extracted", snap.dnsServers.contains("192.168.1.1"));

            File downJson = new File(tmp, "wifi-down.json");
            writeUtf8(downJson, "{\"state\":\"down\"}");
            HomeWifiRoute.Snapshot down = HomeWifiRoute.sampleFromFiles(downJson);
            check("wifi down blocks route", !down.homeWifiUp);

            // Verify split-DNS UDP resolution resolves ha.home.example.com -> 192.168.1.50
            Thread dnsThread = new Thread() {
                @Override
                public void run() {
                    try {
                        byte[] buf = new byte[512];
                        DatagramPacket req = new DatagramPacket(buf, buf.length);
                        mockDns.receive(req);
                        byte[] q = Arrays.copyOf(req.getData(), req.getLength());
                        ByteArrayOutputStream resp = new ByteArrayOutputStream();
                        resp.write(q[0]);
                        resp.write(q[1]);
                        resp.write(0x81);
                        resp.write(0x80);
                        resp.write(0x00); resp.write(0x01); // QDCOUNT=1
                        resp.write(0x00); resp.write(0x01); // ANCOUNT=1
                        resp.write(0x00); resp.write(0x00);
                        resp.write(0x00); resp.write(0x00);
                        resp.write(q, 12, q.length - 12);
                        resp.write(new byte[]{(byte) 0xC0, 0x0C, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x3C, 0x00, 0x04});
                        resp.write(new byte[]{(byte) 192, (byte) 168, 1, 50});
                        byte[] out = resp.toByteArray();
                        mockDns.send(new DatagramPacket(out, out.length, req.getAddress(), req.getPort()));
                    } catch (Exception ignored) {}
                }
            };
            dnsThread.setDaemon(true);
            dnsThread.start();

            HomeWifiDnsResolver resolver = new HomeWifiDnsResolver(
                    InetAddress.getByName("127.0.0.1"),
                    new InetSocketAddress[]{new InetSocketAddress(InetAddress.getByName("127.0.0.1"), dnsPort)},
                    1500);
            InetAddress resolved = resolver.resolve("ha.home.example.com");
            checkEq("split-dns resolved private LAN IP", "192.168.1.50", resolved.getHostAddress());
        } finally {
            mockDns.close();
            deleteRec(tmp);
        }
    }

    private static void testWebSocketAndArchiveUploadRoundTrip() throws Exception {
        final ServerSocket srv = new ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"));
        final int port = srv.getLocalPort();
        final AtomicReference<String> receivedHello = new AtomicReference<String>("");
        final AtomicReference<byte[]> uploadedTar = new AtomicReference<byte[]>(null);
        final CountDownLatch welcomeLatch = new CountDownLatch(1);

        Thread serverThread = new Thread() {
            @Override
            public void run() {
                try {
                    // Connection 1: WebSocket /api/gen5w/ws
                    Socket c1 = srv.accept();
                    InputStream in = c1.getInputStream();
                    OutputStream out = c1.getOutputStream();
                    String wsKey = "";
                    while (true) {
                        String line = readCrLf(in);
                        if (line == null || line.isEmpty()) break;
                        if (line.toLowerCase().startsWith("sec-websocket-key:")) {
                            wsKey = line.substring(line.indexOf(':') + 1).trim();
                        }
                    }
                    String accept = HaWebSocketClient.computeAcceptKey(wsKey);
                    String hs = "HTTP/1.1 101 Switching Protocols\r\n"
                            + "Upgrade: websocket\r\n"
                            + "Connection: Upgrade\r\n"
                            + "Sec-WebSocket-Accept: " + accept + "\r\n\r\n";
                    out.write(hs.getBytes("US-ASCII"));
                    out.flush();

                    // Read client masked hello text frame
                    int b0 = in.read();
                    int b1 = in.read();
                    int len = b1 & 0x7F;
                    byte[] mask = new byte[4];
                    in.read(mask);
                    byte[] payload = new byte[len];
                    in.read(payload);
                    for (int i = 0; i < len; i++) payload[i] ^= mask[i & 3];
                    receivedHello.set(new String(payload, "UTF-8"));

                    // Send unmasked server welcome frame + close frame
                    byte[] welcome = "{\"type\":\"welcome\",\"queued_commands\":[{\"id\":\"c1\",\"command\":\"lock\"}]}".getBytes("UTF-8");
                    out.write(0x81);
                    out.write(welcome.length);
                    out.write(welcome);
                    out.write(new byte[]{(byte) 0x88, 0x00});
                    out.flush();
                    c1.close();

                    // Connection 2: HTTP POST /api/gen5w/upload
                    Socket c2 = srv.accept();
                    InputStream in2 = c2.getInputStream();
                    OutputStream out2 = c2.getOutputStream();
                    int cl = 0;
                    while (true) {
                        String line = readCrLf(in2);
                        if (line == null || line.isEmpty()) break;
                        if (line.toLowerCase().startsWith("content-length:")) {
                            cl = Integer.parseInt(line.substring(line.indexOf(':') + 1).trim());
                        }
                    }
                    byte[] body = new byte[cl];
                    int off = 0;
                    while (off < cl) off += in2.read(body, off, cl - off);
                    uploadedTar.set(body);
                    byte[] resp = "{\"ok\":true}".getBytes("UTF-8");
                    String httpOk = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                            + resp.length + "\r\nConnection: close\r\n\r\n";
                    out2.write(httpOk.getBytes("US-ASCII"));
                    out2.write(resp);
                    out2.flush();
                    c2.close();
                } catch (Exception e) {
                    e.printStackTrace();
                }
            }
        };
        serverThread.setDaemon(true);
        serverThread.start();

        try {
            HaConfig cfg = new HaConfig(
                    "http://127.0.0.1:" + port,
                    "neev-c88b2d",
                    "Ioniq 5",
                    "gha1_unit_tok",
                    "",
                    Collections.<HaConfig.QuickAction>emptyList());
            TlsHttpClient.BindOptions bind = new TlsHttpClient.BindOptions(
                    InetAddress.getByName("127.0.0.1"), null, "TestLoopback");
            final HaWebSocketClient client = new HaWebSocketClient(cfg, bind, 3000, 5000);
            final AtomicReference<String> gotCmd = new AtomicReference<String>("");

            client.runBlocking(new HaWebSocketClient.Listener() {
                @Override
                public void onOpen(HaWebSocketClient ws) {
                    try {
                        ws.sendJson(new JSONObject().put("type", "hello").put("vehicle_id", "neev-c88b2d"));
                    } catch (Exception ignored) {}
                }

                @Override
                public void onJsonMessage(HaWebSocketClient ws, JSONObject message) {
                    JSONArray q = message.optJSONArray("queued_commands");
                    if (q != null && q.length() > 0) {
                        gotCmd.set(q.optJSONObject(0).optString("command", ""));
                        welcomeLatch.countDown();
                    }
                }

                @Override
                public void onClosed(HaWebSocketClient ws, String reason) {}
            });

            check("received welcome queued command", welcomeLatch.await(3, TimeUnit.SECONDS));
            checkEq("queued command is lock", "lock", gotCmd.get());
            check("server received hello frame", receivedHello.get().contains("neev-c88b2d"));

            byte[] tgz = new TarGzArchive().addUtf8("summary.json", "{\"tripKm\":12.4}").buildTarGz(1797000000L);
            TlsHttpClient.HttpResponse upResp = client.uploadArchive("drive", "gen5w-drive-test.tar.gz", tgz);
            checkEq("upload HTTP 200", Integer.valueOf(200), Integer.valueOf(upResp.statusCode));
            check("uploaded bytes match tar.gz", Arrays.equals(tgz, uploadedTar.get()));
        } finally {
            srv.close();
        }
    }

    private static void testTelemetryRecorderPreservesLocalGps() throws Exception {
        File tmp = createTempDir("rec");
        try {
            TelemetryRecorder rec = new TelemetryRecorder(tmp);
            rec.configure("standard", true, "neev", "KVT49L", "0.1.0", "hmgapi-homeassistant@0.1.0", "");

            TelemetryRecorder.StateSample st = new TelemetryRecorder.StateSample();
            st.pwrSt = 0;
            st.ign = 1;
            st.homeWifi = "waiting";

            TelemetryRecorder.DynamicsSample dyn = new TelemetryRecorder.DynamicsSample();
            dyn.speedKmh = 72.5f;
            dyn.gearPos = 5;

            TelemetryRecorder.EvCabinSample ev = new TelemetryRecorder.EvCabinSample();
            ev.hvSoc = 78.5f;
            ev.soc12v = 91;
            ev.odometerKm = 18420.6f;
            ev.gpsFix = true;
            ev.gpsLat = 41.878113;
            ev.gpsLon = -87.629799;
            ev.headingDeg = 182.0;

            long t0 = 1797030000000L;
            rec.onTick("9ef6eb99-1111", t0, 10000L, true, st, dyn, ev, null, null);
            rec.appendAllowlistedLogcatLine("12-11 18:50:00.000 I/HmgHa( 1234): connected to 192.168.1.42");
            boolean closed = rec.flushAndCloseSegment(t0 + 15000L, 25000L, "PARKED_IG_OFF", null, null);
            check("drive segment closed and spooled", closed);

            List<File> archives = rec.listPendingArchives();
            checkEq("1 archive spooled", Integer.valueOf(1), Integer.valueOf(archives.size()));
            check("archive contains __gen5w-drive-", archives.get(0).getName().contains("__gen5w-drive-"));

            // Decompress tar.gz and verify raw GPS coordinates + unscrubbed LAN IP are preserved
            byte[] gz = readAll(archives.get(0));
            GZIPInputStream gis = new GZIPInputStream(new ByteArrayInputStream(gz));
            ByteArrayOutputStream tarBytes = new ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            int n;
            while ((n = gis.read(buf)) >= 0) tarBytes.write(buf, 0, n);
            gis.close();
            String tarText = new String(tarBytes.toByteArray(), "UTF-8");
            check("raw GPS lat preserved for HA map", tarText.contains("41.87811"));
            check("raw GPS lon preserved for HA map", tarText.contains("-87.6298") || tarText.contains("-87.62979"));
            check("unscrubbed LAN IP preserved in local logcat", tarText.contains("192.168.1.42"));
            check("deleteArchive removes spooled file", rec.deleteArchive(archives.get(0).getName()));
            checkEq("0 archives after delete", Integer.valueOf(0), Integer.valueOf(rec.countSpooledArchives()));
        } finally {
            deleteRec(tmp);
        }
    }

    private static void testBinderClassResolverAndGen3Decoders() throws Exception {
        File tmp = createTempDir("binder");
        try {
            File hcanJar = new File(tmp, "com.hkmc.ext.hcan.jar");
            File infoOdex = new File(tmp, "com.infobank.odex");
            writeUtf8(hcanJar, "stub");
            writeUtf8(infoOdex, "odex");

            String dexPath = BinderClassResolver.buildDexPath(new String[]{
                hcanJar.getAbsolutePath(),
                new File(tmp, "com.infobank.jar").getAbsolutePath(),
                new File(tmp, "missing.jar").getAbsolutePath()
            });
            check("buildDexPath includes .jar file", dexPath.contains("com.hkmc.ext.hcan.jar"));
            check("buildDexPath includes .jar with paired .odex", dexPath.contains("com.infobank.jar"));
            check("buildDexPath excludes missing jar", !dexPath.contains("missing.jar"));
            checkEq("buildDexPath falls back when none exist",
                    BinderClassResolver.FALLBACK_DEX_PATH,
                    BinderClassResolver.buildDexPath(new String[]{"/nonexistent/nope.jar"}));

            // Compile a real external AIDL $Stub class outside the default classpath and load via fallback ClassLoader
            final String syntheticStubName = "com.hkmc.telematics.hscan.tm_interface.ITM_HSCANService$Stub";
            File extClassesDir = new File(tmp, "ext_classes");
            File pkgDir = new File(extClassesDir, "com/hkmc/telematics/hscan/tm_interface");
            pkgDir.mkdirs();
            File stubSrc = new File(pkgDir, "ITM_HSCANService.java");
            writeUtf8(stubSrc,
                    "package com.hkmc.telematics.hscan.tm_interface;\n"
                    + "public interface ITM_HSCANService {\n"
                    + "    public static final class Stub {}\n"
                    + "}\n");
            javax.tools.JavaCompiler compiler = javax.tools.ToolProvider.getSystemJavaCompiler();
            int crc = compiler.run(null, null, null, "-d", extClassesDir.getAbsolutePath(), stubSrc.getAbsolutePath());
            checkEq("compiled synthetic ITM_HSCANService$Stub", Integer.valueOf(0), Integer.valueOf(crc));

            boolean defaultMissing = false;
            try {
                Class.forName(syntheticStubName);
            } catch (ClassNotFoundException expected) {
                defaultMissing = true;
            }
            check("ITM_HSCANService$Stub is absent from default classpath", defaultMissing);

            ClassLoader fallback = new java.net.URLClassLoader(
                    new java.net.URL[]{extClassesDir.toURI().toURL()},
                    HaUnitTest.class.getClassLoader());
            Class<?> resolved = BinderClassResolver.resolveClass(syntheticStubName, fallback);
            checkEq("resolveClass loads external Stub from fallback ClassLoader",
                    syntheticStubName, resolved.getName());

            boolean threw = false;
            try {
                BinderClassResolver.resolveClass("com.hkmc.nonexistent.Missing$Stub", fallback);
            } catch (ClassNotFoundException expected) {
                threw = true;
            }
            check("resolveClass rethrows when absent in both loaders", threw);

            // GEN3 (260507 Ioniq 5) HEV & HSCAN signal decoders
            checkEq("HEV 0x19 DISPLAY_SOC 155 -> 77.5%",
                    Float.valueOf(77.5f),
                    Float.valueOf(BinderClassResolver.decodeHevDisplaySoc(155, 0.0f)));
            check("GEN3 unfilled HSCAN 0.0% does not clobber unknown HEV SoC",
                    Float.isNaN(BinderClassResolver.decodeHevDisplaySoc(0, 0.0f)));
            checkEq("HSCAN >0% used when HEV unavailable",
                    Float.valueOf(64.0f),
                    Float.valueOf(BinderClassResolver.decodeHevDisplaySoc(-1, 64.0f)));

            checkEq("HEV 0x31 ENERGYMAP 27400 * 2Wh -> 54.8 kWh",
                    Float.valueOf(54.8f),
                    Float.valueOf(BinderClassResolver.decodeHevRemainingEnergyKwh(27400)));
            check("HEV 0x31 0xFFFF sentinel rejected",
                    Float.isNaN(BinderClassResolver.decodeHevRemainingEnergyKwh(0xFFFF)));

            checkEq("Target SoC prefers valid HSCAN 80%",
                    Integer.valueOf(80),
                    Integer.valueOf(BinderClassResolver.decodeTargetSocPercent(80, 0)));
            checkEq("Target SoC decodes HEV 0.5% steps (160 -> 80%)",
                    Integer.valueOf(80),
                    Integer.valueOf(BinderClassResolver.decodeTargetSocPercent(0, 160)));
            checkEq("Target SoC decodes HEV 0.5% steps (180 -> 90%)",
                    Integer.valueOf(90),
                    Integer.valueOf(BinderClassResolver.decodeTargetSocPercent(-1, 180)));

            checkEq("DTE prefers realTimeAbleDriveDistance when >0",
                    Integer.valueOf(312),
                    Integer.valueOf(BinderClassResolver.decodeEstimatedRangeKm(312, 300, 320.4f)));
            checkEq("DTE falls back to ableDistanceCaseAirConOff when real-time is 0",
                    Integer.valueOf(215),
                    Integer.valueOf(BinderClassResolver.decodeEstimatedRangeKm(0, -1, 214.6f)));
            checkEq("DTE returns -1 when all sources unavailable",
                    Integer.valueOf(-1),
                    Integer.valueOf(BinderClassResolver.decodeEstimatedRangeKm(0, 0, 0.0f)));

            checkEq("HEV ELECTRIC_DTE 164 mi (TRIP_UNIT=2) -> 264 km",
                    Integer.valueOf(264),
                    Integer.valueOf(BinderClassResolver.decodeHevDteKm(164, 164, 2)));
            checkEq("HEV ELECTRIC_DTE 280 km (TRIP_UNIT=1) -> 280 km",
                    Integer.valueOf(280),
                    Integer.valueOf(BinderClassResolver.decodeHevDteKm(280, 0, 1)));
            checkEq("HEV DTE rejects 1023/4095 sentinels and falls back cleanly",
                    Integer.valueOf(-1),
                    Integer.valueOf(BinderClassResolver.decodeHevDteKm(1023, 4095, 2)));

            // E-GMP authoritative cabin ignition gate (ignores bcmIgn IG3 rail false-positives in pwrSt=6/2/7/255)
            check("pwrSt=0 (POWER_ON) -> cabin ignition ON",
                    BinderClassResolver.isCabinIgnitionOn(0, false, false));
            check("pwrSt=1 (ACC_ON) -> cabin ignition ON",
                    BinderClassResolver.isCabinIgnitionOn(1, false, false));
            check("pwrSt=6 (DELAY_MODE dark standby) with bcmIgn=true (IG3 charging/LDC) -> cabin ignition OFF",
                    !BinderClassResolver.isCabinIgnitionOn(6, false, true));
            check("pwrSt=2 (ADM) with bcmIgn=true -> cabin ignition OFF",
                    !BinderClassResolver.isCabinIgnitionOn(2, false, true));
            check("pwrSt=7 (PRE_SYSTEM_OFF) -> cabin ignition OFF",
                    !BinderClassResolver.isCabinIgnitionOn(7, false, true));
            check("prepOff=true overrides pwrSt=0 -> cabin ignition OFF",
                    !BinderClassResolver.isCabinIgnitionOn(0, true, true));
            check("pwrSt=-1 (power service unavailable) falls back to bcmIgn",
                    BinderClassResolver.isCabinIgnitionOn(-1, false, true)
                    && !BinderClassResolver.isCabinIgnitionOn(-1, false, false));

            // GEN3 E-GMP HEV power breakdown decoders + legacy HSCAN fallbacks
            checkEq("HEV DATC_CLMTPWRCNSMPTN_W 42 * 20W -> 840W (ignoring GEN3 HSCAN 0)",
                    Integer.valueOf(840),
                    Integer.valueOf(BinderClassResolver.decodeClimatePowerW(42, 0)));
            checkEq("HEV DATC_CLMTPWRCNSMPTN_W 0 * 20W -> 0W when HVAC off",
                    Integer.valueOf(0),
                    Integer.valueOf(BinderClassResolver.decodeClimatePowerW(0, 0)));
            checkEq("Climate power falls back to legacy HSCAN >0 when HEV sentinel 0xFFFF",
                    Integer.valueOf(1250),
                    Integer.valueOf(BinderClassResolver.decodeClimatePowerW(0xFFFF, 1250)));

            checkEq("Battery-care power sums XEV_BATHEATPWRMONCON_W (1800W) + DATC_BATTERYCOMPPWRCON_W (15*20W=300W)",
                    Integer.valueOf(2100),
                    Integer.valueOf(BinderClassResolver.decodeBatteryCarePowerW(1800, 15, 0)));
            checkEq("Battery-care power falls back to legacy HSCAN >0 when HEV unavailable",
                    Integer.valueOf(900),
                    Integer.valueOf(BinderClassResolver.decodeBatteryCarePowerW(0xFFFF, -1, 900)));

            checkEq("Aux electronics power decodes PWR_OTHER_ECU 24 * 10W -> 240W",
                    Integer.valueOf(240),
                    Integer.valueOf(BinderClassResolver.decodeAuxElectronicsPowerW(24, 0)));
            checkEq("Aux electronics power falls back to legacy HSCAN >0 when HEV unavailable",
                    Integer.valueOf(310),
                    Integer.valueOf(BinderClassResolver.decodeAuxElectronicsPowerW(-1, 310)));

            // MotorPowerTracker: cumulative MG1+MG2 net Wh -> signed traction/regen kW
            BinderClassResolver.MotorPowerTracker mpt = new BinderClassResolver.MotorPowerTracker();
            check("MotorPowerTracker first sample returns NaN",
                    Float.isNaN(mpt.step(10_000L, 1000, 2000)));
            // +15 Wh over 3.0s = +18.0 kW traction
            checkEq("MotorPowerTracker +15 Wh / 3.0s -> +18.0 kW",
                    Float.valueOf(18.0f),
                    Float.valueOf(mpt.step(13_000L, 1005, 2010)));
            // -30 Wh over next 3.0s = -36.0 kW regen
            checkEq("MotorPowerTracker -30 Wh / 3.0s -> -36.0 kW regen",
                    Float.valueOf(-36.0f),
                    Float.valueOf(mpt.step(16_000L, 995, 1990)));
            check("MotorPowerTracker rejects dual 0xFFFF sentinels",
                    Float.isNaN(mpt.step(17_000L, 0xFFFF, 0xFFFF)));
            checkEq("resolveDrivetrainKw uses HEV tracked kW when GEN3 HSCAN returns 0.0",
                    Float.valueOf(-36.0f),
                    Float.valueOf(BinderClassResolver.resolveDrivetrainKw(0.0f, -36.0f)));
            checkEq("resolveDrivetrainKw prefers non-zero legacy HSCAN kW when present",
                    Float.valueOf(24.5f),
                    Float.valueOf(BinderClassResolver.resolveDrivetrainKw(24.5f, 18.0f)));

            // TelemetryRecorder: pre-RTC (2015-01-01) cold-boot backfill + GEN3 decreasing ENERGYMAP driveDigest
            File recDir = new File(tmp, "gen3_rec");
            TelemetryRecorder rec = new TelemetryRecorder(recDir);
            rec.configure("standard", true, "neev", "KVT49L", "0.1.14", "hmgapi-homeassistant@0.1.14", "");
            TelemetryRecorder.StateSample st = new TelemetryRecorder.StateSample();
            st.pwrSt = 0;
            st.ign = 1;
            TelemetryRecorder.DynamicsSample dyn = new TelemetryRecorder.DynamicsSample();
            dyn.speedKmh = 80.0f;
            TelemetryRecorder.EvCabinSample ev1 = new TelemetryRecorder.EvCabinSample();
            ev1.hvSoc = 80.0f;
            ev1.batKwhSum = 58.00f; // GEN3 remaining pack energy (kWh)
            ev1.drivetrainKw = 22.0f;
            ev1.airconW = 800;
            ev1.heaterW = 0;
            ev1.auxElecW = 240;
            ev1.odometerKm = 19000.0f;
            ev1.soc12v = 90;

            long preRtcStart = 1420104604000L; // 2015-01-01 cold boot before GPS/RTC sync
            rec.onTick("abcd1234-5678", preRtcStart, 5_000L, true, st, dyn, ev1, null, null);

            long postRtcMid = 1797510015000L; // 2026-12-17 after RTC sync (+10s elapsed)
            TelemetryRecorder.EvCabinSample ev2 = new TelemetryRecorder.EvCabinSample();
            ev2.hvSoc = 75.0f;
            ev2.batKwhSum = 54.00f; // 4.00 kWh consumed over 20.0 km
            ev2.drivetrainKw = -6.0f; // regen sample -> net avgDrivetrainKw = (22 + -6)/2 = 8.0 kW
            ev2.airconW = 600;
            ev2.heaterW = 200;
            ev2.auxElecW = 260;
            ev2.odometerKm = 19020.0f;
            ev2.soc12v = 92;
            rec.onTick("abcd1234-5678", postRtcMid, 15_000L, true, st, dyn, ev2, null, null);

            check("GEN3 drive closed cleanly",
                    rec.flushAndCloseSegment(postRtcMid + 5_000L, 20_000L, "PARKED_IG_OFF", null, null));
            List<File> arcs = rec.listPendingArchives();
            checkEq("1 GEN3 drive archive spooled", Integer.valueOf(1), Integer.valueOf(arcs.size()));
            byte[] gz = readAll(arcs.get(0));
            GZIPInputStream gis = new GZIPInputStream(new ByteArrayInputStream(gz));
            ByteArrayOutputStream tarBos = new ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            int n;
            while ((n = gis.read(buf)) >= 0) tarBos.write(buf, 0, n);
            gis.close();
            String tarStr = new String(tarBos.toByteArray(), "UTF-8");
            int sumIdx = tarStr.indexOf("{\"schema\":\"gen5w-telemetry-v1\"") >= 0
                    ? tarStr.indexOf("{\"schema\":\"gen5w-telemetry-v1\"")
                    : tarStr.indexOf("{\n  \"schema\": \"gen5w-telemetry-v1\"");
            check("summary.json found in GEN3 archive", sumIdx >= 0);
            int nulIdx = tarStr.indexOf('\0', sumIdx);
            String sumJsonRaw = (nulIdx > sumIdx ? tarStr.substring(sumIdx, nulIdx) : tarStr.substring(sumIdx)).trim();
            JSONObject sumObj = new JSONObject(sumJsonRaw);
            checkEq("pre-RTC startedWallMs backfilled to post-RTC start",
                    Long.valueOf(postRtcMid - 10_000L),
                    Long.valueOf(sumObj.optLong("startedWallMs", -1L)));
            check("segmentId backfilled to 2026 timestamp",
                    sumObj.optString("segmentId", "").startsWith("2026"));
            JSONObject digest = sumObj.optJSONObject("driveDigest");
            check("driveDigest present", digest != null);
            checkEq("GEN3 ENERGYMAP energyUsedKwh = 4.0", Double.valueOf(4.0), Double.valueOf(digest.optDouble("energyUsedKwh", -1.0)));
            checkEq("GEN3 ENERGYMAP whPerKm = 200.0", Double.valueOf(200.0), Double.valueOf(digest.optDouble("whPerKm", -1.0)));
            checkEq("GEN3 ENERGYMAP miPerKwh = 3.11", Double.valueOf(3.11), Double.valueOf(digest.optDouble("miPerKwh", -1.0)));
            checkEq("net signed avgDrivetrainKw = 8.0", Double.valueOf(8.0), Double.valueOf(digest.optDouble("avgDrivetrainKw", -999.0)));
            checkEq("avgAirconKw = 0.7", Double.valueOf(0.7), Double.valueOf(digest.optDouble("avgAirconKw", -1.0)));
            checkEq("avgHeaterKw = 0.1", Double.valueOf(0.1), Double.valueOf(digest.optDouble("avgHeaterKw", -1.0)));
            checkEq("avgAuxKw = 0.25", Double.valueOf(0.25), Double.valueOf(digest.optDouble("avgAuxKw", -1.0)));
        } finally {
            deleteRec(tmp);
        }
    }

    private static void testKeepAwakePeerLeaseAndServiceWakeThrottle() throws Exception {
        // 1. At-home arrival window emits exact HomeWifiKeepAwake.parsePeerLeaseJson schema
        HaKeepAwakePolicy.Decision dArrive = HaKeepAwakePolicy.evaluate(
                50_000L, 10_000L, true, false, false, 2, false,
                88, 72, "20m", false, true, true, 0L, true,
                false, 0L, false, 0L, false);
        check("arrival window active at home", dArrive.active);
        check("arrival window bounded (not unlimited)", !dArrive.unlimited);
        checkEq("arrival window reason", "arrival_window", dArrive.reason);
        JSONObject jArrive = HaKeepAwakePolicy.buildPeerLeaseJson(
                "boot-1213", 50_000L, dArrive, false, false, 88);
        checkEq("lease bootId", "boot-1213", jArrive.optString("bootId", ""));
        checkEq("lease peer id", "hmgapi-homeassistant", jArrive.optString("peer", ""));
        checkEq("lease delegatedPlatformControl=true", Boolean.TRUE, Boolean.valueOf(jArrive.optBoolean("delegatedPlatformControl", false)));
        checkEq("lease active=true", Boolean.TRUE, Boolean.valueOf(jArrive.optBoolean("active", false)));
        checkEq("lease unlimited=false", Boolean.FALSE, Boolean.valueOf(jArrive.optBoolean("unlimited", true)));
        checkEq("lease expiresAtElapsedMs", Long.valueOf(10_000L + 20L * 60_000L), Long.valueOf(jArrive.optLong("expiresAtElapsedMs", -1L)));
        checkEq("lease remainingSec", Integer.valueOf(1160), Integer.valueOf(jArrive.optInt("remainingSec", -99)));
        checkEq("lease updatedAtElapsedMs", Long.valueOf(50_000L), Long.valueOf(jArrive.optLong("updatedAtElapsedMs", -1L)));

        // 2. Active HV charging emits unlimited=true, remainingSec=-1, expiresAtElapsedMs=0
        HaKeepAwakePolicy.Decision dChg = HaKeepAwakePolicy.evaluate(
                90_000L, 10_000L, true, false, false, 6, false,
                95, 72, "20m", true, true, true, 0L, true,
                false, 0L, false, 0L, false);
        check("active charging holds unlimited lease", dChg.active && dChg.unlimited);
        JSONObject jChg = HaKeepAwakePolicy.buildPeerLeaseJson(
                "boot-1213", 90_000L, dChg, true, true, 95);
        checkEq("charging lease active=true", Boolean.TRUE, Boolean.valueOf(jChg.optBoolean("active", false)));
        checkEq("charging lease unlimited=true", Boolean.TRUE, Boolean.valueOf(jChg.optBoolean("unlimited", false)));
        checkEq("charging lease remainingSec=-1", Integer.valueOf(-1), Integer.valueOf(jChg.optInt("remainingSec", 0)));
        checkEq("charging lease expiresAtElapsedMs=0", Long.valueOf(0L), Long.valueOf(jChg.optLong("expiresAtElapsedMs", -1L)));

        // 3. Away-from-home 2-minute cutoff releases lease immediately when Home Wi-Fi never connected
        HaKeepAwakePolicy.Decision dAway = HaKeepAwakePolicy.evaluate(
                135_000L, 10_000L, true, false, false, 2, false,
                90, 72, "20m", false, false, false, 0L, false,
                false, 0L, false, 0L, false);
        check("away-from-home cuts keep-awake at >=2m when Home Wi-Fi absent",
                !dAway.active && dAway.awayFromHome && dAway.expiredLatch);
        checkEq("away-from-home reason", "away_from_home", dAway.reason);

        // 4. PRE_SYSTEM_OFF (pwrSt==7), OFF (pwrSt==255), and prepOff==true never hold or re-arm
        for (int offPwr : new int[]{7, 255}) {
            HaKeepAwakePolicy.Decision dOff = HaKeepAwakePolicy.evaluate(
                    30_000L, 10_000L, true, false, false, offPwr, false,
                    95, 72, "20m", true, true, true, 0L, true,
                    false, 0L, false, 0L, false);
            check("pwrSt=" + offPwr + " immediately aborts keep-awake", !dOff.active && dOff.expiredLatch);
        }
        HaKeepAwakePolicy.Decision dPrep = HaKeepAwakePolicy.evaluate(
                30_000L, 10_000L, true, false, false, 6, true,
                95, 72, "20m", true, true, true, 0L, true,
                false, 0L, false, 0L, false);
        check("prepOff=true immediately aborts keep-awake", !dPrep.active && dPrep.expiredLatch);

        // 5. Low 12V and Sleep Now emit cutBy12vFloor=true / sleepRequested=true
        HaKeepAwakePolicy.Decision dLow12 = HaKeepAwakePolicy.evaluate(
                40_000L, 10_000L, true, false, false, 6, false,
                68, 72, "20m", false, true, true, 0L, true,
                false, 0L, false, 0L, false);
        JSONObject jLow12 = HaKeepAwakePolicy.buildPeerLeaseJson("boot-1213", 40_000L, dLow12, false, false, 68);
        check("low 12V marks cutBy12vFloor=true and active=false",
                !jLow12.optBoolean("active", true) && jLow12.optBoolean("cutBy12vFloor", false));

        HaKeepAwakePolicy.Decision dSleep = HaKeepAwakePolicy.evaluate(
                40_000L, 10_000L, true, false, false, 6, false,
                90, 72, "20m", false, true, true, 0L, true,
                true, 0L, false, 0L, false);
        JSONObject jSleep = HaKeepAwakePolicy.buildPeerLeaseJson("boot-1213", 40_000L, dSleep, false, false, 90);
        check("Sleep Now marks sleepRequested=true and active=false",
                !jSleep.optBoolean("active", true) && jSleep.optBoolean("sleepRequested", false));

        // 6. HaService wake throttle: never fires during 0..30s boot runway or when HaService recently contacted IPC
        check("no service wake before sys.boot_completed=1",
                !HaKeepAwakePolicy.shouldWakeAppService(60_000L, 0L, 0L, false));
        check("no service wake inside 30s cold-boot AA runway",
                !HaKeepAwakePolicy.shouldWakeAppService(25_000L, 0L, 0L, true));
        check("no service wake when HaService polled IPC 5s ago",
                !HaKeepAwakePolicy.shouldWakeAppService(60_000L, 0L, 55_000L, true));
        check("wakes service when zero IPC contact for >=45s after boot runway",
                HaKeepAwakePolicy.shouldWakeAppService(60_000L, 0L, 10_000L, true));
        check("throttles repeated wake attempts within 45s",
                !HaKeepAwakePolicy.shouldWakeAppService(80_000L, 60_000L, 10_000L, true));

        // 7. Silent 35s TCU wake away from home: honors hmgapi.wifi keepawake.json awayFromHome=true immediately
        String hmgAwayJson = "{\"bootId\":\"boot-1214\",\"active\":false,\"effectiveActive\":true,"
                + "\"awayFromHome\":true,\"updatedAtElapsedMs\":36000}\n";
        check("parses fresh awayFromHome=true from keepawake.json",
                HaKeepAwakePolicy.isHmgKeepAwakeFreshAwayFromHome(hmgAwayJson, "boot-1214", 37_000L));
        check("rejects stale awayFromHome from previous boot",
                !HaKeepAwakePolicy.isHmgKeepAwakeFreshAwayFromHome(hmgAwayJson, "boot-other", 37_000L));
        HaKeepAwakePolicy.Decision dSilentTcu = HaKeepAwakePolicy.evaluate(
                37_000L, 1_000L, true, false, false, 6, false,
                86, 72, "20m", false, false, false, 0L, false, true,
                false, 0L, false, 0L, false);
        check("silent TCU wake releases peer lease at +36s when hmgapi.wifi reports awayFromHome=true",
                !dSilentTcu.active && dSilentTcu.awayFromHome && dSilentTcu.expiredLatch);
        checkEq("silent TCU wake release reason", "away_from_home", dSilentTcu.reason);

        // 8. Pre-RTC (2015-01-01) cold-boot dropbox window guard excludes historical crashes from prior days
        long preRtc2015 = 1420104604000L; // 2015-01-01
        long oldCrashDec11 = 1796971798614L; // 3 days earlier
        long syncedEndDec14 = 1797268800000L; // 2026-12-14
        long segDurMs = 40_000L;
        check("pre-RTC start + post-RTC end excludes 3-day-old dropbox entry",
                !TelemetryRecorder.isDropboxTimestampInSegment(oldCrashDec11, preRtc2015, syncedEndDec14, segDurMs));
        check("pre-RTC start + post-RTC end still captures genuine in-segment post-RTC crash",
                TelemetryRecorder.isDropboxTimestampInSegment(syncedEndDec14 - 10_000L, preRtc2015, syncedEndDec14, segDurMs));
        check("pre-RTC start + pre-RTC end (no GPS) excludes post-2020 historical dropbox entries",
                !TelemetryRecorder.isDropboxTimestampInSegment(oldCrashDec11, preRtc2015, preRtc2015 + segDurMs, segDurMs));
        check("pre-RTC start captures genuine early-boot pre-RTC crash on same 2015 timeline",
                TelemetryRecorder.isDropboxTimestampInSegment(preRtc2015 + 5_000L, preRtc2015, syncedEndDec14, segDurMs));

        // 9. hmgapid version output parser & installed_mods fallback HMG-API version population
        checkEq("parses hmgapid version output",
                "2.0.0-alpha.8",
                HaConfig.parseHmgapidVersionOutput("hmgapid 2.0.0-alpha.8\n"));
        String realStateJson = "{\"serial\":1797271496000,\"ble\":true,\"mods\":{"
                + "\"hmgapi-homeassistant\":{\"enabled\":true,\"version\":\"0.1.11\"},"
                + "\"hmgapi-openlink\":{\"enabled\":false,\"version\":\"0.3.22\"}}}";
        JSONObject parsedMods = HaConfig.parseInstalledModsJson(realStateJson, "2.0.0-alpha.8");
        checkEq("populates hmgapi_version from @hmgapid fallback when omitted from state.json",
                "2.0.0-alpha.8",
                parsedMods.optString("hmgapi_version", ""));
        checkEq("preserves enabled mod version in installed_mods",
                "0.1.11",
                parsedMods.optJSONObject("mods").optJSONObject("hmgapi-homeassistant").optString("version", ""));
        checkEq("preserves disabled mod flag in installed_mods",
                Boolean.FALSE,
                Boolean.valueOf(parsedMods.optJSONObject("mods").optJSONObject("hmgapi-openlink").optBoolean("enabled", true)));

        // 10. Mid-charge router reboot / garage Wi-Fi drop (> 3m) after verified home connection never latches away_from_home
        HaKeepAwakePolicy.Decision midChgOutage = HaKeepAwakePolicy.evaluate(
                400_000L,   // nowElapsed
                20_000L,    // parkedSinceElapsed
                true,       // modEnabled
                false,      // carIgnOn
                false,      // openLinkEnabled
                2,          // pwrSt (ADM)
                false,      // prepOff
                95,         // soc12v
                72,         // min12vFloor
                "20m",      // keepChoice
                true,       // liveCharging = true
                false,      // homeWifiUp = false (dropped)
                true,       // everHomeWifiUpThisPark = true (verified at home!)
                100_000L,   // homeWifiLostSinceElapsed (300s ago > 180s HOME_RECONNECT_TIMEOUT_MS)
                true,       // hmgWifiOwnActive
                false,      // hmgWifiAwayFromHome
                false,      // manualSleepRequested
                0L,         // manualStayAwakeUntilElapsed
                true,       // syncCompletedThisPark
                50_000L,    // syncCompletedAtElapsed
                false);     // alreadyExpiredThisPark
        check("mid-charge Wi-Fi outage at home keeps peer lease active", midChgOutage.active && midChgOutage.unlimited);
        check("mid-charge Wi-Fi outage at home never sets awayFromHome or expiredLatch",
                !midChgOutage.awayFromHome && !midChgOutage.expiredLatch);
        checkEq("mid-charge Wi-Fi outage reason remains actively_charging", "actively_charging", midChgOutage.reason);
    }

    private static String gunzipToString(File gzFile) throws Exception {
        byte[] gz = readAll(gzFile);
        GZIPInputStream gis = new GZIPInputStream(new ByteArrayInputStream(gz));
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int n;
        while ((n = gis.read(buf)) >= 0) bos.write(buf, 0, n);
        gis.close();
        return new String(bos.toByteArray(), "UTF-8");
    }

    private static JSONObject extractSummaryJson(String tarStr) throws Exception {
        int sumIdx = tarStr.indexOf("{\"schema\":\"gen5w-telemetry-v1\"") >= 0
                ? tarStr.indexOf("{\"schema\":\"gen5w-telemetry-v1\"")
                : tarStr.indexOf("{\n  \"schema\": \"gen5w-telemetry-v1\"");
        check("summary.json found in archive", sumIdx >= 0);
        int nulIdx = tarStr.indexOf('\0', sumIdx);
        String raw = (nulIdx > sumIdx ? tarStr.substring(sumIdx, nulIdx) : tarStr.substring(sumIdx)).trim();
        return new JSONObject(raw);
    }

    private static void testTelemetryShutdownFlushAndColdBootRecovery() throws Exception {
        check("isShuttingDownPower(-1, false) = false", !BinderClassResolver.isShuttingDownPower(-1, false));
        check("isShuttingDownPower(0, false) = false", !BinderClassResolver.isShuttingDownPower(0, false));
        check("isShuttingDownPower(2, false) = false", !BinderClassResolver.isShuttingDownPower(2, false));
        check("isShuttingDownPower(6, false) = false", !BinderClassResolver.isShuttingDownPower(6, false));
        check("isShuttingDownPower(6, true) = true", BinderClassResolver.isShuttingDownPower(6, true));
        check("isShuttingDownPower(7, false) = true", BinderClassResolver.isShuttingDownPower(7, false));
        check("isShuttingDownPower(255, false) = true", BinderClassResolver.isShuttingDownPower(255, false));

        File tmp = createTempDir("tel-shutdown");
        try {
            File wifiLog = new File(tmp, "wifi-session.log");
            writeUtf8(wifiLog, "2026-12-18 00:31:33 PWRKEEP_STOP stop=OK(ps=7)\n");

            // 1. Clean parked charge shutdown flush (SYSTEM_OFF)
            File dir1 = new File(tmp, "r1");
            TelemetryRecorder r1 = new TelemetryRecorder(dir1);
            r1.configure("standard", true, "neev", "KVT49L", "0.1.15", "hmgapi-homeassistant@0.1.15", "");
            check("no active segment initially", !r1.hasActiveSegment());
            long t0 = 1797575629000L; // 2026-12-18T06:33:49Z
            TelemetryRecorder.StateSample st = new TelemetryRecorder.StateSample();
            st.pwrSt = 6;
            st.ign = 0;
            st.charging = true;
            st.pluggedIn = true;
            TelemetryRecorder.EvCabinSample ev1 = new TelemetryRecorder.EvCabinSample();
            ev1.hvSoc = 63.5f;
            ev1.obcAcKw = 9.5;
            ev1.soc12v = 98;
            r1.onTick("boot-old-1", t0, 10_000L, false, st, null, ev1, wifiLog, null);
            check("active segment after parked charge tick", r1.hasActiveSegment());

            TelemetryRecorder.EvCabinSample ev2 = new TelemetryRecorder.EvCabinSample();
            ev2.hvSoc = 80.0f;
            ev2.obcAcKw = 9.5;
            ev2.soc12v = 99;
            r1.onTick("boot-old-1", t0 + 300_000L, 310_000L, false, st, null, ev2, wifiLog, null);

            st.pwrSt = 7;
            st.charging = false;
            r1.onTick("boot-old-1", t0 + 305_000L, 315_000L, false, st, null, null, wifiLog, null);
            check("SYSTEM_OFF flush spools archive",
                    r1.flushAndCloseSegment(t0 + 305_000L, 315_000L, "SYSTEM_OFF", wifiLog, null));
            check("no active segment after flush", !r1.hasActiveSegment());
            check("second flush is no-op",
                    !r1.flushAndCloseSegment(t0 + 306_000L, 316_000L, "SYSTEM_OFF", wifiLog, null));

            List<File> arcs1 = r1.listPendingArchives();
            checkEq("1 SYSTEM_OFF archive spooled", Integer.valueOf(1), Integer.valueOf(arcs1.size()));
            check("SYSTEM_OFF archive dated 2026-12-18", arcs1.get(0).getName().startsWith("2026-12-18__neev__gen5w-park-"));
            String tar1 = gunzipToString(arcs1.get(0));
            JSONObject sum1 = extractSummaryJson(tar1);
            checkEq("SYSTEM_OFF outcome", "SYSTEM_OFF", sum1.optString("outcome", ""));
            checkEq("SYSTEM_OFF evSamples=2", Integer.valueOf(2), Integer.valueOf(sum1.optInt("evSamples", -1)));
            check("SYSTEM_OFF archive contains wifi-session.log", tar1.contains("PWRKEEP_STOP stop=OK(ps=7)"));
            check("SYSTEM_OFF archive contains driving.ndjson", tar1.contains("driving.ndjson"));

            // 2. Cold-boot recovery on pre-RTC (2015-01-01) clock preserves post-RTC endWall & wifi-session.log
            File dir2 = new File(tmp, "r2");
            TelemetryRecorder r2 = new TelemetryRecorder(dir2);
            r2.configure("standard", true, "neev", "KVT49L", "0.1.15", "hmgapi-homeassistant@0.1.15", "");
            st.pwrSt = 6;
            st.charging = true;
            r2.onTick("boot-cut-1", t0, 10_000L, false, st, null, ev1, wifiLog, null);
            r2.onTick("boot-cut-1", t0 + 300_000L, 310_000L, false, st, null, ev2, wifiLog, null);
            // Simulate sudden power cut: do NOT call flushAndCloseSegment; instantiate fresh recorder on new boot pre-RTC
            long preRtcNow = 1420104604000L; // 2015-01-01
            TelemetryRecorder r2New = new TelemetryRecorder(dir2);
            r2New.configure("standard", true, "neev", "KVT49L", "0.1.15", "hmgapi-homeassistant@0.1.15", "");
            check("cold-boot recovery returns true",
                    r2New.recoverInterruptedSegmentOnStartup("boot-new-2", preRtcNow, wifiLog));
            check("repeated recovery returns false",
                    !r2New.recoverInterruptedSegmentOnStartup("boot-new-2", preRtcNow, wifiLog));
            List<File> arcs2 = r2New.listPendingArchives();
            checkEq("1 recovered archive spooled", Integer.valueOf(1), Integer.valueOf(arcs2.size()));
            check("recovered archive uses post-RTC 2026-12-18 name (not 2015)",
                    arcs2.get(0).getName().startsWith("2026-12-18__neev__gen5w-park-20261218-"));
            String tar2 = gunzipToString(arcs2.get(0));
            JSONObject sum2 = extractSummaryJson(tar2);
            checkEq("recovered outcome = CUT_BY_COLD_BOOT", "CUT_BY_COLD_BOOT", sum2.optString("outcome", ""));
            checkEq("recovered endedWallMs preserves lastWall",
                    Long.valueOf(t0 + 300_000L), Long.valueOf(sum2.optLong("endedWallMs", -1L)));
            checkEq("recovered durationSec = 300", Long.valueOf(300L), Long.valueOf(sum2.optLong("durationSec", -1L)));
            checkEq("recovered daemonVersion = 0.1.15", "0.1.15", sum2.optString("daemonVersion", ""));
            check("recovered archive contains wifi-session.log", tar2.contains("PWRKEEP_STOP stop=OK(ps=7)"));
            check("recovered archive contains driving.ndjson", tar2.contains("driving.ndjson"));

            // 3. Cross-epoch meta (pre-RTC start, post-RTC last) clamps durationSec to 0; equal post-RTC start==last preserved
            File dir3 = new File(tmp, "r3");
            File live3 = new File(dir3, "telemetry-live");
            live3.mkdirs();
            writeUtf8(new File(live3, "events.ndjson"), "{\"ev\":\"SEGMENT_START\"}\n");
            writeUtf8(new File(live3, "live-meta.json"),
                    "{\"kind\":\"park\",\"bootTag\":\"aaaa\",\"carNamespace\":\"neev\","
                            + "\"startedWallMs\":" + preRtcNow + ",\"lastWallMs\":" + t0 + "}\n");
            TelemetryRecorder r3 = new TelemetryRecorder(dir3);
            r3.configure("standard", true, "neev", "KVT49L", "0.1.15", "", "");
            check("cross-epoch recovery returns true", r3.recoverInterruptedSegmentOnStartup("boot-x", preRtcNow, null));
            JSONObject sum3 = extractSummaryJson(gunzipToString(r3.listPendingArchives().get(0)));
            checkEq("cross-epoch durationSec clamped to 0", Long.valueOf(0L), Long.valueOf(sum3.optLong("durationSec", -1L)));
            checkEq("cross-epoch endedWallMs = t0", Long.valueOf(t0), Long.valueOf(sum3.optLong("endedWallMs", -1L)));

            // 4. Empty <3s live-meta.json stub is discarded without spooling
            File dir4 = new File(tmp, "r4");
            File live4 = new File(dir4, "telemetry-live");
            live4.mkdirs();
            writeUtf8(new File(live4, "live-meta.json"),
                    "{\"kind\":\"park\",\"bootTag\":\"aaaa\",\"carNamespace\":\"neev\","
                            + "\"startedWallMs\":" + t0 + ",\"lastWallMs\":" + t0 + "}\n");
            TelemetryRecorder r4 = new TelemetryRecorder(dir4);
            r4.configure("standard", true, "neev", "KVT49L", "0.1.15", "", "");
            check("empty <3s stub is discarded", !r4.recoverInterruptedSegmentOnStartup("boot-y", preRtcNow, null));
            checkEq("0 archives for empty stub", Integer.valueOf(0), Integer.valueOf(r4.listPendingArchives().size()));
        } finally {
            deleteRec(tmp);
        }
    }

    private static String readCrLf(InputStream in) throws Exception {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        while (true) {
            int c = in.read();
            if (c < 0) return b.size() == 0 ? null : new String(b.toByteArray(), "US-ASCII");
            if (c == '\n') break;
            if (c != '\r') b.write(c);
        }
        return new String(b.toByteArray(), "US-ASCII");
    }

    private static File createTempDir(String prefix) throws Exception {
        File f = File.createTempFile("hmgha-" + prefix + "-", "");
        f.delete();
        f.mkdirs();
        return f;
    }

    private static void writeUtf8(File f, String s) throws Exception {
        FileOutputStream fos = new FileOutputStream(f);
        try {
            fos.write(s.getBytes("UTF-8"));
        } finally {
            fos.close();
        }
    }

    private static byte[] readAll(File f) throws Exception {
        FileInputStream fis = new FileInputStream(f);
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] b = new byte[4096];
            int n;
            while ((n = fis.read(b)) >= 0) out.write(b, 0, n);
            return out.toByteArray();
        } finally {
            fis.close();
        }
    }

    private static void testBvm02HandoffReaderAndWatermarking() throws Exception {
        File tmp = createTempDir("bvm02");
        try {
            // 1. Vehicle without BVM02 (e.g. Luna): absent directory leaves snapshot completely untouched
            File missingDir = new File(tmp, "absent-handoff");
            File wmFile = new File(tmp, "bvm02_uploaded_ms.txt");
            JSONObject snapAbsent = new JSONObject();
            snapAbsent.put("soc_12v", 88);
            check("absent BVM02 returns false",
                    !Bvm02HandoffReader.attachLatestToSnapshot(snapAbsent, missingDir));
            check("absent BVM02 omits bvm02_voltage_v", !snapAbsent.has("bvm02_voltage_v"));
            JSONObject emptyBatch = Bvm02HandoffReader.readHistoryBatch(missingDir, wmFile, -1L, 100);
            check("absent BVM02 batch ok", emptyBatch.optBoolean("ok", false));
            checkEq("absent BVM02 sample count 0", Integer.valueOf(0), Integer.valueOf(emptyBatch.optJSONArray("samples").length()));

            // 2. Vehicle with BVM02: latest.json overlay + deduplicated, sorted, watermarked batching
            File handoffDir = new File(tmp, "handoff");
            handoffDir.mkdirs();
            long t0 = 1797940000_000L;
            writeUtf8(new File(handoffDir, "latest.json"),
                    "{\"schema\":\"bvm02-handoff-v1\",\"mac\":\"AA:BB:CC:DD:EE:FF\",\"name\":\"BVM02-BA71\","
                    + "\"fw_version\":1.14,\"hw_version\":2,\"centivolts\":1264,\"volts\":12.64,\"soc_pct\":97,"
                    + "\"status\":\"HEALTHY\",\"has_temp\":true,\"temp_c\":18,\"is_24v\":false,"
                    + "\"reading_at_ms\":" + t0 + ",\"synced_at_ms\":" + (t0 + 2000L)
                    + ",\"history_samples_total\":3}\n");
            writeUtf8(new File(handoffDir, "history.ndjson"),
                    "{\"t\":" + (t0 + 240_000L) + ",\"cv\":1442,\"v\":14.42,\"eng\":1}\n"
                    + "{\"t\":" + t0 + ",\"cv\":1252,\"v\":12.52}\n"
                    + "{\"t\":" + (t0 + 10_000L) + ",\"cv\":1254,\"v\":12.54,\"temp_c\":17}\n" // same minute -> overwrites t0
                    + "{\"t\":1000,\"cv\":1250,\"v\":12.50}\n" // pre-2020 -> filtered
                    + "{\"t\":" + (t0 + 120_000L) + ",\"cv\":1260,\"v\":12.60}\n");

            JSONObject snap = new JSONObject();
            check("present BVM02 attaches cleanly",
                    Bvm02HandoffReader.attachLatestToSnapshot(snap, handoffDir));
            checkEq("bvm02_voltage_v = 12.64", Double.valueOf(12.64), Double.valueOf(snap.optDouble("bvm02_voltage_v", -1.0)));
            checkEq("bvm02_temp_c = 18", Integer.valueOf(18), Integer.valueOf(snap.optInt("bvm02_temp_c", -99)));
            checkEq("bvm02_status = HEALTHY", "HEALTHY", snap.optString("bvm02_status", ""));
            checkEq("bvm02_mac", "AA:BB:CC:DD:EE:FF", snap.optString("bvm02_mac", ""));

            // Batch 1 with limit=2 -> returns first 2 sorted deduplicated samples, has_more=true
            JSONObject b1 = Bvm02HandoffReader.readHistoryBatch(handoffDir, wmFile, -1L, 2);
            check("b1 ok", b1.optBoolean("ok", false));
            check("b1 has_more=true", b1.optBoolean("has_more", false));
            JSONArray s1 = b1.optJSONArray("samples");
            checkEq("b1 count=2", Integer.valueOf(2), Integer.valueOf(s1.length()));
            checkEq("b1[0] deduped minute kept temp=17", Integer.valueOf(17), Integer.valueOf(s1.optJSONObject(0).optInt("temp_c", -1)));
            checkEq("b1[1] cv=1260", Integer.valueOf(1260), Integer.valueOf(s1.optJSONObject(1).optInt("cv", -1)));

            // Save watermark from batch 1 -> batch 2 returns only remaining 1 sample (14.42V, eng=1)
            long wm1 = b1.optLong("batch_max_ms", 0L);
            check("save watermark ok", Bvm02HandoffReader.saveUploadedWatermark(wmFile, wm1));
            checkEq("read watermark matches", Long.valueOf(wm1), Long.valueOf(Bvm02HandoffReader.readUploadedWatermark(wmFile)));

            JSONObject b2 = Bvm02HandoffReader.readHistoryBatch(handoffDir, wmFile, -1L, 10);
            check("b2 has_more=false", !b2.optBoolean("has_more", true));
            JSONArray s2 = b2.optJSONArray("samples");
            checkEq("b2 count=1", Integer.valueOf(1), Integer.valueOf(s2.length()));
            checkEq("b2[0] cv=1442", Integer.valueOf(1442), Integer.valueOf(s2.optJSONObject(0).optInt("cv", -1)));
            checkEq("b2[0] eng=1", Integer.valueOf(1), Integer.valueOf(s2.optJSONObject(0).optInt("eng", 0)));
            long highWm = b2.optLong("batch_max_ms", 0L);
            check("save high watermark ok", Bvm02HandoffReader.saveUploadedWatermark(wmFile, highWm));

            // 3. Historical backfill AFTER a high live watermark:
            //    bvm02-gen5w backfills older flash samples and sets backfill_at_ms in latest.json.
            long backfillTs = t0 + 500_000L;
            writeUtf8(new File(handoffDir, "latest.json"),
                    "{\"schema\":\"bvm02-handoff-v1\",\"mac\":\"AA:BB:CC:DD:EE:FF\",\"name\":\"BVM02-BA71\","
                    + "\"fw_version\":1.14,\"hw_version\":2,\"centivolts\":1264,\"volts\":12.64,\"soc_pct\":97,"
                    + "\"status\":\"HEALTHY\",\"has_temp\":true,\"temp_c\":18,\"is_24v\":false,"
                    + "\"reading_at_ms\":" + (t0 + 240_000L) + ",\"synced_at_ms\":" + backfillTs
                    + ",\"backfill_at_ms\":" + backfillTs + ",\"history_samples_total\":5}\n");
            writeUtf8(new File(handoffDir, "history.ndjson"),
                    "{\"t\":" + (t0 + 240_000L) + ",\"cv\":1442,\"v\":14.42,\"eng\":1}\n"
                    + "{\"t\":" + (t0 + 10_000L) + ",\"cv\":1254,\"v\":12.54,\"temp_c\":17}\n"
                    + "{\"t\":" + (t0 + 120_000L) + ",\"cv\":1260,\"v\":12.60}\n"
                    + "{\"t\":" + (t0 - 86_400_000L) + ",\"cv\":1238,\"v\":12.38}\n"
                    + "{\"t\":" + (t0 - 3_600_000L) + ",\"cv\":1246,\"v\":12.46}\n");

            JSONObject bf1 = Bvm02HandoffReader.readHistoryBatch(handoffDir, wmFile, -1L, 2);
            checkEq("bf1 backfill_pending_ms matches", Long.valueOf(backfillTs), Long.valueOf(bf1.optLong("backfill_pending_ms", 0L)));
            checkEq("bf1 resets watermark to 0", Long.valueOf(0L), Long.valueOf(bf1.optLong("watermark_ms", -1L)));
            check("bf1 has_more=true", bf1.optBoolean("has_more", false));
            JSONArray bfs1 = bf1.optJSONArray("samples");
            checkEq("bf1 returns 2 oldest backfilled samples", Integer.valueOf(2), Integer.valueOf(bfs1.length()));
            checkEq("bf1[0] oldest cv=1238", Integer.valueOf(1238), Integer.valueOf(bfs1.optJSONObject(0).optInt("cv", -1)));
            checkEq("bf1[1] second oldest cv=1246", Integer.valueOf(1246), Integer.valueOf(bfs1.optJSONObject(1).optInt("cv", -1)));

            // Cursor advances chronologically to drain remaining 3 samples
            JSONObject bf2 = Bvm02HandoffReader.readHistoryBatch(handoffDir, wmFile, bf1.optLong("batch_max_ms", 0L), 10);
            check("bf2 has_more=false", !bf2.optBoolean("has_more", true));
            checkEq("bf2 returns remaining 3 samples", Integer.valueOf(3), Integer.valueOf(bf2.optJSONArray("samples").length()));

            // Ack backfill + watermark -> next read returns 0 samples and backfill_pending_ms=0
            check("saveBackfillAck ok", Bvm02HandoffReader.saveBackfillAck(wmFile, backfillTs));
            checkEq("readBackfillAck matches", Long.valueOf(backfillTs), Long.valueOf(Bvm02HandoffReader.readBackfillAck(wmFile)));
            JSONObject afterBf = Bvm02HandoffReader.readHistoryBatch(handoffDir, wmFile, -1L, 10);
            checkEq("after backfill ack pending=0", Long.valueOf(0L), Long.valueOf(afterBf.optLong("backfill_pending_ms", -1L)));
            checkEq("after backfill ack samples=0", Integer.valueOf(0), Integer.valueOf(afterBf.optJSONArray("samples").length()));

            // 4. Large 30-day backfill stress test (43,200 sorted + 1 out-of-order oldest at EOF + malformed tail):
            //    Verifies bounded sliding-window reader drains all 43,201 samples chronologically across 29 batches.
            long bigBase = t0 - (30L * 86_400_000L);
            long bigBfTs = backfillTs + 60_000L;
            StringBuilder bigSb = new StringBuilder(43205 * 64);
            for (int i = 0; i < 43200; i++) {
                long ts = bigBase + ((long) i * 60_000L);
                int cv = 1240 + (i % 200);
                bigSb.append("{\"t\":").append(ts)
                        .append(",\"cv\":").append(cv)
                        .append(",\"v\":").append(cv / 100).append('.').append(cv % 100 < 10 ? "0" : "").append(cv % 100)
                        .append("}\n");
            }
            // Append an even older sample out-of-order at EOF and a malformed/truncated tail line
            long earliestOutOfOrder = bigBase - 60_000L;
            bigSb.append("{\"t\":").append(earliestOutOfOrder).append(",\"cv\":1231,\"v\":12.31}\n");
            bigSb.append("{\"t\":").append(bigBase + 50_000L * 60_000L).append(",\"cv\":0}\n");
            bigSb.append("{\"t\":").append(bigBase + 50_001L * 60_000L).append(",\"cv\":1250,\"trunc");
            writeUtf8(new File(handoffDir, "history.ndjson"), bigSb.toString());
            writeUtf8(new File(handoffDir, "latest.json"),
                    "{\"schema\":\"bvm02-handoff-v1\",\"mac\":\"AA:BB:CC:DD:EE:FF\",\"name\":\"BVM02-BA71\","
                    + "\"fw_version\":1.14,\"hw_version\":2,\"centivolts\":1442,\"volts\":14.42,\"soc_pct\":100,"
                    + "\"status\":\"CHARGING\",\"has_temp\":true,\"temp_c\":0,\"is_24v\":false,"
                    + "\"reading_at_ms\":" + bigBfTs + ",\"synced_at_ms\":" + bigBfTs
                    + ",\"backfill_at_ms\":" + bigBfTs + ",\"history_samples_total\":43201}\n");

            long cursor = -1L;
            int drained = 0;
            int batchCount = 0;
            long prevT = 0L;
            long firstT = 0L;
            boolean strictAsc = true;
            while (batchCount < 40) {
                JSONObject b = Bvm02HandoffReader.readHistoryBatch(
                        handoffDir, wmFile, cursor, Bvm02HandoffReader.DEFAULT_BATCH_LIMIT);
                check("big batch ok", b.optBoolean("ok", false));
                JSONArray arr = b.optJSONArray("samples");
                for (int i = 0; i < arr.length(); i++) {
                    long t = arr.optJSONObject(i).optLong("t", 0L);
                    if (firstT == 0L) firstT = t;
                    if (t <= prevT) strictAsc = false;
                    prevT = t;
                }
                drained += arr.length();
                batchCount++;
                cursor = b.optLong("batch_max_ms", 0L);
                if (!b.optBoolean("has_more", false)) break;
            }
            checkEq("big backfill drained all 43201 samples", Integer.valueOf(43201), Integer.valueOf(drained));
            checkEq("big backfill batch count = 29", Integer.valueOf(29), Integer.valueOf(batchCount));
            checkEq("big backfill found out-of-order earliest sample first", Long.valueOf(earliestOutOfOrder), Long.valueOf(firstT));
            check("big backfill strictly ascending timestamps", strictAsc);

            // 5. Renamed BLE-battery-monitor primary path + legacy bvm02.app fallback + protocol metadata
            File primaryDir = new File(tmp, "blebattery-handoff");
            File legacyDir = new File(tmp, "legacy-bvm02-handoff");
            checkEq("neither exists -> returns primary", primaryDir,
                    Bvm02HandoffReader.resolveActiveHandoffDir(primaryDir, legacyDir));

            legacyDir.mkdirs();
            File legacyLatest = new File(legacyDir, "latest.json");
            writeUtf8(legacyLatest, "{\"schema\":\"bvm02-handoff-v1\",\"volts\":12.40,\"reading_at_ms\":" + t0 + "}\n");
            checkEq("only legacy exists -> returns legacy", legacyDir,
                    Bvm02HandoffReader.resolveActiveHandoffDir(primaryDir, legacyDir));

            primaryDir.mkdirs();
            File primaryLatest = new File(primaryDir, "latest.json");
            writeUtf8(primaryLatest,
                    "{\"schema\":\"ble-battery-handoff-v1\",\"mac\":\"11:22:33:44:55:66\",\"name\":\"BM300 Pro\","
                    + "\"protocol\":\"leagend_bm7\",\"protocol_label\":\"Ancel BM300 Pro (BM7)\","
                    + "\"centivolts\":1278,\"volts\":12.78,\"soc_pct\":100,\"status\":\"HEALTHY\","
                    + "\"has_temp\":true,\"temp_c\":21,\"is_24v\":false,"
                    + "\"reading_at_ms\":" + (t0 + 60_000L) + ",\"synced_at_ms\":" + (t0 + 60_000L) + "}\n");
            legacyLatest.setLastModified(t0);
            primaryLatest.setLastModified(t0 + 60_000L);
            checkEq("both exist, primary newer -> returns primary", primaryDir,
                    Bvm02HandoffReader.resolveActiveHandoffDir(primaryDir, legacyDir));

            legacyLatest.setLastModified(t0 + 120_000L);
            checkEq("both exist, legacy newer -> returns legacy", legacyDir,
                    Bvm02HandoffReader.resolveActiveHandoffDir(primaryDir, legacyDir));

            JSONObject bm7Snap = new JSONObject();
            check("BM7 latest attaches cleanly",
                    Bvm02HandoffReader.attachLatestToSnapshot(bm7Snap, primaryDir));
            checkEq("BM7 bvm02_protocol", "leagend_bm7", bm7Snap.optString("bvm02_protocol", ""));
            checkEq("BM7 bvm02_protocol_label", "Ancel BM300 Pro (BM7)", bm7Snap.optString("bvm02_protocol_label", ""));
            checkEq("BM7 bvm02_voltage_v", Double.valueOf(12.78), Double.valueOf(bm7Snap.optDouble("bvm02_voltage_v", -1.0)));
        } finally {
            deleteRec(tmp);
        }
    }

    private static final class FakeClimateBus implements Ig3ClimateController.CarBus {
        Boolean bodyBusSupported = Boolean.TRUE;
        volatile boolean ig3On = false;
        int wakeOnRelayMode = 0; // -1 = never wake (bus asleep)
        volatile int evReady = 0;
        volatile int gear = 0;
        volatile int bmsFault = 0;
        volatile float hvSoc = 72.0f;
        volatile int blower = 0;
        volatile int blowerOnStart = 4;
        volatile boolean shuttingDown = false;
        volatile boolean persistentFlag = false;
        int wakeProbes = 0;
        int ig3OnCalls = 0;
        int ig3OffCalls = 0;
        int climateStartCalls = 0;
        int climateStopCalls = 0;
        int climateStopEndCalls = 0;
        int lastStartTempCode = -1;
        boolean lastStartDefrost = false;
        int lastRelayRequested = -1;
        int keepAwakeMins = 0;
        boolean dropIg3OnceDuringWatch = false;
        boolean simulateDriverTakeoverDuringWatch = false;
        int watchChecksSeen = 0;

        @Override public Boolean isBodyBusSupported() { return bodyBusSupported; }
        @Override public void sendBusWakeProbe() { wakeProbes++; }
        @Override public boolean isIg3On() { return ig3On; }

        @Override
        public void setIg3(boolean on, int relayMode) {
            if (on) {
                ig3OnCalls++;
                lastRelayRequested = relayMode;
                if (wakeOnRelayMode >= 0 && relayMode == wakeOnRelayMode) {
                    ig3On = true;
                }
            } else {
                ig3OffCalls++;
                ig3On = false;
            }
        }

        @Override public int getEvReady() { return evReady; }
        @Override public int getGearPosition() { return gear; }
        @Override public int getBmsFault() { return bmsFault; }
        @Override public float getHvSocPct() { return hvSoc; }

        @Override
        public int getBlowerLevel() {
            watchChecksSeen++;
            if (dropIg3OnceDuringWatch && watchChecksSeen == 2) {
                dropIg3OnceDuringWatch = false;
                ig3On = false;
            }
            if (simulateDriverTakeoverDuringWatch && watchChecksSeen >= 3) {
                simulateDriverTakeoverDuringWatch = false;
                evReady = 1;
            }
            return blower;
        }

        @Override
        public void sendClimateStart(int tempCode, boolean defrost) {
            climateStartCalls++;
            lastStartTempCode = tempCode;
            lastStartDefrost = defrost;
            blower = blowerOnStart;
        }

        @Override
        public void sendClimateStop() {
            climateStopCalls++;
            blower = 0;
        }

        @Override
        public void sendClimateStopEnd() {
            climateStopEndCalls++;
        }

        @Override public boolean isSystemShuttingDown() { return shuttingDown; }
        @Override public void requestKeepAwakeMinutes(int minutes) { keepAwakeMins = Math.max(keepAwakeMins, minutes); }
        @Override public void onClimateStateChanged(boolean running, int blowerLevel, String detail) {}
        @Override public void setPersistentIg3Flag(boolean active) { persistentFlag = active; }
        @Override public boolean hasPersistentIg3Flag() { return persistentFlag; }

        @Override
        public void sleepMs(long ms) {
            try { Thread.sleep(Math.min(ms, 5L)); } catch (InterruptedException ignored) {}
        }

        @Override public long nowMs() { return System.currentTimeMillis(); }
        @Override public void log(String msg) {}
    }

    private static void testIg3ClimateController() throws Exception {
        // Temperature encoding parity: 17C->6, 22C->16, 27C->26, clamped outside range
        checkEq("temp 17C -> 6", Integer.valueOf(6), Integer.valueOf(Ig3ClimateController.celsiusToTempCode(17.0)));
        checkEq("temp 22C -> 16", Integer.valueOf(16), Integer.valueOf(Ig3ClimateController.celsiusToTempCode(22.0)));
        checkEq("temp 27C -> 26", Integer.valueOf(26), Integer.valueOf(Ig3ClimateController.celsiusToTempCode(27.0)));
        checkEq("temp 10C clamped -> 6", Integer.valueOf(6), Integer.valueOf(Ig3ClimateController.celsiusToTempCode(10.0)));
        checkEq("temp NaN -> default 16", Integer.valueOf(16), Integer.valueOf(Ig3ClimateController.celsiusToTempCode(Double.NaN)));

        // 1. Parked happy path: wakes IG3 on relay mode 0, live re-targets temp/defrost, then stops & tears down IG3
        FakeClimateBus b1 = new FakeClimateBus();
        Ig3ClimateController c1 = new Ig3ClimateController(b1, 2L, 0L, 40L, 5L, 2, 2, 2);
        Ig3ClimateController.ActionResult r1 = c1.startClimate(22.0, false, 10);
        check("parked start ok", r1.ok);
        check("parked start asserts IG3", b1.ig3OnCalls >= 1 && b1.ig3On);
        checkEq("parked start relay=0", Integer.valueOf(0), Integer.valueOf(b1.lastRelayRequested));
        checkEq("parked start tempCode=16", Integer.valueOf(16), Integer.valueOf(b1.lastStartTempCode));
        check("parked start extended keep-awake", b1.keepAwakeMins >= 15);
        check("parked start set crash flag", b1.persistentFlag);

        // Live re-target while running does NOT tear down IG3
        int ig3OffBeforeUpdate = b1.ig3OffCalls;
        Ig3ClimateController.ActionResult upd = c1.startClimate(24.5, true, 15);
        check("live re-target ok", upd.ok);
        checkEq("live re-target tempCode=21", Integer.valueOf(21), Integer.valueOf(b1.lastStartTempCode));
        check("live re-target defrost=true", b1.lastStartDefrost);
        checkEq("live re-target kept IG3 untouched", Integer.valueOf(ig3OffBeforeUpdate), Integer.valueOf(b1.ig3OffCalls));

        Ig3ClimateController.ActionResult stop1 = c1.stopClimate();
        check("stop ok", stop1.ok);
        check("stop called sendClimateStop", b1.climateStopCalls == 1);
        check("stop called sendClimateStopEnd", b1.climateStopEndCalls == 1);
        check("stop released IG3", b1.ig3OffCalls == 1 && !b1.ig3On);
        check("stop cleared crash flag", !b1.persistentFlag);

        // 2. Fallback across relay modes {0, 3, 1}: mode 0 fails, mode 3 succeeds
        FakeClimateBus b2 = new FakeClimateBus();
        b2.wakeOnRelayMode = 3;
        Ig3ClimateController c2 = new Ig3ClimateController(b2, 2L, 0L, 40L, 5L, 2, 2, 2);
        Ig3ClimateController.ActionResult r2 = c2.startClimate(21.0, false, 10);
        check("relay fallback mode 3 ok", r2.ok);
        checkEq("relay fallback ended on mode 3", Integer.valueOf(3), Integer.valueOf(b2.lastRelayRequested));
        c2.stopClimate();
        check("relay fallback teardown released IG3", b2.ig3OffCalls == 1 && !b2.ig3On);

        // 3. Sleeping CAN bus (all 3 relay modes fail): returns ERR, tears down IG3, never sends climate start
        FakeClimateBus b3 = new FakeClimateBus();
        b3.wakeOnRelayMode = -1;
        b3.bodyBusSupported = Boolean.FALSE;
        Ig3ClimateController c3 = new Ig3ClimateController(b3, 2L, 0L, 40L, 5L, 2, 2, 2);
        Ig3ClimateController.ActionResult r3 = c3.startClimate(22.0, false, 10);
        check("sleeping bus rejected", !r3.ok);
        check("sleeping bus tried all 3 relay modes", b3.ig3OnCalls == 3);
        checkEq("sleeping bus never sent climate start", Integer.valueOf(0), Integer.valueOf(b3.climateStartCalls));
        check("sleeping bus cleaned up IG3 & flag", b3.ig3OffCalls == 1 && !b3.persistentFlag);

        // 4. Safety preconditions: not in Park, HV SoC < 20%, BMS fault -> all blocked & IG3 released
        FakeClimateBus bPark = new FakeClimateBus();
        bPark.gear = 3; // Drive
        Ig3ClimateController cPark = new Ig3ClimateController(bPark, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("not in Park blocked", !cPark.startClimate(22.0, false, 10).ok);
        check("not in Park never sent start & released IG3", bPark.climateStartCalls == 0 && bPark.ig3OffCalls == 1 && !bPark.persistentFlag);

        FakeClimateBus bSoc = new FakeClimateBus();
        bSoc.hvSoc = 18.0f;
        Ig3ClimateController cSoc = new Ig3ClimateController(bSoc, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("low HV SoC blocked", !cSoc.startClimate(22.0, false, 10).ok);
        check("low HV SoC never sent start & released IG3", bSoc.climateStartCalls == 0 && bSoc.ig3OffCalls == 1);

        FakeClimateBus bFlt = new FakeClimateBus();
        bFlt.bmsFault = 1;
        Ig3ClimateController cFlt = new Ig3ClimateController(bFlt, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("BMS fault blocked", !cFlt.startClimate(22.0, false, 10).ok);
        check("BMS fault never sent start & released IG3", bFlt.climateStartCalls == 0 && bFlt.ig3OffCalls == 1);

        // 5. Driver handoff + IG3 keepalive during active run:
        //    First stock drops IG3 (supervisor re-asserts it), then driver turns car ON (evReady=1):
        //    supervisor sends stopEnd ONLY, leaves blower & IG3 ON!
        FakeClimateBus b5 = new FakeClimateBus();
        b5.dropIg3OnceDuringWatch = true;
        b5.simulateDriverTakeoverDuringWatch = true;
        Ig3ClimateController c5 = new Ig3ClimateController(b5, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("handoff start ok", c5.startClimate(22.0, false, 10).ok);
        c5.awaitSupervisorForTest(2000L);
        check("supervisor exited after driver takeover", !c5.isSessionActive());
        check("keepalive re-asserted IG3 after stock drop", b5.ig3OnCalls >= 2);
        checkEq("driver handoff sent stopEnd", Integer.valueOf(1), Integer.valueOf(b5.climateStopEndCalls));
        checkEq("driver handoff did NOT stop driver's blower", Integer.valueOf(0), Integer.valueOf(b5.climateStopCalls));
        checkEq("driver handoff did NOT pull IG3 off", Integer.valueOf(0), Integer.valueOf(b5.ig3OffCalls));
        check("driver handoff cleared persistent flag", !b5.persistentFlag);

        // 6. Startup crash recovery: lingering flag with car OFF cleans up; with car ON skips IG3 teardown
        FakeClimateBus bRecOff = new FakeClimateBus();
        bRecOff.persistentFlag = true;
        bRecOff.ig3On = true;
        Ig3ClimateController cRecOff = new Ig3ClimateController(bRecOff, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("boot recovery ran (car OFF)", cRecOff.recoverInterruptedSessionIfNeeded());
        check("boot recovery cleared request + IG3 + flag",
                bRecOff.climateStopEndCalls == 1 && bRecOff.ig3OffCalls == 1 && !bRecOff.persistentFlag);

        FakeClimateBus bRecOn = new FakeClimateBus();
        bRecOn.persistentFlag = true;
        bRecOn.evReady = 1;
        bRecOn.ig3On = true;
        Ig3ClimateController cRecOn = new Ig3ClimateController(bRecOn, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("boot recovery ran (car ON)", cRecOn.recoverInterruptedSessionIfNeeded());
        check("boot recovery (car ON) left IG3 untouched", bRecOn.ig3OffCalls == 0 && !bRecOn.persistentFlag);

        // 7. Car already ON fast path: sends direct HSCAN start/stop without touching IG3
        FakeClimateBus bOn = new FakeClimateBus();
        bOn.evReady = 1;
        Ig3ClimateController cOn = new Ig3ClimateController(bOn, 2L, 0L, 40L, 5L, 2, 2, 2);
        check("car ON start ok", cOn.startClimate(22.0, false, 10).ok);
        check("car ON start untouched IG3", bOn.ig3OnCalls == 0 && bOn.climateStartCalls == 1 && !cOn.isSessionActive());
        check("car ON stop ok", cOn.stopClimate().ok);
        check("car ON stop untouched IG3", bOn.ig3OffCalls == 0 && bOn.climateStopCalls == 1);
    }

    private static void deleteRec(File f) {
        if (f == null || !f.exists()) return;
        if (f.isDirectory()) {
            File[] c = f.listFiles();
            if (c != null) {
                for (int i = 0; i < c.length; i++) deleteRec(c[i]);
            }
        }
        f.delete();
    }
}
