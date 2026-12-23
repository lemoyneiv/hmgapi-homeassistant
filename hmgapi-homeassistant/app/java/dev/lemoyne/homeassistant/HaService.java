package dev.lemoyne.homeassistant;

import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Base64;
import android.util.Log;

import hmgapi.client.HmgApi;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;

/**
 * Sticky background Android service connecting the Gen5W head unit to Home Assistant over
 * Home Wi-Fi ({@code wlan0} / {@code table 95}).
 */
public final class HaService extends Service {

    public static final String TAG = "HmgHa";

    public static final String ACTION_SYNC_NOW      = "dev.lemoyne.homeassistant.ACTION_SYNC_NOW";
    public static final String ACTION_CONNECT_HOLD  = "dev.lemoyne.homeassistant.ACTION_CONNECT_HOLD";
    public static final String ACTION_QUICK_ACTION  = "dev.lemoyne.homeassistant.ACTION_QUICK_ACTION";
    public static final String ACTION_KEEP_AWAKE    = "dev.lemoyne.homeassistant.ACTION_KEEP_AWAKE";
    public static final String ACTION_SLEEP_NOW     = "dev.lemoyne.homeassistant.ACTION_SLEEP_NOW";
    public static final String ACTION_USB_CHECK     = "dev.lemoyne.homeassistant.ACTION_USB_CHECK";
    public static final String EXTRA_ACTION_ID      = "action_id";

    public static final class UiState {
        public final boolean configured;
        public final String haUrl;
        public final String vehicleName;
        public final boolean wifiUp;
        public final String wifiIp;
        public final int wifiRssi;
        public final boolean adbActive;
        public final String adbEndpoint;
        public final boolean wsConnected;
        public final String statusLine;
        public final int hvSoc;
        public final int soc12v;
        public final int spoolCount;
        public final long lastSyncWallMs;
        public final boolean valetPaused;
        public final boolean pwrKeepHeld;
        public final List<HaConfig.QuickAction> quickActions;

        UiState(
                boolean configured,
                String haUrl,
                String vehicleName,
                boolean wifiUp,
                String wifiIp,
                int wifiRssi,
                boolean adbActive,
                String adbEndpoint,
                boolean wsConnected,
                String statusLine,
                int hvSoc,
                int soc12v,
                int spoolCount,
                long lastSyncWallMs,
                boolean valetPaused,
                boolean pwrKeepHeld,
                List<HaConfig.QuickAction> quickActions) {
            this.configured = configured;
            this.haUrl = haUrl == null ? "" : haUrl;
            this.vehicleName = vehicleName == null ? "Gen5W Vehicle" : vehicleName;
            this.wifiUp = wifiUp;
            this.wifiIp = wifiIp == null ? "" : wifiIp;
            this.wifiRssi = wifiRssi;
            this.adbActive = adbActive;
            this.adbEndpoint = adbEndpoint == null ? "" : adbEndpoint;
            this.wsConnected = wsConnected;
            this.statusLine = statusLine == null ? "" : statusLine;
            this.hvSoc = hvSoc;
            this.soc12v = soc12v;
            this.spoolCount = spoolCount;
            this.lastSyncWallMs = lastSyncWallMs;
            this.valetPaused = valetPaused;
            this.pwrKeepHeld = pwrKeepHeld;
            this.quickActions = quickActions;
        }
    }

    public interface UiListener {
        void onUiStateChanged(UiState state);
    }

    private static final CopyOnWriteArrayList<UiListener> uiListeners = new CopyOnWriteArrayList<UiListener>();
    private static volatile UiState latestUiState = new UiState(
            false, "", "Gen5W Vehicle", false, "", 0, false, "", false,
            "Initializing...", -1, -1, 0, 0L, false, false, HaConfig.unconfigured().quickActions);

    public static UiState getLatestUiState() {
        return latestUiState;
    }

    public static void addUiListener(UiListener l) {
        if (l != null) {
            uiListeners.addIfAbsent(l);
            l.onUiStateChanged(latestUiState);
        }
    }

    public static void removeUiListener(UiListener l) {
        uiListeners.remove(l);
    }

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Object wakeMonitor = new Object();

