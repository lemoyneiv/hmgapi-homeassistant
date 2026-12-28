package dev.lemoyne.homeassistant;

import android.content.ComponentName;
import android.content.Intent;
import android.os.IBinder;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Calendar;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.TimeZone;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Privileged root daemon ({@code uid=0}) for {@code hmgapi-homeassistant}.
 *
 * <p>Responsibilities:</p>
 * <ul>
 *   <li>Maintains the {@code 0600} config vault at {@code /data/hmgapi/mods-data/hmgapi-homeassistant/config.json}
 *       so Wireless ADB bootstrap from Home Assistant and USB imports persist across APK updates.</li>
 *   <li>Runs {@link TelemetryRecorder} continuously across {@code drive} and {@code park} segments
 *       with full local GPS coordinates and unscrubbed diagnostic logs for private HA storage.</li>
 *   <li>Publishes the 12V-safe Dark Standby peer keep-awake lease to {@code hmgapi.wifi}
 *       ({@code /data/hmgapi/public/openlink-keepawake.json}), delegating physical MICOM
 *       {@code requestPwrKeepStart/Stop(1)} and LCD blanking exclusively to {@code hmgapi.wifi}.</li>
 *   <li>Executes privileged Micom &amp; {@code tm_hscan_service} Binder calls (locks, IG3-supervised HVAC,
 *       wake timer, and HSCAN Binder signature inspection).</li>
 * </ul>
 */
public final class HaDaemon {

    public static final String TAG = "HmgHa";
    public static final String VERSION = "0.1.21";
    public static final int LOOPBACK_PORT = 45821;

    public static final File DATA_DIR = new File("/data/hmgapi/mods-data/hmgapi-homeassistant");
    public static final File CONFIG_VAULT_FILE = new File(DATA_DIR, "config.json");
    public static final File TELEMETRY_DIR = new File(DATA_DIR, "telemetry");
    public static final File BVM02_WATERMARK_FILE = new File(DATA_DIR, Bvm02HandoffReader.WATERMARK_FILENAME);
    public static final File IG3_CLIMATE_FLAG_FILE = new File(DATA_DIR, "ig3_climate_active.flag");
    public static final File STATE_JSON_FILE = new File("/data/hmgapi/public/state.json");
    public static final File HMG_KEEPAWAKE_FILE = new File("/data/hmgapi/public/keepawake.json");
    public static final File PEER_KEEPAWAKE_FILE = new File("/data/hmgapi/public/openlink-keepawake.json");
    public static final File HMG_WIFI_LOG_FILE = new File("/data/hmgapi/public/wifi-session.log");
    public static final File BOOT_ID_FILE = new File("/proc/sys/kernel/random/boot_id");
    public static final File DROPBOX_DIR = new File("/data/system/dropbox");

    private static final Object LOCK = new Object();
    private static final AtomicInteger activeLoopbackClients = new AtomicInteger(0);
    private static final int MAX_LOOPBACK_CLIENTS = 12;
    private static final Map<String, IBinder> cachedRawBinders = new HashMap<String, IBinder>();
    private static final Map<String, Object> cachedProxies = new HashMap<String, Object>();
    private static final Map<String, Boolean> loggedBinderFailures = new HashMap<String, Boolean>();
    private static final BinderClassResolver.MotorPowerTracker motorPowerTracker =
            new BinderClassResolver.MotorPowerTracker();

    private static TelemetryRecorder recorder;
    private static Ig3ClimateController climateController;

    // Live vehicle & GPS cache updated by Binder + HaService LocationManager
    private static volatile double latestGpsLat = Double.NaN;
    private static volatile double latestGpsLon = Double.NaN;
    private static volatile float latestGpsAccM = Float.NaN;
    private static volatile double latestGpsHeading = Double.NaN;
    private static volatile long latestGpsWallMs = 0L;

    private static volatile boolean livePluggedIn = false;
    private static volatile boolean liveCharging = false;
    private static volatile int liveSoc12v = -1;
    private static volatile int liveB12State = -1;
    private static volatile int liveB12Invalid = -1;
    private static volatile int liveB12Error = -1;
    private static volatile int liveSaver12v = -1;
    private static volatile float liveHvSoc = Float.NaN;
    private static volatile int liveHvSoh = -1;
    private static volatile float liveBatKwh = Float.NaN;
    private static volatile float liveBatCapaKwh = Float.NaN;
    private static volatile float liveAcChargeKw = Float.NaN;
    private static volatile float liveDrivetrainKw = Float.NaN;
    private static volatile int liveClimatePowerW = -1;
    private static volatile int liveBatteryCarePowerW = -1;
    private static volatile int liveAuxPowerW = -1;
    private static volatile int liveLdc12vCharging = -1;
    private static volatile float liveHvTempMinC = Float.NaN;
    private static volatile float liveOutTempC = Float.NaN;
    private static volatile int liveDteKm = -1;
    private static volatile float liveOdometerKm = Float.NaN;
    private static volatile long liveRemainChgMin = -1L;
    private static volatile int liveDoorsLocked = -1;
    private static volatile int liveDoorsClosed = -1;
    private static volatile int liveHvacOn = -1;
    private static volatile int liveWheelHeat = -1;
    private static volatile int liveCabinSetTemp = -1;
    private static volatile int liveAcTargetSoc = -1;
    private static volatile int liveDcTargetSoc = -1;
    private static volatile int livePwrSt = -1;
    private static volatile boolean liveIgnOn = false;
    private static volatile boolean flushedForShutdown = false;

    // Keep-awake peer lease & service health state
    private static volatile long parkedSinceElapsedMs = 0L;
    private static volatile long manualStayAwakeUntilElapsedMs = 0L;
    private static volatile boolean manualSleepRequested = false;
    private static volatile boolean syncCompletedThisPark = false;
    private static volatile long syncCompletedAtElapsedMs = 0L;
    private static volatile boolean everHomeWifiUpThisPark = false;
    private static volatile long homeWifiLostSinceElapsedMs = 0L;
    private static volatile boolean leaseExpiredThisPark = false;
    private static volatile boolean wasChargingWhileParked = false;
    private static volatile boolean pwrKeepHeld = false;
    private static volatile String lastLeaseReason = "";
    private static volatile long lastLeaseWriteElapsedMs = 0L;
    private static volatile long lastTickElapsedMs = 0L;
    private static volatile long lastServiceContactElapsedMs = 0L;
    private static volatile long lastIbsFlagsPollElapsedMs = 0L;
    private static final long IBS_FLAGS_POLL_INTERVAL_MS = 30_000L;
    private static volatile boolean lcdBlanked = false;
    private static final Map<File, Integer> savedBacklights = new LinkedHashMap<File, Integer>();

    private HaDaemon() {}

