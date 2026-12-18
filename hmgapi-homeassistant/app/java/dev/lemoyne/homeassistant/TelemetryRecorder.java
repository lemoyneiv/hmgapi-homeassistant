package dev.lemoyne.homeassistant;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Comparator;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.TimeZone;
import java.util.regex.Pattern;
import java.util.zip.GZIPInputStream;

/**
 * Unified System, Troubleshooting &amp; Driving Telemetry Recorder.
 *
 * <p>Pure-Java, host-unit-testable black-box recorder run inside {@link OpenLinkDaemon}:</p>
 * <ul>
 *   <li>Continuous lifecycle segments: {@code drive} ({@code IG ON -> IG OFF}, {@code 30m} chunk
 *       splits) and {@code park} ({@code IG OFF -> IG ON} or Cold-Boot/STR cut, {@code 2h} chunk
 *       splits), eliminating the post-start blind spot during Wireless Projection / SoftAP / BT
 *       reconnect.</li>
 *   <li>Four structured streams per {@code .tar.gz} bundle:
 *       {@code summary.json} + {@code summary.md}, edge-triggered {@code events.ndjson},
 *       {@code driving.ndjson} ({@code 1 Hz} standard / {@code 4 Hz} high-res dynamics +
 *       {@code 0.2 Hz} EV energy/thermal/cabin), allowlisted {@code system-logcat.txt}, and
 *       scrubbed {@code crashes/} DropBox entries.</li>
 *   <li>RAM-buffered writes ({@code 32 KB} / {@code 30 s} flush while driving) to prevent eMMC
 *       wear, and a bounded {@code <= 32 MB} / {@code 40}-archive FIFO spool flushed exclusively
 *       over Wi-Fi ({@code 0} LTE bytes).</li>
 * </ul>
 */
public final class TelemetryRecorder {

    public static final String KIND_DRIVE = "drive";
    public static final String KIND_PARK = "park";
    public static final String KIND_CATALOG = "catalog";

    public static final long DRIVE_CHUNK_MAX_MS = 30L * 60L * 1000L;
    public static final long PARK_CHUNK_MAX_MS = 2L * 3600L * 1000L;
    public static final long EV_SLOW_SAMPLE_MS = 5_000L;
    public static final long PARK_CHARGING_SAMPLE_MS = 30_000L;
    public static final long RAM_FLUSH_INTERVAL_MS = 30_000L;
    public static final int RAM_FLUSH_BYTES = 32 * 1024;
    public static final int MAX_LOGCAT_BYTES = 384 * 1024;
    public static final int MAX_EVENTS_BYTES = 384 * 1024;
    public static final int MAX_DRIVING_BYTES = 1024 * 1024;

    public static final int MAX_SPOOL_FILES = 40;
    public static final long MAX_SPOOL_TOTAL_BYTES = 32L * 1024L * 1024L;
    public static final long MIN_FREE_DISK_BYTES = 200L * 1024L * 1024L;

    public static final int MAX_DROPBOX_ENTRIES = 5;
    public static final int MAX_DROPBOX_LINES = 180;
    public static final int MAX_ANR_SYSTEM_SERVER_LINES = 180;

    private static final Pattern DROPBOX_NAME_PATTERN = Pattern.compile(
            "^((system_server|system_app|data_app)_(crash|anr|wtf|native_crash)|system_server_watchdog|SYSTEM_TOMBSTONE)@(\\d+)\\.txt(\\.gz)?$");

    private static final Pattern RAW_HEX_MEMORY_LINE = Pattern.compile(
            "^\\s*[0-9a-fA-F]{8}:\\s+[0-9a-fA-F]{8}\\s+[0-9a-fA-F]{8}.*$");

    /** Allowlisted logcat tags &amp; prefixes for troubleshooting projection, audio, Wi-Fi, BT &amp; power. */
    public static final String[] LOGCAT_EXACT_TAGS = {
        "HmgHa", "HMG-API", "OpenLink", "HmgComfort", "AndroidRuntime", "DEBUG", "libc",
        "EvModelSender", "EvCar", "EvPrecond", "EvDriveLog", "EvLiveData",
        "PhoneProjection", "PPService", "GalReceiver", "GalReceiverService", "GalConnectionManager",
        "WirelessExplorer", "BluetoothManagerService", "BluetoothAdapter",
        "WifiStateMachine", "WifiApConfigStore", "SoftapController", "hostapd", "dhcpcd", "wpa_supplicant",
        "ModeManager", "ModeManagerService", "MicomAudioService", "MicomAudioManager", "MediaFocusControl",
        "AudioFlinger", "AudioPolicyManagerBase", "LeafiaAAC", "MicomPowerService", "BCMService", "TMUService"
    };

    public static final String[] LOGCAT_TAG_PREFIXES = {
        "CarPlay", "TccCarPlay", "DiPO", "Dipo", "iAP2", "Iap2", "AAProjection", "Gpm", "Gal",
        "BTCM", "AudioService", "AudioManager", "Micom", "QuickBoot"
    };

    private static final Pattern ACTIVITY_MANAGER_KEEP = Pattern.compile(
            "(?i)(has died|crash|anr in|not responding|force finishing|killing|start proc|low memory|died)");

    /** Snapshot of system, radio, audio, projection, and power state for edge-triggered diffing. */
    public static final class StateSample {
        public int pwrSt = -1;
        public int admSt = -1;
        public int ign = -1;
        public int avOff = -1;
        public int dispOff = -1;
        public int modeScr = -1;
        public int curMode = -1;
        public int audMode = -1;
        public int userMute = -1;
        public String fgPkg = "";
        public String fgAct = "";
        public int rearView = -1;
        public int blockMedia = -1;
        public int apSt = -1;
        public int apMode = -1;
        public int btState = -1;
        public String ppAaDev = "";
        public String ppCpDev = "";
        public int gpmStatus = -1;
        public int gpmMode = -1;
        public int gpmBt = -1;
        public int gpmNavi = -1;
        public int gpmCall = -1;
        public int gpmVr = -1;
        public int dipoStat = -1;
        public String wlan = "";
        public String homeWifi = "";
        public boolean rule905 = false;
        public int adbPort = 0;
        public String lteNet = "";
        public int doorsClosed = -1;
        public int doorsLocked = -1;
        public boolean pluggedIn = false;
        public boolean rawPluggedIn = false;
        public boolean charging = false;
        public boolean pkHeld = false;

        public Map<String, Object> toMap() {
            Map<String, Object> m = new LinkedHashMap<String, Object>();
            m.put("pwrSt", Integer.valueOf(pwrSt));
            m.put("admSt", Integer.valueOf(admSt));
            m.put("ign", Integer.valueOf(ign));
            m.put("avOff", Integer.valueOf(avOff));
            m.put("dispOff", Integer.valueOf(dispOff));
            m.put("modeScr", Integer.valueOf(modeScr));
            m.put("curMode", Integer.valueOf(curMode));
            m.put("audMode", Integer.valueOf(audMode));
            m.put("userMute", Integer.valueOf(userMute));
            m.put("fgPkg", safeStr(fgPkg));
            m.put("fgAct", safeStr(fgAct));
            m.put("rearView", Integer.valueOf(rearView));
            m.put("blockMedia", Integer.valueOf(blockMedia));
            m.put("apSt", Integer.valueOf(apSt));
            m.put("apMode", Integer.valueOf(apMode));
            m.put("btState", Integer.valueOf(btState));
            m.put("ppAaDev", safeStr(ppAaDev));
            m.put("ppCpDev", safeStr(ppCpDev));
            m.put("gpmStatus", Integer.valueOf(gpmStatus));
            m.put("gpmMode", Integer.valueOf(gpmMode));
            m.put("gpmBt", Integer.valueOf(gpmBt));
            m.put("gpmNavi", Integer.valueOf(gpmNavi));
            m.put("gpmCall", Integer.valueOf(gpmCall));
            m.put("gpmVr", Integer.valueOf(gpmVr));
            m.put("dipoStat", Integer.valueOf(dipoStat));
            m.put("wlan", safeStr(wlan));
            m.put("homeWifi", safeStr(homeWifi));
            m.put("rule905", Boolean.valueOf(rule905));
            m.put("adbPort", Integer.valueOf(adbPort));
            m.put("lteNet", safeStr(lteNet));
            m.put("doorsClosed", Integer.valueOf(doorsClosed));
            m.put("doorsLocked", Integer.valueOf(doorsLocked));
            m.put("pluggedIn", Boolean.valueOf(pluggedIn));
            m.put("rawPluggedIn", Boolean.valueOf(rawPluggedIn));
            m.put("charging", Boolean.valueOf(charging));
            m.put("pkHeld", Boolean.valueOf(pkHeld));
            return m;
        }
    }

    /** Fast vehicle dynamics sample ({@code 1 Hz} standard / {@code 4 Hz} high-res). */
    public static final class DynamicsSample {
        public float speedKmh = Float.NaN;
        public float longAccel = Float.NaN;
        public float accelPedal = Float.NaN;
        public float brakePressure = Float.NaN;
        public int stopLampMask = -1; // bit0=left, bit1=right
        public float steerAngleDeg = Float.NaN;
        public int steerSpeed = -1;
        public int gearPos = -1;
        public int moving = -1;
        public int parkingBrake = -1;
        public int driveMode = -1;
    }

    /** Slow EV battery, energy split, thermal, 12V, tire, and cabin sample ({@code 0.2 Hz}). */
    public static final class EvCabinSample {
        public float hvSoc = Float.NaN;
        public int hvSoh = -1;
        public float hvTempMinC = Float.NaN;
        public int condActive = -1;
        public float batKwhSum = Float.NaN;
        public float drivetrainKw = Float.NaN;
        public int heaterW = -1;
        public int airconW = -1;
        public int auxElecW = -1;
        public double obcAcKw = Double.NaN;
        public double evseKw = Double.NaN;
        public int dteKm = -1;
        public float dteNoAcKm = Float.NaN;
        public long remainChgMin = -1L;
        public int soc12v = -1;
        public int b12State = -1;
        public int b12Invalid = -1;
        public int b12Error = -1;
        public int saver12v = -1;
        public int tireMask = -1;
        public int mil = -1;
        public int bmsMil = -1;
        public float outTempC = Float.NaN;
        public float outTempF = Float.NaN;
        public int cabinSetTemp = -1;
        public int hvacOn = -1;
        public int driverOnly = -1;
        public int seatHeatDrv = -1;
        public int seatHeatPass = -1;
        public int seatVentDrv = -1;
        public int seatVentPass = -1;
        public int wheelHeat = -1;
        public int defogger = -1;
        public int headlamp = -1;
        public int occMask = -1;
        public int beltMask = -1;
        public float odometerKm = Float.NaN;
        public boolean gpsFix = false;
        public double headingDeg = Double.NaN;
        public double gpsLat = Double.NaN;
        public double gpsLon = Double.NaN;
    }

