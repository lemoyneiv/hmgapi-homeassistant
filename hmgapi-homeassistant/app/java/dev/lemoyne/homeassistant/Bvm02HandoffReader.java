package dev.lemoyne.homeassistant;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Pure-Java reader for the bounded shared handoff files written by {@code bvm02-gen5w}
 * ({@code /data/data/bvm02.app/files/handoff/latest.json} and {@code history.ndjson}).
 *
 * <p>Silently returns empty/absent results on vehicles where {@code bvm02-gen5w} is not
 * installed so multi-vehicle deployments (e.g. one car with a BVM02 BLE sensor and one
 * without) require zero per-car configuration.</p>
 */
public final class Bvm02HandoffReader {

    public static final File DEFAULT_HANDOFF_DIR = new File("/data/data/bvm02.app/files/handoff");
    public static final String WATERMARK_FILENAME = "bvm02_uploaded_ms.txt";
    public static final long MIN_VALID_EPOCH_MS = 1_577_836_800_000L; // 2020-01-01T00:00:00Z
    public static final int DEFAULT_BATCH_LIMIT = 500;

    private Bvm02HandoffReader() {}

    /**
     * Reads {@code latest.json} from the BVM02 handoff directory, or returns {@code null}
     * if BVM02 is absent or the snapshot is unreadable/malformed.
     */
    public static JSONObject readLatest(File handoffDir) {
        if (handoffDir == null) return null;
        File latest = new File(handoffDir, "latest.json");
        if (!latest.isFile() || !latest.canRead()) return null;
        try {
            String raw = readUtf8Bounded(latest, 16 * 1024).trim();
            if (raw.isEmpty() || raw.charAt(0) != '{') return null;
            return new JSONObject(raw);
        } catch (Throwable ignored) {
            return null;
        }
    }

    /**
     * Attaches live BVM02 sensor fields onto a daemon snapshot JSON object when available.
     * Leaves {@code target} untouched when BVM02 is not present on the vehicle.
     */
    public static boolean attachLatestToSnapshot(JSONObject target, File handoffDir) {
        if (target == null) return false;
        JSONObject latest = readLatest(handoffDir);
        if (latest == null) return false;
        try {
            double volts = latest.optDouble("volts", Double.NaN);
            if (Double.isNaN(volts) || volts <= 0.0) {
                int cv = latest.optInt("centivolts", 0);
                if (cv >= 600 && cv <= 3600) {
                    volts = Math.round(cv) / 100.0;
                }
            }
            if (!Double.isNaN(volts) && volts >= 6.0 && volts <= 36.0) {
                target.put("bvm02_voltage_v", Math.round(volts * 100.0) / 100.0);
            }
            if (latest.has("soc_pct")) {
                int soc = latest.optInt("soc_pct", -1);
                if (soc >= 0 && soc <= 100) {
                    target.put("bvm02_soc_pct", soc);
                }
            }
            String status = latest.optString("status", "");
            if (!status.isEmpty()) target.put("bvm02_status", status);
            if (latest.optBoolean("has_temp", false) && latest.has("temp_c")) {
                target.put("bvm02_temp_c", latest.optInt("temp_c", 0));
            }
            long readingAt = latest.optLong("reading_at_ms", 0L);
            if (readingAt >= MIN_VALID_EPOCH_MS) target.put("bvm02_reading_at_ms", readingAt);
            long syncedAt = latest.optLong("synced_at_ms", 0L);
            if (syncedAt >= MIN_VALID_EPOCH_MS) target.put("bvm02_synced_at_ms", syncedAt);
            double fw = latest.optDouble("fw_version", 0.0);
            if (fw > 0.0) target.put("bvm02_fw", Math.round(fw * 100.0) / 100.0);
            String mac = latest.optString("mac", "");
            if (!mac.isEmpty()) target.put("bvm02_mac", mac);
            String name = latest.optString("name", "");
            if (!name.isEmpty()) target.put("bvm02_name", name);
            if (latest.has("history_samples_total")) {
                target.put("bvm02_history_count", latest.optInt("history_samples_total", 0));
            }
            if (latest.has("is_24v")) {
                target.put("bvm02_is_24v", latest.optBoolean("is_24v", false));
            }
            return true;
        } catch (Throwable ignored) {
            return false;
        }
    }

    public static long readUploadedWatermark(File watermarkFile) {
        if (watermarkFile == null || !watermarkFile.isFile()) return 0L;
        try {
            String raw = readUtf8Bounded(watermarkFile, 64).trim();
            if (raw.isEmpty()) return 0L;
            long v = Long.parseLong(raw);
            return v >= MIN_VALID_EPOCH_MS ? v : 0L;
        } catch (Throwable ignored) {
            return 0L;
        }
    }

