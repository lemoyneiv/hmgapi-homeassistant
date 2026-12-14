package dev.lemoyne.homeassistant;

import org.json.JSONObject;

/**
 * Pure-Java parked Dark Standby peer-lease policy and service-wake throttle for
 * {@code hmgapi-homeassistant}.
 *
 * <p>Delegates physical {@code IMicomPowerService.requestPwrKeepStart/Stop(1)} and display
 * blanking exclusively to HMG-API's {@code hmgapi.wifi} daemon via
 * {@code /data/hmgapi/public/openlink-keepawake.json} so two root daemons never fight over
 * MICOM power latches or prematurely blank the LCD while the driver is still seated in
 * stock Retained Accessory Power ({@code ADM}).</p>
 */
public final class HaKeepAwakePolicy {

    public static final long HOME_ACQUIRE_TIMEOUT_MS = 120_000L;
    public static final long HOME_ACQUIRE_HARD_CAP_MS = 150_000L;
    public static final long HOME_RECONNECT_TIMEOUT_MS = 180_000L;
    public static final long HMG_LEASE_FRESH_MS = 25_000L;
    public static final long LEASE_REFRESH_INTERVAL_MS = 5_000L;

    public static final long SERVICE_WAKE_BOOT_RUNWAY_MS = 30_000L;
    public static final long SERVICE_WAKE_STALE_MS = 45_000L;

    public static final class Decision {
        public final boolean active;
        public final boolean unlimited;
        public final boolean cutBy12v;
        public final boolean awayFromHome;
        public final boolean sleepRequested;
        public final boolean expiredLatch;
        public final String reason;
        public final long remainingMs;

        public Decision(
                boolean active,
                boolean unlimited,
                boolean cutBy12v,
                boolean awayFromHome,
                boolean sleepRequested,
                boolean expiredLatch,
                String reason,
                long remainingMs) {
            this.active = active;
            this.unlimited = unlimited;
            this.cutBy12v = cutBy12v;
            this.awayFromHome = awayFromHome;
            this.sleepRequested = sleepRequested;
            this.expiredLatch = expiredLatch;
            this.reason = reason == null ? "idle" : reason;
            this.remainingMs = Math.max(0L, remainingMs);
        }
    }

    private HaKeepAwakePolicy() {}

    public static long parseKeepAwakeChoiceMs(String choice) {
        if ("10m".equals(choice)) return 10L * 60_000L;
        if ("30m".equals(choice)) return 30L * 60_000L;
        if ("60m".equals(choice)) return 60L * 60_000L;
        if ("sync_only".equals(choice)) return 3L * 60_000L;
        return 20L * 60_000L;
    }

    public static Decision evaluate(
            long nowElapsed,
            long parkedSinceElapsed,
            boolean modEnabled,
            boolean carIgnOn,
            boolean openLinkEnabled,
            int pwrSt,
            boolean prepOff,
            int soc12v,
            int min12vFloor,
            String keepChoice,
            boolean liveCharging,
            boolean homeWifiUp,
            boolean everHomeWifiUpThisPark,
            long homeWifiLostSinceElapsed,
            boolean hmgWifiOwnActive,
            boolean manualSleepRequested,
            long manualStayAwakeUntilElapsed,
            boolean syncCompletedThisPark,
            long syncCompletedAtElapsed,
            boolean alreadyExpiredThisPark) {
        return evaluate(
                nowElapsed,
                parkedSinceElapsed,
                modEnabled,
                carIgnOn,
                openLinkEnabled,
                pwrSt,
                prepOff,
                soc12v,
                min12vFloor,
                keepChoice,
                liveCharging,
                homeWifiUp,
                everHomeWifiUpThisPark,
                homeWifiLostSinceElapsed,
                hmgWifiOwnActive,
                false,
                manualSleepRequested,
                manualStayAwakeUntilElapsed,
                syncCompletedThisPark,
                syncCompletedAtElapsed,
                alreadyExpiredThisPark);
    }