    private final File baseDir;
    private final File liveDir;
    private final File spoolDir;
    private final File catalogStampFile;

    private String mode = "standard"; // off, park_only, standard, high_res
    private boolean includeGps = true;
    private String carNamespace = "car";
    private String buildId = "";
    private String daemonVersion = "";
    private String modsSignature = "";
    private String mdnHint = "";

    // Active segment state
    private String activeKind = "";
    private String activeSegmentId = "";
    private String activeBootTag = "boot0000";
    private long segStartWallMs = 0L;
    private long segStartElapsedMs = 0L;
    private long lastFlushElapsedMs = 0L;
    private long lastDynSampleMs = 0L;
    private long lastEvSampleMs = 0L;
    private int chunkIndex = 0;

    private Map<String, Object> prevStateMap = null;
    private final StringBuilder eventsRam = new StringBuilder(8192);
    private final StringBuilder drivingRam = new StringBuilder(16384);
    private final StringBuilder logcatRam = new StringBuilder(8192);
    private static final int MAX_LOGCAT_ROTATIONS = 8;

    private int eventsDiskBytes = 0;
    private int drivingDiskBytes = 0;
    private int logcatDiskBytes = 0;
    private int logcatRotations = 0;
    private int eventCount = 0;
    private int dynCount = 0;
    private int evCount = 0;

    // Projection & BT Scorecard metrics
    private int preStandbyMode = -1;
    private long igOnAtElapsedMs = -1L;
    private long softApUpAtElapsedMs = -1L;
    private long btOnAtElapsedMs = -1L;
    private long projUpAtElapsedMs = -1L;
    private long muteHoldDurationMs = -1L;
    private boolean fallbackConnectUsed = false;
    private int projDisconnectCount = 0;
    private int btThrashCount = 0;
    private int prevBtStateForThrash = -1;
    private boolean parkBtTurnedOffOnce = false;
    private boolean wasProjConnected = false;
    private int finalCurMode = -1;

    // Driving & Energy Digest metrics
    private float odoStartKm = Float.NaN;
    private float odoLatestKm = Float.NaN;
    private double integratedDistKm = 0.0;
    private long prevSpeedSampleElapsedMs = -1L;
    private float maxSpeedKmh = 0f;
    private float minLongAccel = 0f;
    private float maxBrakePressure = 0f;
    private int stopLampActivations = 0;
    private boolean prevStopLampOn = false;
    /** Settle window for cold/QuickBoot IG_ON BMS CAN frames before latching hvSocStart. */
    public static final long BMS_WAKE_SETTLE_MS = 6_000L;
    /** Maximum physically plausible upward HV SoC step (%) within BMS_WAKE_SETTLE_MS. */
    public static final float BMS_WAKE_MAX_RISE_PCT = 2.0f;
    /** Maximum physically plausible downward HV SoC step (%) within BMS_WAKE_SETTLE_MS. */
    public static final float BMS_WAKE_MAX_DROP_PCT = 10.0f;

    private float hvSocStart = Float.NaN;
    private boolean hvSocStartSettled = false;
    private float hvSocEnd = Float.NaN;
    private int hvSohLatest = -1;
    private float hvTempMinStart = Float.NaN;
    private float hvTempMinEnd = Float.NaN;
    private float kwhSumStart = Float.NaN;
    private float kwhSumEnd = Float.NaN;
    private double sumDrivetrainKw = 0.0;
    private double sumHeaterKw = 0.0;
    private double sumAirconKw = 0.0;
    private double sumAuxKw = 0.0;
    private int powerSplitSamples = 0;
    private int soc12vMin = -1;
    private int soc12vMax = -1;

    public TelemetryRecorder(File baseDir) {
        this.baseDir = baseDir;
        this.liveDir = new File(baseDir, "telemetry-live");
        this.spoolDir = new File(baseDir, "spool");
        this.catalogStampFile = new File(baseDir, "catalog-stamp.txt");
    }

    public File spoolDir() { return spoolDir; }
    public File liveDir() { return liveDir; }

    public synchronized void configure(
            String telemetryMode,
            boolean includeGps,
            String carNamespace,
            String buildId,
            String daemonVersion,
            String modsSignature,
            String mdnHint) {
        this.mode = normalizeMode(telemetryMode);
        this.includeGps = includeGps;
        if (carNamespace != null && !carNamespace.trim().isEmpty()) {
            this.carNamespace = sanitizeToken(carNamespace.trim());
        }
        if (buildId != null) this.buildId = buildId.trim();
        if (daemonVersion != null) this.daemonVersion = daemonVersion.trim();
        if (modsSignature != null) this.modsSignature = modsSignature.trim();
        if (mdnHint != null) this.mdnHint = mdnHint.trim();
        if ("off".equals(this.mode) && !activeKind.isEmpty()) {
            closeSegmentInternal(System.currentTimeMillis(), segStartElapsedMs, "DISABLED_BY_POLICY", null, null);
        }
    }

    public static String normalizeMode(String raw) {
        if (raw == null || raw.trim().isEmpty()) return "standard";
        String m = raw.trim().toLowerCase(Locale.US);
        if ("off".equals(m) || "park_only".equals(m) || "standard".equals(m) || "high_res".equals(m)) {
            return m;
        }
        return "standard";
    }

    public synchronized String getMode() { return mode; }

    public synchronized void setModsSignature(String modsSignature) {
        if (modsSignature != null) {
            this.modsSignature = modsSignature.trim();
        }
    }

    public synchronized int countSpooledArchives() {
        File[] files = spoolDir.listFiles();
        if (files == null) return 0;
        int n = 0;
        for (int i = 0; i < files.length; i++) {
            if (files[i].isFile() && files[i].getName().endsWith(".tar.gz")) n++;
        }
        return n;
    }

    public synchronized List<File> listPendingArchives() {
        File[] files = spoolDir.listFiles();
        if (files == null || files.length == 0) return Collections.<File>emptyList();
        List<File> out = new ArrayList<File>();
        for (int i = 0; i < files.length; i++) {
            if (files[i].isFile() && files[i].getName().endsWith(".tar.gz")) {
                out.add(files[i]);
            }
        }
        Collections.sort(out, new Comparator<File>() {
            @Override
            public int compare(File a, File b) {
                return a.getName().compareTo(b.getName());
            }
        });
        return out;
    }

    public synchronized boolean deleteArchive(String name) {
        if (name == null || name.isEmpty() || name.contains("/") || name.contains("..")) return false;
        File f = new File(spoolDir, name);
        return f.isFile() && f.delete();
    }

    public static String hashBootTag(String rawBootId) {
        if (rawBootId == null || rawBootId.trim().isEmpty()) return "boot0000";
        String clean = rawBootId.trim().replace("-", "").toLowerCase(Locale.US);
        if (clean.length() >= 8) return clean.substring(0, 8);
        return (clean + "00000000").substring(0, 8);
    }

    public synchronized long totalSpooledBytes() {
        File[] files = spoolDir.listFiles();
        if (files == null) return 0L;
        long bytes = 0L;
        for (int i = 0; i < files.length; i++) {
            if (files[i].isFile() && files[i].getName().endsWith(".tar.gz")) {
                bytes += files[i].length();
            }
        }
        return bytes;
    }

    public static boolean shouldKeepLogcatLine(String tag, String message) {
        if (tag == null || tag.isEmpty()) return false;
        String cleanTag = tag.trim();
        if ("MicomD".equals(cleanTag)) {
            return false;
        }
        if (message != null) {
            if (cleanTag.startsWith("Micom")
                    && (message.contains("send_data:")
                            || message.contains("ReceivedData")
                            || message.contains("getADMSetupStatus")
                            || message.contains("getSoundAvailability()")
                            || message.contains("getStreamVolume()")
                            || message.contains("getVolume()")
                            || message.contains("From micom event handleMessage()"))) {
                return false;
            }
            if (("ModeManager".equals(cleanTag) || "ModeManagerService".equals(cleanTag))
                    && (message.contains("sendMessage status:")
                            || message.contains("sendEmptyMessage status:")
                            || message.contains("[last] isBlockMedia()")
                            || message.contains("isAvModeForeground")
                            || message.contains("-- Check RESUMING package")
                            || message.contains("-- Check STARTING package")
                            || message.contains("-- Foreground:")
                            || message.contains("-- AV Mode is foreground")
                            || message.contains("-- ShortcutReason:")
                            || message.contains("-- AA -keepNaviScreen:")
                            || message.contains("=> Foreground?")
                            || message.contains("isCheckNatureSound :"))) {
                return false;
            }
            if ("BCMService".equals(cleanTag)
                    && (message.contains("mDisplaySpeedRaw :")
                            || message.contains("FUNC_HEV_EV_HEV_PHEV_DATA_M_RESP")
                            || message.contains("onEvent() :")
                            || message.contains("what else?? dev id:"))) {
                return false;
            }
            if ("BluetoothAdapter".equals(cleanTag) && message.contains("getState(). Returning ")) {
                return false;
            }
            if ("BluetoothManagerService".equals(cleanTag)
                    && message.contains("checkIfCallerIsForegroundUser:")) {
                return false;
            }
            if ("hostapd".equals(cleanTag) && message.contains("chanspec=")) {
                return false;
            }
            if ("DiPOManager".equals(cleanTag) && message.contains("isDiPOActivated :")) {
                return false;
            }
            if (message.contains("GalReceiverService : isGpmBtConnected =")
                    || message.contains("[ PhoneProjectionProvider ] update, return : 0")
                    || message.contains("[ PhoneProjectionProvider ] getLocaleDescString,")) {
                return false;
            }
        }
        for (int i = 0; i < LOGCAT_EXACT_TAGS.length; i++) {
            if (LOGCAT_EXACT_TAGS[i].equals(cleanTag)) return true;
        }
        for (int i = 0; i < LOGCAT_TAG_PREFIXES.length; i++) {
            if (cleanTag.startsWith(LOGCAT_TAG_PREFIXES[i])) return true;
        }
        if ("ActivityManager".equals(cleanTag) && message != null) {
            return ACTIVITY_MANAGER_KEEP.matcher(message).find();
        }
        return false;
    }