    private volatile boolean running = false;
    private volatile HaWebSocketClient activeWs = null;
    private volatile boolean wsConnected = false;
    private volatile String lastStatusText = "Waiting for Home Wi-Fi";
    private volatile long lastSyncWallMs = 0L;
    private volatile boolean forceImmediateSync = false;

    private LocationManager locationManager;
    private final LocationListener gpsListener = new LocationListener() {
        @Override
        public void onLocationChanged(final Location loc) {
            if (loc == null) return;
            final double lat = loc.getLatitude();
            final double lon = loc.getLongitude();
            final float acc = loc.hasAccuracy() ? loc.getAccuracy() : Float.NaN;
            final double hdg = loc.hasBearing() ? loc.getBearing() : Double.NaN;
            Thread t = new Thread("HmgHaGpsPush") {
                @Override
                public void run() {
                    try {
                        JSONObject req = new JSONObject()
                                .put("op", "update_gps")
                                .put("lat", lat)
                                .put("lon", lon);
                        if (!Float.isNaN(acc)) req.put("acc", acc);
                        if (!Double.isNaN(hdg)) req.put("hdg", hdg);
                        HaDaemon.callLoopback(req, 1500);
                    } catch (Throwable ignored) {}
                }
            };
            t.setDaemon(true);
            t.start();
        }

        @Override public void onStatusChanged(String p, int s, Bundle e) {}
        @Override public void onProviderEnabled(String p) {}
        @Override public void onProviderDisabled(String p) {}
    };

