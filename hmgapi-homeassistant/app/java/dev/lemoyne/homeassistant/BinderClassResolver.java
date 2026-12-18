package dev.lemoyne.homeassistant;

import java.io.File;
import java.lang.reflect.Field;
import java.util.HashMap;
import java.util.Map;

/**
 * Resolves Gen5W system and extension framework AIDL stub classes (such as
 * {@code com.hkmc.telematics.hscan.tm_interface.ITM_HSCANService$Stub} in
 * {@code /system/framework/com.hkmc.ext.hcan.jar} / {@code .odex} and
 * {@code /system/framework/com.infobank.jar}) that sit outside {@code $BOOTCLASSPATH},
 * plus proven GEN3 E-GMP ({@code 260507}) {@code com.hkmc.micom.hev} / {@code tm_hscan_service}
 * signal decoders.
 */
public final class BinderClassResolver {

    public static final String[] DEFAULT_EXT_FRAMEWORK_JARS = {
        "/system/framework/com.hkmc.ext.hcan.jar",
        "/system/framework/com.infobank.jar",
        "/system/framework/automotive.jar",
        "/system/framework/automotive-service.jar"
    };

    public static final String FALLBACK_DEX_PATH =
            "/system/framework/com.hkmc.ext.hcan.jar:/system/framework/com.infobank.jar";

    private static ClassLoader cachedExtLoader;
    private static boolean extLoaderInitialized;
    private static final Map<String, Integer> cachedHevFlags = new HashMap<String, Integer>();

    private BinderClassResolver() {}