    /**
     * Recovers any unclosed {@code telemetry-live/} directory left behind by a sudden MICOM 12V
     * cold-boot cut or process restart and packages it into {@code spool/}.
     */
    public synchronized boolean recoverInterruptedSegmentOnStartup(String rawBootId, long nowWallMs) {
        return recoverInterruptedSegmentOnStartup(rawBootId, nowWallMs, null);
    }

    /**
     * Recovers any unclosed {@code telemetry-live/} directory left behind by a sudden MICOM 12V
     * cold-boot cut or process restart and packages it into {@code spool/}, preserving the last
     * post-RTC wall-clock timestamp so pre-RTC boots do not stamp {@code 2015-01-01} filenames.
     */
    public synchronized boolean recoverInterruptedSegmentOnStartup(
            String rawBootId, long nowWallMs, File hmgWifiLogOrNull) {
        File metaFile = new File(liveDir, "live-meta.json");
        if (!metaFile.isFile()) return false;
        try {
            JSONObject meta = new JSONObject(new String(readBytesBounded(metaFile, 8192), "UTF-8"));
            String prevBoot = meta.optString("bootTag", "");
            String curBoot = hashBootTag(rawBootId);
            String kind = meta.optString("kind", KIND_PARK);
            long startWall = meta.optLong("startedWallMs", nowWallMs);
            long lastWall = meta.optLong("lastWallMs", nowWallMs);
            long endWall;
            if (lastWall >= MIN_VALID_RTC_WALL_MS) {
                endWall = Math.max(lastWall, startWall);
            } else if (startWall >= MIN_VALID_RTC_WALL_MS) {
                endWall = startWall;
            } else {
                endWall = lastWall >= startWall ? lastWall : nowWallMs;
            }
            boolean sameEpoch = (startWall >= MIN_VALID_RTC_WALL_MS) == (endWall >= MIN_VALID_RTC_WALL_MS);
            long durSec = (sameEpoch && endWall > startWall) ? ((endWall - startWall) / 1000L) : 0L;
            String segId = meta.optString("segmentId", "");
            if (segId.isEmpty()) segId = formatTs(endWall);
            String ns = meta.optString("carNamespace", "");
            if (ns.isEmpty()) ns = carNamespace;
            String outcome = (!prevBoot.isEmpty() && !prevBoot.equals(curBoot))
                    ? "CUT_BY_COLD_BOOT"
                    : "CUT_BY_PROC_RESTART";

            byte[] evBytes = readBytesIfExists(new File(liveDir, "events.ndjson"), MAX_EVENTS_BYTES);
            byte[] drvBytes = readBytesIfExists(new File(liveDir, "driving.ndjson"), MAX_DRIVING_BYTES);
            byte[] lcBytes = readRollingLogcatTail(liveDir, MAX_LOGCAT_BYTES);
            boolean hasData = (evBytes != null && evBytes.length > 0)
                    || (drvBytes != null && drvBytes.length > 0)
                    || (lcBytes != null && lcBytes.length > 0);
            if (!hasData && durSec < 3L) {
                clearLiveFiles();
                return false;
            }

            JSONObject sum = new JSONObject();
            sum.put("schema", "gen5w-telemetry-v1");
            sum.put("kind", kind);
            sum.put("segmentId", segId);
            sum.put("outcome", outcome);
            sum.put("telemetryMode", mode);
            sum.put("bootTag", prevBoot);
            sum.put("buildId", buildId);
            sum.put("daemonVersion", daemonVersion);
            sum.put("startedWallMs", startWall);
            sum.put("endedWallMs", endWall);
            sum.put("durationSec", durSec);

            String md = "# OpenLink Telemetry Segment (" + kind + ")\n"
                    + "- Segment: `" + segId + "`\n"
                    + "- Outcome: `" + outcome + "`\n";

            String wifiSlice = (hmgWifiLogOrNull != null && hmgWifiLogOrNull.isFile())
                    ? readTailUtf8(hmgWifiLogOrNull, 64 * 1024)
                    : null;

            boolean ok = writeBundleToSpool(
                    kind,
                    endWall,
                    ns,
                    sum.toString(2),
                    md,
                    evBytes,
                    drvBytes,
                    lcBytes,
                    wifiSlice,
                    null);
            clearLiveFiles();
            return ok;
        } catch (Throwable t) {
            clearLiveFiles();
            return false;
        }
    }

    public static String readFirstLineSafe(File f) {
        if (f == null || !f.isFile()) return "";
        FileInputStream in = null;
        try {
            in = new FileInputStream(f);
            byte[] buf = new byte[1024];
            int total = 0;
            while (total < buf.length) {
                int n = in.read(buf, total, buf.length - total);
                if (n <= 0) break;
                total += n;
            }
            if (total <= 0) return "";
            String s = new String(buf, 0, total, "UTF-8");
            int nl = s.indexOf('\n');
            int cr = s.indexOf('\r');
            int cut = -1;
            if (nl >= 0 && cr >= 0) cut = Math.min(nl, cr);
            else if (nl >= 0) cut = nl;
            else if (cr >= 0) cut = cr;
            if (cut >= 0) {
                s = s.substring(0, cut);
            }
            return s.trim();
        } catch (Throwable ignored) {
            return "";
        } finally {
            if (in != null) {
                try {
                    in.close();
                } catch (IOException ignored) {}
            }
        }
    }

    public synchronized boolean isCatalogStampCurrent(String bId, String dVer, String mSig) {
        String stamp = safeStr(bId) + "|" + safeStr(dVer) + "|" + safeStr(mSig);
        String existing = readFirstLineSafe(catalogStampFile);
        return !existing.isEmpty() && stamp.equals(existing);
    }

    /**
     * Queues a one-shot {@code catalog} archive into {@code spool/} when firmware {@code buildId},
     * {@code daemonVersion}, or {@code modsSignature} changes.
     */
    public synchronized boolean maybeQueueCatalogIfChanged(
            long nowWallMs, String catalogJson, String catalogSummary) {
        if ("off".equals(mode) || catalogJson == null || catalogJson.isEmpty()) return false;
        String stamp = buildId + "|" + daemonVersion + "|" + modsSignature;
        String existing = readFirstLineSafe(catalogStampFile);
        if (stamp.equals(existing)) {
            return false;
        }
        if (!hasEnoughDiskSpace()) return false;
        try {
            String day = formatDay(nowWallMs);
            String ts = formatTs(nowWallMs);
            String archiveName = "gen5w-catalog-" + ts + ".tar.gz";
            TarGzArchive tar = new TarGzArchive()
                    .addUtf8("summary.json", catalogJson)
                    .addUtf8("summary.md", catalogSummary);
            byte[] gz = tar.buildTarGz(nowWallMs / 1000L);
            if (spoolTarGz(day, carNamespace, archiveName, gz)) {
                writeUtf8Quietly(catalogStampFile, stamp + "\n", true);
                return true;
            }
        } catch (Throwable ignored) {}
        return false;
    }

    public synchronized void notePreStandbyMode(int modeCode) {
        if (modeCode > 0) {
            this.preStandbyMode = modeCode;
        }
    }

    public synchronized void noteMuteHoldCompleted(long durationMs) {
        this.muteHoldDurationMs = durationMs;
    }

    public synchronized void noteFallbackConnectTriggered() {
        this.fallbackConnectUsed = true;
    }

    private boolean openedAnySegmentThisProcess = false;
    private int logcatStreamOpenCount = 0;
    private String lastIngestedLogcatTs = "";
    private String lastIngestedLogcatLine = "";
    private String replayCutoffTs = "";
    private String replayCutoffLine = "";
    private boolean replayPassedCutoffLine = true;

    /**
     * Parses enabled mod versions from {@code /data/hmgapi/public/state.json}, supporting both
     * HMG-API's {@code JSONObject} map ({@code "mods": {"id": {"version": "...", "enabled": true}}})
     * and {@code JSONArray} formats.
     */
    public static String parseModsSignatureFromStateJson(JSONObject st) {
        if (st == null) return "";
        java.util.List<String> entries = new java.util.ArrayList<String>();
        JSONObject modsObj = st.optJSONObject("mods");
        if (modsObj != null) {
            java.util.Iterator<String> it = modsObj.keys();
            while (it != null && it.hasNext()) {
                String id = safeStr(it.next());
                if (id.isEmpty()) continue;
                JSONObject m = modsObj.optJSONObject(id);
                if (m == null || !m.optBoolean("enabled", true)) continue;
                entries.add(id + "@" + safeStr(m.optString("version", "")));
            }
        } else {
            org.json.JSONArray modsArr = st.optJSONArray("mods");
            if (modsArr != null) {
                for (int i = 0; i < modsArr.length(); i++) {
                    JSONObject m = modsArr.optJSONObject(i);
                    if (m == null || !m.optBoolean("enabled", true)) continue;
                    String id = safeStr(m.optString("id", ""));
                    if (id.isEmpty()) continue;
                    entries.add(id + "@" + safeStr(m.optString("version", "")));
                }
            }
        }
        if (entries.isEmpty()) return "";
        java.util.Collections.sort(entries);
        StringBuilder sb = new StringBuilder(128);
        for (int i = 0; i < entries.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(entries.get(i));
        }
        return sb.toString();
    }

    /**
     * Called each time the streaming {@code /system/bin/logcat -v time -b main -b system} reader
     * starts. Android 4.4.2 KitKat {@code logcat} lacks {@code -T}, so on a mid-boot reader restart
     * this arms a timestamp/line watermark to skip previously ingested kernel ring-buffer lines.
     */
    public synchronized void onLogcatStreamOpened() {
        logcatStreamOpenCount++;
        if (logcatStreamOpenCount > 1 && !lastIngestedLogcatTs.isEmpty()) {
            replayCutoffTs = lastIngestedLogcatTs;
            replayCutoffLine = lastIngestedLogcatLine;
            replayPassedCutoffLine = false;
        } else {
            replayCutoffTs = "";
            replayCutoffLine = "";
            replayPassedCutoffLine = true;
        }
    }