    public static Decision evaluate(
            long nowElapsed,
            long parkedSinceElapsed,
            boolean modEnabled,
            boolean carIgnOn,
            boolean openLinkEnabled,
            int pwrSt,
            boolean prepOff,
            int soc12v,
            int min12vFloor,
            String keepChoice,
            boolean liveCharging,
            boolean homeWifiUp,
            boolean everHomeWifiUpThisPark,
            long homeWifiLostSinceElapsed,
            boolean hmgWifiOwnActive,
            boolean hmgWifiAwayFromHome,
            boolean manualSleepRequested,
            long manualStayAwakeUntilElapsed,
            boolean syncCompletedThisPark,
            long syncCompletedAtElapsed,
            boolean alreadyExpiredThisPark) {
        if (!modEnabled) {
            return new Decision(false, false, false, false, false, false, "disabled", 0L);
        }
        if (carIgnOn) {
            return new Decision(false, false, false, false, false, false, "ig_on", 0L);
        }
        if (openLinkEnabled) {
            return new Decision(false, false, false, false, false, false, "openlink_yield", 0L);
        }
        if (prepOff || pwrSt == 7 || pwrSt == 255) {
            return new Decision(false, false, false, false, false, true, "system_off", 0L);
        }
        if (soc12v > 0 && soc12v < min12vFloor) {
            return new Decision(false, false, true, false, false, true, "low_12v", 0L);
        }
        if (manualSleepRequested) {
            return new Decision(false, false, false, false, true, true, "ha_sleep", 0L);
        }

        long parkedElapsed = parkedSinceElapsed > 0L ? Math.max(0L, nowElapsed - parkedSinceElapsed) : 0L;
        if (!homeWifiUp) {
            boolean away;
            if (everHomeWifiUpThisPark) {
                away = !liveCharging
                        && homeWifiLostSinceElapsed > 0L
                        && (nowElapsed - homeWifiLostSinceElapsed) >= HOME_RECONNECT_TIMEOUT_MS;
            } else {
                away = hmgWifiAwayFromHome
                        || (parkedElapsed >= HOME_ACQUIRE_TIMEOUT_MS
                                && (parkedElapsed >= HOME_ACQUIRE_HARD_CAP_MS || !hmgWifiOwnActive));
            }
            if (away) {
                return new Decision(false, false, false, true, false, true, "away_from_home", 0L);
            }
        }

        if (alreadyExpiredThisPark) {
            return new Decision(false, false, false, false, false, true, "expired", 0L);
        }

        if (nowElapsed < manualStayAwakeUntilElapsed) {
            return new Decision(true, false, false, false, false, false,
                    "ha_stay_awake", manualStayAwakeUntilElapsed - nowElapsed);
        }
        if (liveCharging) {
            return new Decision(true, true, false, false, false, false,
                    "actively_charging", 0L);
        }
        if ("sync_only".equals(keepChoice)) {
            if (!syncCompletedThisPark && parkedElapsed < 180_000L) {
                return new Decision(true, false, false, false, false, false,
                        "sync_pending", 180_000L - parkedElapsed);
            }
            if (syncCompletedThisPark && (nowElapsed - syncCompletedAtElapsed) < 30_000L) {
                long elapsedSinceSync = Math.max(0L, nowElapsed - syncCompletedAtElapsed);
                return new Decision(true, false, false, false, false, false,
                        "sync_grace", 30_000L - elapsedSinceSync);
            }
            return new Decision(false, false, false, false, false, true, "expired", 0L);
        }

        long windowMs = parseKeepAwakeChoiceMs(keepChoice);
        if (parkedElapsed < windowMs) {
            return new Decision(true, false, false, false, false, false,
                    "arrival_window", windowMs - parkedElapsed);
        }
        return new Decision(false, false, false, false, false, true, "expired", 0L);
    }

