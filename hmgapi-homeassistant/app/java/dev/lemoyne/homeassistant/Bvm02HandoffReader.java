package dev.lemoyne.homeassistant;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.TreeMap;

/**
 * Pure-Java reader for the bounded shared handoff files written by {@code ble-battery-monitor}
 * ({@code /data/data/dev.lemoyne.blebattery/files/handoff/latest.json} and {@code history.ndjson})
 * with automatic fallback to legacy {@code bvm02-gen5w} ({@code /data/data/bvm02.app/files/handoff/}).
 *
 * <p>Silently returns empty/absent results on vehicles where no BLE battery monitor mod is
 * installed so multi-vehicle deployments require zero per-car configuration.</p>
 */
public final class Bvm02HandoffReader {

    public static final File DEFAULT_HANDOFF_DIR = new File("/data/data/dev.lemoyne.blebattery/files/handoff");
    public static final File LEGACY_HANDOFF_DIR = new File("/data/data/bvm02.app/files/handoff");
    public static final String WATERMARK_FILENAME = "bvm02_uploaded_ms.txt";
    public static final String BACKFILL_ACK_FILENAME = "bvm02_backfill_ack_ms.txt";
    public static final long MIN_VALID_EPOCH_MS = 1_577_836_800_000L; // 2020-01-01T00:00:00Z
    public static final int DEFAULT_BATCH_LIMIT = 1500;

    private Bvm02HandoffReader() {}

    /**
     * Resolves the active BLE battery monitor handoff directory, preferring the renamed
     * {@code dev.lemoyne.blebattery} path while seamlessly falling back to legacy {@code bvm02.app}
     * (and picking the fresher {@code latest.json} if both exist on a unit during migration).
     */
    public static File resolveDefaultHandoffDir() {
        return resolveActiveHandoffDir(DEFAULT_HANDOFF_DIR, LEGACY_HANDOFF_DIR);
    }

    public static File resolveActiveHandoffDir(File primaryDir, File legacyDir) {
        boolean hasPrimary = hasHandoffFiles(primaryDir);
        boolean hasLegacy = hasHandoffFiles(legacyDir);
        if (hasPrimary && hasLegacy) {
            File pLatest = new File(primaryDir, "latest.json");
            File lLatest = new File(legacyDir, "latest.json");
            if (lLatest.isFile() && (!pLatest.isFile() || lLatest.lastModified() > pLatest.lastModified())) {
                return legacyDir;
            }
            return primaryDir;
        }
        if (hasPrimary) return primaryDir;
        if (hasLegacy) return legacyDir;
        return primaryDir != null ? primaryDir : legacyDir;
    }

    private static boolean hasHandoffFiles(File dir) {
        if (dir == null || !dir.isDirectory()) return false;
        File latest = new File(dir, "latest.json");
        if (latest.isFile() && latest.canRead()) return true;
        File hist = new File(dir, "history.ndjson");
        return hist.isFile() && hist.canRead();
    }

