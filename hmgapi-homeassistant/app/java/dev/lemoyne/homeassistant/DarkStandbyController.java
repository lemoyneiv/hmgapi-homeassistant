package dev.lemoyne.homeassistant;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Pure-Java state machine governing Retained Accessory Power (RAP / Mobis ADM) to
 * Pitch-Black Dark Standby transitions on Gen5W head units.
 *
 * <p>Preserves 100% stock OEM behavior when the driver presses the Start/Stop Power button while
 * seated inside the cabin: {@code OpenLinkDaemon} never pre-arms {@code requestPwrKeepStart(1)}
 * during {@link #PHASE_IG_ON} or {@link #PHASE_RAP_WAIT}, allowing the hardware MICOM controller
 * to run native Hyundai/Kia ADM and cut the display &amp; AV immediately when a door opens.
 * As soon as MICOM flips {@code blackScreen=1}, {@code avOff=1}, {@code prepOff=1}, or
 * {@code pwrSt 0->2}/{@code 1->2} (or a live door-open/power-off/door-lock signal fires),
 * OpenLink tears down Wireless Android Auto / SoftAP / Bluetooth, reinforces LCD blanking,
 * and starts the Dark Standby countdown.</p>
 */
public final class DarkStandbyController {

    public static final int UNKNOWN = -99;

    /** Stock Hyundai/Kia Retained Accessory Power reference duration (3 minutes). */
    public static final long RAP_TIMEOUT_MS = 180_000L;

    /** Maximum seated ADM hold before forcing Dark Standby if no door switch ever fires (5 minutes). */
    public static final long ADM_SAFETY_BLANK_MS = 300_000L;

    /** Minimum time {@code ignOn==0 && pwrSt==0} must hold to count as active stock ADM (avoids CAN jitter). */
    public static final long ADM_SETTLE_MS = 1_500L;

    /** Periodic LCD blank re-assertion cadence while unattended in Dark Standby. */
    public static final long LCD_REBLANK_INTERVAL_MS = 3_000L;

    /** Relay command poll interval while parked in Pitch-Black Dark Standby. */
    public static final long STANDBY_POLL_INTERVAL_MS = 15_000L;

    /** Special duration indicating "while plugged in (no time limit while actively charging)". */
    public static final long UNLIMITED_DURATION_MS = -1L;

    /**
     * Post-charge / idle-EVSE keep-awake cap (30 minutes) when {@link #UNLIMITED_DURATION_MS}
     * ("While plugged in") is selected, the EVSE cable is plugged in, and HV charging is inactive
     * ({@code charging == false}). Prevents draining the 12V battery overnight once HV reaches its
     * target SoC and the ICCU LDC turns off, while remaining unlimited whenever {@code charging == true}.
     */
    public static final long IDLE_PLUGGED_CAP_MS = 30L * 60L * 1000L;

    /** Grace period on physical charger unplug so OpenLink can push a final "Unplugged" snapshot. */
    public static final long UNPLUG_GRACE_MS = 60_000L;

    /** Cold-boot Driver Entry Grace on delay_mode wakes with door unlocked/open before START. */
    public static final long DRIVER_ENTRY_GRACE_MS = 45_000L;

    /** Cold-boot projection runway deferral window for non-urgent HTTPS sync & probe flushes. */
    public static final long COLD_BOOT_DEFER_MS = 25_000L;

    public static final String PHASE_IG_ON = "ig_on";
    public static final String PHASE_RAP_WAIT = "rap_wait";
    public static final String PHASE_DARK = "dark";

    public static final class Signals {
        public long nowMs;
        public int pwrSt = UNKNOWN;
        /** {@code BCM.getIGNStatus()}: 1 = IG ON, 0 = IG OFF, -1/UNKNOWN = unavailable. */
        public int ignOn = -1;
        public int prepOff = -1;
        public int avOff = -1;
        public int dispOff = -1;
        public int blackScreen = -1;
        public int modeScr = -1;
        public int frontDrOpen = UNKNOWN;
        public int ajarSw = UNKNOWN;
        public int admAjar = UNKNOWN;
        public int sbcmDoor = UNKNOWN;
        public int doorLock = UNKNOWN;
        public int carSpeed = UNKNOWN;
        public boolean standbyEnabled;
        public boolean probeActive;
        public long configuredDurationMs;
        public boolean pluggedIn = false;
        public boolean charging = false;
        public int doorsLocked = UNKNOWN;
        public int doorsClosed = UNKNOWN;
        public long unpluggedDurationMs = Long.MIN_VALUE;
        public long pluggedDurationMs = Long.MIN_VALUE;
        public boolean peerHoldActive = false;
    }

    public static final class TickResult {
        public boolean restoreLcd;
        public boolean restoreMedia;
        public boolean blankLcd;
        public boolean muteStopMedia;
        public boolean syncIgOnResumed;
        public boolean enteredRapWait;
        public boolean syncDarkEntered;
        public boolean syncDarkPoll;
        public boolean expireStandby;
        public String triggerReason = "";
    }

    private boolean baselineCaptured = false;
    private boolean baselineVerifiedDriving = false;
    private int baselineFrontDrOpen = UNKNOWN;
    private int baselineAjarSw = UNKNOWN;
    private int baselineAdmAjar = UNKNOWN;
    private int baselineSbcmDoor = UNKNOWN;
    private int baselineDoorLock = UNKNOWN;
    private int baselineModeScr = -1;

    private final Map<String, String> callbackBaselines = new HashMap<String, String>();
    private final List<String> recentRapCallbacks = new ArrayList<String>();
    private String pendingCallbackTrigger = "";
    private int liveDoorLock = -1;
    private int liveAnyDoorOpen = -1;

    private boolean weBlankedLcd = false;
    private boolean needsRestoreOnWake = false;
    private boolean sawAdmPwr0 = false;
    private boolean sawPwrSt1 = false;
    private boolean sawPwrSt2 = false;
    private boolean sawDoorUnlockedAfterOff = false;
    private boolean sawBcmUnlockedAfterOff = false;
    private boolean wasPluggedInDuringDark = false;
    private boolean latchedPluggedWhileLocked = false;
    private boolean lastRawPluggedWhileOff = false;
    private boolean lastChargingWhileOff = false;
    private boolean expiredForCurrentIgOff = false;
    private boolean everSawIgOn = false;
    private long driverEntryGraceStartMs = 0L;
    private boolean driverEntryGraceExited = false;
    private int rapInitialStolenVal = UNKNOWN;

    private long admPwr0StartMs = 0L;
    private long igOffDetectedMs = 0L;
    private long darkEnteredMs = 0L;
    private long lastPluggedOrChargingAnchorMs = 0L;
    private long unplugGraceUntilMs = 0L;
    private long lastLcdBlankMs = 0L;
    private long lastStandbyPollMs = 0L;
    private String lastTrigger = "";

    /**
     * Ingests a live push callback from {@code IBCMListener}, {@code ITMUListener}, or
     * {@code IMicomPowerStatusListener}.
     *
     * @param source     short service tag ({@code "bcm"}, {@code "tmu"}, {@code "pwr"}, or {@code "sys"})
     * @param methodName AIDL callback name (without {@code TRANSACTION_} prefix)
     * @param payload    compact comma-separated int arguments (or {@code ""} if 0-arg)
     * @return {@code true} if this callback triggered immediate Dark Standby transition
     */
    public synchronized boolean onMicomCallback(String source, String methodName, String payload) {
        if (methodName == null || methodName.isEmpty()) return false;
        String src = (source == null || source.isEmpty()) ? "cb" : source;
        String safePayload = payload == null ? "" : payload;
        String key = src + ":" + methodName;
        String lower = methodName.toLowerCase(Locale.US);

        // BCM onDoorAllStateChanged on Gen5W delivers 10 ints:
        //   v[0..3] = unlock states (driver, passenger, RL, RR; 1 = unlocked, 0 = locked)
        //   v[4..7] = open states   (driver, passenger, RL, RR; 1 = open, 0 = closed)
        //   v[8..9] = trunk open, hood open
        // Also preserves 4-int fallback for compact lock-only test payloads.
        if ("bcm".equals(src) && lower.contains("doorallstate")) {
            int[] vals = parseIntArrayPayload(safePayload);
            if (vals.length >= 8) {
                boolean allLocked = true;
                boolean anyUnlocked = false;
                for (int i = 0; i < 4; i++) {
                    if (vals[i] != 0) allLocked = false;
                    if (vals[i] == 1) anyUnlocked = true;
                }
                if (allLocked) {
                    liveDoorLock = 1;
                } else if (anyUnlocked) {
                    liveDoorLock = 0;
                    if (igOffDetectedMs > 0L) {
                        sawBcmUnlockedAfterOff = true;
                    }
                }
                boolean anyDoorOpen = false;
                boolean allDoorsClosed = true;
                for (int i = 4; i < 8; i++) {
                    if (vals[i] == 1) anyDoorOpen = true;
                    if (vals[i] != 0) allDoorsClosed = false;
                }
                if (anyDoorOpen) {
                    liveAnyDoorOpen = 1;
                } else if (allDoorsClosed) {
                    liveAnyDoorOpen = 0;
                }
                if (igOffDetectedMs > 0L && darkEnteredMs == 0L) {
                    recordRapCallbackLocked(key + "(" + safePayload + ")");
                    if (anyDoorOpen) {
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = "bcm-door-open";
                        }
                        return true;
                    }
                    if (allLocked && (sawBcmUnlockedAfterOff || baselineDoorLock == 0)) {
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = "bcm-door-locked";
                        }
                        return true;
                    }
                }
                return false;
            }

            int lockVal = parseAllDoorLockPayload(safePayload);
            if (lockVal == 0) {
                liveDoorLock = 0;
                if (igOffDetectedMs > 0L) {
                    sawBcmUnlockedAfterOff = true;
                }
            } else if (lockVal == 1) {
                liveDoorLock = 1;
            }
            if (igOffDetectedMs > 0L && darkEnteredMs == 0L) {
                recordRapCallbackLocked(key + "(" + safePayload + ")");
                // Only trigger Dark Standby when doors transition unlocked -> locked AFTER IG OFF,
                // never on Power-OFF auto-unlock (1,1,1,1 -> 0,0,0,0)!
                if (lockVal == 1 && sawBcmUnlockedAfterOff) {
                    if (pendingCallbackTrigger.isEmpty()) {
                        pendingCallbackTrigger = "bcm-door-locked";
                    }
                    return true;
                }
            }
            return false;
        }

        // BCM onStolen(state) is CF_Gway_BCMArmState (4 = Inhibit/Disarmed, 2 = Pre-Arm after
        // all doors closed, 1 = Armed, 7 = Disarmed by key-fob / proximity unlock). Do NOT trigger
        // on 4 -> 2 (which fires on door close, not door open); only treat 1 (fully Armed) as a
        // locked-vehicle fallback trigger, and treat 7 as an explicit unlock signal.
        if ("bcm".equals(src) && "onstolen".equals(lower)) {
            int stVal = parseFirstInt(safePayload, UNKNOWN);
            if (stVal == 7) {
                liveDoorLock = 0;
                if (igOffDetectedMs > 0L) {
                    sawBcmUnlockedAfterOff = true;
                }
            }
            if (igOffDetectedMs > 0L && darkEnteredMs == 0L) {
                recordRapCallbackLocked(key + "(" + safePayload + ")");
                if (stVal != UNKNOWN) {
                    if (rapInitialStolenVal == UNKNOWN) {
                        rapInitialStolenVal = stVal;
                    } else if (stVal != rapInitialStolenVal && stVal == 1) {
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = "bcm-alarm-armed";
                        }
                        return true;
                    }
                }
            }
            return false;
        }

        boolean isDoorOpenCb = isDoorOpenCallbackName(lower);
        boolean isPowerOffCb = "pwr".equals(src) && isPowerOffCallbackName(lower);

        // During IG ON: capture baseline payloads (without overwriting driving-verified closed values).
        if (igOffDetectedMs == 0L) {
            if (isDoorOpenCb || isPowerOffCb) {
                if (!baselineVerifiedDriving
                        || !callbackBaselines.containsKey(key)
                        || isZeroOnlyPayload(safePayload)) {
                    callbackBaselines.put(key, safePayload);
                }
            }
            return false;
        }

        // During RAP wait: record up to 10 distinct callback events for live diagnostics.
        if (darkEnteredMs == 0L) {
            recordRapCallbackLocked(key + "(" + safePayload + ")");

            if (isDoorOpenCb || isPowerOffCb) {
                String base = callbackBaselines.get(key);
                if (base != null) {
                    if (!base.equals(safePayload)) {
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = src + "-" + methodName;
                        }
                        return true;
                    }
                } else {
                    // Never seen during IG ON: ignore an all-zero heartbeat and baseline it;
                    // trigger on 0-arg event callbacks or any non-zero payload.
                    if (!safePayload.isEmpty() && isZeroOnlyPayload(safePayload)) {
                        callbackBaselines.put(key, safePayload);
                    } else {
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = src + "-" + methodName;
                        }
                        return true;
                    }
                }
            }
        }
        return false;
    }

    private void recordRapCallbackLocked(String entry) {
        if (!recentRapCallbacks.contains(entry)) {
            if (recentRapCallbacks.size() >= 10) {
                recentRapCallbacks.remove(0);
            }
            recentRapCallbacks.add(entry);
        }
    }

    private static int[] parseIntArrayPayload(String payload) {
        if (payload == null || payload.isEmpty()) return new int[0];
        String[] parts = payload.split(",");
        int[] out = new int[parts.length];
        for (int i = 0; i < parts.length; i++) {
            try {
                out[i] = Integer.parseInt(parts[i].trim());
            } catch (NumberFormatException e) {
                return new int[0];
            }
        }
        return out;
    }

    private static int parseAllDoorLockPayload(String payload) {
        if (payload == null || payload.isEmpty()) return -1;
        String[] parts = payload.split(",");
        if (parts.length < 4) return -1;
        boolean allZero = true;
        boolean allOne = true;
        for (int i = 0; i < 4; i++) {
            String p = parts[i].trim();
            if (!"0".equals(p)) allZero = false;
            if (!"1".equals(p)) allOne = false;
        }
        if (allOne) return 1;
        if (allZero) return 0;
        return -1;
    }

    private static int parseFirstInt(String payload, int fallback) {
        if (payload == null || payload.isEmpty()) return fallback;
        int comma = payload.indexOf(',');
        String first = (comma >= 0 ? payload.substring(0, comma) : payload).trim();
        try {
            return Integer.parseInt(first);
        } catch (NumberFormatException ignored) {
            return fallback;
        }
    }

    public static boolean isDoorOpenCallbackName(String lowerName) {
        if (lowerName == null || lowerName.isEmpty()) return false;
        if (lowerName.contains("lock")
                || lowerName.contains("doorallstate")
                || lowerName.contains("charge")
                || lowerName.contains("wdw")
                || lowerName.contains("window")
                || lowerName.contains("sunroof")
                || lowerName.contains("mirror")
                || lowerName.contains("seat")
                || lowerName.contains("digitalkey")) {
            return false;
        }
        return lowerName.contains("door")
                || lowerName.contains("ajar")
                || lowerName.contains("dropen")
                || lowerName.contains("opncls");
    }

    public static boolean isPowerOffCallbackName(String lowerName) {
        if (lowerName == null || lowerName.isEmpty()) return false;
        if (lowerName.contains("poweron") || lowerName.contains("screenon") || lowerName.contains("accon")) {
            return false;
        }
        return lowerName.contains("systemoff")
                || lowerName.contains("avoff")
                || lowerName.contains("screenoff")
                || lowerName.contains("displayoff")
                || lowerName.contains("blackscreen")
                || lowerName.contains("admoff")
                || lowerName.contains("poweroff")
                || lowerName.contains("accoff")
                || lowerName.contains("sleep");
    }

    private static boolean isZeroOnlyPayload(String payload) {
        if (payload == null || payload.isEmpty()) return false;
        String[] parts = payload.split(",");
        for (int i = 0; i < parts.length; i++) {
            String p = parts[i].trim();
            if (!"0".equals(p)) return false;
        }
        return true;
    }

    public static boolean isPanelConfirmedDark(Signals sig) {
        if (sig == null) return false;
        // When Mobis Clock Screen Saver is active, blackScreen==1 but modeScr==1 and dispOff==0
        if (sig.modeScr == 1) return false;
        return sig.dispOff == 1 || sig.modeScr == 0 || sig.blackScreen == 1;
    }

    public static boolean isDarkStatePluggedIn(String darkState) {
        return darkState != null && darkState.contains("pluggedIn=1");
    }

    public static boolean isDarkStateRawPluggedIn(String darkState) {
        if (darkState == null || darkState.isEmpty()) return false;
        if (darkState.contains("rawPluggedIn=")) {
            return darkState.contains("rawPluggedIn=1");
        }
        return darkState.contains("pluggedIn=1");
    }

    public synchronized boolean resolveEffectivePluggedIn(boolean rawPluggedIn, boolean carIgnOn) {
        if (carIgnOn) {
            latchedPluggedWhileLocked = false;
            return rawPluggedIn;
        }
        boolean lockedAndClosed = (liveDoorLock == 1 && liveAnyDoorOpen != 1);
        if (rawPluggedIn) {
            latchedPluggedWhileLocked = lockedAndClosed;
        } else if (latchedPluggedWhileLocked && !lockedAndClosed) {
            latchedPluggedWhileLocked = false;
        }
        return rawPluggedIn || latchedPluggedWhileLocked;
    }

    public synchronized boolean isPlugLatchedWhileLocked() {
        return latchedPluggedWhileLocked;
    }

    public synchronized boolean isExpiredForCurrentIgOff() {
        return expiredForCurrentIgOff;
    }

    public synchronized void markExpiredForCurrentIgOff() {
        expiredForCurrentIgOff = true;
    }

    private boolean resolveEffectivePluggedInForSignalsLocked(Signals s) {
        int effLock = (s.doorsLocked != UNKNOWN) ? s.doorsLocked : liveDoorLock;
        int effOpen = (s.doorsClosed != UNKNOWN) ? (s.doorsClosed == 0 ? 1 : 0) : liveAnyDoorOpen;
        boolean lockedAndClosed = (effLock == 1 && effOpen != 1);
        if (s.pluggedIn) {
            latchedPluggedWhileLocked = lockedAndClosed;
        } else if (latchedPluggedWhileLocked && !lockedAndClosed) {
            latchedPluggedWhileLocked = false;
        }
        return s.pluggedIn || latchedPluggedWhileLocked;
    }

    public synchronized TickResult tick(Signals s) {
        TickResult res = new TickResult();
        if (s == null) return res;

        boolean carIgnOn = ((s.ignOn == 1) || (s.ignOn < 0 && s.pwrSt == 0))
                && !isLockedRemoteClimateStandby(s);
        if (carIgnOn) {
            everSawIgOn = true;
            driverEntryGraceStartMs = 0L;
            driverEntryGraceExited = false;
            if (weBlankedLcd || needsRestoreOnWake) {
                res.restoreLcd = true;
                res.restoreMedia = true;
                res.syncIgOnResumed = true;
                needsRestoreOnWake = false;
            } else if (igOffDetectedMs != 0L) {
                res.syncIgOnResumed = true;
            }
            expiredForCurrentIgOff = false;
            latchedPluggedWhileLocked = false;
            lastRawPluggedWhileOff = s.pluggedIn;
            lastChargingWhileOff = s.charging;
            resetOffStateLocked();
            updateBaselinesWhileIgOnLocked(s);
            return res;
        }

        // If the vehicle was parked & blanked (either still in pwrSt>=2 Dark Standby or waking
        // via QuickBoot STR after standby expiration/cutoff) and the driver presses Power into
        // Accessory Mode (pwrSt==1, or pwrSt==0 with MICOM awake), restore LCD, SoftAP, BT & media.
        boolean accAwakeSignals = s.prepOff != 1
                && (s.pwrSt == 1 || (s.blackScreen != 1 && s.dispOff != 1 && s.avOff != 1));
        if (accAwakeSignals
                && ((weBlankedLcd && sawPwrSt2) || (!weBlankedLcd && needsRestoreOnWake))
                && (s.pwrSt == 0 || s.pwrSt == 1)) {
            res.restoreLcd = true;
            res.restoreMedia = true;
            res.syncIgOnResumed = true;
            weBlankedLcd = false;
            needsRestoreOnWake = false;
            expiredForCurrentIgOff = false;
            latchedPluggedWhileLocked = false;
            lastRawPluggedWhileOff = s.pluggedIn;
            lastChargingWhileOff = s.charging;
            darkEnteredMs = 0L;
            lastPluggedOrChargingAnchorMs = 0L;
            lastLcdBlankMs = 0L;
            lastStandbyPollMs = 0L;
            sawPwrSt2 = false;
            sawAdmPwr0 = (s.pwrSt == 0);
            admPwr0StartMs = (s.pwrSt == 0) ? s.nowMs : 0L;
            sawPwrSt1 = (s.pwrSt == 1);
            igOffDetectedMs = s.nowMs;
            pendingCallbackTrigger = "";
            recentRapCallbacks.clear();
            rapInitialStolenVal = UNKNOWN;
            lastTrigger = "";
            return res;
        }

        boolean effectivePlugged = resolveEffectivePluggedInForSignalsLocked(s);
        // If a previous standby window expired while MICOM remained in ADM (pwrSt==2),
        // allow a genuine physical EVSE plug-in (raw false -> true) or active HV charging
        // start (charging false -> true, e.g. scheduled TOU charging) to start a session.
        // Never allow re-entry once MICOM is already in DELAY_MODE (6), PRE_SYSTEM_OFF (7), or OFF (255).
        if (expiredForCurrentIgOff
                && ((!lastRawPluggedWhileOff && s.pluggedIn)
                        || (!lastChargingWhileOff && s.charging))
                && s.pwrSt != 6
                && s.pwrSt != 7
                && s.pwrSt != 255) {
            expiredForCurrentIgOff = false;
        }
        lastRawPluggedWhileOff = s.pluggedIn;
        lastChargingWhileOff = s.charging;

        if (!s.standbyEnabled) {
            return res;
        }
        if (s.ignOn < 0 && s.pwrSt <= 0) {
            return res;
        }
        if (expiredForCurrentIgOff && !s.peerHoldActive && !s.probeActive) {
            return res;
        }

        if (s.pwrSt == 0) {
            if (admPwr0StartMs == 0L) {
                admPwr0StartMs = s.nowMs;
            } else if ((s.nowMs - admPwr0StartMs) >= ADM_SETTLE_MS) {
                sawAdmPwr0 = true;
            }
        } else if (s.pwrSt == 1) {
            sawPwrSt1 = true;
        } else if (s.pwrSt >= 2) {
            sawPwrSt2 = true;
        }

        if (darkEnteredMs == 0L && !s.probeActive && (s.pwrSt == 7 || s.pwrSt == 255)) {
            // Never start a brand-new Dark Standby session during MICOM PRE_SYSTEM_OFF / OFF.
            return res;
        }

        if (igOffDetectedMs == 0L) {
            igOffDetectedMs = s.nowMs;
            pendingCallbackTrigger = "";
            recentRapCallbacks.clear();
            rapInitialStolenVal = UNKNOWN;
            res.enteredRapWait = true;
        }

        if (s.doorLock == 0) {
            sawDoorUnlockedAfterOff = true;
        }

        if (darkEnteredMs == 0L) {
            // Cold-boot Driver Entry Grace: when the car cold-boots into DELAY_MODE (pwrSt==6,
            // never IG ON this boot) with a door unlocked or open, keep Mode 2 SoftAP + BT UP
            // for up to 45 s while the driver buckles in (exiting immediately on IG ON, door
            // close + re-lock, or 45 s timeout). Locked-cabin silent wakes (doorsLocked==1 &&
            // doorsClosed==1) bypass grace and enter Dark Standby at 0 s.
            if (!everSawIgOn && !s.probeActive && s.pwrSt == 6 && s.prepOff != 1 && !driverEntryGraceExited) {
                int effLocked = resolveEffectiveDoorsLocked(s);
                int effOpen = resolveEffectiveDoorOpen(s);
                if (driverEntryGraceStartMs == 0L && (effLocked == 0 || effOpen == 1)) {
                    driverEntryGraceStartMs = Math.max(1L, s.nowMs);
                }
                if (driverEntryGraceStartMs > 0L) {
                    if (effOpen == 0 && effLocked == 1) {
                        driverEntryGraceExited = true;
                        driverEntryGraceStartMs = 0L;
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = "entry-grace-relock";
                        }
                    } else if ((s.nowMs - driverEntryGraceStartMs) >= DRIVER_ENTRY_GRACE_MS) {
                        driverEntryGraceExited = true;
                        driverEntryGraceStartMs = 0L;
                        if (pendingCallbackTrigger.isEmpty()) {
                            pendingCallbackTrigger = "entry-grace-timeout";
                        }
                    } else {
                        pendingCallbackTrigger = "";
                        res.enteredRapWait = false;
                        return res;
                    }
                } else if (effLocked == 1 && effOpen == 0 && pendingCallbackTrigger.isEmpty()) {
                    pendingCallbackTrigger = "silent-locked-delay-wake";
                }
            }

            String trigger = detectDarkEntryTriggerLocked(s);
            if (trigger == null) {
                // Still in stock Retained Accessory Power (RAP / ADM) — MICOM owns door-open
                // detection in hardware; keep LCD & Wireless AA completely untouched!
                return res;
            }
            darkEnteredMs = s.nowMs;
            lastPluggedOrChargingAnchorMs = s.nowMs;
            wasPluggedInDuringDark = effectivePlugged;
            unplugGraceUntilMs = 0L;
            lastTrigger = trigger;
            pendingCallbackTrigger = "";
            lastStandbyPollMs = s.nowMs;
            lastLcdBlankMs = s.nowMs;
            weBlankedLcd = true;
            needsRestoreOnWake = true;
            res.blankLcd = true;
            res.muteStopMedia = true;
            res.syncDarkEntered = true;
            res.triggerReason = trigger;
            return res;
        }

        // Active Pitch-Black Dark Standby: detect mid-park plug / unplug transitions!
        if (wasPluggedInDuringDark && !effectivePlugged) {
            wasPluggedInDuringDark = false;
            unplugGraceUntilMs = s.nowMs + UNPLUG_GRACE_MS;
            lastStandbyPollMs = s.nowMs;
            res.syncDarkPoll = true;
        } else if (!wasPluggedInDuringDark && effectivePlugged) {
            wasPluggedInDuringDark = true;
            unplugGraceUntilMs = 0L;
            lastPluggedOrChargingAnchorMs = s.nowMs;
            lastStandbyPollMs = s.nowMs;
            res.syncDarkPoll = true;
        }
        if (s.charging) {
            lastPluggedOrChargingAnchorMs = s.nowMs;
        }

        if (!weBlankedLcd || (s.nowMs - lastLcdBlankMs >= LCD_REBLANK_INTERVAL_MS)) {
            weBlankedLcd = true;
            needsRestoreOnWake = true;
            lastLcdBlankMs = s.nowMs;
            res.blankLcd = true;
        }

        if (s.nowMs - lastStandbyPollMs >= STANDBY_POLL_INTERVAL_MS) {
            lastStandbyPollMs = s.nowMs;
            res.syncDarkPoll = true;
        }

        if (!s.probeActive) {
            long activeDurMs = resolveActiveDurationMsLocked(s, effectivePlugged);
            if (!isUnlimitedNowLocked(activeDurMs, effectivePlugged, s.charging, false)) {
                long unpluggedFbMs = s.unpluggedDurationMs != Long.MIN_VALUE
                        ? s.unpluggedDurationMs : 0L;
                long ownDeadline = computeOwnExpiresAtLocked(
                        activeDurMs, unpluggedFbMs, effectivePlugged, s.charging, false);
                if ((ownDeadline <= 0L || s.nowMs >= ownDeadline) && !s.peerHoldActive) {
                    res.expireStandby = true;
                    resetOffStateLocked();
                    expiredForCurrentIgOff = true;
                }
            }
        }
        return res;
    }

    private long resolveActiveDurationMsLocked(Signals s, boolean effectivePlugged) {
        if (effectivePlugged) {
            return s.pluggedDurationMs != Long.MIN_VALUE ? s.pluggedDurationMs : s.configuredDurationMs;
        }
        return s.unpluggedDurationMs != Long.MIN_VALUE ? s.unpluggedDurationMs : s.configuredDurationMs;
    }

    private boolean isUnlimitedNowLocked(
            long configuredDurationMs,
            boolean effectivePlugged,
            boolean charging,
            boolean probeActive) {
        return darkEnteredMs > 0L
                && !probeActive
                && configuredDurationMs == UNLIMITED_DURATION_MS
                && effectivePlugged
                && charging;
    }

    private long computeOwnExpiresAtLocked(
            long configuredDurationMs,
            long unpluggedFallbackMs,
            boolean effectivePlugged,
            boolean charging,
            boolean probeActive) {
        if (darkEnteredMs <= 0L || probeActive) {
            return 0L;
        }
        if (configuredDurationMs == UNLIMITED_DURATION_MS) {
            if (effectivePlugged && charging) {
                return 0L;
            }
            long idleCapMs = unpluggedFallbackMs > IDLE_PLUGGED_CAP_MS
                    ? unpluggedFallbackMs : IDLE_PLUGGED_CAP_MS;
            long anchorMs = Math.max(darkEnteredMs, lastPluggedOrChargingAnchorMs);
            return Math.max(anchorMs + idleCapMs, unplugGraceUntilMs);
        }
        return configuredDurationMs > 0L
                ? Math.max(darkEnteredMs + configuredDurationMs, unplugGraceUntilMs)
                : unplugGraceUntilMs;
    }

    private void updateBaselinesWhileIgOnLocked(Signals s) {
        if (s.carSpeed > 0) {
            if (liveAnyDoorOpen == 1) {
                liveAnyDoorOpen = 0;
            }
            if (s.frontDrOpen != UNKNOWN) baselineFrontDrOpen = s.frontDrOpen;
            if (s.ajarSw != UNKNOWN) baselineAjarSw = s.ajarSw;
            if (s.admAjar != UNKNOWN) baselineAdmAjar = s.admAjar;
            if (s.sbcmDoor != UNKNOWN) baselineSbcmDoor = s.sbcmDoor;
            if (s.frontDrOpen != UNKNOWN || s.ajarSw != UNKNOWN
                    || s.admAjar != UNKNOWN || s.sbcmDoor != UNKNOWN) {
                baselineCaptured = true;
                baselineVerifiedDriving = true;
            }
        } else if (!baselineVerifiedDriving) {
            if (s.frontDrOpen != UNKNOWN && (baselineFrontDrOpen == UNKNOWN || s.frontDrOpen == 0)) {
                baselineFrontDrOpen = s.frontDrOpen;
                baselineCaptured = true;
            }
            if (s.ajarSw != UNKNOWN && (baselineAjarSw == UNKNOWN || s.ajarSw == 0)) {
                baselineAjarSw = s.ajarSw;
                baselineCaptured = true;
            }
            if (s.admAjar != UNKNOWN && (baselineAdmAjar == UNKNOWN || s.admAjar == 0)) {
                baselineAdmAjar = s.admAjar;
                baselineCaptured = true;
            }
            if (s.sbcmDoor != UNKNOWN && (baselineSbcmDoor == UNKNOWN || s.sbcmDoor == 0)) {
                baselineSbcmDoor = s.sbcmDoor;
                baselineCaptured = true;
            }
        }

        if (s.doorLock != UNKNOWN) {
            baselineDoorLock = s.doorLock;
        }
        if (s.modeScr == 0 || s.modeScr == 1) {
            baselineModeScr = s.modeScr;
        }
    }

    private String detectDarkEntryTriggerLocked(Signals s) {
        if (!pendingCallbackTrigger.isEmpty()) {
            return pendingCallbackTrigger;
        }
        if (liveAnyDoorOpen == 1) {
            return "bcm-door-already-open";
        }
        // Native MICOM ADM / door-open hardware shutdown signals:
        if (s.prepOff == 1) {
            return "micom-prep-off";
        }
        if (s.avOff == 1) {
            return "micom-av-off";
        }
        if (s.blackScreen == 1) {
            return "micom-blackscreen";
        }
        if (baselineModeScr == 1 && s.modeScr == 0 && s.dispOff != 1) {
            return "micom-screen-off";
        }
        if (sawAdmPwr0 && s.pwrSt >= 2) {
            return "adm-pwr-off";
        }
        if (sawPwrSt1 && s.pwrSt >= 2) {
            return "pwrSt-1-to-2";
        }
        // Direct door-ajar getters (for trims where populated):
        if (s.admAjar != UNKNOWN && baselineAdmAjar != UNKNOWN && s.admAjar != baselineAdmAjar) {
            return "adm-ajar";
        }
        if (s.sbcmDoor != UNKNOWN && baselineSbcmDoor != UNKNOWN && s.sbcmDoor != baselineSbcmDoor) {
            return "sbcm-door";
        }
        if (s.frontDrOpen != UNKNOWN && baselineFrontDrOpen != UNKNOWN && s.frontDrOpen != baselineFrontDrOpen) {
            return "door-open";
        }
        if (s.ajarSw != UNKNOWN && baselineAjarSw != UNKNOWN && s.ajarSw != baselineAjarSw) {
            return "door-ajar";
        }
        if (s.doorLock == 1
                && (sawDoorUnlockedAfterOff
                        || (baselineDoorLock != UNKNOWN && baselineDoorLock != 1))) {
            return "door-lock";
        }
        if (igOffDetectedMs > 0L && (s.nowMs - igOffDetectedMs) >= ADM_SAFETY_BLANK_MS) {
            return "adm-safety-timeout";
        }
        return null;
    }

    private void resetOffStateLocked() {
        weBlankedLcd = false;
        sawAdmPwr0 = false;
        sawPwrSt1 = false;
        sawPwrSt2 = false;
        sawDoorUnlockedAfterOff = false;
        sawBcmUnlockedAfterOff = false;
        wasPluggedInDuringDark = false;
        latchedPluggedWhileLocked = false;
        rapInitialStolenVal = UNKNOWN;
        admPwr0StartMs = 0L;
        igOffDetectedMs = 0L;
        darkEnteredMs = 0L;
        lastPluggedOrChargingAnchorMs = 0L;
        unplugGraceUntilMs = 0L;
        lastLcdBlankMs = 0L;
        lastStandbyPollMs = 0L;
        pendingCallbackTrigger = "";
        recentRapCallbacks.clear();
        lastTrigger = "";
    }

    public synchronized void resetOffState() {
        resetOffStateLocked();
    }

    public synchronized boolean isBaselineCaptured() {
        return baselineCaptured;
    }

    public synchronized boolean isInDarkPhase() {
        return darkEnteredMs > 0L;
    }

    public synchronized boolean isInRapWait() {
        return igOffDetectedMs > 0L && darkEnteredMs == 0L;
    }

    public synchronized boolean isLcdBlanked() {
        return weBlankedLcd;
    }

    public synchronized boolean needsRestoreOnWake() {
        return needsRestoreOnWake;
    }

    public synchronized String getPhase() {
        if (darkEnteredMs > 0L) return PHASE_DARK;
        if (igOffDetectedMs > 0L) return PHASE_RAP_WAIT;
        return PHASE_IG_ON;
    }

    public synchronized String getLastTrigger() {
        return lastTrigger;
    }

    public synchronized int getLiveDoorLock() {
        return liveDoorLock;
    }

    public synchronized int getLiveAnyDoorOpen() {
        return liveAnyDoorOpen;
    }

    public synchronized String getRecentRapCallbackSummary() {
        if (recentRapCallbacks.isEmpty()) return "";
        StringBuilder sb = new StringBuilder(128);
        for (int i = 0; i < recentRapCallbacks.size(); i++) {
            if (i > 0) sb.append(';');
            sb.append(recentRapCallbacks.get(i));
        }
        return sb.toString();
    }

    public synchronized boolean isStandbyCurrentlyUnlimited(
            long configuredDurationMs,
            boolean effectivePlugged,
            boolean charging,
            boolean probeActive) {
        return isUnlimitedNowLocked(configuredDurationMs, effectivePlugged, charging, probeActive);
    }

    public synchronized long getRemainingStandbySec(
            long nowMs,
            long configuredDurationMs,
            long unpluggedFallbackMs,
            boolean effectivePlugged,
            boolean charging,
            boolean probeActive) {
        if (darkEnteredMs <= 0L
                || probeActive
                || isUnlimitedNowLocked(configuredDurationMs, effectivePlugged, charging, false)) {
            return -1L;
        }
        long deadline = computeOwnExpiresAtLocked(
                configuredDurationMs, unpluggedFallbackMs, effectivePlugged, charging, false);
        if (deadline <= 0L) return -1L;
        return Math.max(0L, (deadline - nowMs) / 1000L);
    }

    public synchronized long getRemainingStandbySec(
            long nowMs, long configuredDurationMs, boolean probeActive) {
        return getRemainingStandbySec(nowMs, configuredDurationMs, 0L, true, true, probeActive);
    }

    public synchronized long getExpiresAtElapsedMs(
            long configuredDurationMs,
            long unpluggedFallbackMs,
            boolean effectivePlugged,
            boolean charging,
            boolean probeActive) {
        return computeOwnExpiresAtLocked(
                configuredDurationMs, unpluggedFallbackMs, effectivePlugged, charging, probeActive);
    }

    public synchronized long getExpiresAtElapsedMs(long configuredDurationMs, boolean probeActive) {
        return getExpiresAtElapsedMs(configuredDurationMs, 0L, true, true, probeActive);
    }

    // ---- Pure-Java IG ON wake sequencing & Projection FM-fallback suppression policy ----

    public static final int MODE_CARPLAY = 115;
    public static final int MODE_ANDROID_AUTO = 116;
    public static final int AUDIO_MODE_CARPLAY = 22;
    public static final int AUDIO_MODE_ANDROID_AUTO = 23;

    /** Maximum post-wake muteAV hold while Wireless CarPlay/AA reconnects (if phone is present). */
    public static final long PROJECTION_UNMUTE_MAX_MS = 22_000L;
    /** Maximum wait for HomeWifiDaemon to bring Mode 2 SoftAP to AP_STATE_ENABLED (13) before enabling BT. */
    public static final long BT_SOFTAP_WAIT_MAX_MS = 3_000L;
    /** Maximum wait on IG ON for MICOM to step out of ADM (pwrSt==2 -> 0) before releasing PwrKeep(1). */
    public static final long PWRKEEP_STOP_WAIT_MAX_MS = 2_500L;

    public static boolean isProjectionModeOrAudio(int modeType, int micomAudioMode) {
        return modeType == MODE_CARPLAY
                || modeType == MODE_ANDROID_AUTO
                || micomAudioMode == AUDIO_MODE_CARPLAY
                || micomAudioMode == AUDIO_MODE_ANDROID_AUTO;
    }

    public static int normalizedProjectionMode(int modeType, int micomAudioMode) {
        if (modeType == MODE_CARPLAY || micomAudioMode == AUDIO_MODE_CARPLAY) {
            return MODE_CARPLAY;
        }
        if (modeType == MODE_ANDROID_AUTO || micomAudioMode == AUDIO_MODE_ANDROID_AUTO) {
            return MODE_ANDROID_AUTO;
        }
        return -1;
    }

    /**
     * Prevents MICOM dipping 2 (ADM) -> 6 (DELAY_MODE) -> 0 (ACC_ON) when {@code bcm.onIgnitionChanged(1)}
     * arrives ~0.8-1.1s before {@code pwr.onPowerStatusChanged(0)}. Releases {@code requestPwrKeepStop(1)}
     * immediately once {@code pwrSt == 0} (or {@code 1}), or after a 2.5s safety cap.
     */
    public static boolean shouldReleasePwrKeepOnIgOn(int pwrSt, long igOnSinceElapsedMs, long nowElapsedMs) {
        if (pwrSt == 0 || pwrSt == 1) return true;
        if (pwrSt != 2) return true;
        return igOnSinceElapsedMs > 0L && (nowElapsedMs - igOnSinceElapsedMs) >= PWRKEEP_STOP_WAIT_MAX_MS;
    }

    /**
     * Sequences Mode 2 SoftAP readiness ahead of Bluetooth re-enable on IG ON when Home Wi-Fi
     * manages {@code wlan0}, so the phone never begins its Bluetooth SPP/GAL projection handshake
     * right as {@code HomeWifiDaemon.restoreSoftAp(2)} bounces {@code wlan0}.
     */
    public static boolean shouldEnableBluetoothAfterWake(
            boolean waitingForHomeWifiAp,
            int apState,
            long waitStartedElapsedMs,
            long nowElapsedMs) {
        if (!waitingForHomeWifiAp) return true;
        if (apState == 13) return true;
        long maxWaitMs = (apState == 10) ? 6_500L : BT_SOFTAP_WAIT_MAX_MS;
        return waitStartedElapsedMs > 0L && (nowElapsedMs - waitStartedElapsedMs) >= maxWaitMs;
    }

    /**
     * Determines when {@link OpenLinkDaemon} should nudge Mode 2 SoftAP back on during IG ON
     * post-wake recovery. Holds off while {@code WifiStateMachine} is still in
     * {@code WIFI_AP_STATE_DISABLING (10)} (up to a 6s cap) so {@code setWifiApEnabled(true)}
     * never collides with an in-flight {@code hostapd} teardown.
     */
    public static boolean shouldNudgeSoftApDuringWakeRestore(
            int apState,
            long startedAtElapsedMs,
            long nowElapsedMs,
            long minDelayMs) {
        if (apState == 12 || apState == 13) return false;
        if (startedAtElapsedMs <= 0L) return false;
        long waitedMs = nowElapsedMs - startedAtElapsedMs;
        if (waitedMs < minDelayMs) return false;
        if (apState == 10 && waitedMs < 6_000L) return false;
        return true;
    }

    /**
     * Determines when to release {@code muteAV()} during a post-standby wireless Projection
     * reconnect window (entered strictly when CarPlay 115 or Android Auto 116 was active before
     * Dark Standby tore projection down in ADM):
     *  - Immediately once ModeManager or MicomAudioManager reports CarPlay/AA active again;
     *  - Immediately if the driver manually switches away from the post-wake fallback mode;
     *  - Cleanly at {@link #PROJECTION_UNMUTE_MAX_MS} (22s) if the driver's phone is not present.
     */
    public static boolean shouldUnmuteProjectionHold(
            int curMode,
            int curAudioMode,
            int settledFallbackMode,
            long holdStartedMs,
            long nowElapsedMs) {
        if (isProjectionModeOrAudio(curMode, curAudioMode)) {
            return true;
        }
        if (holdStartedMs <= 0L || (nowElapsedMs - holdStartedMs) >= PROJECTION_UNMUTE_MAX_MS) {
            return true;
        }
        if ((nowElapsedMs - holdStartedMs) >= 2_500L
                && settledFallbackMode > 0
                && curMode > 0
                && curMode != settledFallbackMode) {
            return true;
        }
        return false;
    }

    public static final int MAX_DARK_BT_DISABLE_RETRIES = 2;

    /**
     * Guards {@code IBluetoothManager.enable()} on wake/recovery: calling {@code enable()} a second
     * time while Android 4.4 {@code BluetoothManagerService} is already in {@code STATE_TURNING_ON (11)}
     * or {@code STATE_ON (12)} triggers a duplicate {@code handleEnable} GATT bind attempt that arms
     * {@code MESSAGE_TIMEOUT_BIND} and drops Bluetooth 60 s later mid-drive.
     */
    public static boolean shouldInvokeBluetoothEnable(int btState, int isEnabled) {
        return btState != 11 && btState != 12 && isEnabled != 1;
    }

    /** Caps Dark Standby volatile BT re-disable retries as defense-in-depth if Zygote BtStandby is absent. */
    public static boolean shouldRetryDarkBluetoothDisable(int retriesSoFar) {
        return retriesSoFar < MAX_DARK_BT_DISABLE_RETRIES;
    }

    public synchronized boolean isInDriverEntryGrace() {
        return driverEntryGraceStartMs > 0L && !driverEntryGraceExited && darkEnteredMs == 0L;
    }

    /** Maximum grace window (ms) to hold initial dark-standby-entered sync while Home Wi-Fi is "searching". */
    public static final long HOME_WIFI_ACQUIRE_GRACE_MS = 8_000L;

    /**
     * Defers cold-boot background HTTPS sync, spooled probe flushes, and non-urgent wake jobs
     * while {@code elapsedRealtimeMs < 25_000} unless Wireless Android Auto ({@code gpmStatus == 6})
     * or CarPlay ({@code dipoStat == 1}) is already connected.
     */
    public static boolean shouldDeferColdBootBackgroundWork(
            long elapsedRealtimeMs,
            int gpmStatus,
            int dipoStat) {
        if (gpmStatus == 6 || dipoStat == 1) return false;
        return elapsedRealtimeMs >= 0L && elapsedRealtimeMs < COLD_BOOT_DEFER_MS;
    }

    /**
     * Normalizes raw {@code com.hkmc.micom.tmu.getFrontDrLock()} HKMC unlock polarity
     * ({@code 0 = locked, 1 = unlocked}) into {@link DarkStandbyController}'s {@code doorLock}
     * contract ({@code 1 = locked, 0 = unlocked}, {@link #UNKNOWN} otherwise).
     */
    public static int normalizeTmuFrontDrLock(int raw) {
        if (raw == 0) return 1;
        if (raw == 1) return 0;
        return UNKNOWN;
    }

    /**
     * Holds the initial {@code dark-standby-entered} sync for up to {@code 8 s} when HMG-API
     * Home Wi-Fi is enabled and actively {@code "searching"} so garage wakes wait briefly for
     * {@code home-wifi-up} (5 GHz Wi-Fi) instead of timing out on weak indoor {@code rmnet0} LTE.
     */
    public static boolean shouldHoldInitialDarkSyncForHomeWifi(
            boolean homeWifiEnabled,
            String wifiState,
            long nowElapsedMs,
            long darkEnteredElapsedMs) {
        if (!homeWifiEnabled || !"searching".equals(wifiState)) {
            return false;
        }
        if (darkEnteredElapsedMs <= 0L || nowElapsedMs < darkEnteredElapsedMs) {
            return false;
        }
        return (nowElapsedMs - darkEnteredElapsedMs) < HOME_WIFI_ACQUIRE_GRACE_MS;
    }

    private int resolveEffectiveDoorsLocked(Signals s) {
        if (s.doorsLocked == 0 || s.doorLock == 0 || liveDoorLock == 0) return 0;
        if (s.doorsLocked == 1 || s.doorLock == 1 || liveDoorLock == 1) return 1;
        return UNKNOWN;
    }

    private int resolveEffectiveDoorOpen(Signals s) {
        if (s.doorsClosed == 0
                || s.frontDrOpen == 1
                || s.ajarSw == 1
                || s.admAjar == 1
                || s.sbcmDoor == 1
                || liveAnyDoorOpen == 1) {
            return 1;
        }
        if (s.doorsClosed == 1
                || liveAnyDoorOpen == 0
                || s.frontDrOpen == 0) {
            return 0;
        }
        return UNKNOWN;
    }

    /**
     * Returns {@code true} when MICOM is in {@code DELAY_MODE (pwrSt == 6)} with {@code ignOn == 1}
     * while all doors remain locked and closed and the panel is dark — i.e., a parked Remote Climate
     * start (Bluelink / key fob) rather than driver entry. Exits immediately once any door unlocks
     * or opens, or MICOM transitions to {@code ACC_ON (0)} / {@code LOGIC_ON (1)}.
     */
    public synchronized boolean isLockedRemoteClimateStandby(Signals s) {
        if (s == null || s.ignOn != 1 || s.pwrSt != 6) {
            return false;
        }
        if (s.blackScreen == 0) {
            return false;
        }
        int effLocked = resolveEffectiveDoorsLocked(s);
        int effOpen = resolveEffectiveDoorOpen(s);
        if (effLocked == 0 || effOpen == 1) {
            return false;
        }
        return effLocked == 1 || (!everSawIgOn && effLocked == UNKNOWN);
    }

    /** Minimum settle delay after an active Bluetooth link is observed before invoking connectPP fallback. */
    public static final long PROJECTION_BT_LINK_SETTLE_MS = 3_500L;
    /** Maximum post-wake window to watch for a Bluetooth link before retiring connectPP fallback. */
    public static final long PROJECTION_FALLBACK_MAX_WAIT_MS = 30_000L;

    /**
     * Checks whether {@code IPPManager} reports an active Bluetooth HFP/A2DP/device connection
     * compatible with {@code targetBtAddr} (rejecting zero-link wakes and household-other-phone links).
     */
    public static boolean matchesActiveProjectionBtLink(
            String targetBtAddr,
            String hfpAddr,
            String a2dp1Addr,
            String a2dp2Addr,
            String connectedAddr,
            String playingAddr,
            int btConnectWithMe,
            int btConnectWithOther) {
        String target = normalizeBtMac(targetBtAddr);
        if (target.isEmpty()) return false;
        String[] addrs = { hfpAddr, a2dp1Addr, a2dp2Addr, connectedAddr, playingAddr };
        boolean sawOtherMac = false;
        for (int i = 0; i < addrs.length; i++) {
            String m = normalizeBtMac(addrs[i]);
            if (m.isEmpty()) continue;
            if (target.equals(m)) return true;
            sawOtherMac = true;
        }
        if (sawOtherMac) return false;
        return btConnectWithMe == 1 && btConnectWithOther != 1;
    }

    /**
     * Returns {@code true} only when projection is not already up, an active Bluetooth link to the
     * target phone has been present for at least {@link #PROJECTION_BT_LINK_SETTLE_MS}, and the
     * post-wake {@code btEnabledAtMs} fallback delay has elapsed.
     */
    public static boolean shouldTriggerProjectionConnectFallback(
            boolean alreadyConnected,
            boolean hasTargetBtLink,
            long btEnabledAtMs,
            long btLinkSeenAtMs,
            long nowElapsedMs,
            long minFallbackDelayMs) {
        if (alreadyConnected || !hasTargetBtLink) return false;
        if (btEnabledAtMs <= 0L || btLinkSeenAtMs <= 0L) return false;
        if ((nowElapsedMs - btEnabledAtMs) < minFallbackDelayMs) return false;
        return (nowElapsedMs - btLinkSeenAtMs) >= PROJECTION_BT_LINK_SETTLE_MS;
    }

    private static String normalizeBtMac(String raw) {
        if (raw == null) return "";
        String s = raw.trim().toUpperCase(Locale.US);
        if (s.length() != 17 || "00:00:00:00:00:00".equals(s)) return "";
        for (int i = 0; i < 17; i++) {
            char c = s.charAt(i);
            if (i % 3 == 2) {
                if (c != ':') return "";
            } else if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'F'))) {
                return "";
            }
        }
        return s;
    }
}
