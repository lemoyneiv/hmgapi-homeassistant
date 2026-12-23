package dev.lemoyne.homeassistant;

import java.util.Locale;

/**
 * Supervised IG3 remote-climate state machine for parked Gen5W E-GMP / HKMC EVs.
 *
 * <p>IG3 network bring-up (relay modes {@code 0, 3, 1}), pre-start safety checks
 * (not READY, in Park, no BMS fault, HV SoC &ge; 20%), IG3 keepalive against stock
 * 20-second releases, driver handoff, and clean teardown sequence
 * ({@code requestImmediatelyAirCon(1,1,0,false)} &rarr; {@code (0,1,0,false)} &rarr;
 * {@code reqEVIG3Change(false)} &rarr; 1 s &rarr; {@code sendIG3RlyMode(0)} +
 * {@code requestTMUIG3DrvState(0)}) are adapted from {@code zpoon/gen5w-kilowatch}
 * (MIT License, Copyright (c) zpoon).</p>
 *
 * <p>Safety invariants:</p>
 * <ul>
 *   <li>Only invokes reviewed stock Binder services (never {@code requestStartEngine},
 *       never raw MICOM packet injection).</li>
 *   <li>Never tears down IG3 or stops the cabin blower when the driver has switched
 *       the car ON ({@code getEvReady() == 1}).</li>
 *   <li>Always releases remote climate request + IG3 on every exit path and cleans up
 *       any interrupted session flag on next daemon startup.</li>
 * </ul>
 */
public final class Ig3ClimateController {

    /** Relay modes tried in order: 0 (immediate parked wake), 3 (Bluelink climate), 1 (status refresh). */
    public static final int[] RELAY_MODES = { 0, 3, 1 };
    public static final int TEMP_MIN = 6;       // 17.0 C / 62 F
    public static final int TEMP_MAX = 26;      // 27.0 C / 82 F
    public static final int TEMP_DEFAULT = 16;  // 22.0 C / 72 F
    public static final float MIN_HV_SOC_PCT = 20.0f;
    public static final int DEFAULT_DURATION_MIN = 15;
    public static final int MAX_DURATION_MIN = 30;

    /**
     * Abstraction over Gen5W stock Binder services so the full state machine can be
     * exhaustively unit-tested off-car.
     */
    public interface CarBus {
        /** {@code IBCMService.isSupportMMCAN()} — {@code null} if unavailable. */
        Boolean isBodyBusSupported();

        /** {@code IBCMService.requestPreCranking(true)} (when MMCAN supported) + {@code requestVehicleStatusReq((byte) 1)}. */
        void sendBusWakeProbe();

        /** {@code IHEVService.getLastIGN3Status()}. */
        boolean isIg3On();

        /**
         * Brings IG3 up or down:
         * <ul>
         *   <li>{@code on=true}: {@code sendIG3RlyMode((byte) relayMode)}, {@code requestTMUIG3DrvState(1)}, {@code reqEVIG3Change(true)}</li>
         *   <li>{@code on=false}: {@code reqEVIG3Change(false)}, sleep 1 s, {@code sendIG3RlyMode((byte) 0)}, {@code requestTMUIG3DrvState(0)}</li>
         * </ul>
         */
        void setIg3(boolean on, int relayMode) throws Exception;

        /** {@code 1} if car is ON / EV_RDY, {@code 0} if OFF, {@code -1} if unreadable. */
        int getEvReady();

        /** {@code ITM_HSCANService.getGearPosition()} ({@code 0} = Park, {@code -1} = unreadable). */
        int getGearPosition();

        /** {@code ITM_HSCANService.getCfBmsFlt()} ({@code 1} = fault, {@code 0} = ok, {@code -1} = unreadable). */
        int getBmsFault();

        /** HV battery SoC percentage, or {@code Float.NaN} if unreadable. */
        float getHvSocPct();

        /** {@code ITM_HSCANService.getAirConOnOffStatus()} ({@code 1..10} = blowing, {@code 0} = off, {@code -1} = unknown). */
        int getBlowerLevel();

        /** {@code ITM_HSCANService.requestImmediatelyAirCon(1, 0, tempCode, defrost)}. */
        void sendClimateStart(int tempCode, boolean defrost) throws Exception;

        /** {@code ITM_HSCANService.requestImmediatelyAirCon(1, 1, 0, false)}. */
        void sendClimateStop() throws Exception;