    /**
     * Parses a raw {@code logcat -v time} line ({@code "MM-DD HH:MM:SS.mmm P/Tag( 1234): msg"}),
     * deduplicates across mid-boot reader restarts, filters through {@link #shouldKeepLogcatLine},
     * scrubs PII, and appends to the active (or pre-boot-tick) logcat buffer.
     */
    public synchronized boolean ingestRawLogcatTimeLine(String line) {
        if ("off".equals(mode) || line == null || line.length() < 21) return false;
        if (line.charAt(2) != '-' || line.charAt(5) != ' ' || line.charAt(8) != ':'
                || line.charAt(11) != ':' || line.charAt(14) != '.') {
            return false;
        }
        int slash = line.indexOf('/', 18);
        if (slash < 18 || slash > 24) return false;
        int openParen = line.indexOf('(', slash + 1);
        int closeColon = openParen > slash ? line.indexOf("):", openParen) : -1;
        if (openParen < 0 || closeColon < 0) return false;

        String ts = line.substring(0, 18);
        if (!replayCutoffTs.isEmpty() && ts.regionMatches(0, replayCutoffTs, 0, 5)) {
            int cmp = ts.compareTo(replayCutoffTs);
            if (cmp < 0) {
                return false;
            }
            if (cmp == 0 && !replayPassedCutoffLine) {
                if (line.equals(replayCutoffLine)) {
                    replayPassedCutoffLine = true;
                }
                return false;
            }
            replayPassedCutoffLine = true;
        }

        lastIngestedLogcatTs = ts;
        lastIngestedLogcatLine = line;

        String tag = line.substring(slash + 1, openParen).trim();
        String msg = (closeColon + 2 < line.length()) ? line.substring(closeColon + 2) : "";
        if (!shouldKeepLogcatLine(tag, msg)) {
            return false;
        }
        appendAllowlistedLogcatLine(line);
        return true;
    }

    public synchronized void appendAllowlistedLogcatLine(String formattedLine) {
        if ("off".equals(mode) || formattedLine == null || formattedLine.isEmpty()) {
            return;
        }
        if (!activeKind.isEmpty() && logcatRotations >= MAX_LOGCAT_ROTATIONS && logcatDiskBytes >= MAX_LOGCAT_BYTES) {
            return;
        }
        String safe = formattedLine;
        logcatRam.append(safe).append('\n');
        int ramCap = activeKind.isEmpty() ? (32 * 1024) : MAX_LOGCAT_BYTES;
        if (logcatRam.length() > ramCap) {
            trimBuilderToTail(logcatRam, ramCap);
        }
    }

    public synchronized void recordEvent(
            long wallMs, long elapsedMs, String eventName, String detail) {
        if ("off".equals(mode) || activeKind.isEmpty()) return;
        try {
            JSONObject o = new JSONObject();
            o.put("t", wallMs);
            o.put("el", Math.max(0L, elapsedMs - segStartElapsedMs));
            o.put("ev", sanitizeToken(eventName));
            if (detail != null && !detail.isEmpty()) {
                o.put("detail", detail);
            }
            appendEventJsonLine(o.toString());
        } catch (Throwable ignored) {}
    }

    /**
     * Main tick entry called from {@link OpenLinkDaemon}: manages {@code drive} &lt;-&gt; {@code park}
     * segment transitions, 30m/2h chunk splits, edge-triggered state diffs, and periodic RAM flush.
     */
    public synchronized void onTick(
            String rawBootId,
            long wallMs,
            long elapsedMs,
            boolean carIgnOn,
            StateSample state,
            DynamicsSample dynOrNull,
            EvCabinSample evOrNull,
            File hmgWifiLogOrNull,
            File dropboxDirOrNull) {
        if ("off".equals(mode)) return;

        String desiredKind = carIgnOn ? KIND_DRIVE : KIND_PARK;
        if ("park_only".equals(mode) && KIND_DRIVE.equals(desiredKind)) {
            if (!activeKind.isEmpty()) {
                closeSegmentInternal(wallMs, elapsedMs, "RESUMED_IG_ON", hmgWifiLogOrNull, dropboxDirOrNull);
            }
            return;
        }

        if (activeKind.isEmpty()) {
            startSegmentInternal(desiredKind, rawBootId, wallMs, elapsedMs, 0);
        } else if (!activeKind.equals(desiredKind)) {
            String outcome = KIND_PARK.equals(activeKind) ? "RESUMED_IG_ON" : "PARKED_IG_OFF";
            closeSegmentInternal(wallMs, elapsedMs, outcome, hmgWifiLogOrNull, dropboxDirOrNull);
            startSegmentInternal(desiredKind, rawBootId, wallMs, elapsedMs, 0);
        } else {
            if (segStartWallMs < MIN_VALID_RTC_WALL_MS && wallMs >= MIN_VALID_RTC_WALL_MS) {
                long durSoFar = Math.max(0L, elapsedMs - segStartElapsedMs);
                segStartWallMs = wallMs - durSoFar;
                activeSegmentId = formatTs(segStartWallMs) + "-" + activeBootTag.substring(0, 4)
                        + (chunkIndex > 0 ? ("-p" + chunkIndex) : "");
                writeLiveMeta(wallMs);
            }
            long maxChunk = KIND_DRIVE.equals(activeKind) ? DRIVE_CHUNK_MAX_MS : PARK_CHUNK_MAX_MS;
            if (elapsedMs - segStartElapsedMs >= maxChunk) {
                int nextIdx = chunkIndex + 1;
                closeSegmentInternal(wallMs, elapsedMs, "CHUNK_SPLIT_" + nextIdx, hmgWifiLogOrNull, dropboxDirOrNull);
                startSegmentInternal(desiredKind, rawBootId, wallMs, elapsedMs, nextIdx);
            }
        }

        if (state != null) {
            observeStateSample(wallMs, elapsedMs, state);
        }

        boolean wantDrivingSeries = KIND_DRIVE.equals(activeKind) && ("standard".equals(mode) || "high_res".equals(mode));
        if (wantDrivingSeries) {
            long dynInterval = "high_res".equals(mode) ? 250L : 1000L;
            if (dynOrNull != null && (lastDynSampleMs == 0L || (elapsedMs - lastDynSampleMs) >= dynInterval)) {
                lastDynSampleMs = elapsedMs;
                recordDynamicsSample(wallMs, elapsedMs, dynOrNull);
            }
            if (evOrNull != null && (lastEvSampleMs == 0L || (elapsedMs - lastEvSampleMs) >= EV_SLOW_SAMPLE_MS)) {
                lastEvSampleMs = elapsedMs;
                recordEvCabinSample(wallMs, elapsedMs, evOrNull);
            }
        } else if (KIND_PARK.equals(activeKind) && state != null && state.charging && evOrNull != null) {
            if (lastEvSampleMs == 0L || (elapsedMs - lastEvSampleMs) >= PARK_CHARGING_SAMPLE_MS) {
                lastEvSampleMs = elapsedMs;
                recordEvCabinSample(wallMs, elapsedMs, evOrNull);
            }
        }

        int bufferedBytes = eventsRam.length() + drivingRam.length() + logcatRam.length();
        if (bufferedBytes >= RAM_FLUSH_BYTES
                || (bufferedBytes > 0 && (elapsedMs - lastFlushElapsedMs) >= RAM_FLUSH_INTERVAL_MS)) {
            flushRamToLiveFiles(wallMs, false);
            lastFlushElapsedMs = elapsedMs;
        }
    }

    /** Returns true when a {@code drive} or {@code park} telemetry segment is currently open. */
    public synchronized boolean hasActiveSegment() {
        return !activeKind.isEmpty();
    }

    /** Explicitly flushes and closes the active segment (e.g. Dark Standby expiry or shutdown). */
    public synchronized boolean flushAndCloseSegment(
            long wallMs,
            long elapsedMs,
            String outcome,
            File hmgWifiLogOrNull,
            File dropboxDirOrNull) {
        if (activeKind.isEmpty()) return false;
        return closeSegmentInternal(wallMs, elapsedMs, outcome, hmgWifiLogOrNull, dropboxDirOrNull);
    }

    private void startSegmentInternal(
            String kind, String rawBootId, long wallMs, long elapsedMs, int idx) {
        boolean preservePreBootLogcat = !openedAnySegmentThisProcess && activeKind.isEmpty() && logcatRam.length() > 0;
        openedAnySegmentThisProcess = true;
        clearLiveFiles();
        activeKind = kind;
        activeBootTag = hashBootTag(rawBootId);
        activeSegmentId = formatTs(wallMs) + "-" + activeBootTag.substring(0, 4) + (idx > 0 ? ("-p" + idx) : "");
        segStartWallMs = wallMs;
        segStartElapsedMs = elapsedMs;
        lastFlushElapsedMs = elapsedMs;
        lastDynSampleMs = 0L;
        lastEvSampleMs = 0L;
        chunkIndex = idx;

        prevStateMap = null;
        eventsRam.setLength(0);
        drivingRam.setLength(0);
        if (!preservePreBootLogcat) {
            logcatRam.setLength(0);
        }
        eventsDiskBytes = 0;
        drivingDiskBytes = 0;
        logcatDiskBytes = 0;
        logcatRotations = 0;
        eventCount = 0;
        dynCount = 0;
        evCount = 0;

        igOnAtElapsedMs = KIND_DRIVE.equals(kind) ? elapsedMs : -1L;
        softApUpAtElapsedMs = -1L;
        btOnAtElapsedMs = -1L;
        projUpAtElapsedMs = -1L;
        muteHoldDurationMs = -1L;
        fallbackConnectUsed = false;
        projDisconnectCount = 0;
        btThrashCount = 0;
        prevBtStateForThrash = -1;
        parkBtTurnedOffOnce = false;
        wasProjConnected = false;
        finalCurMode = -1;

        odoStartKm = Float.NaN;
        odoLatestKm = Float.NaN;
        integratedDistKm = 0.0;
        prevSpeedSampleElapsedMs = -1L;
        maxSpeedKmh = 0f;
        minLongAccel = 0f;
        maxBrakePressure = 0f;
        stopLampActivations = 0;
        prevStopLampOn = false;
        hvSocStart = Float.NaN;
        hvSocStartSettled = false;
        hvSocEnd = Float.NaN;
        hvSohLatest = -1;
        hvTempMinStart = Float.NaN;
        hvTempMinEnd = Float.NaN;
        kwhSumStart = Float.NaN;
        kwhSumEnd = Float.NaN;
        sumDrivetrainKw = 0.0;
        sumHeaterKw = 0.0;
        sumAirconKw = 0.0;
        sumAuxKw = 0.0;
        powerSplitSamples = 0;
        soc12vMin = -1;
        soc12vMax = -1;

        writeLiveMeta(wallMs);
    }