    public static JSONObject buildPeerLeaseJson(
            String bootId,
            long nowElapsed,
            Decision d,
            boolean pluggedIn,
            boolean charging,
            int soc12v) throws Exception {
        boolean active = d != null && d.active;
        boolean unlimited = active && d.unlimited;
        boolean cut12v = d != null && d.cutBy12v;
        boolean sleepReq = d != null && d.sleepRequested;
        long remMs = (active && !unlimited) ? d.remainingMs : 0L;
        long expiresAt = (active && !unlimited) ? (nowElapsed + remMs) : 0L;
        int remSec = !active ? 0 : (unlimited ? -1 : (int) ((remMs + 999L) / 1000L));

        JSONObject o = new JSONObject();
        o.put("bootId", bootId == null ? "" : bootId.trim());
        o.put("peer", "hmgapi-homeassistant");
        o.put("delegatedPlatformControl", true);
        o.put("active", active);
        o.put("unlimited", unlimited);
        o.put("cutBy12vFloor", cut12v);
        o.put("sleepRequested", sleepReq);
        o.put("flushingFinalSync", false);
        o.put("expiresAtElapsedMs", expiresAt);
        o.put("remainingSec", remSec);
        o.put("updatedAtElapsedMs", nowElapsed);
        o.put("holdPower", active);
        o.put("pluggedIn", pluggedIn);
        o.put("charging", charging);
        o.put("soc12v", soc12v);
        o.put("reason", d != null ? d.reason : "idle");
        return o;
    }

    public static boolean isHmgKeepAwakeFreshActive(
            String rawJson,
            String curBootId,
            long nowElapsed,
            boolean checkEffective) {
        if (rawJson == null || rawJson.trim().isEmpty()) return false;
        try {
            JSONObject o = new JSONObject(rawJson);
            String fBoot = o.optString("bootId", "").trim();
            String cBoot = curBootId == null ? "" : curBootId.trim();
            if (!cBoot.isEmpty() && !fBoot.isEmpty() && !cBoot.equals(fBoot)) {
                return false;
            }
            long upd = o.optLong("updatedAtElapsedMs", 0L);
            if (upd > 0L && Math.abs(nowElapsed - upd) > HMG_LEASE_FRESH_MS) {
                return false;
            }
            if (checkEffective && o.has("effectiveActive")) {
                return o.optBoolean("effectiveActive", false);
            }
            return o.optBoolean("active", false);
        } catch (Throwable ignored) {
            return false;
        }
    }

    public static boolean isHmgKeepAwakeFreshAwayFromHome(
            String rawJson,
            String curBootId,
            long nowElapsed) {
        if (rawJson == null || rawJson.trim().isEmpty()) return false;
        try {
            JSONObject o = new JSONObject(rawJson);
            String fBoot = o.optString("bootId", "").trim();
            String cBoot = curBootId == null ? "" : curBootId.trim();
            if (!cBoot.isEmpty() && !fBoot.isEmpty() && !cBoot.equals(fBoot)) {
                return false;
            }
            long upd = o.optLong("updatedAtElapsedMs", 0L);
            if (upd > 0L && Math.abs(nowElapsed - upd) > HMG_LEASE_FRESH_MS) {
                return false;
            }
            return o.optBoolean("awayFromHome", false);
        } catch (Throwable ignored) {
            return false;
        }
    }

    public static boolean shouldWakeAppService(
            long nowElapsed,
            long lastWakeElapsed,
            long lastServiceContactElapsed,
            boolean bootCompleted) {
        if (!bootCompleted || nowElapsed < SERVICE_WAKE_BOOT_RUNWAY_MS) {
            return false;
        }
        if (lastWakeElapsed > 0L && (nowElapsed - lastWakeElapsed) < SERVICE_WAKE_STALE_MS) {
            return false;
        }
        return lastServiceContactElapsed <= 0L
                || (nowElapsed - lastServiceContactElapsed) >= SERVICE_WAKE_STALE_MS;
    }
}