        /** {@code ITM_HSCANService.requestImmediatelyAirCon(0, 1, 0, false)}. */
        void sendClimateStopEnd() throws Exception;

        /** True when MICOM power status is {@code PRESYSTEMOFF (7)} or {@code OFF (255)}. */
        boolean isSystemShuttingDown();

        /** Extend parked Home Wi-Fi / ADM keep-awake lease via daemon policy (never bypasses hmgapi.wifi). */
        void requestKeepAwakeMinutes(int minutes);

        /** Callback when climate session state or blower level changes. */
        void onClimateStateChanged(boolean running, int blowerLevel, String detail);

        /** Persists/clears crash-recovery marker indicating we asserted IG3. */
        void setPersistentIg3Flag(boolean active);

        /** True if persistent crash-recovery marker exists on disk. */
        boolean hasPersistentIg3Flag();

        void sleepMs(long ms);

        long nowMs();

        void log(String msg);
    }

    public static final class ActionResult {
        public final boolean ok;
        public final String detail;

        public ActionResult(boolean ok, String detail) {
            this.ok = ok;
            this.detail = detail == null ? "" : detail;
        }
    }

    private final CarBus bus;
    private final long stepMs;
    private final long postIg3SettleMs;
    private final long confirmTimeoutMs;
    private final long watchIntervalMs;
    private final int pollStepsPerRelay;
    private final int preconditionRetries;
    private final int stopWaitSteps;

    private final Object stateLock = new Object();
    private volatile boolean sessionActive = false;
    private volatile boolean ig3ProbeActive = false;
    private volatile boolean stopRequested = false;
    private volatile int activeRelay = RELAY_MODES[0];
    private volatile int targetTempCode = TEMP_DEFAULT;
    private volatile boolean targetDefrost = false;
    private volatile long sessionDeadlineMs = 0L;
    private volatile long sessionRemainingMs = 0L;
    private volatile String lastStatus = "idle";
    private Thread supervisorThread = null;

    public Ig3ClimateController(CarBus bus) {
        this(bus, 1000L, 2500L, 45_000L, 5000L, 7, 4, 5);
    }

    Ig3ClimateController(
            CarBus bus,
            long stepMs,
            long postIg3SettleMs,
            long confirmTimeoutMs,
            long watchIntervalMs,
            int pollStepsPerRelay,
            int preconditionRetries,
            int stopWaitSteps) {
        this.bus = bus;
        this.stepMs = Math.max(1L, stepMs);
        this.postIg3SettleMs = Math.max(0L, postIg3SettleMs);
        this.confirmTimeoutMs = Math.max(this.stepMs, confirmTimeoutMs);
        this.watchIntervalMs = Math.max(this.stepMs, watchIntervalMs);
        this.pollStepsPerRelay = Math.max(1, pollStepsPerRelay);
        this.preconditionRetries = Math.max(1, preconditionRetries);
        this.stopWaitSteps = Math.max(1, stopWaitSteps);
    }

    public static int celsiusToTempCode(double tempC) {
        if (Double.isNaN(tempC)) return TEMP_DEFAULT;
        double clamped = Math.max(17.0, Math.min(27.0, tempC));
        int code = (int) Math.round((clamped - 14.0) * 2.0);
        return Math.max(TEMP_MIN, Math.min(TEMP_MAX, code));
    }

    public static double tempCodeToCelsius(int tempCode) {
        int clamped = Math.max(TEMP_MIN, Math.min(TEMP_MAX, tempCode));
        return 14.0 + (clamped * 0.5);
    }

    public boolean isSessionActive() {
        return sessionActive;
    }

    public String getLastStatus() {
        return lastStatus;
    }

    /**
     * Cleans up any IG3 / remote-climate flag left over from an abrupt daemon stop or power cut.
     * Safe to call on startup: never touches IG3 if the car is already switched ON.
     */
    public boolean recoverInterruptedSessionIfNeeded() {
        if (!bus.hasPersistentIg3Flag()) return false;
        try {
            if (bus.getEvReady() == 1) {
                bus.log("startup recovery: car is ON, clearing stale IG3 marker without touching IG3");
                bus.setPersistentIg3Flag(false);
                return true;
            }
            bus.log("startup recovery: clearing interrupted remote-climate request & IG3");
            try { bus.sendClimateStopEnd(); } catch (Throwable ignored) {}
            try { bus.setIg3(false, 0); } catch (Throwable ignored) {}
            bus.setPersistentIg3Flag(false);
            lastStatus = "recovered_on_boot";
            return true;
        } catch (Throwable t) {
            bus.log("startup recovery error: " + shortWhy(t));
            try { bus.setPersistentIg3Flag(false); } catch (Throwable ignored) {}
            return false;
        }
    }