    private void observeStateSample(long wallMs, long elapsedMs, StateSample s) {
        finalCurMode = s.curMode;
        if (igOnAtElapsedMs >= 0L) {
            if (softApUpAtElapsedMs < 0L && s.apSt == 13) {
                softApUpAtElapsedMs = elapsedMs;
            }
            if (btOnAtElapsedMs < 0L && s.btState == 12) {
                btOnAtElapsedMs = elapsedMs;
            }
            boolean projNow = !safeStr(s.ppAaDev).isEmpty()
                    || !safeStr(s.ppCpDev).isEmpty()
                    || s.gpmStatus >= 2
                    || s.dipoStat == 1;
            if (projUpAtElapsedMs < 0L && projNow) {
                projUpAtElapsedMs = elapsedMs;
            }
            if (wasProjConnected && !projNow) {
                projDisconnectCount++;
            }
            wasProjConnected = projNow;
        }
        if (prevBtStateForThrash == 12 && (s.btState == 10 || s.btState == 13)) {
            if (KIND_PARK.equals(activeKind) && !parkBtTurnedOffOnce) {
                parkBtTurnedOffOnce = true;
            } else {
                btThrashCount++;
            }
        }
        prevBtStateForThrash = s.btState;

        Map<String, Object> cur = s.toMap();
        if (prevStateMap == null) {
            prevStateMap = cur;
            try {
                JSONObject stObj = new JSONObject();
                for (Map.Entry<String, Object> ent : cur.entrySet()) {
                    stObj.put(ent.getKey(), ent.getValue());
                }
                JSONObject o = new JSONObject();
                o.put("t", wallMs);
                o.put("el", 0L);
                o.put("ev", "SEGMENT_START");
                o.put("kind", activeKind);
                o.put("state", stObj);
                appendEventJsonLine(o.toString());
            } catch (Throwable ignored) {}
            return;
        }

        JSONObject diff = new JSONObject();
        boolean anyChanged = false;
        for (Map.Entry<String, Object> e : cur.entrySet()) {
            String k = e.getKey();
            Object v = e.getValue();
            Object p = prevStateMap.get(k);
            if (v == null ? p != null : !v.equals(p)) {
                try {
                    diff.put(k, v);
                    anyChanged = true;
                } catch (Throwable ignored) {}
            }
        }
        prevStateMap = cur;
        if (anyChanged) {
            try {
                JSONObject o = new JSONObject();
                o.put("t", wallMs);
                o.put("el", Math.max(0L, elapsedMs - segStartElapsedMs));
                o.put("ev", "STATE_DIFF");
                o.put("changes", diff);
                appendEventJsonLine(o.toString());
            } catch (Throwable ignored) {}
        }
    }

    private void recordDynamicsSample(long wallMs, long elapsedMs, DynamicsSample d) {
        if (!Float.isNaN(d.speedKmh) && d.speedKmh >= 0f) {
            if (d.speedKmh > maxSpeedKmh) maxSpeedKmh = d.speedKmh;
            if (prevSpeedSampleElapsedMs > 0L && elapsedMs > prevSpeedSampleElapsedMs) {
                double dtHr = (elapsedMs - prevSpeedSampleElapsedMs) / 3600000.0;
                if (dtHr > 0.0 && dtHr < 0.02) {
                    integratedDistKm += d.speedKmh * dtHr;
                }
            }
            prevSpeedSampleElapsedMs = elapsedMs;
        }
        if (!Float.isNaN(d.longAccel) && d.longAccel < minLongAccel) {
            minLongAccel = d.longAccel;
        }
        if (!Float.isNaN(d.brakePressure) && d.brakePressure > maxBrakePressure) {
            maxBrakePressure = d.brakePressure;
        }
        boolean stopOn = d.stopLampMask > 0;
        if (stopOn && !prevStopLampOn) {
            stopLampActivations++;
        }
        prevStopLampOn = stopOn;

        try {
            JSONObject o = new JSONObject();
            o.put("t", wallMs);
            o.put("el", Math.max(0L, elapsedMs - segStartElapsedMs));
            o.put("k", "dyn");
            putFloat1(o, "spd", d.speedKmh);
            putFloat2(o, "acc", d.longAccel);
            putFloat1(o, "ped", d.accelPedal);
            putFloat1(o, "brk", d.brakePressure);
            if (d.stopLampMask >= 0) o.put("sl", d.stopLampMask);
            putFloat1(o, "str", d.steerAngleDeg);
            if (d.steerSpeed >= 0) o.put("sspd", d.steerSpeed);
            if (d.gearPos >= 0) o.put("gear", d.gearPos);
            if (d.moving >= 0) o.put("mov", d.moving);
            if (d.parkingBrake >= 0) o.put("epb", d.parkingBrake);
            if (d.driveMode >= 0) o.put("dm", d.driveMode);
            appendDrivingJsonLine(o.toString());
            dynCount++;
        } catch (Throwable ignored) {}
    }

    private void recordEvCabinSample(long wallMs, long elapsedMs, EvCabinSample e) {
        long relElMs = Math.max(0L, elapsedMs - segStartElapsedMs);
        if (!Float.isNaN(e.odometerKm) && e.odometerKm > 0f) {
            if (Float.isNaN(odoStartKm)) odoStartKm = e.odometerKm;
            odoLatestKm = e.odometerKm;
        }
        if (!Float.isNaN(e.hvSoc) && e.hvSoc > 0f && e.hvSoc <= 100f) {
            if (Float.isNaN(hvSocStart)) {
                hvSocStart = e.hvSoc;
                hvSocStartSettled = (relElMs >= BMS_WAKE_SETTLE_MS);
            } else if (!hvSocStartSettled) {
                float delta = e.hvSoc - hvSocStart;
                if (delta > BMS_WAKE_MAX_RISE_PCT || -delta > BMS_WAKE_MAX_DROP_PCT) {
                    hvSocStart = e.hvSoc;
                }
                if (relElMs >= BMS_WAKE_SETTLE_MS) {
                    hvSocStartSettled = true;
                }
            }
            hvSocEnd = e.hvSoc;
        }
        if (e.hvSoh > 0) hvSohLatest = e.hvSoh;
        if (!Float.isNaN(e.hvTempMinC)) {
            if (Float.isNaN(hvTempMinStart)) hvTempMinStart = e.hvTempMinC;
            hvTempMinEnd = e.hvTempMinC;
        }
        if (!Float.isNaN(e.batKwhSum) && e.batKwhSum >= 0f) {
            if (Float.isNaN(kwhSumStart)) kwhSumStart = e.batKwhSum;
            kwhSumEnd = e.batKwhSum;
        }
        if (!Float.isNaN(e.drivetrainKw) || e.heaterW >= 0 || e.airconW >= 0 || e.auxElecW >= 0) {
            if (!Float.isNaN(e.drivetrainKw)) sumDrivetrainKw += e.drivetrainKw;
            if (e.heaterW >= 0) sumHeaterKw += e.heaterW / 1000.0;
            if (e.airconW >= 0) sumAirconKw += e.airconW / 1000.0;
            if (e.auxElecW >= 0) sumAuxKw += e.auxElecW / 1000.0;
            powerSplitSamples++;
        }
        if (e.soc12v > 0) {
            if (soc12vMin < 0 || e.soc12v < soc12vMin) soc12vMin = e.soc12v;
            if (soc12vMax < 0 || e.soc12v > soc12vMax) soc12vMax = e.soc12v;
        }

        float tripKm = computeTripKm();
        try {
            JSONObject o = new JSONObject();
            o.put("t", wallMs);
            o.put("el", relElMs);
            o.put("k", "ev");
            putFloat1(o, "hvSoc", e.hvSoc);
            if (e.hvSoh > 0) o.put("soh", e.hvSoh);
            putFloat1(o, "hvTMin", e.hvTempMinC);
            if (e.condActive >= 0) o.put("cond", e.condActive);
            putFloat2(o, "kwhSum", e.batKwhSum);
            putFloat2(o, "drvKw", e.drivetrainKw);
            if (e.heaterW >= 0) o.put("htrW", e.heaterW);
            if (e.airconW >= 0) o.put("acW", e.airconW);
            if (e.auxElecW >= 0) o.put("auxW", e.auxElecW);
            if (!Double.isNaN(e.obcAcKw) && e.obcAcKw >= 0) o.put("obcKw", Math.round(e.obcAcKw * 100.0) / 100.0);
            if (!Double.isNaN(e.evseKw) && e.evseKw >= 0) o.put("evseKw", Math.round(e.evseKw * 100.0) / 100.0);
            if (e.dteKm >= 0) o.put("dteKm", e.dteKm);
            putFloat1(o, "dteNoAcKm", e.dteNoAcKm);
            if (e.remainChgMin >= 0) o.put("remChgM", e.remainChgMin);
            if (e.soc12v >= 0) o.put("soc12v", e.soc12v);
            if (e.b12State >= 0) o.put("b12St", e.b12State);
            if (e.b12Invalid >= 0) o.put("b12Inv", e.b12Invalid);
            if (e.b12Error >= 0) o.put("b12Err", e.b12Error);
            if (e.saver12v >= 0) o.put("sav12v", e.saver12v);
            if (e.tireMask >= 0) o.put("tpms", e.tireMask);
            if (e.mil >= 0) o.put("mil", e.mil);
            if (e.bmsMil >= 0) o.put("bmsMil", e.bmsMil);
            putFloat1(o, "outC", e.outTempC);
            putFloat1(o, "outF", e.outTempF);
            if (e.cabinSetTemp >= 0) o.put("setT", e.cabinSetTemp);
            if (e.hvacOn >= 0) o.put("hvac", e.hvacOn);
            if (e.driverOnly >= 0) o.put("drvOnly", e.driverOnly);
            if (e.seatHeatDrv >= 0) o.put("shD", e.seatHeatDrv);
            if (e.seatHeatPass >= 0) o.put("shP", e.seatHeatPass);
            if (e.seatVentDrv >= 0) o.put("svD", e.seatVentDrv);
            if (e.seatVentPass >= 0) o.put("svP", e.seatVentPass);
            if (e.wheelHeat >= 0) o.put("wh", e.wheelHeat);
            if (e.defogger >= 0) o.put("def", e.defogger);
            if (e.headlamp >= 0) o.put("hl", e.headlamp);
            if (e.occMask >= 0) o.put("occ", e.occMask);
            if (e.beltMask >= 0) o.put("belt", e.beltMask);
            putFloat2(o, "tripKm", tripKm);
            o.put("gpsFix", e.gpsFix);
            if (!Double.isNaN(e.headingDeg)) {
                o.put("hdg", Math.round(e.headingDeg * 10.0) / 10.0);
            }
            if (includeGps) {
                putFloat1(o, "odoKm", e.odometerKm);
                if (!Double.isNaN(e.gpsLat) && !Double.isNaN(e.gpsLon)) {
                    o.put("lat", Math.round(e.gpsLat * 1000000.0) / 1000000.0);
                    o.put("lon", Math.round(e.gpsLon * 1000000.0) / 1000000.0);
                }
            }
            appendDrivingJsonLine(o.toString());
            evCount++;
        } catch (Throwable ignored) {}
    }