    @Override
    public void onCreate() {
        super.onCreate();
        running = true;
        registerGpsListenerQuietly();
        startWorkerLoop();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : "";
        if (ACTION_USB_CHECK.equals(action)) {
            checkUsbProvisioningAsync();
        } else if (ACTION_SYNC_NOW.equals(action)) {
            triggerImmediateSyncAsync();
        } else if (ACTION_CONNECT_HOLD.equals(action)) {
            fireButtonEventAsync("connect_hold", "");
        } else if (ACTION_QUICK_ACTION.equals(action)) {
            String qid = intent.getStringExtra(EXTRA_ACTION_ID);
            if (qid != null && !qid.isEmpty()) {
                fireButtonEventAsync("quick_action", qid);
            }
        } else if (ACTION_KEEP_AWAKE.equals(action)) {
            runDaemonOpAsync("keep_awake", 30, "Stay Awake +30m latched");
        } else if (ACTION_SLEEP_NOW.equals(action)) {
            runDaemonOpAsync("sleep_now", 0, "Keep-awake released");
        }
        synchronized (wakeMonitor) {
            wakeMonitor.notifyAll();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        HaWebSocketClient ws = activeWs;
        if (ws != null) ws.close();
        unregisterGpsListenerQuietly();
        synchronized (wakeMonitor) {
            wakeMonitor.notifyAll();
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private void startWorkerLoop() {
        Thread worker = new Thread("HmgHaWorker") {
            @Override
            public void run() {
                checkUsbProvisioningSync();
                int backoffSec = 3;
                while (running) {
                    try {
                        HaConfig cfg = loadConfig();
                        HomeWifiRoute.Snapshot wifi = HomeWifiRoute.sample();
                        publishUiSnapshot(cfg, wifi);

                        if (!cfg.isConfigured()) {
                            wsConnected = false;
                            lastStatusText = "Not paired — run Wireless ADB Bootstrap in Home Assistant or insert USB HomeAssistant/config.json";
                            publishUiSnapshot(cfg, wifi);
                            waitWake(5000L);
                            continue;
                        }

                        if (!wifi.homeWifiUp) {
                            wsConnected = false;
                            lastStatusText = "Offline (away / Home Wi-Fi disconnected) — recording trips locally";
                            publishUiSnapshot(cfg, wifi);
                            waitWake(3000L);
                            backoffSec = 2;
                            continue;
                        }

                        lastStatusText = "Connecting to " + cfg.haUrl + "...";
                        publishUiSnapshot(cfg, wifi);
                        runConnectedSession(cfg, wifi);
                        backoffSec = 3;
                    } catch (Throwable t) {
                        wsConnected = false;
                        lastStatusText = "Connection retry in " + backoffSec + "s: " + shortErr(t);
                        publishUiSnapshot(loadConfig(), HomeWifiRoute.sample());
                        waitWake(backoffSec * 1000L);
                        backoffSec = Math.min(30, backoffSec * 2);
                    }
                }
            }
        };
        worker.setDaemon(true);
        worker.start();
    }

    private void runConnectedSession(final HaConfig cfg, final HomeWifiRoute.Snapshot initialWifi) throws Exception {
        final TlsHttpClient.BindOptions bindOpts = initialWifi.toBindOptions(2500);
        final HaWebSocketClient client = new HaWebSocketClient(cfg, bindOpts, 6000, 30000);
        this.activeWs = client;

        final Thread heartbeatAndSpool = new Thread("HmgHaSessionPump") {
            @Override
            public void run() {
                long lastPingMs = System.currentTimeMillis();
                try {
                    while (running && activeWs == client) {
                        try {
                            HomeWifiRoute.Snapshot wf = HomeWifiRoute.sample();
                            if (!wf.homeWifiUp) {
                                break;
                            }
                            if (wsConnected) {
                                pushLiveStateFrame(client, cfg, wf);
                                drainSpoolOverHttp(client, cfg);
                                long now = System.currentTimeMillis();
                                if (now - lastPingMs >= 25_000L) {
                                    client.sendPing();
                                    lastPingMs = now;
                                }
                            }
                            publishUiSnapshot(loadConfig(), wf);
                            waitWake(forceImmediateSync ? 250L : 8000L);
                            forceImmediateSync = false;
                        } catch (Throwable t) {
                            Log.w(TAG, "[hmgapi-homeassistant] session pump exit: " + shortErr(t));
                            break;
                        }
                    }
                } finally {
                    client.close();
                }
            }
        };
        heartbeatAndSpool.setDaemon(true);

        try {
            client.runBlocking(new HaWebSocketClient.Listener() {
                @Override
                public void onOpen(HaWebSocketClient ws) {
                    wsConnected = true;
                    lastStatusText = "Connected to Home Assistant (" + initialWifi.wlanIp + ")";
                    try {
                        JSONObject hello = new JSONObject();
                        hello.put("type", "hello");
                        hello.put("vehicle_id", cfg.vehicleId);
                        hello.put("vehicle_name", cfg.vehicleName);
                        hello.put("mod_version", HaDaemon.VERSION);
                        ws.sendJson(hello);
                        pushLiveStateFrame(ws, cfg, HomeWifiRoute.sample());
                    } catch (Throwable ignored) {}
                    heartbeatAndSpool.start();
                    synchronized (wakeMonitor) {
                        wakeMonitor.notifyAll();
                    }
                }

                @Override
                public void onJsonMessage(HaWebSocketClient ws, JSONObject msg) {
                    handleIncomingHaMessage(ws, cfg, msg);
                }

                @Override
                public void onClosed(HaWebSocketClient ws, String reason) {
                    wsConnected = false;
                }
            });
        } finally {
            wsConnected = false;
            if (activeWs == client) activeWs = null;
            synchronized (wakeMonitor) {
                wakeMonitor.notifyAll();
            }
        }
    }

    private void handleIncomingHaMessage(HaWebSocketClient ws, HaConfig cfg, JSONObject msg) {
        String type = msg.optString("type", "");
        if ("welcome".equals(type) || "config_update".equals(type)) {
            if (msg.has("quick_actions")) {
                List<HaConfig.QuickAction> qa = HaConfig.parseQuickActionsArray(msg.optJSONArray("quick_actions"));
                saveConfig(cfg.withQuickActions(qa));
            }
            JSONArray queued = msg.optJSONArray("queued_commands");
            if (queued != null && queued.length() > 0) {
                for (int i = 0; i < queued.length(); i++) {
                    JSONObject cmd = queued.optJSONObject(i);
                    if (cmd != null) executeAndAckCommand(ws, cfg, cmd);
                }
            }
            publishUiSnapshot(loadConfig(), HomeWifiRoute.sample());
        } else if ("command".equals(type)) {
            final JSONObject liveCmd = msg;
            Thread cmdThread = new Thread("HmgHaCmd") {
                @Override
                public void run() {
                    executeAndAckCommand(ws, cfg, liveCmd);
                }
            };
            cmdThread.setDaemon(true);
            cmdThread.start();
        }
    }

    private void executeAndAckCommand(HaWebSocketClient ws, HaConfig cfg, JSONObject cmd) {
        try {
            HmgApi api = HmgApi.connect().timeout(2500);
            JSONObject daemonSnap = HaDaemon.callLoopback(new JSONObject().put("op", "snapshot"), 2500);
            VehicleController.Policy pol = VehicleController.readPolicyFromHmgApi(api);
            JSONObject ack = VehicleController.executeCommand(cmd, api, daemonSnap, pol);
            ws.sendJson(ack);
            lastStatusText = "Executed " + cmd.optString("command", "cmd") + ": " + ack.optString("code", "OK");
            if ("sync_now".equalsIgnoreCase(cmd.optString("command", ""))) {
                forceImmediateSync = true;
                drainSpoolOverHttp(ws, cfg);
            }
            pushLiveStateFrame(ws, cfg, HomeWifiRoute.sample());
        } catch (Throwable t) {
            Log.w(TAG, "[hmgapi-homeassistant] command execution error: " + t.getMessage());
        }
    }

    private void pushLiveStateFrame(HaWebSocketClient ws, HaConfig cfg, HomeWifiRoute.Snapshot wifi) throws Exception {
        HmgApi api = HmgApi.connect().timeout(2000);
        JSONObject daemonSnap = HaDaemon.callLoopback(new JSONObject().put("op", "snapshot"), 2000);
        VehicleController.Policy pol = VehicleController.readPolicyFromHmgApi(api);
        JSONObject stateMsg = VehicleController.buildFullStateMessage(cfg, wifi, api, daemonSnap, pol);
        ws.sendJson(stateMsg);
        lastSyncWallMs = System.currentTimeMillis();
    }

    private void drainSpoolOverHttp(HaWebSocketClient ws, HaConfig cfg) {
        try {
            HmgApi api = HmgApi.connect().timeout(1500);
            VehicleController.Policy pol = VehicleController.readPolicyFromHmgApi(api);
            if (pol.valetPause) return;

            JSONObject listResp = HaDaemon.callLoopback(new JSONObject().put("op", "list_spool"), 3000);
            if (listResp == null || !listResp.optBoolean("ok", false)) return;
            JSONArray files = listResp.optJSONArray("files");
            if (files == null || files.length() == 0) {
                drainBvm02HistoryOverHttp(ws, cfg);
                HaDaemon.callLoopback(new JSONObject().put("op", "mark_sync_done"), 1500);
                return;
            }

            int uploaded = 0;
            for (int i = 0; i < files.length(); i++) {
                JSONObject item = files.optJSONObject(i);
                if (item == null) continue;
                String name = item.optString("name", "");
                if (name.isEmpty()) continue;

                JSONObject readResp = HaDaemon.callLoopback(
                        new JSONObject().put("op", "read_spool").put("name", name), 8000);
                if (readResp == null || !readResp.optBoolean("ok", false)) continue;
                byte[] gzBytes = Base64.decode(readResp.optString("b64", ""), Base64.DEFAULT);
                String kind = name.contains("-drive-") ? "drive"
                        : (name.contains("-park-") ? "park" : "catalog");

                TlsHttpClient.HttpResponse httpResp = ws.uploadArchive(kind, name, gzBytes);
                if (httpResp.statusCode >= 200 && httpResp.statusCode < 300) {
                    HaDaemon.callLoopback(
                            new JSONObject().put("op", "delete_spool").put("name", name), 3000);
                    uploaded++;
                    lastSyncWallMs = System.currentTimeMillis();
                } else {
                    lastStatusText = "Archive upload HTTP " + httpResp.statusCode;
                    break;
                }
            }
            if (uploaded > 0) {
                lastStatusText = "Uploaded " + uploaded + " telemetry archive(s) to Home Assistant";
                Log.i(TAG, "[hmgapi-homeassistant] uploaded " + uploaded + " archive(s) to Home Assistant");
            }
            drainBvm02HistoryOverHttp(ws, cfg);
            JSONObject postCheck = HaDaemon.callLoopback(new JSONObject().put("op", "list_spool"), 2000);
            JSONArray rem = postCheck != null ? postCheck.optJSONArray("files") : null;
            if (rem != null && rem.length() == 0) {
                HaDaemon.callLoopback(new JSONObject().put("op", "mark_sync_done"), 1500);
            }
        } catch (Throwable t) {
            Log.w(TAG, "[hmgapi-homeassistant] spool drain error: " + t.getMessage());
        }
    }

    private void drainBvm02HistoryOverHttp(HaWebSocketClient ws, HaConfig cfg) {
        try {
            int totalSamples = 0;
            int batchesUploaded = 0;
            long cursorAfterMs = -1L;
            long pendingBackfillMs = 0L;
            long highestAckedMs = 0L;
            boolean drainedAll = false;
            long drainStartMs = System.currentTimeMillis();
            long lastKeepaliveMs = drainStartMs;

            for (int batch = 0; batch < 40; batch++) {
                JSONObject req = new JSONObject()
                        .put("op", "read_bvm02_history")
                        .put("limit", Bvm02HandoffReader.DEFAULT_BATCH_LIMIT);
                if (cursorAfterMs >= 0L) {
                    req.put("after_ms", cursorAfterMs);
                }
                JSONObject resp = HaDaemon.callLoopback(req, 15000);
                if (resp == null || !resp.optBoolean("ok", false)) {
                    Log.w(TAG, "[hmgapi-homeassistant] BVM02 history read failed at batch " + batch
                            + ": " + (resp == null ? "loopback_timeout_or_null" : resp.optString("err", "not_ok")));
                    return;
                }
                long bfMs = resp.optLong("backfill_pending_ms", 0L);
                if (bfMs > pendingBackfillMs) pendingBackfillMs = bfMs;

                JSONArray samples = resp.optJSONArray("samples");
                if (samples == null || samples.length() == 0) {
                    drainedAll = true;
                    break;
                }

                JSONObject payload = new JSONObject();
                payload.put("vehicle_id", cfg.vehicleId);
                payload.put("samples", samples);
                if (resp.has("latest")) {
                    payload.put("latest", resp.optJSONObject("latest"));
                }
                TlsHttpClient.HttpResponse httpResp = ws.uploadBvm02History(payload);
                if (httpResp.statusCode >= 200 && httpResp.statusCode < 300) {
                    long maxMs = resp.optLong("batch_max_ms", 0L);
                    if (maxMs > highestAckedMs) highestAckedMs = maxMs;
                    totalSamples += samples.length();
                    batchesUploaded++;
                    long nowMs = System.currentTimeMillis();
                    lastSyncWallMs = nowMs;
                    boolean hasMore = resp.optBoolean("has_more", false);

                    if (pendingBackfillMs > 0L) {
                        // Walk forward chronologically across the entire backfilled history
                        cursorAfterMs = maxMs;
                    } else if (maxMs > 0L) {
                        HaDaemon.callLoopback(
                                new JSONObject().put("op", "ack_bvm02_watermark").put("watermark_ms", maxMs), 2500);
                    }
                    if (!hasMore) {
                        drainedAll = true;
                        break;
                    }
                    // Keep the WebSocket session alive while draining a multi-batch 30-day backfill
                    if (nowMs - lastKeepaliveMs >= 10_000L) {
                        try { ws.sendPing(); } catch (Throwable ignored) {}
                        lastKeepaliveMs = nowMs;
                    }
                } else {
                    Log.w(TAG, "[hmgapi-homeassistant] BVM02 history upload HTTP " + httpResp.statusCode
                            + " at batch " + batch);
                    break;
                }
            }

            if (pendingBackfillMs > 0L && drainedAll) {
                JSONObject ackReq = new JSONObject()
                        .put("op", "ack_bvm02_watermark")
                        .put("backfill_ack_ms", pendingBackfillMs);
                if (highestAckedMs > 0L) {
                    ackReq.put("watermark_ms", highestAckedMs);
                }
                HaDaemon.callLoopback(ackReq, 2500);
            }
            if (totalSamples > 0) {
                long elapsedMs = System.currentTimeMillis() - drainStartMs;
                Log.i(TAG, "[hmgapi-homeassistant] uploaded " + totalSamples
                        + " BVM02 24/7 sample(s) in " + batchesUploaded + " batch(es) (" + elapsedMs + "ms)"
                        + (pendingBackfillMs > 0L ? (drainedAll ? " (backfill complete)" : " (backfill partial)") : ""));
            }
        } catch (Throwable t) {
            Log.w(TAG, "[hmgapi-homeassistant] BVM02 history drain error: " + t.getMessage());
        }
    }

    private void triggerImmediateSyncAsync() {
        Thread t = new Thread("HmgHaManualSync") {
            @Override
            public void run() {
                try {
                    HaDaemon.callLoopback(
                            new JSONObject().put("op", "flush_segment").put("reason", "USER_SYNC_NOW"), 4000);
                    forceImmediateSync = true;
                    lastStatusText = "Flushing current telemetry segment...";
                    synchronized (wakeMonitor) {
                        wakeMonitor.notifyAll();
                    }
                } catch (Throwable ignored) {}
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private void fireButtonEventAsync(final String eventKind, final String actionId) {
        Thread t = new Thread("HmgHaButtonEvent") {
            @Override
            public void run() {
                try {
                    HaConfig cfg = loadConfig();
                    HomeWifiRoute.Snapshot wf = HomeWifiRoute.sample();
                    if (!cfg.isConfigured() || !wf.homeWifiUp) {
                        HmgApi.toast(getApplicationContext(), "Home Assistant: Home Wi-Fi not connected");
                        return;
                    }
                    JSONObject ev = new JSONObject();
                    ev.put("type", "button_event");
                    ev.put("vehicle_id", cfg.vehicleId);
                    ev.put("event_kind", eventKind);
                    ev.put("action_id", actionId == null ? "" : actionId);
                    ev.put("timestamp_ms", System.currentTimeMillis());

                    HaWebSocketClient ws = activeWs;
                    if (ws != null && wsConnected) {
                        ws.sendJson(ev);
                    } else {
                        HaWebSocketClient oneShot = new HaWebSocketClient(cfg, wf.toBindOptions(2500), 4000, 8000);
                        oneShot.postEvent(ev);
                    }
                    String toastMsg = "quick_action".equals(eventKind)
                            ? ("Sent to Home Assistant: " + actionId)
                            : "Triggered Home Assistant CONNECT action";
                    HmgApi.toast(getApplicationContext(), toastMsg);
                    lastStatusText = toastMsg;
                    publishUiSnapshot(cfg, wf);
                } catch (Throwable e) {
                    HmgApi.toast(getApplicationContext(), "Home Assistant error: " + shortErr(e));
                }
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private void runDaemonOpAsync(final String op, final int minutes, final String toastText) {
        Thread t = new Thread("HmgHaDaemonOp") {
            @Override
            public void run() {
                try {
                    JSONObject req = new JSONObject().put("op", op);
                    if (minutes > 0) req.put("minutes", minutes);
                    HaDaemon.callLoopback(req, 3000);
                    lastStatusText = toastText;
                    HmgApi.toast(getApplicationContext(), "Home Assistant: " + toastText);
                    publishUiSnapshot(loadConfig(), HomeWifiRoute.sample());
                } catch (Throwable ignored) {}
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private void checkUsbProvisioningAsync() {
        Thread t = new Thread("HmgHaUsbImport") {
            @Override
            public void run() {
                checkUsbProvisioningSync();
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private void checkUsbProvisioningSync() {
        try {
            File localFallback = new File(getFilesDir(), "config.json");
            HaConfig.UsbImportResult res = HaConfig.tryImportFromUsbRoots(HaConfig.DEFAULT_USB_MOUNTS, localFallback);
            if (res.imported && res.config != null) {
                saveConfig(res.config);
                lastStatusText = res.message;
                HmgApi.toast(getApplicationContext(), "Home Assistant paired from USB (" + res.config.haUrl + ")");
                synchronized (wakeMonitor) {
                    wakeMonitor.notifyAll();
                }
            }
        } catch (Throwable ignored) {}
    }

    private HaConfig loadConfig() {
        try {
            JSONObject r = HaDaemon.callLoopback(new JSONObject().put("op", "load_config"), 2000);
            if (r != null && r.optBoolean("ok", false)) {
                JSONObject c = r.optJSONObject("config");
                if (c != null) {
                    HaConfig parsed = HaConfig.fromJsonString(c.toString());
                    if (parsed.isConfigured()) return parsed;
                }
            }
        } catch (Throwable ignored) {}
        return HaConfig.loadFromFile(new File(getFilesDir(), "config.json"));
    }

    private void saveConfig(HaConfig cfg) {
        if (cfg == null) return;
        HaConfig.saveToFileAtomic(new File(getFilesDir(), "config.json"), cfg);
        try {
            HaDaemon.callLoopback(
                    new JSONObject().put("op", "save_config").put("config_json", cfg.toJsonString()), 2500);
        } catch (Throwable ignored) {}
    }

    private void publishUiSnapshot(HaConfig cfg, HomeWifiRoute.Snapshot wifi) {
        int hvSoc = -1;
        int soc12v = -1;
        int spool = 0;
        boolean pkHeld = false;
        boolean valet = false;
        try {
            JSONObject snap = HaDaemon.callLoopback(new JSONObject().put("op", "snapshot"), 1200);
            if (snap != null) {
                if (snap.has("hv_soc")) hvSoc = (int) Math.round(snap.optDouble("hv_soc", -1));
                soc12v = snap.optInt("soc_12v", -1);
                spool = snap.optInt("spool_count", 0);
                pkHeld = snap.optBoolean("pwrkeep_held", false);
            }
            HmgApi api = HmgApi.connect().timeout(1000);
            valet = VehicleController.readPolicyFromHmgApi(api).valetPause;
            pushTempsToDaemon(api);
        } catch (Throwable ignored) {}

        final UiState st = new UiState(
                cfg != null && cfg.isConfigured(),
                cfg != null ? cfg.haUrl : "",
                cfg != null ? cfg.vehicleName : "Gen5W Vehicle",
                wifi != null && wifi.homeWifiUp,
                wifi != null ? wifi.wlanIp : "",
                wifi != null ? wifi.rssiDbm : 0,
                wifi != null && wifi.adbActive,
                wifi != null ? wifi.adbEndpoint : "",
                wsConnected,
                lastStatusText,
                hvSoc,
                soc12v,
                spool,
                lastSyncWallMs,
                valet,
                pkHeld,
                cfg != null ? cfg.quickActions : HaConfig.unconfigured().quickActions);
        latestUiState = st;
        for (int i = 0; i < uiListeners.size(); i++) {
            uiListeners.get(i).onUiStateChanged(st);
        }
    }

    private long lastTempPushWallMs = 0L;

    private void pushTempsToDaemon(HmgApi api) {
        long now = System.currentTimeMillis();
        if (now - lastTempPushWallMs < 10_000L) return;
        try {
            if (api == null || !api.available()) return;
            java.util.Map<String, String> vals = api.vehicle("hv.battery_temp_min", "outside_temp");
            if (vals == null || vals.isEmpty()) return;
            JSONObject req = new JSONObject().put("op", "update_temps");
            boolean any = false;
            String hvRaw = vals.get("hv.battery_temp_min");
            if (hvRaw != null && !"-".equals(hvRaw)) {
                try {
                    req.put("hv_temp_min_c", Double.parseDouble(hvRaw.trim()));
                    any = true;
                } catch (NumberFormatException ignored) {}
            }
            String outRaw = vals.get("outside_temp");
            if (outRaw != null && !"-".equals(outRaw)) {
                try {
                    req.put("outside_temp_c", Double.parseDouble(outRaw.trim()));
                    any = true;
                } catch (NumberFormatException ignored) {}
            }
            if (any) {
                lastTempPushWallMs = now;
                HaDaemon.callLoopback(req, 1000);
            }
        } catch (Throwable ignored) {}
    }

    private void registerGpsListenerQuietly() {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
                    if (locationManager != null && locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                        locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 2000L, 2.0f, gpsListener);
                    }
                } catch (Throwable ignored) {}
            }
        });
    }

    private void unregisterGpsListenerQuietly() {
        try {
            if (locationManager != null) {
                locationManager.removeUpdates(gpsListener);
            }
        } catch (Throwable ignored) {}
    }

    private void waitWake(long ms) {
        synchronized (wakeMonitor) {
            try {
                wakeMonitor.wait(Math.max(100L, ms));
            } catch (InterruptedException ignored) {}
        }
    }

    private static String shortErr(Throwable t) {
        if (t == null) return "unknown";
        String m = t.getMessage();
        return (m == null || m.isEmpty()) ? t.getClass().getSimpleName() : m;
    }
}