    /**
     * Starts parked remote climate using the IG3 bring-up sequence (or updates settings if a
     * supervised session is already active, or sends direct HSCAN start when car is already ON).
     */
    public ActionResult startClimate(double tempC, boolean defrost, int requestedDurationMin) {
        final int tempCode = celsiusToTempCode(tempC);
        final int durationMin = requestedDurationMin > 0
                ? Math.max(1, Math.min(MAX_DURATION_MIN, requestedDurationMin))
                : DEFAULT_DURATION_MIN;

        synchronized (stateLock) {
            if (sessionActive) {
                targetTempCode = tempCode;
                targetDefrost = defrost;
                long durMs = durationMin * 60_000L;
                sessionDeadlineMs = bus.nowMs() + durMs;
                sessionRemainingMs = durMs;
                try {
                    bus.requestKeepAwakeMinutes(durationMin + 5);
                    bus.sendClimateStart(tempCode, defrost);
                    String detail = String.format(
                            Locale.US,
                            "climate updated (temp=%.1fC, code=%d, defrost=%s, max=%dm)",
                            Double.valueOf(tempCodeToCelsius(tempCode)),
                            Integer.valueOf(tempCode),
                            Boolean.valueOf(defrost),
                            Integer.valueOf(durationMin));
                    lastStatus = detail;
                    bus.log(detail);
                    return new ActionResult(true, detail);
                } catch (Throwable t) {
                    String err = "climate update failed: " + shortWhy(t);
                    bus.log(err);
                    return new ActionResult(false, err);
                }
            }
            if (ig3ProbeActive) {
                return new ActionResult(false, "climate start already in progress");
            }
            ig3ProbeActive = true;
            stopRequested = false;
        }

        boolean ig3Asserted = false;
        boolean handoffCarOn = false;
        try {
            // Fast path: car is already switched ON -> send direct climate request, never touch IG3.
            if (bus.getEvReady() == 1) {
                bus.sendClimateStart(tempCode, defrost);
                String detail = String.format(
                        Locale.US,
                        "car already ON: direct HSCAN start sent (temp=%.1fC, defrost=%s, IG3 untouched)",
                        Double.valueOf(tempCodeToCelsius(tempCode)),
                        Boolean.valueOf(defrost));
                lastStatus = detail;
                bus.log(detail);
                return new ActionResult(true, detail);
            }

            if (bus.isSystemShuttingDown()) {
                return new ActionResult(false, "head unit is shutting down");
            }

            bus.requestKeepAwakeMinutes(durationMin + 5);
            bus.setPersistentIg3Flag(true);
            ig3Asserted = true;

            String openErr = openIg3();
            if (openErr != null) {
                lastStatus = "start_failed: " + openErr;
                bus.log("start aborted: " + openErr);
                return new ActionResult(false, openErr);
            }

            String preErr = verifyPreconditions();
            if (preErr != null) {
                if ("CAR_ALREADY_ON".equals(preErr)) {
                    handoffCarOn = true;
                    bus.sendClimateStart(tempCode, defrost);
                    String detail = String.format(
                            Locale.US,
                            "car switched ON during wake: direct HSCAN start sent (temp=%.1fC, IG3 untouched)",
                            Double.valueOf(tempCodeToCelsius(tempCode)));
                    lastStatus = detail;
                    bus.log(detail);
                    return new ActionResult(true, detail);
                }
                lastStatus = "start_blocked: " + preErr;
                bus.log("start blocked: " + preErr);
                return new ActionResult(false, preErr);
            }

            if (stopRequested || bus.isSystemShuttingDown()) {
                return new ActionResult(false, "stopped before climate start");
            }

            // Send climate start and launch background supervisor
            targetTempCode = tempCode;
            targetDefrost = defrost;
            long durMs = durationMin * 60_000L;
            sessionDeadlineMs = bus.nowMs() + durMs;
            sessionRemainingMs = durMs;

            bus.sendClimateStart(tempCode, defrost);
            float soc = bus.getHvSocPct();
            int initialBlower = bus.getBlowerLevel();
            final String startDetail = String.format(
                    Locale.US,
                    "IG3 active (relay=%d, soc=%.0f%%), climate started (temp=%.1fC, defrost=%s, max=%dm)",
                    Integer.valueOf(activeRelay),
                    Double.valueOf(Float.isNaN(soc) ? -1.0 : soc),
                    Double.valueOf(tempCodeToCelsius(tempCode)),
                    Boolean.valueOf(defrost),
                    Integer.valueOf(durationMin));

            synchronized (stateLock) {
                sessionActive = true;
                ig3ProbeActive = false;
                lastStatus = startDetail;
                Thread t = new Thread(new Runnable() {
                    @Override
                    public void run() {
                        runSupervisorLoop();
                    }
                }, "HmgHaClimateRun");
                t.setDaemon(true);
                supervisorThread = t;
                t.start();
            }
            bus.onClimateStateChanged(true, Math.max(0, initialBlower), startDetail);
            bus.log(startDetail);
            ig3Asserted = false; // ownership transferred to supervisor thread
            return new ActionResult(true, startDetail);
        } catch (Throwable t) {
            String err = "climate start error: " + shortWhy(t);
            lastStatus = err;
            bus.log(err);
            return new ActionResult(false, err);
        } finally {
            synchronized (stateLock) {
                ig3ProbeActive = false;
            }
            if (ig3Asserted) {
                if (handoffCarOn) {
                    try { bus.setPersistentIg3Flag(false); } catch (Throwable ignored) {}
                } else {
                    teardownSession(false, false, "start_aborted");
                }
            }
        }
    }