    private float computeTripKm() {
        if (!Float.isNaN(odoStartKm) && !Float.isNaN(odoLatestKm) && odoLatestKm >= odoStartKm) {
            return odoLatestKm - odoStartKm;
        }
        return (float) integratedDistKm;
    }

    private boolean closeSegmentInternal(
            long wallMs,
            long elapsedMs,
            String outcome,
            File hmgWifiLogOrNull,
            File dropboxDirOrNull) {
        long durMs = Math.max(0L, elapsedMs - segStartElapsedMs);
        String kind = activeKind;
        String segId = activeSegmentId;

        // Skip trivial empty segments (< 3s with <= 1 state event and no crash/cut)
        boolean isCut = outcome != null && outcome.startsWith("CUT_");
        if (!isCut && durMs < 3000L && eventCount <= 1 && dynCount == 0 && evCount == 0) {
            activeKind = "";
            clearLiveFiles();
            return false;
        }

        recordEvent(wallMs, elapsedMs, "SEGMENT_END", "outcome=" + outcome + " durationSec=" + (durMs / 1000L));
        flushRamToLiveFiles(wallMs, true);

        Map<String, String> crashEntries = collectScrubbedDropboxEntries(
                dropboxDirOrNull, segStartWallMs, wallMs, durMs);
        double tripKm = Math.round((double) computeTripKm() * 100.0) / 100.0;
        long igToAp = (igOnAtElapsedMs >= 0L && softApUpAtElapsedMs >= igOnAtElapsedMs)
                ? (softApUpAtElapsedMs - igOnAtElapsedMs) : -1L;
        long apToBt = (softApUpAtElapsedMs >= 0L && btOnAtElapsedMs >= softApUpAtElapsedMs)
                ? (btOnAtElapsedMs - softApUpAtElapsedMs) : -1L;
        long btToProj = (btOnAtElapsedMs >= 0L && projUpAtElapsedMs >= btOnAtElapsedMs)
                ? (projUpAtElapsedMs - btOnAtElapsedMs) : -1L;
        long igToProj = (igOnAtElapsedMs >= 0L && projUpAtElapsedMs >= igOnAtElapsedMs)
                ? (projUpAtElapsedMs - igOnAtElapsedMs) : -1L;

        JSONObject sum = new JSONObject();
        StringBuilder md = new StringBuilder(1024);
        try {
            sum.put("schema", "gen5w-telemetry-v1");
            sum.put("kind", kind);
            sum.put("segmentId", segId);
            sum.put("outcome", outcome);
            sum.put("telemetryMode", mode);
            sum.put("bootTag", activeBootTag);
            sum.put("buildId", buildId);
            sum.put("daemonVersion", daemonVersion);
            sum.put("modsSignature", modsSignature);
            sum.put("startedWallMs", segStartWallMs);
            sum.put("endedWallMs", wallMs);
            sum.put("durationSec", durMs / 1000L);
            sum.put("eventCount", eventCount);
            sum.put("dynamicsSamples", dynCount);
            sum.put("evSamples", evCount);
            sum.put("crashOrAnrCount", crashEntries.size());

            JSONObject proj = new JSONObject();
            proj.put("preStandbyMode", preStandbyMode);
            proj.put("finalMode", finalCurMode);
            proj.put("igOnToSoftApMs", igToAp);
            proj.put("softApToBtOnMs", apToBt);
            proj.put("btOnToProjectionMs", btToProj);
            proj.put("totalIgOnToProjectionMs", igToProj);
            proj.put("muteHoldMs", muteHoldDurationMs);
            proj.put("fallbackConnectTriggered", fallbackConnectUsed);
            proj.put("disconnectCount", projDisconnectCount);
            proj.put("btThrashCount", btThrashCount);
            sum.put("projectionScorecard", proj);

            JSONObject drv = new JSONObject();
            drv.put("tripKm", tripKm);
            drv.put("maxSpeedKmh", Math.round((double) maxSpeedKmh * 10.0) / 10.0);
            drv.put("peakDecel", Math.round((double) minLongAccel * 100.0) / 100.0);
            drv.put("maxBrakePressure", Math.round((double) maxBrakePressure * 10.0) / 10.0);
            drv.put("stopLampActivations", stopLampActivations);
            putFloat1(drv, "hvSocStart", hvSocStart);
            putFloat1(drv, "hvSocEnd", hvSocEnd);
            if (!Float.isNaN(hvSocStart) && !Float.isNaN(hvSocEnd)) {
                drv.put("hvSocDelta", Math.round(((double) hvSocEnd - (double) hvSocStart) * 10.0) / 10.0);
            }
            if (hvSohLatest > 0) drv.put("hvSoh", hvSohLatest);
            putFloat1(drv, "hvTempMinStartC", hvTempMinStart);
            putFloat1(drv, "hvTempMinEndC", hvTempMinEnd);
            if (!Float.isNaN(kwhSumStart) && !Float.isNaN(kwhSumEnd)) {
                double rawUsed = 0.0;
                if (kwhSumStart > kwhSumEnd) {
                    // GEN3 E-GMP ENERGYMAP_1000MS remaining pack energy (kWh) decreases over a drive
                    rawUsed = (double) kwhSumStart - (double) kwhSumEnd;
                } else if (kwhSumStart <= 1.0f && kwhSumEnd >= kwhSumStart) {
                    // Legacy 0-based cumulative drive energy counter (getXEV_BatPwrSum_Kwh)
                    rawUsed = (double) kwhSumEnd - (double) kwhSumStart;
                }
                double kwhUsed = Math.round(rawUsed * 100.0) / 100.0;
                if (kwhUsed > 0.0 || (kwhSumStart <= 1.0f && kwhSumEnd >= kwhSumStart)) {
                    drv.put("energyUsedKwh", kwhUsed);
                    if (tripKm >= 0.5 && kwhUsed > 0.0) {
                        double whPerKm = (kwhUsed * 1000.0) / tripKm;
                        double miPerKwh = (tripKm * 0.621371) / kwhUsed;
                        drv.put("whPerKm", Math.round(whPerKm * 10.0) / 10.0);
                        drv.put("miPerKwh", Math.round(miPerKwh * 100.0) / 100.0);
                    }
                }
            }
            if (powerSplitSamples > 0) {
                drv.put("avgDrivetrainKw", Math.round((sumDrivetrainKw / powerSplitSamples) * 100.0) / 100.0);
                drv.put("avgHeaterKw", Math.round((sumHeaterKw / powerSplitSamples) * 100.0) / 100.0);
                drv.put("avgAirconKw", Math.round((sumAirconKw / powerSplitSamples) * 100.0) / 100.0);
                drv.put("avgAuxKw", Math.round((sumAuxKw / powerSplitSamples) * 100.0) / 100.0);
            }
            if (soc12vMin >= 0) drv.put("soc12vMin", soc12vMin);
            if (soc12vMax >= 0) drv.put("soc12vMax", soc12vMax);
            sum.put("driveDigest", drv);

            md.append("# OpenLink Telemetry Segment (`").append(kind).append("`)\n\n");
            md.append("- **Segment ID**: `").append(segId).append("` (`").append(outcome).append("`)\n");
            md.append("- **Duration**: `").append(durMs / 1000L).append(" s`  |  **Mode**: `").append(mode).append("`\n");
            md.append("- **Build / Daemon**: `").append(buildId).append("` / `v").append(daemonVersion).append("`\n");
            md.append("- **Events / Samples**: `").append(eventCount).append("` events, `")
                    .append(dynCount).append("` dyn, `").append(evCount).append("` EV/cabin, `")
                    .append(crashEntries.size()).append("` crash/ANR\n");
            if (KIND_DRIVE.equals(kind)) {
                md.append("- **Projection Reconnect**: `IG->AP=").append(igToAp)
                        .append("ms`, `AP->BT=").append(apToBt)
                        .append("ms`, `BT->Proj=").append(btToProj)
                        .append("ms`, `total=").append(igToProj)
                        .append("ms`, `finalMode=").append(finalCurMode)
                        .append("`, `btThrash=").append(btThrashCount).append("`\n");
                md.append("- **Drive Digest**: `tripKm=").append(tripKm)
                        .append("`, `maxSpd=").append(Math.round(maxSpeedKmh))
                        .append(" km/h`, `hvSoc=").append(Math.round((double) hvSocStart * 10.0) / 10.0)
                        .append(" -> ").append(Math.round((double) hvSocEnd * 10.0) / 10.0)
                        .append("%`, `12V=").append(soc12vMin).append("..").append(soc12vMax).append("%`\n");
            } else {
                md.append("- **Park Digest**: `12V=").append(soc12vMin).append("..").append(soc12vMax)
                        .append("%`, `btThrash=").append(btThrashCount).append("`\n");
            }
        } catch (Throwable ignored) {}

        byte[] evBytes = readBytesIfExists(new File(liveDir, "events.ndjson"), MAX_EVENTS_BYTES);
        byte[] drvBytes = readBytesIfExists(new File(liveDir, "driving.ndjson"), MAX_DRIVING_BYTES);
        byte[] lcBytes = readRollingLogcatTail(liveDir, MAX_LOGCAT_BYTES);
        String wifiSlice = hmgWifiLogOrNull != null && hmgWifiLogOrNull.isFile()
                ? readTailUtf8(hmgWifiLogOrNull, 64 * 1024)
                : null;

        boolean ok = false;
        try {
            ok = writeBundleToSpool(
                    kind,
                    wallMs,
                    carNamespace,
                    sum.toString(2),
                    md.toString(),
                    evBytes,
                    drvBytes,
                    lcBytes,
                    wifiSlice,
                    crashEntries);
        } catch (Throwable ignored) {}

        activeKind = "";
        preStandbyMode = -1;
        clearLiveFiles();
        return ok;
    }