    /**
     * Reads {@code latest.json} from the BLE battery monitor handoff directory, or returns
     * {@code null} if absent or unreadable/malformed.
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
     * Attaches live BLE battery monitor fields onto a daemon snapshot JSON object when available.
     * Leaves {@code target} untouched when no BLE battery monitor handoff is present on the vehicle.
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
            String protocol = latest.optString("protocol", "");
            if (!protocol.isEmpty()) target.put("bvm02_protocol", protocol);
            String protocolLabel = latest.optString("protocol_label", "");
            if (!protocolLabel.isEmpty()) target.put("bvm02_protocol_label", protocolLabel);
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
        return readEpochFile(watermarkFile);
    }

    public static boolean saveUploadedWatermark(File watermarkFile, long watermarkMs) {
        return saveMonotonicEpochFile(watermarkFile, watermarkMs);
    }

    public static File getBackfillAckFile(File watermarkFile) {
        if (watermarkFile == null) return null;
        File parent = watermarkFile.getParentFile();
        return parent != null ? new File(parent, BACKFILL_ACK_FILENAME) : new File(BACKFILL_ACK_FILENAME);
    }

    public static long readBackfillAck(File watermarkFile) {
        return readEpochFile(getBackfillAckFile(watermarkFile));
    }

    public static boolean saveBackfillAck(File watermarkFile, long backfillMs) {
        return saveMonotonicEpochFile(getBackfillAckFile(watermarkFile), backfillMs);
    }

    private static long readEpochFile(File file) {
        if (file == null || !file.isFile()) return 0L;
        try {
            String raw = readUtf8Bounded(file, 64).trim();
            if (raw.isEmpty()) return 0L;
            long v = Long.parseLong(raw);
            return v >= MIN_VALID_EPOCH_MS ? v : 0L;
        } catch (Throwable ignored) {
            return 0L;
        }
    }

    private static boolean saveMonotonicEpochFile(File targetFile, long valueMs) {
        if (targetFile == null || valueMs < MIN_VALID_EPOCH_MS) return false;
        long prev = readEpochFile(targetFile);
        if (valueMs < prev) return true;
        FileOutputStream fos = null;
        try {
            File parent = targetFile.getParentFile();
            if (parent != null && !parent.exists()) parent.mkdirs();
            File tmp = new File(targetFile.getAbsolutePath() + ".tmp");
            fos = new FileOutputStream(tmp);
            fos.write((Long.toString(valueMs) + "\n").getBytes("UTF-8"));
            fos.flush();
            fos.close();
            fos = null;
            if (!tmp.renameTo(targetFile)) {
                if (targetFile.exists()) targetFile.delete();
                if (!tmp.renameTo(targetFile)) {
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
     * Checks that a line is a complete single-line JSON object without allocating a trimmed copy
     * on the common case where {@code line} starts with {@code '{'} and ends with {@code '}'}.
     */
    private static boolean isJsonObjectLine(String line) {
        int len = line.length();
        if (len < 2) return false;
        if (line.charAt(0) == '{' && line.charAt(len - 1) == '}') return true;
        int start = 0;
        while (start < len) {
            char c = line.charAt(start);
            if (c == ' ' || c == '\t' || c == '\r') start++;
            else break;
        }
        if (start >= len || line.charAt(start) != '{') return false;
        int end = len - 1;
        while (end > start) {
            char c = line.charAt(end);
            if (c == ' ' || c == '\t' || c == '\r') end--;
            else break;
        }
        return line.charAt(end) == '}';
    }

    /**
     * Fast-path extraction of {@code "t":<digits>} from a single NDJSON line without allocating
     * a {@link JSONObject}. Uses an O(1) prefix check for canonical {@code {"t":...}} rows.
     */
    private static long extractFastTimestampMs(String line) {
        int len = line.length();
        int pos;
        if (len > 5
                && line.charAt(0) == '{'
                && line.charAt(1) == '"'
                && line.charAt(2) == 't'
                && line.charAt(3) == '"'
                && line.charAt(4) == ':') {
            pos = 5;
        } else {
            int keyIdx = line.indexOf("\"t\":");
            if (keyIdx < 0) return -1L;
            if (keyIdx > 0) {
                char prev = line.charAt(keyIdx - 1);
                if (prev != '{' && prev != ',' && prev != ' ' && prev != '\t') return -1L;
            }
            pos = keyIdx + 4;
        }
        return parseNonNegLongAt(line, pos);
    }

    /**
     * Fast-path extraction of a non-negative integer JSON field (e.g. {@code "cv":}) from a
     * single NDJSON line without allocating a {@link JSONObject}. Returns {@code -1L} on miss.
     */
    private static long extractFastNonNegLong(String line, String keyWithColon) {
        int keyIdx = line.indexOf(keyWithColon);
        if (keyIdx < 0) return -1L;
        if (keyIdx > 0) {
            char prev = line.charAt(keyIdx - 1);
            if (prev != '{' && prev != ',' && prev != ' ' && prev != '\t') return -1L;
        }
        return parseNonNegLongAt(line, keyIdx + keyWithColon.length());
    }

    private static long parseNonNegLongAt(String line, int pos) {
        int len = line.length();
        while (pos < len) {
            char c = line.charAt(pos);
            if (c == ' ' || c == '\t') pos++;
            else break;
        }
        int start = pos;
        long val = 0L;
        while (pos < len) {
            char c = line.charAt(pos);
            if (c >= '0' && c <= '9') {
                val = (val * 10L) + (c - '0');
                pos++;
            } else {
                break;
            }
        }
        return (pos > start) ? val : -1L;
    }

    private static JSONObject parseNormalizedSample(String line, long watermark) {
        try {
            JSONObject row = new JSONObject(line);
            long t = row.optLong("t", 0L);
            if (t < MIN_VALID_EPOCH_MS || t <= watermark) return null;
            int cv = row.optInt("cv", 0);
            if (cv <= 0 && row.has("v")) {
                cv = (int) Math.round(row.optDouble("v", 0.0) * 100.0);
            }
            if (cv < 600 || cv > 3600) return null;

            JSONObject norm = new JSONObject();
            norm.put("t", t);
            norm.put("cv", cv);
            norm.put("v", Math.round(cv) / 100.0);
            int eng = (row.optInt("eng", 0) != 0 || row.optBoolean("eng", false)) ? 1 : 0;
            if (eng != 0) norm.put("eng", 1);
            if (row.has("temp_c")) norm.put("temp_c", row.optInt("temp_c", 0));
            return norm;
        } catch (Throwable ignored) {
            return null;
        }
    }