    /**
     * Stops an active remote climate session (or cancels an in-flight IG3 probe) and releases IG3.
     */
    public ActionResult stopClimate() {
        Thread toJoin;
        boolean hadSession;
        boolean hadProbe;
        synchronized (stateLock) {
            stopRequested = true;
            hadSession = sessionActive;
            hadProbe = ig3ProbeActive;
            toJoin = supervisorThread;
            if (toJoin != null) {
                toJoin.interrupt();
            }
        }

        if (hadSession && toJoin != null) {
            try {
                toJoin.join(Math.max(15_000L, (stopWaitSteps + 3) * stepMs));
            } catch (InterruptedException ignored) {}
            return new ActionResult(true, "climate stopped and IG3 released (" + lastStatus + ")");
        }

        if (hadProbe) {
            return new ActionResult(true, "cancelled in-flight IG3 climate start");
        }

        // No active supervised session: still honor explicit stop request safely
        try {
            boolean carOn = (bus.getEvReady() == 1);
            bus.sendClimateStop();
            try { bus.sendClimateStopEnd(); } catch (Throwable ignored) {}
            if (!carOn && bus.hasPersistentIg3Flag()) {
                try { bus.setIg3(false, 0); } catch (Throwable ignored) {}
                try { bus.setPersistentIg3Flag(false); } catch (Throwable ignored) {}
                lastStatus = "stopped_with_ig3_cleanup";
                bus.onClimateStateChanged(false, 0, lastStatus);
                return new ActionResult(true, "climate stopped and stale IG3 released");
            }
            lastStatus = carOn ? "stopped_car_on" : "stopped_idle";
            bus.onClimateStateChanged(false, 0, lastStatus);
            return new ActionResult(true, carOn
                    ? "direct HSCAN climate stop sent (car ON, IG3 untouched)"
                    : "direct HSCAN climate stop sent");
        } catch (Throwable t) {
            String err = "climate stop error: " + shortWhy(t);
            bus.log(err);
            return new ActionResult(false, err);
        }
    }

    /** Waits for the active supervisor thread to finish (used by tests and shutdown hooks). */
    public void awaitSupervisorForTest(long timeoutMs) {
        Thread t;
        synchronized (stateLock) {
            t = supervisorThread;
        }
        if (t != null) {
            try { t.join(timeoutMs); } catch (InterruptedException ignored) {}
        }
    }