    private boolean writeBundleToSpool(
            String kind,
            long nowWallMs,
            String ns,
            String summaryJson,
            String summaryMd,
            byte[] eventsBytes,
            byte[] drivingBytes,
            byte[] logcatBytes,
            String wifiLogSlice,
            Map<String, String> crashes) throws IOException {
        if (!hasEnoughDiskSpace()) return false;
        String day = formatDay(nowWallMs);
        String ts = formatTs(nowWallMs);
        String archiveName = "gen5w-" + sanitizeToken(kind) + "-" + ts + ".tar.gz";

        TarGzArchive tar = new TarGzArchive()
                .addUtf8("summary.json", summaryJson)
                .addUtf8("summary.md", summaryMd);
        if (eventsBytes != null && eventsBytes.length > 0) {
            tar.addBytes("events.ndjson", eventsBytes);
        }
        if (drivingBytes != null && drivingBytes.length > 0) {
            tar.addBytes("driving.ndjson", drivingBytes);
        }
        if (logcatBytes != null && logcatBytes.length > 0) {
            tar.addBytes("system-logcat.txt", logcatBytes);
        }
        if (wifiLogSlice != null && !wifiLogSlice.trim().isEmpty()) {
            tar.addUtf8("wifi-session.log", wifiLogSlice);
        }
        if (crashes != null) {
            for (Map.Entry<String, String> e : crashes.entrySet()) {
                tar.addUtf8("crashes/" + sanitizeToken(e.getKey()), e.getValue());
            }
        }
        byte[] gz = tar.buildTarGz(nowWallMs / 1000L);
        return spoolTarGz(day, ns, archiveName, gz);
    }

    private boolean spoolTarGz(String day, String ns, String archiveName, byte[] gz) {
        if (gz == null || gz.length == 0) return false;
        try {
            if (!baseDir.exists()) {
                baseDir.mkdirs();
            }
            baseDir.setReadable(true, false);
            baseDir.setExecutable(true, false);
            if (!spoolDir.exists()) {
                spoolDir.mkdirs();
            }
            spoolDir.setReadable(true, false);
            spoolDir.setExecutable(true, false);
            enforceSpoolQuotaBeforeWrite(gz.length);
            String safeName = sanitizeToken(day) + "__" + sanitizeToken(ns) + "__" + sanitizeToken(archiveName);
            File tmp = new File(spoolDir, "." + safeName + ".tmp");
            File dst = new File(spoolDir, safeName);
            FileOutputStream fos = new FileOutputStream(tmp);
            try {
                fos.write(gz);
                fos.getFD().sync();
            } finally {
                fos.close();
            }
            tmp.setReadable(true, false);
            if (!tmp.renameTo(dst)) {
                tmp.delete();
                return false;
            }
            dst.setReadable(true, false);
            return true;
        } catch (Throwable t) {
            return false;
        }
    }

    private void enforceSpoolQuotaBeforeWrite(int incomingBytes) {
        File[] existing = spoolDir.listFiles();
        if (existing == null || existing.length == 0) return;
        List<File> archives = new ArrayList<File>(existing.length);
        long totalBytes = 0L;
        for (int i = 0; i < existing.length; i++) {
            File f = existing[i];
            if (f.isFile() && f.getName().endsWith(".tar.gz")) {
                archives.add(f);
                totalBytes += f.length();
            }
        }
        if (archives.size() < MAX_SPOOL_FILES && (totalBytes + incomingBytes) <= MAX_SPOOL_TOTAL_BYTES) {
            return;
        }
        File[] sorted = archives.toArray(new File[archives.size()]);
        Arrays.sort(sorted, new Comparator<File>() {
            @Override
            public int compare(File a, File b) {
                long d = a.lastModified() - b.lastModified();
                return d < 0L ? -1 : (d > 0L ? 1 : a.getName().compareTo(b.getName()));
            }
        });
        int count = sorted.length;
        for (int i = 0; i < sorted.length; i++) {
            if (count < MAX_SPOOL_FILES && (totalBytes + incomingBytes) <= MAX_SPOOL_TOTAL_BYTES) {
                break;
            }
            long len = sorted[i].length();
            if (sorted[i].delete()) {
                totalBytes -= len;
                count--;
            }
        }
    }

    /** Minimum sane post-RTC wall-clock epoch (2020-01-01T00:00:00Z). */
    public static final long MIN_VALID_RTC_WALL_MS = 1577836800000L;

    static boolean isDropboxTimestampInSegment(long entryWallMs, long segStartWallMs, long endWallMs, long durMs) {
        long safeDurMs = Math.max(0L, durMs);
        if (segStartWallMs >= MIN_VALID_RTC_WALL_MS) {
            return entryWallMs >= (segStartWallMs - 5000L);
        }
        // Segment started before RTC/GPS clock sync (e.g. 2015-01-01 cold boot):
        // 1) Any dropbox entry written while the clock was still on that pre-RTC timeline
        if (entryWallMs < MIN_VALID_RTC_WALL_MS) {
            long maxPreRtcMs = segStartWallMs + safeDurMs + 5000L;
            return entryWallMs >= (segStartWallMs - 5000L) && entryWallMs <= maxPreRtcMs;
        }
        // 2) If RTC/GPS synced before segment end, infer true post-RTC segment start from endWallMs - durMs
        if (endWallMs >= MIN_VALID_RTC_WALL_MS) {
            long inferredStartWallMs = endWallMs - safeDurMs;
            return entryWallMs >= (inferredStartWallMs - 5000L);
        }
        // 3) Segment started and ended pre-RTC (e.g. underground-garage TCU wake): never match historical post-2020 files
        return false;
    }

    private Map<String, String> collectScrubbedDropboxEntries(
            File dropboxDir,
            long segStartWallMs,
            long endWallMs,
            long durMs) {
        Map<String, String> out = new LinkedHashMap<String, String>();
        if (dropboxDir == null || !dropboxDir.isDirectory()) return out;
        File[] files = dropboxDir.listFiles();
        if (files == null || files.length == 0) return out;
        List<File> matches = new ArrayList<File>();
        for (int i = 0; i < files.length; i++) {
            File f = files[i];
            if (!f.isFile()) continue;
            java.util.regex.Matcher m = DROPBOX_NAME_PATTERN.matcher(f.getName());
            if (!m.matches()) continue;
            long ts = f.lastModified();
            try {
                ts = Long.parseLong(m.group(4));
            } catch (NumberFormatException ignored) {}
            if (isDropboxTimestampInSegment(ts, segStartWallMs, endWallMs, durMs)) {
                matches.add(f);
            }
        }
        if (matches.isEmpty()) return out;
        File[] sorted = matches.toArray(new File[matches.size()]);
        Arrays.sort(sorted, new Comparator<File>() {
            @Override
            public int compare(File a, File b) {
                return b.getName().compareTo(a.getName()); // newest first
            }
        });
        int limit = Math.min(MAX_DROPBOX_ENTRIES, sorted.length);
        for (int i = 0; i < limit; i++) {
            File f = sorted[i];
            String trimmed = readAndTrimDropboxEntry(f, mdnHint);
            if (!trimmed.isEmpty()) {
                String cleanName = f.getName().endsWith(".gz")
                        ? f.getName().substring(0, f.getName().length() - 3)
                        : f.getName();
                out.put(cleanName, trimmed);
            }
        }
        return out;
    }

    static String readAndTrimDropboxEntry(File f, String mdnHint) {
        try {
            boolean isAnr = f.getName().contains("_anr@");
            int maxReadBytes = isAnr ? 196608 : 65536;
            byte[] raw;
            if (f.getName().endsWith(".gz")) {
                GZIPInputStream gis = new GZIPInputStream(new FileInputStream(f));
                try {
                    ByteArrayOutputStream bos = new ByteArrayOutputStream(8192);
                    byte[] buf = new byte[2048];
                    int n;
                    while ((n = gis.read(buf)) >= 0 && bos.size() < maxReadBytes) {
                        bos.write(buf, 0, n);
                    }
                    raw = bos.toByteArray();
                } finally {
                    gis.close();
                }
            } else {
                raw = readBytesBounded(f, maxReadBytes);
            }
            String text = new String(raw, "UTF-8");
            String[] lines = text.split("\n");
            StringBuilder sb = new StringBuilder(8192);
            int kept = 0;
            boolean skipSection = false;
            boolean sawSystemServer = false;
            int idx = 0;
            for (; idx < lines.length && kept < MAX_DROPBOX_LINES; idx++) {
                String line = lines[idx];
                String trim = line.trim();
                String lower = trim.toLowerCase(Locale.US);
                if (trim.equals("Cmd line: system_server")) {
                    sawSystemServer = true;
                }
                if (lower.startsWith("memory near ") || lower.startsWith("code around ") || lower.startsWith("stack:")) {
                    skipSection = true;
                    continue;
                }
                if (skipSection) {
                    if (lower.isEmpty()) skipSection = false;
                    continue;
                }
                if (RAW_HEX_MEMORY_LINE.matcher(line).matches()) {
                    continue;
                }
                sb.append(line).append('\n');
                kept++;
            }
            if (isAnr && !sawSystemServer && idx < lines.length) {
                int sysStart = -1;
                for (int j = idx; j < lines.length; j++) {
                    if (lines[j].trim().equals("Cmd line: system_server")) {
                        sysStart = (j > idx && lines[j - 1].startsWith("----- pid ")) ? (j - 1) : j;
                        break;
                    }
                }
                if (sysStart >= 0) {
                    sb.append("\n... [truncated intermediate processes] ...\n");
                    int sysKept = 0;
                    for (int j = sysStart; j < lines.length && sysKept < MAX_ANR_SYSTEM_SERVER_LINES; j++) {
                        String line = lines[j];
                        if (j > sysStart + 2 && line.startsWith("----- end ")) {
                            sb.append(line).append('\n');
                            break;
                        }
                        if (RAW_HEX_MEMORY_LINE.matcher(line).matches()) {
                            continue;
                        }
                        sb.append(line).append('\n');
                        sysKept++;
                    }
                }
            }
            return sb.toString();
        } catch (Throwable t) {
            return "";
        }
    }