    /**
     * Reads up to {@code maxSamples} deduplicated, chronologically sorted BVM02 history
     * samples strictly newer than the stored (or explicit) watermark.
     *
     * <p>Uses a bounded {@link TreeMap} sliding window of at most {@code limit} raw NDJSON
     * lines so 30-day 43k-sample files stay under ~2 MB transient heap and complete in tens
     * of milliseconds on KitKat Dalvik, while remaining exact even if lines are unsorted.</p>
     *
     * <p>When {@code latest.json} publishes a {@code backfill_at_ms} newer than the last
     * acknowledged backfill stamp ({@code bvm02_backfill_ack_ms.txt}), this method automatically
     * resets the effective starting watermark to {@code 0} (unless {@code explicitAfterMs >= 0}
     * is supplied to advance batch-by-batch) and returns {@code backfill_pending_ms} so older
     * backfilled flash samples are never skipped behind a prior live reading.</p>
     */
    public static JSONObject readHistoryBatch(
            File handoffDir,
            File watermarkFile,
            long explicitAfterMs,
            int maxSamples) {
        JSONObject resp = new JSONObject();
        try {
            resp.put("ok", true);
            JSONObject latest = readLatest(handoffDir);
            if (latest != null) {
                resp.put("latest", latest);
            }
            long latestBackfillMs = latest != null ? latest.optLong("backfill_at_ms", 0L) : 0L;
            long ackedBackfillMs = readBackfillAck(watermarkFile);
            boolean backfillPending = (latestBackfillMs >= MIN_VALID_EPOCH_MS && latestBackfillMs > ackedBackfillMs);
            resp.put("backfill_pending_ms", backfillPending ? latestBackfillMs : 0L);

            long watermark;
            if (explicitAfterMs >= 0L) {
                watermark = explicitAfterMs;
            } else if (backfillPending) {
                watermark = 0L;
            } else {
                watermark = readUploadedWatermark(watermarkFile);
            }
            resp.put("watermark_ms", watermark);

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
            TreeMap<Long, String> window = new TreeMap<Long, String>();
            long maxKeyInWindow = Long.MAX_VALUE;
            boolean hasMore = false;
            BufferedReader br = null;
            try {
                br = new BufferedReader(new InputStreamReader(new FileInputStream(historyFile), "UTF-8"), 65536);
                String line;
                while ((line = br.readLine()) != null) {
                    if (!isJsonObjectLine(line)) continue;
                    long fastT = extractFastTimestampMs(line);
                    if (fastT >= 0L) {
                        if (fastT < MIN_VALID_EPOCH_MS || fastT <= watermark) {
                            continue;
                        }
                        long mk = fastT / 60_000L;
                        if (window.size() >= limit && mk > maxKeyInWindow) {
                            if (!hasMore) {
                                long fastCv = extractFastNonNegLong(line, "\"cv\":");
                                if ((fastCv >= 600L && fastCv <= 3600L)
                                        || parseNormalizedSample(line, watermark) != null) {
                                    hasMore = true;
                                }
                            }
                            continue;
                        }
                        long fastCv = extractFastNonNegLong(line, "\"cv\":");
                        if (fastCv < 600L || fastCv > 3600L) {
                            if (parseNormalizedSample(line, watermark) == null) {
                                continue;
                            }
                        }
                        window.put(Long.valueOf(mk), line);
                        if (window.size() > limit) {
                            window.remove(window.lastKey());
                            hasMore = true;
                        }
                        if (window.size() == limit) {
                            maxKeyInWindow = window.lastKey().longValue();
                        }
                    } else {
                        JSONObject norm = parseNormalizedSample(line, watermark);
                        if (norm == null) continue;
                        long mk = norm.optLong("t", 0L) / 60_000L;
                        if (window.size() >= limit && mk > maxKeyInWindow) {
                            hasMore = true;
                            continue;
                        }
                        window.put(Long.valueOf(mk), line);
                        if (window.size() > limit) {
                            window.remove(window.lastKey());
                            hasMore = true;
                        }
                        if (window.size() == limit) {
                            maxKeyInWindow = window.lastKey().longValue();
                        }
                    }
                }
            } finally {
                if (br != null) {
                    try { br.close(); } catch (IOException ignored) {}
                }
            }

            JSONArray arr = new JSONArray();
            long batchMaxMs = watermark;
            for (String rawLine : window.values()) {
                JSONObject item = parseNormalizedSample(rawLine, watermark);
                if (item == null) continue;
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