    /**
     * Builds a colon-separated {@code dexPath} from candidate framework {@code .jar}
     * (or paired {@code .odex}) files present on disk, falling back to
     * {@link #FALLBACK_DEX_PATH} if none match locally.
     */
    public static String buildDexPath(String[] candidateJarPaths) {
        if (candidateJarPaths == null || candidateJarPaths.length == 0) {
            return FALLBACK_DEX_PATH;
        }
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < candidateJarPaths.length; i++) {
            String p = candidateJarPaths[i];
            if (p == null || p.isEmpty()) continue;
            File jar = new File(p);
            File odex = p.endsWith(".jar")
                    ? new File(p.substring(0, p.length() - 4) + ".odex")
                    : null;
            if (jar.isFile() || (odex != null && odex.isFile())) {
                if (sb.length() > 0) sb.append(File.pathSeparatorChar);
                sb.append(p);
            }
        }
        return sb.length() > 0 ? sb.toString() : FALLBACK_DEX_PATH;
    }

    /**
     * Lazily constructs and caches a {@code dalvik.system.PathClassLoader} over Gen5W's
     * extension framework jars ({@code com.hkmc.ext.hcan.jar}, {@code com.infobank.jar}, etc.).
     */
    public static synchronized ClassLoader getExtFrameworkClassLoader() {
        if (extLoaderInitialized) {
            return cachedExtLoader;
        }
        extLoaderInitialized = true;
        try {
            String dexPath = buildDexPath(DEFAULT_EXT_FRAMEWORK_JARS);
            ClassLoader parent = BinderClassResolver.class.getClassLoader();
            if (parent == null) {
                parent = ClassLoader.getSystemClassLoader();
            }
            Class<?> pcl = Class.forName("dalvik.system.PathClassLoader");
            cachedExtLoader = (ClassLoader) pcl
                    .getConstructor(String.class, ClassLoader.class)
                    .newInstance(dexPath, parent);
        } catch (Throwable ignored) {
            cachedExtLoader = null;
        }
        return cachedExtLoader;
    }

    /**
     * Resolves {@code className} via the default classloader first, falling back to
     * {@code fallbackLoader} when {@link ClassNotFoundException} occurs.
     */
    public static Class<?> resolveClass(String className, ClassLoader fallbackLoader)
            throws ClassNotFoundException {
        try {
            return Class.forName(className);
        } catch (ClassNotFoundException first) {
            if (fallbackLoader != null) {
                return Class.forName(className, true, fallbackLoader);
            }
            throw first;
        }
    }

    public static Class<?> resolveFrameworkClass(String className) throws ClassNotFoundException {
        return resolveClass(className, getExtFrameworkClassLoader());
    }

    /**
     * Resolves a {@code com.hkmc.hev.HEVManager$HEVFlag} integer constant by field name,
     * falling back to the proven NEEV {@code 260507} flag constant if absent.
     */
    public static synchronized int resolveHevFlag(String fieldName, int fallback260507) {
        if (fieldName == null || fieldName.isEmpty()) {
            return fallback260507;
        }
        Integer cached = cachedHevFlags.get(fieldName);
        if (cached != null) {
            return cached.intValue();
        }
        int val = fallback260507;
        try {
            Class<?> cls = resolveFrameworkClass("com.hkmc.hev.HEVManager$HEVFlag");
            Field f = cls.getField(fieldName);
            Object v = f.get(null);
            if (v instanceof Integer) {
                val = ((Integer) v).intValue();
            }
        } catch (Throwable ignored) {}
        cachedHevFlags.put(fieldName, Integer.valueOf(val));
        return val;
    }

    /** HEV {@code DISPLAY_SOC} (0x19): 0.5% steps (1..200 -> 0.5..100.0%), or HSCAN >0 fallback. */
    public static float decodeHevDisplaySoc(int hevRaw, float hscanFallbackPct) {
        if (hevRaw > 0 && hevRaw <= 200) {
            return hevRaw * 0.5f;
        }
        if (!Float.isNaN(hscanFallbackPct) && hscanFallbackPct > 0f && hscanFallbackPct <= 100f) {
            return hscanFallbackPct;
        }
        return Float.NaN;
    }

    /** HEV {@code ENERGYMAP_1000MS} (0x31): 2 Wh/unit (1..60000 -> kWh), ignoring 0 and 0xFFFF. */
    public static float decodeHevRemainingEnergyKwh(int energyMapRaw) {
        if (energyMapRaw > 0 && energyMapRaw < 0xFFFF && energyMapRaw <= 60000) {
            return (energyMapRaw * 2) / 1000.0f;
        }
        return Float.NaN;
    }

    /**
     * Decodes AC/DC target SoC percentage (50..100%) from either HSCAN direct percent
     * or HEV {@code TARGET_SOC_SLOW}/{@code TARGET_SOC_QUICK} (0x22/0x23, 0.5% steps: 100..200).
     */
    public static int decodeTargetSocPercent(int hscanPct, int hevRaw) {
        if (hscanPct >= 50 && hscanPct <= 100) {
            return hscanPct;
        }
        if (hevRaw >= 100 && hevRaw <= 200) {
            return Math.round(hevRaw * 0.5f);
        }
        if (hevRaw >= 50 && hevRaw < 100) {
            return hevRaw;
        }
        return -1;
    }

    /**
     * Resolves estimated EV driving range (km) across real-time DTE, AVN eco DTE,
     * and climate-off DTE fallback (used while parked/charging when real-time DTE is 0).
     */
    public static int decodeEstimatedRangeKm(int realTimeKm, int ecoAvnKm, float airConOffKm) {
        if (realTimeKm > 0 && realTimeKm < 2000) {
            return realTimeKm;
        }
        if (ecoAvnKm > 0 && ecoAvnKm < 2000) {
            return ecoAvnKm;
        }
        if (!Float.isNaN(airConOffKm) && airConOffKm > 0f && airConOffKm < 2000f) {
            return Math.round(airConOffKm);
        }
        return -1;
    }

    /**
     * Decodes EV driving range from {@code com.hkmc.micom.hev} {@code ELECTRIC_DTE} (0x09, invalid=1023)
     * or {@code TOTAL_DTE} (0x0b, invalid=4095), converting miles -> km when {@code TRIP_UNIT} == 2.
     */
    public static int decodeHevDteKm(int electricDte, int totalDte, int tripUnit) {
        int raw = -1;
        if (electricDte > 0 && electricDte < 1023) {
            raw = electricDte;
        } else if (totalDte > 0 && totalDte < 4095) {
            raw = totalDte;
        }
        if (raw <= 0) {
            return -1;
        }
        if (tripUnit == 2) {
            return Math.round(raw * 1.609344f);
        }
        return raw;
    }

    /**
     * Authoritative cabin ignition check for E-GMP Gen5W head units:
     * when {@code com.hkmc.micom.power.getPowerStatus()} ({@code pwrSt >= 0}) is available,
     * only {@code POWER_ON (0)} and {@code ACC_ON (1)} count as cabin ignition ON.
     * In {@code ADM (2)}, {@code BOOT (5)}, {@code DELAY_MODE (6)}, {@code PRE_SYSTEM_OFF (7)},
     * and {@code OFF (255)}, {@code com.hkmc.micom.bcm.getIGNStatus()} can report {@code true}
     * whenever the E-GMP IG3 rail is energized (charging, 12V LDC maintenance, or dark standby),
     * so {@code bcmIgn} is used strictly as a fallback when {@code pwrSt < 0}.
     */
    public static boolean isCabinIgnitionOn(int pwrSt, boolean prepOff, boolean bcmIgn) {
        if (prepOff) {
            return false;
        }
        if (pwrSt >= 0) {
            return pwrSt == 0 || pwrSt == 1;
        }
        return bcmIgn;
    }

    /** Returns true when MICOM reports {@code PRE_SYSTEM_OFF (7)}, {@code OFF (255)}, or {@code isPreparingSystemOff()}. */
    public static boolean isShuttingDownPower(int pwrSt, boolean prepOff) {
        return prepOff || pwrSt == 7 || pwrSt == 255;
    }

    /**
     * Decodes live cabin HVAC electrical power (W) from HEV {@code DATC_CLMTPWRCNSMPTN_W} (0x4f,
     * 20 W/unit, 0xFFFE/0xFFFF invalid), falling back to legacy HSCAN {@code airConEleConsum} (>0).
     */
    public static int decodeClimatePowerW(int hevClimRaw, int hscanAirConW) {
        if (hevClimRaw >= 0 && hevClimRaw < 0xfffe && hevClimRaw <= 1000) {
            return hevClimRaw * 20;
        }
        if (hscanAirConW > 0 && hscanAirConW <= 20000) {
            return hscanAirConW;
        }
        return -1;
    }

    /**
     * Decodes live HV battery-care power (W): sum of HEV {@code XEV_BATHEATPWRMONCON_W} (0x43,
     * 1 W/unit, <20000) and {@code DATC_BATTERYCOMPPWRCON_W} (20 W/unit, <0xFE), falling back to
     * legacy HSCAN {@code heaterEleConsum} (>0).
     */
    public static int decodeBatteryCarePowerW(int hevBatHeaterW, int hevBatCompRaw, int hscanHeaterW) {
        boolean haveHeater = hevBatHeaterW >= 0 && hevBatHeaterW < 20000;
        boolean haveComp = hevBatCompRaw >= 0 && hevBatCompRaw < 0xfe;
        if (haveHeater || haveComp) {
            return (haveHeater ? hevBatHeaterW : 0) + (haveComp ? (hevBatCompRaw * 20) : 0);
        }
        if (hscanHeaterW > 0 && hscanHeaterW <= 20000) {
            return hscanHeaterW;
        }
        return -1;
    }

    /**
     * Decodes live 12V / auxiliary electronics power (W) from HEV {@code PWR_OTHER_ECU}
     * (10 W/unit, <0xFE), falling back to legacy HSCAN {@code electricConsum} (>0).
     */
    public static int decodeAuxElectronicsPowerW(int hevOtherEcuRaw, int hscanAuxW) {
        if (hevOtherEcuRaw >= 0 && hevOtherEcuRaw < 0xfe) {
            return hevOtherEcuRaw * 10;
        }
        if (hscanAuxW > 0 && hscanAuxW <= 10000) {
            return hscanAuxW;
        }
        return -1;
    }

    /**
     * Prefers non-zero legacy HSCAN {@code driveLineEleConsum} when populated on older Gen5W EVs,
     * falling back to GEN3 E-GMP HEV motor net-Wh derived kW ({@link MotorPowerTracker}).
     */
    public static float resolveDrivetrainKw(float hscanDrvKw, float hevTrackedKw) {
        if (!Float.isNaN(hscanDrvKw) && Math.abs(hscanDrvKw) > 0.01f && Math.abs(hscanDrvKw) <= 700f) {
            return hscanDrvKw;
        }
        return hevTrackedKw;
    }

    /**
     * Derives signed live drivetrain traction/regen power (kW) on GEN3 E-GMP from 1 Hz samples
     * of {@code com.hkmc.micom.hev} {@code MCU_MG1MOTPOWER_WH} (0x47) and
     * {@code MCU_MG2MOTPOWER_WH} (0x48), which report cumulative front/rear motor net Wh
     * (increasing under traction, decreasing under regenerative braking).
     */
    public static final class MotorPowerTracker {
        private static final int RING_CAP = 16;
        private static final long TARGET_WINDOW_MS = 3000L;
        private static final long MIN_WINDOW_MS = 900L;
        private static final long MAX_STEP_WH_PER_SEC = 500L;

        private final long[] sampleMs = new long[RING_CAP];
        private final long[] sampleWh = new long[RING_CAP];
        private int count = 0;
        private boolean havePrev = false;
        private int prevMg1 = 0;
        private int prevMg2 = 0;
        private long prevMs = 0L;
        private long cumulativeNetWh = 0L;

        public synchronized void reset() {
            count = 0;
            havePrev = false;
            prevMg1 = 0;
            prevMg2 = 0;
            prevMs = 0L;
            cumulativeNetWh = 0L;
        }

        public synchronized float step(long elapsedMs, int mg1Wh, int mg2Wh) {
            boolean ok1 = mg1Wh >= 0 && mg1Wh < 0xffff;
            boolean ok2 = mg2Wh >= 0 && mg2Wh < 0xffff;
            if (!ok1 && !ok2) {
                return Float.NaN;
            }
            int cur1 = ok1 ? mg1Wh : 0;
            int cur2 = ok2 ? mg2Wh : 0;

            if (havePrev) {
                if (elapsedMs <= prevMs || (elapsedMs - prevMs) > 15_000L) {
                    count = 0;
                    cumulativeNetWh = 0L;
                } else {
                    long dtSec = Math.max(1L, (elapsedMs - prevMs + 999L) / 1000L);
                    long maxStep = MAX_STEP_WH_PER_SEC * dtSec;
                    long d1 = cur1 - prevMg1;
                    long d2 = cur2 - prevMg2;
                    if (Math.abs(d1) > maxStep || Math.abs(d2) > maxStep) {
                        // Counter wrap or drive-cycle reset: restart window cleanly
                        count = 0;
                        cumulativeNetWh = 0L;
                    } else {
                        cumulativeNetWh += (d1 + d2);
                    }
                }
            }

            prevMg1 = cur1;
            prevMg2 = cur2;
            prevMs = elapsedMs;
            havePrev = true;

            if (count == RING_CAP) {
                System.arraycopy(sampleMs, 1, sampleMs, 0, RING_CAP - 1);
                System.arraycopy(sampleWh, 1, sampleWh, 0, RING_CAP - 1);
                count--;
            }
            sampleMs[count] = elapsedMs;
            sampleWh[count] = cumulativeNetWh;
            count++;

            int refIdx = -1;
            for (int i = count - 2; i >= 0; i--) {
                if (elapsedMs - sampleMs[i] >= TARGET_WINDOW_MS) {
                    refIdx = i;
                    break;
                }
            }
            if (refIdx < 0 && count >= 2 && (elapsedMs - sampleMs[0]) >= MIN_WINDOW_MS) {
                refIdx = 0;
            }
            if (refIdx < 0) {
                return Float.NaN;
            }

            double dtSec = (elapsedMs - sampleMs[refIdx]) / 1000.0;
            if (dtSec <= 0.0) {
                return Float.NaN;
            }
            double kw = ((cumulativeNetWh - sampleWh[refIdx]) * 3.6) / dtSec;
            if (kw < -400.0 || kw > 700.0) {
                reset();
                return Float.NaN;
            }
            return (float) (Math.round(kw * 100.0) / 100.0);
        }
    }
}
