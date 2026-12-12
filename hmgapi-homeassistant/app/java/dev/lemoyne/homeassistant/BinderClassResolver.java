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
}