    public static boolean saveUploadedWatermark(File watermarkFile, long watermarkMs) {
        if (watermarkFile == null || watermarkMs < MIN_VALID_EPOCH_MS) return false;
        long prev = readUploadedWatermark(watermarkFile);
        if (watermarkMs < prev) return true;
        FileOutputStream fos = null;
        try {
            File parent = watermarkFile.getParentFile();
            if (parent != null && !parent.exists()) parent.mkdirs();
            File tmp = new File(watermarkFile.getAbsolutePath() + ".tmp");
            fos = new FileOutputStream(tmp);
            fos.write((Long.toString(watermarkMs) + "\n").getBytes("UTF-8"));
            fos.flush();
            fos.close();
            fos = null;
            if (!tmp.renameTo(watermarkFile)) {
                if (watermarkFile.exists()) watermarkFile.delete();
                if (!tmp.renameTo(watermarkFile)) {
                    tmp.delete();
                    return false;
                }
            }
            return true;
        } catch (Throwable ignored) {
            return false;
        } finally {
            if (fos != null) {
                try { fos.close(); } catch (IOException ignored) {}
            }
        }
    }

    /**
     * Reads up to {@code maxSamples} deduplicated, chronologically sorted BVM02 history
     * samples strictly newer than the stored (or explicit) watermark.
     */
    public static JSONObject readHistoryBatch(
            File handoffDir,
            File watermarkFile,
            long explicitAfterMs,
            int maxSamples) {
        JSONObject resp = new JSONObject();
        try {
            resp.put("ok", true);
            long watermark = explicitAfterMs >= 0L ? explicitAfterMs : readUploadedWatermark(watermarkFile);
            resp.put("watermark_ms", watermark);
            JSONObject latest = readLatest(handoffDir);
            if (latest != null) {
                resp.put("latest", latest);
            }
            if (handoffDir == null) {
                resp.put("samples", new JSONArray());
                resp.put("has_more", false);
                return resp;
            }
            File historyFile = new File(handoffDir, "history.ndjson");
            if (!historyFile.isFile() || !historyFile.canRead()) {
                resp.put("samples", new JSONArray());
                resp.put("has_more", false);
                return resp;
            }

            int limit = maxSamples > 0 ? Math.min(maxSamples, 2000) : DEFAULT_BATCH_LIMIT;
            Map<Long, JSONObject> byMinute = new LinkedHashMap<Long, JSONObject>();
            BufferedReader br = null;
            try {
                br = new BufferedReader(new InputStreamReader(new FileInputStream(historyFile), "UTF-8"), 8192);
                String line;
                while ((line = br.readLine()) != null) {
                    String trimmed = line.trim();
                    if (trimmed.isEmpty() || trimmed.charAt(0) != '{') continue;
                    try {
                        JSONObject row = new JSONObject(trimmed);
                        long t = row.optLong("t", 0L);
                        if (t < MIN_VALID_EPOCH_MS || t <= watermark) continue;
                        int cv = row.optInt("cv", 0);
                        if (cv <= 0 && row.has("v")) {
                            cv = (int) Math.round(row.optDouble("v", 0.0) * 100.0);
                        }
                        if (cv < 600 || cv > 3600) continue;

                        JSONObject norm = new JSONObject();
                        norm.put("t", t);
                        norm.put("cv", cv);
                        norm.put("v", Math.round(cv) / 100.0);
                        int eng = (row.optInt("eng", 0) != 0 || row.optBoolean("eng", false)) ? 1 : 0;
                        if (eng != 0) norm.put("eng", 1);
                        if (row.has("temp_c")) norm.put("temp_c", row.optInt("temp_c", 0));

                        byMinute.put(Long.valueOf(t / 60_000L), norm);
                    } catch (Throwable ignored) {}
                }
            } finally {
                if (br != null) {
                    try { br.close(); } catch (IOException ignored) {}
                }
            }

            List<JSONObject> sorted = new ArrayList<JSONObject>(byMinute.values());
            Collections.sort(sorted, new Comparator<JSONObject>() {
                @Override
                public int compare(JSONObject a, JSONObject b) {
                    long ta = a.optLong("t", 0L);
                    long tb = b.optLong("t", 0L);
                    return (ta < tb) ? -1 : ((ta > tb) ? 1 : 0);
                }
            });

            boolean hasMore = sorted.size() > limit;
            int count = hasMore ? limit : sorted.size();
            JSONArray arr = new JSONArray();
            long batchMaxMs = watermark;
            for (int i = 0; i < count; i++) {
                JSONObject item = sorted.get(i);
                arr.put(item);
                long t = item.optLong("t", 0L);
                if (t > batchMaxMs) batchMaxMs = t;
            }
            resp.put("samples", arr);
            resp.put("has_more", hasMore);
            resp.put("batch_max_ms", batchMaxMs);
            return resp;
        } catch (Throwable t) {
            try {
                return new JSONObject().put("ok", false).put("err", String.valueOf(t.getMessage()));
            } catch (Exception ignored) {
                return new JSONObject();
            }
        }
    }

    private static String readUtf8Bounded(File f, int maxBytes) throws IOException {
        FileInputStream in = new FileInputStream(f);
        try {
            byte[] buf = new byte[maxBytes];
            int off = 0;
            int n;
            while (off < buf.length && (n = in.read(buf, off, buf.length - off)) > 0) {
                off += n;
            }
            return new String(buf, 0, off, "UTF-8");
        } finally {
            in.close();
        }
    }
}