    private String openIg3() {
        if (bus.isIg3On()) {
            activeRelay = RELAY_MODES[0];
            bus.log("IG3 already ON; taking over with relay mode " + activeRelay);
            try {
                bus.setIg3(true, activeRelay);
            } catch (Throwable t) {
                return "failed to latch IG3: " + shortWhy(t);
            }
            if (postIg3SettleMs > 0L) {
                bus.sleepMs(Math.min(1000L, postIg3SettleMs));
            }
            return null;
        }

        Boolean bodyUp = bus.isBodyBusSupported();
        bus.log("probing IG3 wake (MMCAN supported=" + bodyUp + ")");
        try {
            bus.sendBusWakeProbe();
        } catch (Throwable t) {
            bus.log("BCM bus wake probe notice: " + shortWhy(t));
        }
        bus.sleepMs(stepMs);

        for (int r = 0; r < RELAY_MODES.length; r++) {
            int mode = RELAY_MODES[r];
            activeRelay = mode;
            if (stopRequested || bus.isSystemShuttingDown()) {
                return "stopped during IG3 wake";
            }
            if (r > 0 && !Boolean.TRUE.equals(bus.isBodyBusSupported())) {
                try { bus.sendBusWakeProbe(); } catch (Throwable ignored) {}
            }
            try {
                bus.setIg3(true, mode);
            } catch (Throwable t) {
                bus.log("setIg3(true, " + mode + ") error: " + shortWhy(t));
            }
            for (int s = 0; s < pollStepsPerRelay; s++) {
                bus.sleepMs(stepMs);
                if (stopRequested || bus.isSystemShuttingDown()) {
                    return "stopped during IG3 wake";
                }
                if (bus.isIg3On()) {
                    bus.log("IG3 came ON with relay mode " + mode + " after " + (s + 1) + " step(s)");
                    if (postIg3SettleMs > 0L) {
                        bus.sleepMs(postIg3SettleMs);
                    }
                    return null;
                }
            }
        }
        return "car CAN bus asleep (IG3 did not wake across relay modes 0, 3, 1)";
    }

    private String verifyPreconditions() {
        String lastIssue = "CAN signals unreadable";
        for (int i = 0; i < preconditionRetries; i++) {
            if (stopRequested || bus.isSystemShuttingDown()) {
                return "stopped before preconditions passed";
            }
            int ready = bus.getEvReady();
            if (ready == 1) return "CAR_ALREADY_ON";
            int gear = bus.getGearPosition();
            int fault = bus.getBmsFault();
            float soc = bus.getHvSocPct();

            if (ready != 0) {
                lastIssue = "cannot confirm car is OFF (evReady=" + ready + ")";
            } else if (gear != 0) {
                lastIssue = "car is not in Park (gear=" + gear + ")";
            } else if (fault == 1) {
                lastIssue = "BMS fault active";
            } else if (Float.isNaN(soc)) {
                lastIssue = "HV battery SoC unreadable";
            } else if (soc < MIN_HV_SOC_PCT) {
                lastIssue = String.format(Locale.US, "HV battery %.0f%% is below %.0f%% floor",
                        Double.valueOf(soc), Double.valueOf(MIN_HV_SOC_PCT));
            } else {
                return null;
            }
            if (i + 1 < preconditionRetries) {
                bus.sleepMs(stepMs);
            }
        }
        return lastIssue;
    }

    private boolean keepIg3Alive() {
        if (bus.isIg3On()) return true;
        bus.log("IG3 dropped during session; re-asserting relay mode " + activeRelay);
        try {
            bus.setIg3(true, activeRelay);
        } catch (Throwable t) {
            bus.log("IG3 re-assert error: " + shortWhy(t));
        }
        return false;
    }

    private static boolean isBlowing(int blowerLevel) {
        return blowerLevel >= 1 && blowerLevel <= 10;
    }

