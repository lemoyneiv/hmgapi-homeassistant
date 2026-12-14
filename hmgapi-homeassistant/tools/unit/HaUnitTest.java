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