    private void appendEventJsonLine(String jsonLine) {
        if (eventsDiskBytes + eventsRam.length() >= MAX_EVENTS_BYTES) return;
        eventsRam.append(jsonLine).append('\n');
        eventCount++;
    }

    private void appendDrivingJsonLine(String jsonLine) {
        if (drivingDiskBytes + drivingRam.length() >= MAX_DRIVING_BYTES) return;
        drivingRam.append(jsonLine).append('\n');
    }

    private void flushRamToLiveFiles(long wallMs, boolean doFsync) {
        if (!hasEnoughDiskSpace()) {
            eventsRam.setLength(0);
            drivingRam.setLength(0);
            logcatRam.setLength(0);
            return;
        }
        if (!liveDir.exists()) {
            liveDir.mkdirs();
        }
        if (eventsRam.length() > 0) {
            int written = appendUtf8Quietly(new File(liveDir, "events.ndjson"), eventsRam.toString(), doFsync);
            eventsDiskBytes += written;
            eventsRam.setLength(0);
        }
        if (drivingRam.length() > 0) {
            int written = appendUtf8Quietly(new File(liveDir, "driving.ndjson"), drivingRam.toString(), doFsync);
            drivingDiskBytes += written;
            drivingRam.setLength(0);
        }
        if (logcatRam.length() > 0) {
            File lcFile = new File(liveDir, "system-logcat.txt");
            String chunk = logcatRam.toString();
            int chunkBytes = chunk.length();
            if (logcatDiskBytes > 0 && logcatDiskBytes + chunkBytes > MAX_LOGCAT_BYTES && logcatRotations < MAX_LOGCAT_ROTATIONS) {
                File prev = new File(liveDir, "system-logcat.txt.1");
                prev.delete();
                if (lcFile.renameTo(prev)) {
                    logcatDiskBytes = 0;
                    logcatRotations++;
                }
            }
            if (logcatRotations < MAX_LOGCAT_ROTATIONS || logcatDiskBytes < MAX_LOGCAT_BYTES) {
                int written = appendUtf8Quietly(lcFile, chunk, doFsync);
                logcatDiskBytes += written;
            }
            logcatRam.setLength(0);
        }
        writeLiveMeta(wallMs);
    }

    private void writeLiveMeta(long wallMs) {
        try {
            if (!liveDir.exists()) liveDir.mkdirs();
            JSONObject meta = new JSONObject();
            meta.put("kind", activeKind);
            meta.put("segmentId", activeSegmentId);
            meta.put("bootTag", activeBootTag);
            meta.put("carNamespace", carNamespace);
            meta.put("startedWallMs", segStartWallMs);
            meta.put("lastWallMs", wallMs);
            writeUtf8Quietly(new File(liveDir, "live-meta.json"), meta.toString() + "\n", false);
        } catch (Throwable ignored) {}
    }

    private void clearLiveFiles() {
        File[] files = liveDir.listFiles();
        if (files != null) {
            for (int i = 0; i < files.length; i++) {
                files[i].delete();
            }
        }
    }

    private boolean hasEnoughDiskSpace() {
        try {
            File target = baseDir.exists() ? baseDir : baseDir.getParentFile();
            if (target != null && target.exists()) {
                long usable = target.getUsableSpace();
                if (usable > 0L && usable < MIN_FREE_DISK_BYTES) {
                    return false;
                }
            }
        } catch (Throwable ignored) {}
        return true;
    }

    private static void putFloat1(JSONObject o, String key, float val) {
        if (!Float.isNaN(val) && !Float.isInfinite(val)) {
            try { o.put(key, Math.round((double) val * 10.0) / 10.0); } catch (Throwable ignored) {}
        }
    }

    private static void putFloat2(JSONObject o, String key, float val) {
        if (!Float.isNaN(val) && !Float.isInfinite(val)) {
            try { o.put(key, Math.round((double) val * 100.0) / 100.0); } catch (Throwable ignored) {}
        }
    }

    private static String safeStr(String s) {
        return s == null ? "" : s.trim();
    }

    private static String sanitizeToken(String s) {
        if (s == null || s.isEmpty()) return "item";
        return s.replaceAll("[^A-Za-z0-9._@#-]", "_");
    }

    private static String formatDay(long wallMs) {
        SimpleDateFormat fmt = new SimpleDateFormat("yyyy-MM-dd", Locale.US);
        fmt.setTimeZone(TimeZone.getTimeZone("UTC"));
        return fmt.format(new Date(wallMs));
    }

    private static String formatTs(long wallMs) {
        SimpleDateFormat fmt = new SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US);
        fmt.setTimeZone(TimeZone.getTimeZone("UTC"));
        return fmt.format(new Date(wallMs));
    }

    private static int appendUtf8Quietly(File f, String content, boolean sync) {
        FileOutputStream fos = null;
        try {
            byte[] b = content.getBytes("UTF-8");
            fos = new FileOutputStream(f, true);
            fos.write(b);
            fos.flush();
            if (sync) fos.getFD().sync();
            return b.length;
        } catch (Throwable ignored) {
            return 0;
        } finally {
            if (fos != null) {
                try { fos.close(); } catch (IOException ignored) {}
            }
        }
    }

    private static void writeUtf8Quietly(File f, String content, boolean sync) {
        FileOutputStream fos = null;
        try {
            if (f.getParentFile() != null && !f.getParentFile().exists()) {
                f.getParentFile().mkdirs();
            }
            byte[] b = content.getBytes("UTF-8");
            fos = new FileOutputStream(f, false);
            fos.write(b);
            fos.flush();
            if (sync) fos.getFD().sync();
        } catch (Throwable ignored) {
        } finally {
            if (fos != null) {
                try { fos.close(); } catch (IOException ignored) {}
            }
        }
    }

    private static String readUtf8Quietly(File f) {
        if (f == null || !f.isFile()) return "";
        try {
            return new String(readBytesBounded(f, 4096), "UTF-8");
        } catch (Throwable t) {
            return "";
        }
    }

    private static String readTailUtf8(File f, int maxBytes) {
        if (f == null || !f.isFile()) return "";
        FileInputStream in = null;
        try {
            long len = f.length();
            in = new FileInputStream(f);
            if (len > maxBytes) {
                long skip = len - maxBytes;
                while (skip > 0L) {
                    long s = in.skip(skip);
                    if (s <= 0L) break;
                    skip -= s;
                }
            }
            ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(len, maxBytes));
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) >= 0) {
                bos.write(buf, 0, n);
            }
            return new String(bos.toByteArray(), "UTF-8");
        } catch (Throwable t) {
            return "";
        } finally {
            if (in != null) {
                try { in.close(); } catch (IOException ignored) {}
            }
        }
    }

    private static byte[] readBytesIfExists(File f, int maxBytes) {
        if (f == null || !f.isFile() || f.length() == 0L) return null;
        try {
            return readBytesBounded(f, maxBytes);
        } catch (IOException e) {
            return null;
        }
    }

    private static byte[] readBytesBounded(File f, int maxBytes) throws IOException {
        FileInputStream in = new FileInputStream(f);
        try {
            int cap = (int) Math.min(f.length(), maxBytes);
            ByteArrayOutputStream out = new ByteArrayOutputStream(Math.max(64, cap));
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) >= 0 && out.size() < maxBytes) {
                int take = Math.min(n, maxBytes - out.size());
                out.write(buf, 0, take);
            }
            return out.toByteArray();
        } finally {
            in.close();
        }
    }

    private static void trimBuilderToTail(StringBuilder sb, int maxChars) {
        if (sb.length() <= maxChars) return;
        int cut = sb.length() - maxChars;
        int nl = sb.indexOf("\n", cut);
        if (nl >= 0 && nl + 1 < sb.length()) {
            cut = nl + 1;
        }
        sb.delete(0, cut);
    }

    private static byte[] readRollingLogcatTail(File dir, int maxBytes) {
        if (dir == null || maxBytes <= 0) return null;
        File cur = new File(dir, "system-logcat.txt");
        File prev = new File(dir, "system-logcat.txt.1");
        byte[] curTail = readTailBytesLineAligned(cur, maxBytes);
        if (curTail.length >= maxBytes || !prev.isFile() || prev.length() == 0L) {
            return curTail.length == 0 ? null : curTail;
        }
        byte[] prevTail = readTailBytesLineAligned(prev, maxBytes - curTail.length);
        if (prevTail.length == 0) {
            return curTail.length == 0 ? null : curTail;
        }
        if (curTail.length == 0) {
            return prevTail;
        }
        byte[] out = new byte[prevTail.length + curTail.length];
        System.arraycopy(prevTail, 0, out, 0, prevTail.length);
        System.arraycopy(curTail, 0, out, prevTail.length, curTail.length);
        return out;
    }

    private static byte[] readTailBytesLineAligned(File f, int maxBytes) {
        if (f == null || !f.isFile() || f.length() == 0L || maxBytes <= 0) return new byte[0];
        FileInputStream in = null;
        try {
            long len = f.length();
            boolean skipped = len > maxBytes;
            in = new FileInputStream(f);
            if (skipped) {
                long skip = len - maxBytes;
                while (skip > 0L) {
                    long s = in.skip(skip);
                    if (s <= 0L) break;
                    skip -= s;
                }
            }
            ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(len, maxBytes));
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) >= 0) {
                bos.write(buf, 0, n);
            }
            byte[] raw = bos.toByteArray();
            if (!skipped || raw.length == 0) return raw;
            for (int i = 0; i < raw.length; i++) {
                if (raw[i] == (byte) '\n') {
                    int rem = raw.length - (i + 1);
                    if (rem <= 0) return new byte[0];
                    byte[] aligned = new byte[rem];
                    System.arraycopy(raw, i + 1, aligned, 0, rem);
                    return aligned;
                }
            }
            return raw;
        } catch (Throwable t) {
            return new byte[0];
        } finally {
            if (in != null) {
                try { in.close(); } catch (IOException ignored) {}
            }
        }
    }
}