    private void runSupervisorLoop() {
        boolean driving = false;
        String exitReason = "completed";
        try {
            // Phase A: confirm cabin blower starts within confirmTimeoutMs
            boolean confirmed = isBlowing(bus.getBlowerLevel());
            boolean lostNetwork = false;
            long waited = 0L;
            long confirmStep = Math.min(2000L, Math.max(stepMs, confirmTimeoutMs / 4L));
            while (!confirmed && waited < confirmTimeoutMs && !stopRequested && !bus.isSystemShuttingDown()) {
                bus.sleepMs(confirmStep);
                waited += confirmStep;
                if (stopRequested) {
                    exitReason = "stopped_before_blower_start";
                    break;
                }
                if (bus.getEvReady() == 1) {
                    driving = true;
                    exitReason = "driver_turned_car_on";
                    break;
                }
                int b = bus.getBlowerLevel();
                if (isBlowing(b)) {
                    confirmed = true;
                    bus.log("blower confirmed at level " + b);
                    bus.onClimateStateChanged(true, b, "running (blower " + b + ")");
                    break;
                }
                if (!keepIg3Alive()) {
                    lostNetwork = true;
                } else if (lostNetwork) {
                    lostNetwork = false;
                    bus.log("IG3 restored during confirm; re-sending climate start");
                    try { bus.sendClimateStart(targetTempCode, targetDefrost); } catch (Throwable ignored) {}
                }
            }

            if (!confirmed && !driving && !stopRequested) {
                exitReason = bus.isSystemShuttingDown() ? "head_unit_shutting_down" : "blower_did_not_start";
                bus.log("climate supervisor exiting: " + exitReason);
            } else if (confirmed) {
                // Phase B: supervise running climate until timeout, stop, driver takeover, low HV SoC, or early stop
                int offChecks = 0;
                while (!stopRequested && !bus.isSystemShuttingDown()
                        && sessionRemainingMs > 0L && bus.nowMs() < sessionDeadlineMs) {
                    bus.sleepMs(watchIntervalMs);
                    sessionRemainingMs -= watchIntervalMs;
                    if (stopRequested) {
                        exitReason = "stopped_by_user";
                        break;
                    }
                    if (bus.isSystemShuttingDown()) {
                        exitReason = "head_unit_shutting_down";
                        break;
                    }
                    if (bus.getEvReady() == 1) {
                        driving = true;
                        exitReason = "driver_turned_car_on";
                        break;
                    }
                    float soc = bus.getHvSocPct();
                    if (!Float.isNaN(soc) && soc < MIN_HV_SOC_PCT) {
                        exitReason = String.format(Locale.US, "hv_soc_below_%.0f", Double.valueOf(MIN_HV_SOC_PCT));
                        break;
                    }
                    keepIg3Alive();
                    int b = bus.getBlowerLevel();
                    if (isBlowing(b)) {
                        offChecks = 0;
                        bus.onClimateStateChanged(true, b, "running (blower " + b + ")");
                    } else {
                        offChecks++;
                        if (offChecks >= 3) {
                            exitReason = "car_ended_climate_early";
                            break;
                        }
                    }
                }
                if ("completed".equals(exitReason) && !stopRequested && !driving) {
                    exitReason = "duration_elapsed";
                }
            }
        } catch (Throwable t) {
            exitReason = "supervisor_err: " + shortWhy(t);
            bus.log("climate supervisor error: " + shortWhy(t));
        } finally {
            teardownSession(true, driving, exitReason);
            synchronized (stateLock) {
                sessionActive = false;
                supervisorThread = null;
                lastStatus = exitReason;
            }
        }
    }

    private void teardownSession(boolean asked, boolean driving, String exitReason) {
        if (asked) {
            if (!driving) {
                try {
                    bus.sendClimateStop();
                    for (int i = 0; i < stopWaitSteps && isBlowing(bus.getBlowerLevel()); i++) {
                        bus.sleepMs(stepMs);
                    }
                } catch (Throwable t) {
                    bus.log("teardown sendClimateStop error: " + shortWhy(t));
                }
            }
            try {
                bus.sendClimateStopEnd();
            } catch (Throwable t) {
                bus.log("teardown sendClimateStopEnd error: " + shortWhy(t));
            }
        }
        if (!driving) {
            try {
                bus.setIg3(false, 0);
            } catch (Throwable t) {
                bus.log("teardown setIg3(false) error: " + shortWhy(t));
            }
        } else {
            bus.log("driver took over car; cleared remote request and left IG3/HVAC running");
        }
        try {
            bus.setPersistentIg3Flag(false);
        } catch (Throwable ignored) {}
        try {
            bus.onClimateStateChanged(false, 0, exitReason);
        } catch (Throwable ignored) {}
        bus.log("climate teardown complete (" + exitReason + ")");
    }

    private static String shortWhy(Throwable t) {
        Throwable cur = t;
        while (cur.getCause() != null) cur = cur.getCause();
        String msg = cur.getMessage();
        return cur.getClass().getSimpleName() + (msg == null || msg.isEmpty() ? "" : ": " + msg);
    }
}