    public static void main(String[] args) {
        Log.i(TAG, "[hmgapi-homeassistant] daemon started (uid=0, ver=" + VERSION + ")");
        DATA_DIR.mkdirs();
        TELEMETRY_DIR.mkdirs();
        setDirOwnerOnly(DATA_DIR);

        recorder = new TelemetryRecorder(TELEMETRY_DIR);
        climateController = new Ig3ClimateController(createClimateCarBus());
        String model = readModelPrefix();
        recorder.configure("standard", true, model, readSystemProp("ro.build.id"), VERSION, readModsSignature(), "");
        try {
            if (recorder.recoverInterruptedSegmentOnStartup(
                    readFirstLine(BOOT_ID_FILE), System.currentTimeMillis(), HMG_WIFI_LOG_FILE)) {
                Log.i(TAG, "[hmgapi-homeassistant] recovered interrupted telemetry segment into spool");
            }
        } catch (Throwable ignored) {}
        if (IG3_CLIMATE_FLAG_FILE.isFile()) {
            Thread recoveryThread = new Thread(new Runnable() {
                @Override
                public void run() {
                    try {
                        Thread.sleep(5000L);
                        if (climateController != null) {
                            climateController.recoverInterruptedSessionIfNeeded();
                        }
                    } catch (Throwable ignored) {}
                }
            }, "HmgHaIg3Recover");
            recoveryThread.setDaemon(true);
            recoveryThread.start();
        }
        Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    if (climateController != null && climateController.isSessionActive()) {
                        climateController.stopClimate();
                    }
                } catch (Throwable ignored) {}
                try {
                    if (recorder != null && recorder.hasActiveSegment()) {
                        recorder.flushAndCloseSegment(
                                System.currentTimeMillis(),
                                SystemClock.elapsedRealtime(),
                                "PROCESS_STOP",
                                HMG_WIFI_LOG_FILE,
                                DROPBOX_DIR);
                    }
                } catch (Throwable ignored) {}
            }
        }, "hmgha-shutdown-flush"));

        startLoopbackServer();

        long startedElapsed = SystemClock.elapsedRealtime();
        long lastWakeServiceElapsed = 0L;
        while (true) {
            try {
                long now = SystemClock.elapsedRealtime();
                if (now - startedElapsed > 10_000L) {
                    String diskVer = readInstalledModVersion();
                    if (!diskVer.isEmpty() && !VERSION.equals(diskVer)) {
                        Log.i(TAG, "[hmgapi-homeassistant] mod updated on disk (" + VERSION + " -> " + diskVer + "); exiting for respawn");
                        try {
                            if (recorder != null) {
                                recorder.flushAndCloseSegment(System.currentTimeMillis(), now, "MOD_UPGRADE", HMG_WIFI_LOG_FILE, DROPBOX_DIR);
                            }
                        } catch (Throwable ignored) {}
                        Thread.sleep(1200L);
                        System.exit(0);
                    }
                }
                tickOnce(now);
                boolean bootDone = "1".equals(readSystemProp("sys.boot_completed"));
                if (HaKeepAwakePolicy.shouldWakeAppService(
                        now, lastWakeServiceElapsed, lastServiceContactElapsedMs, bootDone)) {
                    lastWakeServiceElapsed = now;
                    wakeAppServiceQuietly();
                }
                Thread.sleep(1000L);
            } catch (Throwable t) {
                try { Thread.sleep(2000L); } catch (InterruptedException ignored) {}
            }
        }
    }

    private static void resetParkSessionTracking(long parkedStartMs) {
        parkedSinceElapsedMs = parkedStartMs;
        manualSleepRequested = false;
        syncCompletedThisPark = false;
        syncCompletedAtElapsedMs = 0L;
        everHomeWifiUpThisPark = false;
        homeWifiLostSinceElapsedMs = 0L;
        leaseExpiredThisPark = false;
        wasChargingWhileParked = false;
        lastLeaseReason = "";
        lastLeaseWriteElapsedMs = 0L;
    }

    private static void tickOnce(long now) {
        JSONObject modSettings = readOurModSettings();
        boolean modEnabled = modSettings.optBoolean("enabled", true);
        boolean valetPause = modSettings.optBoolean("valet_pause", false);
        int min12v = Math.max(55, Math.min(90, modSettings.optInt("min_12v_soc", 72)));
        String keepChoice = modSettings.optString("unplugged_keepawake", "20m");
        String telMode = valetPause ? "off" : modSettings.optString("telemetry_mode", "standard");

        recorder.configure(
                modEnabled ? telMode : "off",
                !valetPause,
                readModelPrefix(),
                readSystemProp("ro.build.id"),
                VERSION,
                readModsSignature(),
                "");

        int pwrSt = invokeExactIntBinder("com.hkmc.micom.power", "getPowerStatus", -1);
        boolean prepOff = invokeExactBooleanBinder("com.hkmc.micom.power", "isPreparingSystemOff", false);
        boolean bcmIgn = invokeExactBooleanBinder("com.hkmc.micom.bcm", "getIGNStatus", false);
        boolean carIgnOn = BinderClassResolver.isCabinIgnitionOn(pwrSt, prepOff, bcmIgn);
        if (lastTickElapsedMs > 0L && (now - lastTickElapsedMs) > 15_000L) {
            // Resumed from Suspend-to-RAM: reset parked arrival timer, motor tracker, and peer lease tracking
            pwrKeepHeld = false;
            motorPowerTracker.reset();
            liveDrivetrainKw = Float.NaN;
            resetParkSessionTracking(carIgnOn ? 0L : now);
        }
        lastTickElapsedMs = now;
        boolean wasIgnOn = liveIgnOn;
        livePwrSt = pwrSt;
        liveIgnOn = carIgnOn;

        if (carIgnOn) {
            resetParkSessionTracking(0L);
            if (pwrKeepHeld || PEER_KEEPAWAKE_FILE.isFile()) {
                clearKeepAwakeLeaseOnIgnition();
            }
            if (lcdBlanked) {
                restoreSysfsBacklight();
            }
        } else {
            if (wasIgnOn) {
                motorPowerTracker.reset();
                liveDrivetrainKw = Float.NaN;
            }
            if (wasIgnOn || parkedSinceElapsedMs == 0L) {
                resetParkSessionTracking(now);
            }
        }

        sampleLiveVehiclePrivileged(carIgnOn);
        HomeWifiRoute.Snapshot wf = HomeWifiRoute.sample();
        manageDarkStandbyKeepAwake(now, modEnabled, carIgnOn, pwrSt, prepOff, min12v, keepChoice, wf);

        TelemetryRecorder.StateSample st = sampleState(pwrSt, carIgnOn ? 1 : 0, wf);
        TelemetryRecorder.DynamicsSample dyn = null;
        TelemetryRecorder.EvCabinSample ev = null;
        if (modEnabled && !valetPause && !"off".equals(telMode)) {
            Object hs = getBinderProxy("tm_hscan_service");
            if (carIgnOn && hs != null && ("standard".equals(telMode) || "high_res".equals(telMode))) {
                dyn = sampleDynamics(hs);
            }
            if (hs != null && (carIgnOn || liveCharging)) {
                ev = sampleEvCabin(hs);
            }
        }
        long wallMs = System.currentTimeMillis();
        String bootId = readFirstLine(BOOT_ID_FILE);
        boolean shuttingDown = BinderClassResolver.isShuttingDownPower(pwrSt, prepOff);
        if (!shuttingDown) {
            flushedForShutdown = false;
            recorder.onTick(bootId, wallMs, now, carIgnOn, st, dyn, ev, HMG_WIFI_LOG_FILE, DROPBOX_DIR);
        } else if (!flushedForShutdown) {
            if (recorder.hasActiveSegment()) {
                recorder.onTick(bootId, wallMs, now, carIgnOn, st, dyn, ev, HMG_WIFI_LOG_FILE, DROPBOX_DIR);
                if (recorder.flushAndCloseSegment(wallMs, now, "SYSTEM_OFF", HMG_WIFI_LOG_FILE, DROPBOX_DIR)) {
                    Log.i(TAG, "[hmgapi-homeassistant] flushed telemetry segment on shutdown (pwrSt="
                            + pwrSt + " prepOff=" + prepOff + ")");
                }
            }
            flushedForShutdown = true;
        }
    }

    private static void manageDarkStandbyKeepAwake(
            long now,
            boolean modEnabled,
            boolean carIgnOn,
            int pwrSt,
            boolean prepOff,
            int min12vFloor,
            String keepChoice,
            HomeWifiRoute.Snapshot wf) {
        if (carIgnOn) return;
        boolean openLinkEnabled = isOpenLinkCurrentlyEnabled();
        if (!modEnabled || openLinkEnabled) {
            if (pwrKeepHeld || PEER_KEEPAWAKE_FILE.isFile()) {
                clearKeepAwakeLeaseOnIgnition();
            }
            return;
        }

        boolean homeWifiUp = wf != null && wf.homeWifiUp;
        if (homeWifiUp) {
            everHomeWifiUpThisPark = true;
            homeWifiLostSinceElapsedMs = 0L;
        } else if (everHomeWifiUpThisPark) {
            if (liveCharging || homeWifiLostSinceElapsedMs == 0L) {
                homeWifiLostSinceElapsedMs = now;
            }
        }

        // Allow charging start while parked at home (ADM pwrSt==2 or pre-latched DELAY_MODE pwrSt==6)
        // to re-open standby, matching HomeWifiKeepAwake; never re-enter in PRE_SYSTEM_OFF (7) or OFF (255).
        if (leaseExpiredThisPark
                && !wasChargingWhileParked
                && liveCharging
                && (homeWifiUp || everHomeWifiUpThisPark)
                && !prepOff
                && (pwrSt == 2 || pwrSt == 6)) {
            leaseExpiredThisPark = false;
        }
        wasChargingWhileParked = liveCharging;

        String bootId = readFirstLine(BOOT_ID_FILE);
        boolean hmgWifiOwnActive = readHmgKeepAwakeActive(bootId, now, false);
        boolean hmgWifiAwayFromHome = readHmgKeepAwakeAwayFromHome(bootId, now);

        HaKeepAwakePolicy.Decision d = HaKeepAwakePolicy.evaluate(
                now,
                parkedSinceElapsedMs,
                modEnabled,
                false,
                false,
                pwrSt,
                prepOff,
                liveSoc12v,
                min12vFloor,
                keepChoice,
                liveCharging,
                homeWifiUp,
                everHomeWifiUpThisPark,
                homeWifiLostSinceElapsedMs,
                hmgWifiOwnActive,
                hmgWifiAwayFromHome,
                manualSleepRequested,
                manualStayAwakeUntilElapsedMs,
                syncCompletedThisPark,
                syncCompletedAtElapsedMs,
                leaseExpiredThisPark);

        if (d.expiredLatch) {
            leaseExpiredThisPark = true;
        }

        if (d.active) {
            boolean stateChanged = !pwrKeepHeld || !d.reason.equals(lastLeaseReason);
            if (!pwrKeepHeld) {
                Log.i(TAG, "[hmgapi-homeassistant] published Dark Standby peer lease (" + d.reason + ", pwrSt=" + pwrSt + ")");
            }
            pwrKeepHeld = true;
            lastLeaseReason = d.reason;
            if (stateChanged || (now - lastLeaseWriteElapsedMs) >= HaKeepAwakePolicy.LEASE_REFRESH_INTERVAL_MS) {
                writeKeepAwakeLease(bootId, now, d);
                lastLeaseWriteElapsedMs = now;
            }
        } else if (pwrKeepHeld || d.sleepRequested || d.cutBy12v) {
            boolean wasHeld = pwrKeepHeld;
            pwrKeepHeld = false;
            boolean reasonChanged = !d.reason.equals(lastLeaseReason);
            lastLeaseReason = d.reason;
            if (wasHeld || reasonChanged) {
                writeKeepAwakeLease(bootId, now, d);
                lastLeaseWriteElapsedMs = now;
            }
            if (wasHeld) {
                Log.i(TAG, "[hmgapi-homeassistant] released Dark Standby peer lease (" + d.reason + ", pwrSt=" + pwrSt + ")");
            }
        }
    }

    private static void clearKeepAwakeLeaseOnIgnition() {
        pwrKeepHeld = false;
        lastLeaseReason = "";
        lastLeaseWriteElapsedMs = 0L;
        try {
            if (PEER_KEEPAWAKE_FILE.exists()) {
                PEER_KEEPAWAKE_FILE.delete();
            }
        } catch (Throwable ignored) {}
    }

    public static long parseKeepAwakeChoiceMs(String choice) {
        return HaKeepAwakePolicy.parseKeepAwakeChoiceMs(choice);
    }

    private static void writeKeepAwakeLease(String bootId, long nowElapsed, HaKeepAwakePolicy.Decision d) {
        try {
            JSONObject o = HaKeepAwakePolicy.buildPeerLeaseJson(
                    bootId, nowElapsed, d, livePluggedIn, liveCharging, liveSoc12v);
            File parent = PEER_KEEPAWAKE_FILE.getParentFile();
            if (parent != null && !parent.exists()) {
                parent.mkdirs();
            }
            File tmp = new File(PEER_KEEPAWAKE_FILE.getAbsolutePath() + ".tmp");
            FileOutputStream fos = new FileOutputStream(tmp);
            try {
                fos.write((o.toString() + "\n").getBytes("UTF-8"));
                fos.flush();
            } finally {
                fos.close();
            }
            tmp.setReadable(true, false);
            if (tmp.renameTo(PEER_KEEPAWAKE_FILE)) {
                PEER_KEEPAWAKE_FILE.setReadable(true, false);
            } else {
                tmp.delete();
            }
        } catch (Throwable ignored) {}
    }

    private static boolean readHmgKeepAwakeActive(String bootId, long nowElapsed, boolean checkEffective) {
        try {
            if (!HMG_KEEPAWAKE_FILE.isFile()) return false;
            return HaKeepAwakePolicy.isHmgKeepAwakeFreshActive(
                    HaConfig.readUtf8(HMG_KEEPAWAKE_FILE), bootId, nowElapsed, checkEffective);
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static boolean readHmgKeepAwakeAwayFromHome(String bootId, long nowElapsed) {
        try {
            if (!HMG_KEEPAWAKE_FILE.isFile()) return false;
            return HaKeepAwakePolicy.isHmgKeepAwakeFreshAwayFromHome(
                    HaConfig.readUtf8(HMG_KEEPAWAKE_FILE), bootId, nowElapsed);
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static boolean isOpenLinkCurrentlyEnabled() {
        try {
            if (!STATE_JSON_FILE.isFile()) return false;
            JSONObject st = new JSONObject(HaConfig.readUtf8(STATE_JSON_FILE));
            JSONObject mods = st.optJSONObject("mods");
            if (mods == null) return false;
            JSONObject ol = mods.optJSONObject("hmgapi-openlink");
            return ol != null && ol.optBoolean("enabled", false);
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static void sampleLiveVehiclePrivileged(boolean carIgnOn) {
        Object hs = getBinderProxy("tm_hscan_service");
        float hscanSoc = Float.NaN;
        int hscanAcLim = -1;
        int hscanDcLim = -1;
        long hscanRemMin = -1L;

        if (hs != null) {
            int chg = invokeInt(hs, "getChargingStatus", -1);
            int conn = invokeInt(hs, "getConnectStatus", -1);
            int pd = invokeInt(hs, "getCF_OBC_PD_Stat", -1);
            boolean chgNow = chg > 0 && chg < 0xff;
            // Never treat isConnectExternalEquipment() (interior V2L) as EVSE plug
            boolean plugNow = chgNow || (conn > 0 && conn < 0x0f) || pd == 1 || pd == 2;
            liveCharging = chgNow;
            livePluggedIn = plugNow;

            hscanSoc = invokeFloat(hs, "remainBatteryPercentage", Float.NaN);
            int soh = invokeInt(hs, "getXEV_Bms_GDS_SOH", -1);
            if (soh > 0 && soh <= 100) liveHvSoh = soh;
            int dte = BinderClassResolver.decodeEstimatedRangeKm(
                    invokeInt(hs, "realTimeAbleDriveDistance", -1),
                    invokeInt(hs, "getEcoEVDistEmptyAvnKm", -1),
                    invokeFloat(hs, "ableDistanceCaseAirConOff", Float.NaN));
            if (dte > 0) liveDteKm = dte;
            hscanRemMin = invokeLong(hs, "remainChargeTime", -1L);
            int s12 = invokeInt(hs, "getBatSoc", -1);
            if (s12 > 0 && s12 <= 100) liveSoc12v = s12;
            long nowIbsEl = SystemClock.elapsedRealtime();
            if (lastIbsFlagsPollElapsedMs == 0L || (nowIbsEl - lastIbsFlagsPollElapsedMs) >= IBS_FLAGS_POLL_INTERVAL_MS) {
                lastIbsFlagsPollElapsedMs = nowIbsEl;
                int b12St = invokeInt(hs, "getBATSNSRState", -1);
                if (b12St >= 0 && b12St < 0x7F) liveB12State = b12St;
                int b12Inv = invokeInt(hs, "getBATSNSRInvalid", -1);
                if (b12Inv >= 0 && b12Inv < 0x7F) liveB12Invalid = b12Inv;
                int b12Err = invokeInt(hs, "getBATSNSRError", -1);
                if (b12Err >= 0 && b12Err < 0x7F) liveB12Error = b12Err;
            }
            int auxSav = invokeInt(hs, "get_BAT_AuxBattOpt", -1);
            if (auxSav >= 0 && auxSav < 0x7F) liveSaver12v = auxSav;
            int hvac = invokeInt(hs, "getAirConOnOffStatus", -1);
            if (hvac >= 0) liveHvacOn = hvac;
            int setT = invokeInt(hs, "getSettingAirConTemperature", -1);
            if (setT >= 0) liveCabinSetTemp = setT;
            hscanAcLim = invokeInt(hs, "getStandardModeCharge", -1);
            hscanDcLim = invokeInt(hs, "getFastModeCharge", -1);
            float odo = invokeFloatByte(hs, "getOdometer", (byte) 0, Float.NaN);
            if (!Float.isNaN(odo) && odo > 0f) liveOdometerKm = odo;

            if (carIgnOn) {
                try {
                    Object g = hs.getClass().getMethod("getGpsInfo").invoke(hs);
                    if (g instanceof double[] && ((double[]) g).length >= 2) {
                        double lat = ((double[]) g)[0];
                        double lon = ((double[]) g)[1];
                        if (isValidLatLon(lat, lon)) {
                            latestGpsLat = lat;
                            latestGpsLon = lon;
                            latestGpsWallMs = System.currentTimeMillis();
                        }
                    }
                } catch (Throwable ignored) {}
            }
        }

        // Proven GEN3 E-GMP (260507) com.hkmc.micom.hev readings (works both driving and parked)
        float resolvedSoc = BinderClassResolver.decodeHevDisplaySoc(
                readHevStatus("DISPLAY_SOC", 0x19), hscanSoc);
        if (!Float.isNaN(resolvedSoc)) {
            liveHvSoc = resolvedSoc;
        }

        float resolvedKwh = BinderClassResolver.decodeHevRemainingEnergyKwh(
                readHevStatus("ENERGYMAP_1000MS", 0x31));
        if (!Float.isNaN(resolvedKwh)) {
            liveBatKwh = resolvedKwh;
        } else if (hs != null) {
            float tripKwh = invokeFloat(hs, "getXEV_BatPwrSum_Kwh", Float.NaN);
            if (!Float.isNaN(tripKwh) && tripKwh > 0f) liveBatKwh = tripKwh;
        }

        float resolvedCapaKwh = BinderClassResolver.decodeHevRemainingEnergyKwh(
                readHevStatus("BMS_EVENERGYCAPA", 0x35));
        if (!Float.isNaN(resolvedCapaKwh)) {
            liveBatCapaKwh = resolvedCapaKwh;
        }

        int obcKwRaw = readHevStatus("OBC_ACPWRDIS", 0x58);
        if (obcKwRaw >= 0 && obcKwRaw < 250) {
            liveAcChargeKw = liveCharging ? (obcKwRaw * 0.1f) : 0.0f;
        } else if (!liveCharging) {
            liveAcChargeKw = 0.0f;
        }

        int ldc12v = readHevStatus("CF_LDC_12VCHARGE", 0x3e);
        if (ldc12v == 0 || ldc12v == 1) {
            liveLdc12vCharging = ldc12v;
        }

        int hevDteKm = BinderClassResolver.decodeHevDteKm(
                readHevStatus("ELECTRIC_DTE", 0x09),
                readHevStatus("TOTAL_DTE", 0x0b),
                readHevStatus("TRIP_UNIT", 0x0c));
        if (hevDteKm > 0 && hevDteKm < 2000) {
            liveDteKm = hevDteKm;
        }

        int acPct = BinderClassResolver.decodeTargetSocPercent(
                hscanAcLim, readHevStatus("TARGET_SOC_SLOW", 0x22));
        if (acPct >= 50) liveAcTargetSoc = acPct;
        int dcPct = BinderClassResolver.decodeTargetSocPercent(
                hscanDcLim, readHevStatus("TARGET_SOC_QUICK", 0x23));
        if (dcPct >= 50) liveDcTargetSoc = dcPct;

        if (hscanRemMin > 0L && hscanRemMin < 10000L) {
            liveRemainChgMin = hscanRemMin;
        } else if (liveCharging || livePluggedIn) {
            int fastChg = readHevStatus("FAST_CHARGING", 0x28);
            int hevRem = (fastChg > 0) ? readHevStatus(null, 0x0f) : readHevStatus(null, 0x15);
            if (hevRem <= 0 || hevRem >= 10000) hevRem = readHevStatus(null, 0x13);
            if (hevRem > 0 && hevRem < 10000) {
                liveRemainChgMin = hevRem;
            } else if (hscanRemMin == 0L) {
                liveRemainChgMin = 0L;
            }
        } else {
            liveRemainChgMin = 0L;
        }

        if (Float.isNaN(liveOdometerKm)) {
            int hevOdoRaw = readHevStatus("ODOMETER", 0x1f);
            if (hevOdoRaw > 0 && hevOdoRaw < 0xFFFFFF) {
                liveOdometerKm = hevOdoRaw * 0.1f;
            }
        }

        // GEN3 E-GMP (260507) EV subsystem power breakdown (HSCAN getters return 0 on GEN3)
        if (carIgnOn) {
            int mg1 = readHevStatus("MCU_MG1MOTPOWER_WH", 0x47);
            int mg2 = readHevStatus("MCU_MG2MOTPOWER_WH", 0x48);
            liveDrivetrainKw = motorPowerTracker.step(SystemClock.elapsedRealtime(), mg1, mg2);
        } else {
            liveDrivetrainKw = Float.NaN;
        }
        if (carIgnOn || liveCharging) {
            int climRaw = readHevStatus("DATC_CLMTPWRCNSMPTN_W", 0x4f);
            int batHeatW = readHevStatus("XEV_BATHEATPWRMONCON_W", 0x43);
            int batCompRaw = readHevStatus("DATC_BATTERYCOMPPWRCON_W", -1);
            int otherEcuRaw = readHevStatus("PWR_OTHER_ECU", -1);
            liveClimatePowerW = BinderClassResolver.decodeClimatePowerW(
                    climRaw, hs != null ? invokeInt(hs, "airConEleConsum", -1) : -1);
            liveBatteryCarePowerW = BinderClassResolver.decodeBatteryCarePowerW(
                    batHeatW, batCompRaw, hs != null ? invokeInt(hs, "heaterEleConsum", -1) : -1);
            liveAuxPowerW = BinderClassResolver.decodeAuxElectronicsPowerW(
                    otherEcuRaw, hs != null ? invokeInt(hs, "electricConsum", -1) : -1);
            if (liveHvacOn <= 0 && liveClimatePowerW >= 150) {
                liveHvacOn = 1;
            }
        } else {
            liveClimatePowerW = -1;
            liveBatteryCarePowerW = -1;
            liveAuxPowerW = -1;
        }

        int frontLock = invokeExactIntBinder("com.hkmc.micom.tmu", "getFrontDrLock", -1);
        if (frontLock == 0 || frontLock == 1) {
            // Gen5W TMU getFrontDrLock / BCM UnlockState polarity: 0 = locked, 1 = unlocked
            liveDoorsLocked = (frontLock == 0) ? 1 : 0;
        }
        int tmuWheel = invokeExactIntBinder("com.hkmc.micom.tmu", "getHeatStrWheelStatus", -1);
        if (tmuWheel == 0 || tmuWheel == 1) {
            liveWheelHeat = tmuWheel;
        }
    }

    private static TelemetryRecorder.StateSample sampleState(int pwrSt, int ign, HomeWifiRoute.Snapshot wfSnap) {
        TelemetryRecorder.StateSample s = new TelemetryRecorder.StateSample();
        s.pwrSt = pwrSt;
        s.admSt = invokeExactIntBinder("com.hkmc.micom.power", "getADMSetupStatus", -1);
        s.ign = ign;
        s.curMode = invokeExactIntBinder("com.hkmc.micom.mode", "getCurrentMode", -1);
        s.audMode = invokeExactIntBinder("com.hkmc.micom.audiosetup", "getAudioMode", -1);
        s.fgPkg = invokeStringBinder("com.hkmc.micom.mode", "getForegroundPackageName");
        s.fgAct = invokeStringBinder("com.hkmc.micom.mode", "getForegroundActivity");
        s.apSt = invokeExactIntBinder("wifi", "getWifiApEnabledState", -1);
        s.apMode = invokeExactIntBinder("wifi", "getWifiApMode", -1);
        s.gpmStatus = invokeExactIntBinder("gpm", "getGpmStatus", -1);
        s.gpmMode = invokeExactIntBinder("gpm", "getGPMConnectedMode", -1);
        s.dipoStat = invokeExactIntBinder("dipo", "getCurrentDiPOStat", -1);
        HomeWifiRoute.Snapshot wf = wfSnap != null ? wfSnap : HomeWifiRoute.sample();
        s.homeWifi = wf.homeWifiUp ? "up" : "waiting";
        s.rule905 = wf.homeWifiUp;
        s.adbPort = wf.adbActive ? 5555 : 0;
        s.doorsLocked = liveDoorsLocked;
        s.doorsClosed = liveDoorsClosed;
        s.pluggedIn = livePluggedIn;
        s.rawPluggedIn = livePluggedIn;
        s.charging = liveCharging;
        s.pkHeld = pwrKeepHeld || readHmgKeepAwakeActive(readFirstLine(BOOT_ID_FILE), SystemClock.elapsedRealtime(), true);
        return s;
    }

    private static TelemetryRecorder.DynamicsSample sampleDynamics(Object hs) {
        TelemetryRecorder.DynamicsSample d = new TelemetryRecorder.DynamicsSample();
        d.speedKmh = invokeFloatByte(hs, "getCarSpeed", (byte) 0, Float.NaN);
        d.longAccel = invokeFloat(hs, "getLongAccelVal", Float.NaN);
        d.accelPedal = invokeFloat(hs, "getAccelPdlVal", Float.NaN);
        d.brakePressure = invokeFloat(hs, "getCylPrsrVal", Float.NaN);
        int ls = invokeInt(hs, "getLeftStopLamp", -1);
        int rs = invokeInt(hs, "getRightStopLamp", -1);
        if (ls >= 0 || rs >= 0) {
            d.stopLampMask = ((ls > 0 && ls < 0xff) ? 1 : 0) | ((rs > 0 && rs < 0xff) ? 2 : 0);
        }
        float rawSas = invokeFloat(hs, "navi_getSasAngleVal", Float.NaN);
        if (!Float.isNaN(rawSas)) {
            d.steerAngleDeg = ((short) Math.round(rawSas)) * 0.1f;
        }
        d.gearPos = invokeInt(hs, "getGearPosition", -1);
        d.parkingBrake = invokeExactIntBinder("com.hkmc.micom.bcm", "getParkingBrakeStatus", -1);
        return d;
    }

    private static TelemetryRecorder.EvCabinSample sampleEvCabin(Object hs) {
        TelemetryRecorder.EvCabinSample e = new TelemetryRecorder.EvCabinSample();
        e.hvSoc = liveHvSoc;
        e.hvSoh = liveHvSoh;
        e.hvTempMinC = liveHvTempMinC;
        e.batKwhSum = liveBatKwh;
        e.drivetrainKw = BinderClassResolver.resolveDrivetrainKw(
                invokeFloat(hs, "driveLineEleConsum", Float.NaN), liveDrivetrainKw);
        e.heaterW = liveBatteryCarePowerW >= 0
                ? liveBatteryCarePowerW
                : BinderClassResolver.decodeBatteryCarePowerW(-1, -1, invokeInt(hs, "heaterEleConsum", -1));
        e.airconW = liveClimatePowerW >= 0
                ? liveClimatePowerW
                : BinderClassResolver.decodeClimatePowerW(-1, invokeInt(hs, "airConEleConsum", -1));
        e.auxElecW = liveAuxPowerW >= 0
                ? liveAuxPowerW
                : BinderClassResolver.decodeAuxElectronicsPowerW(-1, invokeInt(hs, "electricConsum", -1));
        e.obcAcKw = !Float.isNaN(liveAcChargeKw)
                ? (double) liveAcChargeKw
                : invokeDouble(hs, "getOBC_AcPwrDis", Double.NaN);
        e.evseKw = invokeDouble(hs, "getVCMS_EvsePwrDis", Double.NaN);
        e.dteKm = liveDteKm;
        e.dteNoAcKm = invokeFloat(hs, "ableDistanceCaseAirConOff", Float.NaN);
        e.remainChgMin = liveRemainChgMin;
        e.soc12v = liveSoc12v;
        e.b12State = liveB12State;
        e.b12Invalid = liveB12Invalid;
        e.b12Error = liveB12Error;
        e.saver12v = liveSaver12v;
        e.outTempC = liveOutTempC;
        if (!Float.isNaN(liveOutTempC)) {
            e.outTempF = (liveOutTempC * 9.0f / 5.0f) + 32.0f;
        }
        e.cabinSetTemp = liveCabinSetTemp;
        e.hvacOn = liveHvacOn;
        float hscanOdo = invokeFloatByte(hs, "getOdometer", (byte) 0, Float.NaN);
        e.odometerKm = (!Float.isNaN(hscanOdo) && hscanOdo > 0f) ? hscanOdo : liveOdometerKm;
        if (isValidLatLon(latestGpsLat, latestGpsLon)) {
            e.gpsFix = true;
            e.gpsLat = latestGpsLat;
            e.gpsLon = latestGpsLon;
            e.headingDeg = latestGpsHeading;
        }
        return e;
    }

    // ===================== LOOPBACK IPC SERVER =====================

    private static void startLoopbackServer() {
        Thread t = new Thread("HmgHaLoopback") {
            @Override
            public void run() {
                ServerSocket srv = null;
                try {
                    srv = new ServerSocket(LOOPBACK_PORT, 16, InetAddress.getByName("127.0.0.1"));
                    while (true) {
                        final Socket c = srv.accept();
                        if (activeLoopbackClients.get() >= MAX_LOOPBACK_CLIENTS) {
                            handleClient(c);
                            continue;
                        }
                        activeLoopbackClients.incrementAndGet();
                        Thread worker = new Thread(new Runnable() {
                            @Override
                            public void run() {
                                try {
                                    handleClient(c);
                                } finally {
                                    activeLoopbackClients.decrementAndGet();
                                }
                            }
                        }, "HmgHaIpc");
                        worker.setDaemon(true);
                        worker.start();
                    }
                } catch (Throwable e) {
                    Log.e(TAG, "[hmgapi-homeassistant] loopback server error: " + e.getMessage());
                } finally {
                    if (srv != null) {
                        try { srv.close(); } catch (Throwable ignored) {}
                    }
                }
            }
        };
        t.setDaemon(true);
        t.start();
    }

    private static void handleClient(Socket c) {
        try {
            c.setSoTimeout(5000);
            BufferedReader in = new BufferedReader(new InputStreamReader(c.getInputStream(), "UTF-8"));
            OutputStreamWriter out = new OutputStreamWriter(c.getOutputStream(), "UTF-8");
            String line = in.readLine();
            String resp = dispatchIpc(line == null ? "" : line.trim());
            out.write(resp + "\n");
            out.flush();
        } catch (Throwable ignored) {
        } finally {
            try { c.close(); } catch (Throwable ignored) {}
        }
    }

    static String dispatchIpc(String rawLine) {
        try {
            if (rawLine.isEmpty()) return "{\"ok\":false,\"err\":\"empty\"}";
            JSONObject req = new JSONObject(rawLine);
            lastServiceContactElapsedMs = SystemClock.elapsedRealtime();
            String op = req.optString("op", "");

            if ("load_config".equals(op)) {
                HaConfig cfg = HaConfig.loadFromFile(CONFIG_VAULT_FILE);
                JSONObject r = new JSONObject();
                r.put("ok", true);
                r.put("config", new JSONObject(cfg.toJsonString()));
                return r.toString();
            }
            if ("save_config".equals(op)) {
                HaConfig cfg = HaConfig.fromJsonString(req.optString("config_json", "{}"));
                boolean ok = HaConfig.saveToFileAtomic(CONFIG_VAULT_FILE, cfg);
                return new JSONObject().put("ok", ok).toString();
            }
            if ("update_gps".equals(op)) {
                double lat = req.optDouble("lat", Double.NaN);
                double lon = req.optDouble("lon", Double.NaN);
                if (isValidLatLon(lat, lon)) {
                    latestGpsLat = lat;
                    latestGpsLon = lon;
                    latestGpsAccM = (float) req.optDouble("acc", Float.NaN);
                    latestGpsHeading = req.optDouble("hdg", Double.NaN);
                    latestGpsWallMs = System.currentTimeMillis();
                }
                return "{\"ok\":true}";
            }
            if ("update_temps".equals(op)) {
                if (req.has("hv_temp_min_c")) {
                    double ht = req.optDouble("hv_temp_min_c", Double.NaN);
                    if (!Double.isNaN(ht) && ht >= -50.0 && ht <= 80.0) {
                        liveHvTempMinC = (float) ht;
                    }
                }
                if (req.has("outside_temp_c")) {
                    double ot = req.optDouble("outside_temp_c", Double.NaN);
                    if (!Double.isNaN(ot) && ot >= -50.0 && ot <= 70.0) {
                        liveOutTempC = (float) ot;
                    }
                }
                return "{\"ok\":true}";
            }
            if ("snapshot".equals(op)) {
                return buildDaemonSnapshotJson().toString();
            }
            if ("list_spool".equals(op)) {
                JSONArray arr = new JSONArray();
                List<File> files = recorder != null ? recorder.listPendingArchives() : Collections.<File>emptyList();
                for (int i = 0; i < files.size(); i++) {
                    File f = files.get(i);
                    JSONObject item = new JSONObject();
                    item.put("name", f.getName());
                    item.put("path", f.getAbsolutePath());
                    item.put("bytes", f.length());
                    arr.put(item);
                }
                return new JSONObject().put("ok", true).put("files", arr).toString();
            }
            if ("read_spool".equals(op)) {
                String name = req.optString("name", "");
                File f = safeSpoolFile(name);
                if (f == null || !f.isFile()) return "{\"ok\":false,\"err\":\"not_found\"}";
                byte[] raw = readBytes(f);
                return new JSONObject().put("ok", true).put("b64", HaWebSocketClient.base64Encode(raw)).toString();
            }
            if ("delete_spool".equals(op)) {
                String name = req.optString("name", "");
                boolean deleted = recorder != null && recorder.deleteArchive(name);
                return new JSONObject().put("ok", deleted).toString();
            }
            if ("flush_segment".equals(op)) {
                if (recorder != null) {
                    recorder.flushAndCloseSegment(
                            System.currentTimeMillis(),
                            SystemClock.elapsedRealtime(),
                            req.optString("reason", "MANUAL_SYNC"),
                            HMG_WIFI_LOG_FILE,
                            DROPBOX_DIR);
                }
                return "{\"ok\":true}";
            }
            if ("mark_sync_done".equals(op)) {
                syncCompletedThisPark = true;
                syncCompletedAtElapsedMs = SystemClock.elapsedRealtime();
                return "{\"ok\":true}";
            }
            if ("keep_awake".equals(op)) {
                int mins = Math.max(1, Math.min(240, req.optInt("minutes", 30)));
                long nowEl = SystemClock.elapsedRealtime();
                manualSleepRequested = false;
                if (livePwrSt != 6 && livePwrSt != 7 && livePwrSt != 255) {
                    leaseExpiredThisPark = false;
                }
                manualStayAwakeUntilElapsedMs = nowEl + (mins * 60_000L);
                lastLeaseWriteElapsedMs = 0L;
                return new JSONObject().put("ok", true).put("detail", "Stay awake latched for " + mins + "m").toString();
            }
            if ("sleep_now".equals(op)) {
                long nowEl = SystemClock.elapsedRealtime();
                manualStayAwakeUntilElapsedMs = 0L;
                manualSleepRequested = true;
                leaseExpiredThisPark = true;
                pwrKeepHeld = false;
                lastLeaseReason = "ha_sleep";
                writeKeepAwakeLease(
                        readFirstLine(BOOT_ID_FILE),
                        nowEl,
                        new HaKeepAwakePolicy.Decision(false, false, false, false, true, true, "ha_sleep", 0L));
                lastLeaseWriteElapsedMs = nowEl;
                restoreSysfsBacklight();
                return new JSONObject().put("ok", true).put("detail", "Released keep-awake; vehicle may sleep").toString();
            }
            if ("schedule_wake".equals(op)) {
                int hour = req.optInt("hour", -1);
                int minute = req.optInt("minute", -1);
                boolean enable = req.optBoolean("enable", true);
                String res = scheduleMicomWakePrivileged(enable, hour, minute);
                return new JSONObject().put("ok", res.startsWith("OK")).put("detail", res).toString();
            }
            if ("actuate_lock".equals(op)) {
                boolean lock = req.optBoolean("lock", true);
                String res = actuateDoorLockPrivileged(lock);
                return new JSONObject().put("ok", res.startsWith("OK")).put("detail", res).toString();
            }
            if ("actuate_climate".equals(op)) {
                boolean on = req.optBoolean("on", true);
                double tempC = req.optDouble("temp_c", Double.NaN);
                boolean defrost = req.optBoolean("defrost", false);
                int durationMin = req.optInt("duration_min", Ig3ClimateController.DEFAULT_DURATION_MIN);
                String res = actuateClimatePrivileged(on, tempC, defrost, durationMin);
                return new JSONObject().put("ok", res.startsWith("OK")).put("detail", res).toString();
            }
            if ("actuate_wheel_heat".equals(op)) {
                boolean on = req.optBoolean("on", true);
                String res = actuateWheelHeatPrivileged(on);
                return new JSONObject().put("ok", res.startsWith("OK")).put("detail", res).toString();
            }
            if ("inspect_hscan".equals(op)) {
                return inspectHscanServiceJson().toString();
            }
            if ("read_bvm02_history".equals(op)) {
                long afterMs = req.has("after_ms") ? req.optLong("after_ms", -1L) : -1L;
                int limit = req.optInt("limit", Bvm02HandoffReader.DEFAULT_BATCH_LIMIT);
                return Bvm02HandoffReader.readHistoryBatch(
                        Bvm02HandoffReader.resolveDefaultHandoffDir(),
                        BVM02_WATERMARK_FILE,
                        afterMs,
                        limit).toString();
            }
            if ("ack_bvm02_watermark".equals(op)) {
                long wm = req.optLong("watermark_ms", 0L);
                long bfAck = req.optLong("backfill_ack_ms", 0L);
                boolean ok = true;
                if (wm > 0L) {
                    ok = Bvm02HandoffReader.saveUploadedWatermark(BVM02_WATERMARK_FILE, wm) && ok;
                }
                if (bfAck > 0L) {
                    ok = Bvm02HandoffReader.saveBackfillAck(BVM02_WATERMARK_FILE, bfAck) && ok;
                }
                return new JSONObject()
                        .put("ok", ok)
                        .put("watermark_ms", wm)
                        .put("backfill_ack_ms", bfAck)
                        .toString();
            }
            return "{\"ok\":false,\"err\":\"unknown_op\"}";
        } catch (Throwable t) {
            try {
                return new JSONObject().put("ok", false).put("err", String.valueOf(t.getMessage())).toString();
            } catch (Exception e) {
                return "{\"ok\":false}";
            }
        }
    }

    private static JSONObject buildDaemonSnapshotJson() throws Exception {
        boolean effectiveHeld = !liveIgnOn
                && (pwrKeepHeld || readHmgKeepAwakeActive(
                        readFirstLine(BOOT_ID_FILE), SystemClock.elapsedRealtime(), true));
        JSONObject o = new JSONObject();
        o.put("ok", true);
        o.put("daemon_version", VERSION);
        o.put("power_state_raw", livePwrSt);
        o.put("ignition_on", liveIgnOn);
        o.put("power_mode", liveIgnOn ? "driving" : (effectiveHeld ? "dark_standby" : "checkin"));
        o.put("pwrkeep_held", effectiveHeld);
        o.put("plugged_in", livePluggedIn);
        o.put("charging", liveCharging);
        if (liveSoc12v >= 0) o.put("soc_12v", liveSoc12v);
        if (liveB12State >= 0) o.put("b12_sensor_state", liveB12State);
        if (liveB12Invalid >= 0) o.put("b12_sensor_invalid", liveB12Invalid);
        if (liveB12Error >= 0) o.put("b12_sensor_error", liveB12Error);
        if (liveSaver12v >= 0) o.put("saver_12v", liveSaver12v > 0);
        if (!Float.isNaN(liveHvSoc)) o.put("hv_soc", Math.round(liveHvSoc * 10.0) / 10.0);
        if (liveHvSoh > 0) o.put("hv_soh", liveHvSoh);
        if (!Float.isNaN(liveBatKwh)) o.put("hv_energy_kwh", Math.round(liveBatKwh * 100.0) / 100.0);
        if (!Float.isNaN(liveBatCapaKwh)) o.put("hv_capacity_kwh", Math.round(liveBatCapaKwh * 100.0) / 100.0);
        if (!Float.isNaN(liveAcChargeKw)) o.put("ac_charge_kw", Math.round(liveAcChargeKw * 10.0) / 10.0);
        if (!Float.isNaN(liveDrivetrainKw)) o.put("drivetrain_kw", Math.round(liveDrivetrainKw * 10.0) / 10.0);
        if (liveClimatePowerW >= 0) o.put("climate_power_w", liveClimatePowerW);
        if (liveBatteryCarePowerW >= 0) o.put("battery_care_power_w", liveBatteryCarePowerW);
        if (liveAuxPowerW >= 0) o.put("aux_power_w", liveAuxPowerW);
        if (liveLdc12vCharging >= 0) o.put("ldc_12v_charging", liveLdc12vCharging == 1);
        if (liveDteKm >= 0) o.put("dte_km", liveDteKm);
        if (!Float.isNaN(liveOdometerKm) && liveOdometerKm > 0f) {
            o.put("odometer", Math.round(liveOdometerKm * 10.0) / 10.0);
        }
        if (liveRemainChgMin >= 0) o.put("remain_charge_min", liveRemainChgMin);
        if (liveDoorsLocked >= 0) o.put("doors_locked", liveDoorsLocked == 1);
        if (liveHvacOn >= 0) o.put("hvac_on", liveHvacOn > 0);
        if (climateController != null && climateController.isSessionActive()) {
            o.put("ig3_climate_active", true);
        }
        if (liveWheelHeat >= 0) o.put("tmu_wheel_heat", liveWheelHeat > 0);
        if (liveCabinSetTemp >= 0) o.put("cabin_set_temp_raw", liveCabinSetTemp);
        if (liveAcTargetSoc >= 50) o.put("ac_target_soc", liveAcTargetSoc);
        if (liveDcTargetSoc >= 50) o.put("dc_target_soc", liveDcTargetSoc);
        if (isValidLatLon(latestGpsLat, latestGpsLon)) {
            o.put("gps_lat", latestGpsLat);
            o.put("gps_lon", latestGpsLon);
            if (!Float.isNaN(latestGpsAccM)) o.put("gps_accuracy_m", Math.round(latestGpsAccM));
            if (!Double.isNaN(latestGpsHeading)) o.put("gps_heading", Math.round(latestGpsHeading));
            o.put("gps_updated_ms", latestGpsWallMs);
        }
        Bvm02HandoffReader.attachLatestToSnapshot(o, Bvm02HandoffReader.resolveDefaultHandoffDir());
        int spoolCount = (recorder != null) ? recorder.listPendingArchives().size() : 0;
        o.put("spool_count", spoolCount);
        return o;
    }

    private static String actuateDoorLockPrivileged(boolean lock) {
        String tmu = invokeVoidBooleanBinder("com.hkmc.micom.tmu", "lockDoor", lock);
        String bcm = invokeVoidBooleanBinder("com.hkmc.micom.bcm", "lockDoor", lock);
        int fl = invokeExactIntBinder("com.hkmc.micom.tmu", "getFrontDrLock", -1);
        if (fl == 0 || fl == 1) liveDoorsLocked = (fl == 0) ? 1 : 0;
        else if ("OK".equals(tmu) || "OK".equals(bcm)) liveDoorsLocked = lock ? 1 : 0;
        boolean ok = "OK".equals(tmu) || "OK".equals(bcm);
        return (ok ? "OK " : "ERR ") + (lock ? "LOCK" : "UNLOCK") + " (tmu=" + tmu + ", bcm=" + bcm + ")";
    }

    private static String actuateClimatePrivileged(boolean on, double tempC, boolean defrost, int durationMin) {
        if (climateController == null) {
            climateController = new Ig3ClimateController(createClimateCarBus());
        }
        Ig3ClimateController.ActionResult r = on
                ? climateController.startClimate(tempC, defrost, durationMin)
                : climateController.stopClimate();
        return (r.ok ? "OK " : "ERR ") + r.detail;
    }

    private static String resolveHkmcServiceName(String fieldName, String fallback) {
        try {
            Class<?> cls = BinderClassResolver.resolveFrameworkClass("com.hkmc.Service");
            Object val = cls.getField(fieldName).get(null);
            if (val instanceof String && !((String) val).isEmpty()) {
                return (String) val;
            }
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static Ig3ClimateController.CarBus createClimateCarBus() {
        final String hevSvcName = resolveHkmcServiceName("HEV_SERVICE", "com.hkmc.micom.hev");
        final String bcmSvcName = resolveHkmcServiceName("BCM_SERVICE", "com.hkmc.micom.bcm");
        return new Ig3ClimateController.CarBus() {
            @Override
            public Boolean isBodyBusSupported() {
                try {
                    Object bcm = getBinderProxy(bcmSvcName);
                    if (bcm == null) return null;
                    Object v = bcm.getClass().getMethod("isSupportMMCAN").invoke(bcm);
                    return (v instanceof Boolean) ? (Boolean) v : null;
                } catch (Throwable ignored) {
                    return null;
                }
            }

            @Override
            public void sendBusWakeProbe() {
                Object bcm = getBinderProxy(bcmSvcName);
                if (bcm == null) return;
                Boolean mmcan = isBodyBusSupported();
                if (!Boolean.FALSE.equals(mmcan)) {
                    try {
                        bcm.getClass().getMethod("requestPreCranking", boolean.class)
                                .invoke(bcm, Boolean.TRUE);
                    } catch (Throwable ignored) {}
                }
                try {
                    bcm.getClass().getMethod("requestVehicleStatusReq", byte.class)
                            .invoke(bcm, Byte.valueOf((byte) 1));
                } catch (Throwable ignored) {}
            }

            @Override
            public boolean isIg3On() {
                try {
                    Object hev = getBinderProxy(hevSvcName);
                    if (hev == null) return false;
                    Object v = hev.getClass().getMethod("getLastIGN3Status").invoke(hev);
                    return (v instanceof Boolean) && ((Boolean) v).booleanValue();
                } catch (Throwable ignored) {
                    return false;
                }
            }

            @Override
            public void setIg3(boolean on, int relayMode) throws Exception {
                Object hs = getBinderProxy("tm_hscan_service");
                Object hev = getBinderProxy(hevSvcName);
                if (on) {
                    if (hs == null) throw new IllegalStateException("tm_hscan_service unavailable");
                    if (hev == null) throw new IllegalStateException(hevSvcName + " unavailable");
                    hs.getClass().getMethod("sendIG3RlyMode", byte.class)
                            .invoke(hs, Byte.valueOf((byte) relayMode));
                    hs.getClass().getMethod("requestTMUIG3DrvState", int.class)
                            .invoke(hs, Integer.valueOf(1));
                    hev.getClass().getMethod("reqEVIG3Change", boolean.class)
                            .invoke(hev, Boolean.TRUE);
                    return;
                }
                Exception first = null;
                if (hev != null) {
                    try {
                        hev.getClass().getMethod("reqEVIG3Change", boolean.class)
                                .invoke(hev, Boolean.FALSE);
                    } catch (Exception e) {
                        first = e;
                    }
                }
                sleepMs(1000L);
                if (hs != null) {
                    try {
                        hs.getClass().getMethod("sendIG3RlyMode", byte.class)
                                .invoke(hs, Byte.valueOf((byte) 0));
                    } catch (Exception e) {
                        if (first == null) first = e;
                    }
                    try {
                        hs.getClass().getMethod("requestTMUIG3DrvState", int.class)
                                .invoke(hs, Integer.valueOf(0));
                    } catch (Exception e) {
                        if (first == null) first = e;
                    }
                }
                if (first != null) throw first;
            }

            @Override
            public int getEvReady() {
                if (liveIgnOn) return 1;
                Object hs = getBinderProxy("tm_hscan_service");
                int rdy = hs != null ? invokeInt(hs, "getEvRdy", -1) : -1;
                if (rdy == 0 || rdy == 1) return rdy;
                return -1;
            }

            @Override
            public int getGearPosition() {
                Object hs = getBinderProxy("tm_hscan_service");
                return hs != null ? invokeInt(hs, "getGearPosition", -1) : -1;
            }

            @Override
            public int getBmsFault() {
                Object hs = getBinderProxy("tm_hscan_service");
                return hs != null ? invokeInt(hs, "getCfBmsFlt", -1) : -1;
            }

            @Override
            public float getHvSocPct() {
                Object hs = getBinderProxy("tm_hscan_service");
                if (hs != null) {
                    float pct = invokeFloat(hs, "remainBatteryPercentage", Float.NaN);
                    if (!Float.isNaN(pct) && pct >= 0f && pct <= 100f) {
                        return pct;
                    }
                }
                return liveHvSoc;
            }

            @Override
            public int getBlowerLevel() {
                Object hs = getBinderProxy("tm_hscan_service");
                return hs != null ? invokeInt(hs, "getAirConOnOffStatus", -1) : -1;
            }

            @Override
            public void sendClimateStart(int tempCode, boolean defrost) throws Exception {
                Object hs = getBinderProxy("tm_hscan_service");
                if (hs == null) throw new IllegalStateException("tm_hscan_service unavailable");
                hs.getClass().getMethod("requestImmediatelyAirCon", int.class, int.class, int.class, boolean.class)
                        .invoke(hs, Integer.valueOf(1), Integer.valueOf(0), Integer.valueOf(tempCode), Boolean.valueOf(defrost));
            }

            @Override
            public void sendClimateStop() throws Exception {
                Object hs = getBinderProxy("tm_hscan_service");
                if (hs == null) throw new IllegalStateException("tm_hscan_service unavailable");
                hs.getClass().getMethod("requestImmediatelyAirCon", int.class, int.class, int.class, boolean.class)
                        .invoke(hs, Integer.valueOf(1), Integer.valueOf(1), Integer.valueOf(0), Boolean.FALSE);
            }

            @Override
            public void sendClimateStopEnd() throws Exception {
                Object hs = getBinderProxy("tm_hscan_service");
                if (hs == null) throw new IllegalStateException("tm_hscan_service unavailable");
                hs.getClass().getMethod("requestImmediatelyAirCon", int.class, int.class, int.class, boolean.class)
                        .invoke(hs, Integer.valueOf(0), Integer.valueOf(1), Integer.valueOf(0), Boolean.FALSE);
            }

            @Override
            public boolean isSystemShuttingDown() {
                return livePwrSt == 7 || livePwrSt == 255;
            }

            @Override
            public void requestKeepAwakeMinutes(int minutes) {
                int mins = Math.max(1, Math.min(60, minutes));
                long nowEl = SystemClock.elapsedRealtime();
                long targetUntil = nowEl + (mins * 60_000L);
                if (targetUntil > manualStayAwakeUntilElapsedMs) {
                    manualStayAwakeUntilElapsedMs = targetUntil;
                    manualSleepRequested = false;
                    if (livePwrSt != 6 && livePwrSt != 7 && livePwrSt != 255) {
                        leaseExpiredThisPark = false;
                    }
                    lastLeaseWriteElapsedMs = 0L;
                }
            }

            @Override
            public void onClimateStateChanged(boolean running, int blowerLevel, String detail) {
                if (running) {
                    liveHvacOn = blowerLevel > 0 ? blowerLevel : 1;
                } else {
                    int b = getBlowerLevel();
                    liveHvacOn = b >= 0 ? b : 0;
                }
            }

            @Override
            public void setPersistentIg3Flag(boolean active) {
                try {
                    if (active) {
                        DATA_DIR.mkdirs();
                        FileOutputStream fos = new FileOutputStream(IG3_CLIMATE_FLAG_FILE);
                        try {
                            fos.write((Long.toString(System.currentTimeMillis()) + "\n").getBytes("UTF-8"));
                        } finally {
                            fos.close();
                        }
                    } else if (IG3_CLIMATE_FLAG_FILE.exists()) {
                        IG3_CLIMATE_FLAG_FILE.delete();
                    }
                } catch (Throwable ignored) {}
            }

            @Override
            public boolean hasPersistentIg3Flag() {
                return IG3_CLIMATE_FLAG_FILE.isFile();
            }

            @Override
            public void sleepMs(long ms) {
                if (ms <= 0L) return;
                try {
                    Thread.sleep(ms);
                } catch (InterruptedException ignored) {}
            }

            @Override
            public long nowMs() {
                return System.currentTimeMillis();
            }

            @Override
            public void log(String msg) {
                Log.i(TAG, "[hmgapi-homeassistant] ig3-climate: " + msg);
            }
        };
    }

    private static String actuateWheelHeatPrivileged(boolean on) {
        String tmu = invokeVoidBooleanBinder("com.hkmc.micom.tmu", "requestHTRStrOnOff", on);
        int st = invokeExactIntBinder("com.hkmc.micom.tmu", "getHeatStrWheelStatus", -1);
        if (st == 0 || st == 1) liveWheelHeat = st;
        boolean ok = "OK".equals(tmu);
        return (ok ? "OK " : "ERR ") + "tmuHTRStr=" + tmu + "(on=" + on + ",status=" + st + ")";
    }

    private static String scheduleMicomWakePrivileged(boolean enable, int hour, int minute) {
        try {
            Object sys = getBinderProxy("com.hkmc.micom.system");
            if (sys == null) return "ERR no com.hkmc.micom.system";
            Method m = sys.getClass().getMethod("setDownloadReservationWithMinute", boolean.class, int.class, int.class);
            if (!enable) {
                m.invoke(sys, Boolean.FALSE, Integer.valueOf(0), Integer.valueOf(0));
                return "OK wake schedule cleared";
            }
            int h = hour;
            int min = minute;
            if (h < 0 || h > 23 || min < 0 || min > 59) {
                Calendar cal = Calendar.getInstance();
                cal.add(Calendar.MINUTE, 15);
                h = cal.get(Calendar.HOUR_OF_DAY);
                min = cal.get(Calendar.MINUTE);
            }
            m.invoke(sys, Boolean.TRUE, Integer.valueOf(h), Integer.valueOf(min));
            return String.format(Locale.US, "OK Micom wake armed for %02d:%02d (%s)",
                    Integer.valueOf(h), Integer.valueOf(min), TimeZone.getDefault().getID());
        } catch (Throwable t) {
            return "ERR schedule_wake: " + t.getMessage();
        }
    }

    private static JSONObject inspectHscanServiceJson() throws Exception {
        JSONObject out = new JSONObject();
        out.put("ext_dex_path", BinderClassResolver.buildDexPath(BinderClassResolver.DEFAULT_EXT_FRAMEWORK_JARS));
        out.put("ext_loader_ready", BinderClassResolver.getExtFrameworkClassLoader() != null);
        Object hs = getBinderProxy("tm_hscan_service");
        if (hs == null) {
            out.put("ok", false);
            out.put("err", "tm_hscan_service unavailable");
            return out;
        }
        out.put("ok", true);
        out.put("interface", hs.getClass().getName());
        Method[] methods = hs.getClass().getMethods();
        Arrays.sort(methods, new Comparator<Method>() {
            @Override
            public int compare(Method a, Method b) {
                return a.getName().compareTo(b.getName());
            }
        });
        JSONArray sigs = new JSONArray();
        for (int i = 0; i < methods.length; i++) {
            Method m = methods[i];
            String n = m.getName().toLowerCase(Locale.US);
            if (n.contains("aircon") || n.contains("charge") || n.contains("reserv")
                    || n.contains("temp") || n.contains("soc") || n.contains("dist")
                    || n.contains("dte") || n.contains("range") || n.contains("able")) {
                StringBuilder sb = new StringBuilder();
                sb.append(m.getReturnType().getSimpleName()).append(' ').append(m.getName()).append('(');
                Class<?>[] pts = m.getParameterTypes();
                for (int p = 0; p < pts.length; p++) {
                    if (p > 0) sb.append(", ");
                    sb.append(pts[p].getSimpleName());
                }
                sb.append(')');
                sigs.put(sb.toString());
            }
        }
        out.put("methods", sigs);
        JSONObject vals = new JSONObject();
        vals.put("getXEV_Bms_GDS_SOH", invokeInt(hs, "getXEV_Bms_GDS_SOH", -99));
        vals.put("getBatSoc_12v", invokeInt(hs, "getBatSoc", -99));
        vals.put("getChargingStatus", invokeInt(hs, "getChargingStatus", -99));
        vals.put("getConnectStatus", invokeInt(hs, "getConnectStatus", -99));
        vals.put("getCF_OBC_PD_Stat", invokeInt(hs, "getCF_OBC_PD_Stat", -99));
        vals.put("realTimeAbleDriveDistance_km", invokeInt(hs, "realTimeAbleDriveDistance", -99));
        vals.put("getEcoEVDistEmptyAvnKm", invokeInt(hs, "getEcoEVDistEmptyAvnKm", -99));
        float acOffDte = invokeFloat(hs, "ableDistanceCaseAirConOff", -99f);
        vals.put("ableDistanceCaseAirConOff", Float.isNaN(acOffDte) ? -99 : Math.round(acOffDte * 10.0) / 10.0);
        float remPct = invokeFloat(hs, "remainBatteryPercentage", -99f);
        vals.put("remainBatteryPercentage", Float.isNaN(remPct) ? -99 : Math.round(remPct * 10.0) / 10.0);
        float pwrSum = invokeFloat(hs, "getXEV_BatPwrSum_Kwh", -99f);
        vals.put("getXEV_BatPwrSum_Kwh", Float.isNaN(pwrSum) ? -99 : Math.round(pwrSum * 100.0) / 100.0);
        float odoKm = invokeFloatByte(hs, "getOdometer", (byte) 0, -99f);
        vals.put("getOdometer_km", Float.isNaN(odoKm) ? -99 : Math.round(odoKm * 10.0) / 10.0);
        vals.put("getAirConOnOffStatus", invokeInt(hs, "getAirConOnOffStatus", -99));
        vals.put("getSettingAirConTemperature", invokeInt(hs, "getSettingAirConTemperature", -99));
        vals.put("getStandardModeCharge", invokeInt(hs, "getStandardModeCharge", -99));
        vals.put("getFastModeCharge", invokeInt(hs, "getFastModeCharge", -99));
        vals.put("remainChargeTime", invokeLong(hs, "remainChargeTime", -99L));
        vals.put("remainChargeTime240V", invokeLong(hs, "remainChargeTime240V", -99L));
        vals.put("remainChargeTime120V", invokeLong(hs, "remainChargeTime120V", -99L));
        vals.put("quickRemainChargeTime", invokeLong(hs, "quickRemainChargeTime", -99L));
        vals.put("getChargeMode", invokeInt(hs, "getChargeMode", -99));
        try {
            Object vcu8 = hs.getClass().getMethod("getAirconVCU8Info", int.class).invoke(hs, Integer.valueOf(0));
            if (vcu8 != null) {
                JSONObject vcuJson = new JSONObject();
                java.lang.reflect.Field[] fields = vcu8.getClass().getDeclaredFields();
                for (int i = 0; i < fields.length; i++) {
                    java.lang.reflect.Field f = fields[i];
                    f.setAccessible(true);
                    Object fv = f.get(vcu8);
                    vcuJson.put(f.getName(), fv != null ? fv : JSONObject.NULL);
                }
                vals.put("getAirconVCU8Info_0", vcuJson);
            }
        } catch (Throwable ignored) {}
        out.put("readings", vals);

        JSONObject hevVals = new JSONObject();
        hevVals.put("DISPLAY_SOC_raw_half_pct", readHevStatus("DISPLAY_SOC", 0x19));
        hevVals.put("ENERGYMAP_1000MS_raw_2wh", readHevStatus("ENERGYMAP_1000MS", 0x31));
        hevVals.put("BMS_EVENERGYCAPA_raw_2wh", readHevStatus("BMS_EVENERGYCAPA", 0x35));
        hevVals.put("TARGET_SOC_SLOW_raw", readHevStatus("TARGET_SOC_SLOW", 0x22));
        hevVals.put("TARGET_SOC_QUICK_raw", readHevStatus("TARGET_SOC_QUICK", 0x23));
        hevVals.put("CHARGE_STATE_0x07", readHevStatus("CHARGE_STATE", 0x07));
        hevVals.put("CHG_STS_0x1d", readHevStatus("CHG_STS", 0x1d));
        hevVals.put("FAST_CHARGING_0x28", readHevStatus("FAST_CHARGING", 0x28));
        hevVals.put("QUICK_REMAIN_MIN_0x0f", readHevStatus(null, 0x0f));
        hevVals.put("EVSE_REMAIN_MIN_0x13", readHevStatus(null, 0x13));
        hevVals.put("INTEGRATED_REMAIN_MIN_0x15", readHevStatus(null, 0x15));
        hevVals.put("ODOMETER_raw_0_1km", readHevStatus("ODOMETER", 0x1f));
        out.put("hev_readings", hevVals);

        JSONObject hevExtra = new JSONObject();
        try {
            Class<?> flagCls = BinderClassResolver.resolveFrameworkClass("com.hkmc.hev.HEVManager$HEVFlag");
            Object hev = getBinderProxy("com.hkmc.micom.hev");
            if (hev != null) {
                java.lang.reflect.Field[] ff = flagCls.getFields();
                for (int i = 0; i < ff.length; i++) {
                    String fn = ff[i].getName();
                    String up = fn.toUpperCase(Locale.US);
                    if (up.contains("DTE") || up.contains("DIST") || up.contains("RANGE")
                            || up.contains("TEMP") || up.contains("CABIN") || up.contains("AIRCON")
                            || up.contains("CLIM")) {
                        Object rawFlag = ff[i].get(null);
                        if (rawFlag instanceof Integer) {
                            int fv = ((Integer) rawFlag).intValue();
                            Object val = hev.getClass().getMethod("getHEVStatus", int.class)
                                    .invoke(hev, Integer.valueOf(fv));
                            hevExtra.put(fn + "_0x" + Integer.toHexString(fv), val != null ? val : JSONObject.NULL);
                        }
                    }
                }
            }
        } catch (Throwable ignored) {}
        out.put("hev_extra_flags", hevExtra);
        return out;
    }

    // ===================== CLIENT IPC HELPERS =====================

    public static JSONObject callLoopback(JSONObject req, int timeoutMs) {
        Socket s = null;
        try {
            s = new Socket("127.0.0.1", LOOPBACK_PORT);
            s.setSoTimeout(Math.max(1000, timeoutMs));
            OutputStreamWriter out = new OutputStreamWriter(s.getOutputStream(), "UTF-8");
            out.write(req.toString() + "\n");
            out.flush();
            BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), "UTF-8"), 32768);
            String line = in.readLine();
            return line == null ? null : new JSONObject(line);
        } catch (Throwable ignored) {
            return null;
        } finally {
            if (s != null) {
                try { s.close(); } catch (Throwable ignored) {}
            }
        }
    }

    // ===================== BINDER & SYSFS HELPERS =====================

    private static synchronized Object getBinderProxy(String serviceName) {
        IBinder prevBinder = cachedRawBinders.get(serviceName);
        Object cached = cachedProxies.get(serviceName);
        if (cached != null && prevBinder != null && prevBinder.isBinderAlive()) {
            return cached;
        }
        try {
            Class<?> sm = Class.forName("android.os.ServiceManager");
            IBinder binder = (IBinder) sm.getMethod("getService", String.class).invoke(null, serviceName);
            if (binder == null) return null;
            String desc = binder.getInterfaceDescriptor();
            if (desc == null || desc.isEmpty()) return null;
            Class<?> stub = BinderClassResolver.resolveFrameworkClass(desc + "$Stub");
            Object proxy = stub.getMethod("asInterface", IBinder.class).invoke(null, binder);
            if (proxy != null) {
                cachedRawBinders.put(serviceName, binder);
                cachedProxies.put(serviceName, proxy);
                loggedBinderFailures.remove(serviceName);
            }
            return proxy;
        } catch (Throwable t) {
            if (!loggedBinderFailures.containsKey(serviceName)) {
                loggedBinderFailures.put(serviceName, Boolean.TRUE);
                Log.w(TAG, "[hmgapi-homeassistant] getBinderProxy(" + serviceName + ") failed: " + t);
            }
            return null;
        }
    }

    private static int readHevStatus(String flagName, int fallback260507) {
        try {
            Object hev = getBinderProxy("com.hkmc.micom.hev");
            if (hev == null) return -1;
            int flag = BinderClassResolver.resolveHevFlag(flagName, fallback260507);
            if (flag < 0) return -1;
            Object v = hev.getClass().getMethod("getHEVStatus", int.class).invoke(hev, Integer.valueOf(flag));
            if (v instanceof Number) return ((Number) v).intValue();
        } catch (Throwable ignored) {}
        return -1;
    }

    private static int invokeExactIntBinder(String svc, String method, int fallback) {
        Object p = getBinderProxy(svc);
        return p == null ? fallback : invokeInt(p, method, fallback);
    }

    private static boolean invokeExactBooleanBinder(String svc, String method, boolean fallback) {
        try {
            Object p = getBinderProxy(svc);
            if (p == null) return fallback;
            Object v = p.getClass().getMethod(method).invoke(p);
            if (v instanceof Boolean) return ((Boolean) v).booleanValue();
            if (v instanceof Number) return ((Number) v).intValue() != 0;
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static String invokeStringBinder(String svc, String method) {
        try {
            Object p = getBinderProxy(svc);
            if (p == null) return "";
            Object v = p.getClass().getMethod(method).invoke(p);
            return v == null ? "" : v.toString();
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static String invokeVoidIntBinder(String svc, String method, int arg) {
        try {
            Object p = getBinderProxy(svc);
            if (p == null) return "no-svc";
            p.getClass().getMethod(method, int.class).invoke(p, Integer.valueOf(arg));
            return "OK";
        } catch (Throwable t) {
            return "ERR";
        }
    }

    private static String invokeVoidBooleanBinder(String svc, String method, boolean arg) {
        try {
            Object p = getBinderProxy(svc);
            if (p == null) return "no-svc";
            p.getClass().getMethod(method, boolean.class).invoke(p, Boolean.valueOf(arg));
            return "OK";
        } catch (Throwable t) {
            return "ERR";
        }
    }

    private static int invokeInt(Object p, String method, int fallback) {
        try {
            Object v = p.getClass().getMethod(method).invoke(p);
            if (v instanceof Number) return ((Number) v).intValue();
            if (v instanceof Boolean) return ((Boolean) v).booleanValue() ? 1 : 0;
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static long invokeLong(Object p, String method, long fallback) {
        try {
            Object v = p.getClass().getMethod(method).invoke(p);
            if (v instanceof Number) return ((Number) v).longValue();
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static float invokeFloat(Object p, String method, float fallback) {
        try {
            Object v = p.getClass().getMethod(method).invoke(p);
            if (v instanceof Number) return ((Number) v).floatValue();
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static float invokeFloatByte(Object p, String method, byte arg, float fallback) {
        try {
            Object v = p.getClass().getMethod(method, byte.class).invoke(p, Byte.valueOf(arg));
            if (v instanceof Number) return ((Number) v).floatValue();
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static double invokeDouble(Object p, String method, double fallback) {
        try {
            Object v = p.getClass().getMethod(method).invoke(p);
            if (v instanceof Number) return ((Number) v).doubleValue();
        } catch (Throwable ignored) {}
        return fallback;
    }

    private static synchronized void blankSysfsBacklight() {
        if (lcdBlanked) return;
        File root = new File("/sys/class/backlight");
        File[] dirs = root.listFiles();
        if (dirs == null) return;
        for (int i = 0; i < dirs.length; i++) {
            File b = new File(dirs[i], "brightness");
            if (!b.isFile()) continue;
            try {
                int cur = Integer.parseInt(readFirstLine(b));
                if (cur > 0) {
                    savedBacklights.put(b, Integer.valueOf(cur));
                    writeAscii(b, "0");
                }
            } catch (Throwable ignored) {}
        }
        lcdBlanked = true;
    }

    private static synchronized void restoreSysfsBacklight() {
        if (!lcdBlanked && savedBacklights.isEmpty()) return;
        for (Map.Entry<File, Integer> e : savedBacklights.entrySet()) {
            try {
                writeAscii(e.getKey(), String.valueOf(e.getValue()));
            } catch (Throwable ignored) {}
        }
        savedBacklights.clear();
        lcdBlanked = false;
    }

    private static void writeAscii(File f, String s) {
        FileOutputStream fos = null;
        try {
            fos = new FileOutputStream(f);
            fos.write(s.getBytes("US-ASCII"));
        } catch (Throwable ignored) {
        } finally {
            if (fos != null) {
                try { fos.close(); } catch (Throwable ignored) {}
            }
        }
    }

    private static String readInstalledModVersion() {
        try {
            if (!STATE_JSON_FILE.isFile()) return "";
            JSONObject st = new JSONObject(HaConfig.readUtf8(STATE_JSON_FILE));
            JSONObject mods = st.optJSONObject("mods");
            if (mods == null) return "";
            JSONObject m = mods.optJSONObject("hmgapi-homeassistant");
            if (m == null) return "";
            return m.optString("version", "").trim();
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static JSONObject readOurModSettings() {
        try {
            if (!STATE_JSON_FILE.isFile()) return new JSONObject();
            JSONObject st = new JSONObject(HaConfig.readUtf8(STATE_JSON_FILE));
            JSONObject mods = st.optJSONObject("mods");
            if (mods == null) return new JSONObject();
            JSONObject m = mods.optJSONObject("hmgapi-homeassistant");
            if (m == null) return new JSONObject();
            JSONObject s = m.optJSONObject("settings");
            return s != null ? s : new JSONObject();
        } catch (Throwable ignored) {
            return new JSONObject();
        }
    }

    private static String readModsSignature() {
        try {
            if (!STATE_JSON_FILE.isFile()) return "";
            JSONObject st = new JSONObject(HaConfig.readUtf8(STATE_JSON_FILE));
            JSONObject mods = st.optJSONObject("mods");
            if (mods == null) return "";
            List<String> list = new ArrayList<String>();
            JSONArray names = mods.names();
            if (names != null) {
                for (int i = 0; i < names.length(); i++) {
                    String k = names.optString(i, "");
                    JSONObject m = mods.optJSONObject(k);
                    if (m != null && m.optBoolean("enabled", true)) {
                        list.add(k + "@" + m.optString("version", "?"));
                    }
                }
            }
            Collections.sort(list);
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < list.size(); i++) {
                if (i > 0) sb.append(',');
                sb.append(list.get(i));
            }
            return sb.toString();
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static String readModelPrefix() {
        String prod = readSystemProp("ro.build.product");
        if (prod.isEmpty()) return "gen5w";
        int dot = prod.indexOf('.');
        return (dot > 0 ? prod.substring(0, dot) : prod).toLowerCase(Locale.US);
    }

    private static String readSystemProp(String key) {
        return HomeWifiRoute.readSystemProp(key);
    }

    private static String readFirstLine(File f) {
        try {
            String s = HaConfig.readUtf8(f);
            int nl = s.indexOf('\n');
            return (nl >= 0 ? s.substring(0, nl) : s).trim();
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static File safeSpoolFile(String name) {
        if (name == null || name.isEmpty() || name.contains("/") || name.contains("..")) return null;
        return new File(new File(TELEMETRY_DIR, "spool"), name);
    }

    private static byte[] readBytes(File f) throws Exception {
        java.io.FileInputStream fis = new java.io.FileInputStream(f);
        try {
            java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream((int) f.length());
            byte[] buf = new byte[8192];
            int n;
            while ((n = fis.read(buf)) >= 0) out.write(buf, 0, n);
            return out.toByteArray();
        } finally {
            fis.close();
        }
    }

    private static void setDirOwnerOnly(File d) {
        try {
            d.setReadable(false, false);
            d.setWritable(false, false);
            d.setExecutable(false, false);
            d.setReadable(true, true);
            d.setWritable(true, true);
            d.setExecutable(true, true);
        } catch (Throwable ignored) {}
    }

    private static void wakeAppServiceQuietly() {
        try {
            Intent svc = new Intent();
            svc.setComponent(new ComponentName("dev.lemoyne.homeassistant", "dev.lemoyne.homeassistant.HaService"));
            Class<?> amn = Class.forName("android.app.ActivityManagerNative");
            Object am = amn.getMethod("getDefault").invoke(null);
            if (am != null) {
                Method[] methods = am.getClass().getMethods();
                for (int i = 0; i < methods.length; i++) {
                    Method m = methods[i];
                    if (!"startService".equals(m.getName())) continue;
                    Class<?>[] p = m.getParameterTypes();
                    if (p.length == 4) {
                        m.invoke(am, null, svc, null, Integer.valueOf(0));
                        return;
                    } else if (p.length == 5) {
                        m.invoke(am, null, svc, null, "android", Integer.valueOf(0));
                        return;
                    } else if (p.length == 3) {
                        m.invoke(am, null, svc, null);
                        return;
                    }
                }
            }
        } catch (Throwable ignored) {}

        try {
            final Process proc = Runtime.getRuntime().exec(new String[]{
                "/system/bin/am", "startservice", "--user", "0",
                "-n", "dev.lemoyne.homeassistant/.HaService"
            });
            try { proc.getOutputStream().close(); } catch (Throwable ignored) {}
            try { proc.getInputStream().close(); } catch (Throwable ignored) {}
            try { proc.getErrorStream().close(); } catch (Throwable ignored) {}
            Thread reaper = new Thread("HmgHaAmReaper") {
                @Override
                public void run() {
                    try { proc.waitFor(); } catch (Throwable ignored) {}
                }
            };
            reaper.setDaemon(true);
            reaper.start();
        } catch (Throwable ignored) {}
    }

    static boolean isValidLatLon(double lat, double lon) {
        return !Double.isNaN(lat) && !Double.isNaN(lon)
                && lat >= -90.0 && lat <= 90.0 && lon >= -180.0 && lon <= 180.0
                && (Math.abs(lat) > 0.001 || Math.abs(lon) > 0.001);
    }
}
