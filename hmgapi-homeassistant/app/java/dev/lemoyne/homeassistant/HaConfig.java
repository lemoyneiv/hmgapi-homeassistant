package dev.lemoyne.homeassistant;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.net.URI;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

/**
 * Configuration &amp; scoped per-car token model for {@code hmgapi-homeassistant}.
 *
 * <p>Supports both plain LAN URLs ({@code http://192.168.1.50:8123}) and Caddy split-DNS TLS URLs
 * ({@code https://ha.example.com}). Provisioned wirelessly over ADB ({@code :5555}) directly from
 * Home Assistant's Config Flow or via {@code HomeAssistant/config.json} on a USB drive.</p>
 */
public final class HaConfig {

    public static final String USB_REL_PATH = "HomeAssistant/config.json";
    public static final String[] DEFAULT_USB_MOUNTS = {
        "/storage/usb0", "/storage/usb1", "/storage/usb2",
        "/mnt/media_rw/usb0", "/mnt/media_rw/usb1", "/mnt/media_rw/usb2"
    };

    public static final class QuickAction {
        public final String id;
        public final String label;
        public final String subtitle;

        public QuickAction(String id, String label, String subtitle) {
            this.id = id == null ? "" : id.trim();
            this.label = label == null ? "" : label.trim();
            this.subtitle = subtitle == null ? "" : subtitle.trim();
        }

        public JSONObject toJson() throws JSONException {
            JSONObject o = new JSONObject();
            o.put("id", id);
            o.put("label", label);
            o.put("subtitle", subtitle);
            return o;
        }

        public static QuickAction fromJson(JSONObject o) {
            if (o == null) return null;
            String id = o.optString("id", "").trim();
            String label = o.optString("label", "").trim();
            if (id.isEmpty() || label.isEmpty()) return null;
            return new QuickAction(id, label, o.optString("subtitle", ""));
        }
    }

    public static final class ParsedEndpoint {
        public final boolean useTls;
        public final String host;
        public final int port;
        public final String basePath;

        public ParsedEndpoint(boolean useTls, String host, int port, String basePath) {
            this.useTls = useTls;
            this.host = host;
            this.port = port;
            this.basePath = basePath;
        }

        public String apiPath(String suffix) {
            String s = (suffix == null || suffix.isEmpty()) ? "/" : (suffix.startsWith("/") ? suffix : ("/" + suffix));
            return basePath.isEmpty() ? s : (basePath + s);
        }
    }

    public final String haUrl;
    public final String vehicleId;
    public final String vehicleName;
    public final String scopedToken;
    public final String customCaPem;
    public final List<QuickAction> quickActions;

    public HaConfig(
            String haUrl,
            String vehicleId,
            String vehicleName,
            String scopedToken,
            String customCaPem,
            List<QuickAction> quickActions) {
        this.haUrl = normalizeUrl(haUrl);
        this.vehicleId = sanitizeVehicleId(vehicleId);
        this.vehicleName = (vehicleName == null || vehicleName.trim().isEmpty()) ? "Gen5W Vehicle" : vehicleName.trim();
        this.scopedToken = scopedToken == null ? "" : scopedToken.trim();
        this.customCaPem = customCaPem == null ? "" : customCaPem.trim();
        List<QuickAction> copy = new ArrayList<QuickAction>();
        if (quickActions != null) {
            for (int i = 0; i < quickActions.size() && copy.size() < 4; i++) {
                QuickAction qa = quickActions.get(i);
                if (qa != null && !qa.id.isEmpty() && !qa.label.isEmpty()) {
                    copy.add(qa);
                }
            }
        }
        this.quickActions = Collections.unmodifiableList(copy);
    }

    public static HaConfig unconfigured() {
        return new HaConfig("", "gen5w-car", "Gen5W Vehicle", "", "", Collections.<QuickAction>emptyList());
    }

    public boolean isConfigured() {
        return !haUrl.isEmpty() && !scopedToken.isEmpty() && parseEndpoint() != null;
    }

    public HaConfig withQuickActions(List<QuickAction> updated) {
        return new HaConfig(haUrl, vehicleId, vehicleName, scopedToken, customCaPem, updated);
    }

    public ParsedEndpoint parseEndpoint() {
        return parseEndpointUrl(haUrl);
    }

    public static ParsedEndpoint parseEndpointUrl(String rawUrl) {
        if (rawUrl == null || rawUrl.trim().isEmpty()) return null;
        try {
            URI u = new URI(normalizeUrl(rawUrl));
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.US);
            boolean tls;
            if ("https".equals(scheme) || "wss".equals(scheme)) {
                tls = true;
            } else if ("http".equals(scheme) || "ws".equals(scheme)) {
                tls = false;
            } else {
                return null;
            }
            String host = u.getHost();
            if (host == null || host.trim().isEmpty()) return null;
            int port = u.getPort();
            if (port <= 0) {
                port = tls ? 443 : 8123;
                if ("http".equals(scheme) && rawUrl.indexOf(":8123") < 0 && u.getPort() == -1) {
                    // Standard HTTP URL without explicit port uses 80
                    port = 80;
                }
            }
            String path = u.getPath() == null ? "" : u.getPath().trim();
            while (path.endsWith("/")) {
                path = path.substring(0, path.length() - 1);
            }
            return new ParsedEndpoint(tls, host.trim(), port, path);
        } catch (Exception e) {
            return null;
        }
    }

    public String toJsonString() {
        try {
            JSONObject o = new JSONObject();
            o.put("version", 1);
            o.put("ha_url", haUrl);
            o.put("vehicle_id", vehicleId);
            o.put("vehicle_name", vehicleName);
            o.put("scoped_token", scopedToken);
            if (!customCaPem.isEmpty()) {
                o.put("custom_ca_pem", customCaPem);
            }
            JSONArray qa = new JSONArray();
            for (int i = 0; i < quickActions.size(); i++) {
                qa.put(quickActions.get(i).toJson());
            }
            o.put("quick_actions", qa);
            return o.toString();
        } catch (JSONException e) {
            return "{}";
        }
    }

    public static HaConfig fromJsonString(String raw) {
        if (raw == null || raw.trim().isEmpty()) return unconfigured();
        try {
            JSONObject o = new JSONObject(raw.trim());
            String url = firstNonEmpty(o.optString("ha_url", ""), o.optString("url", ""), o.optString("haUrl", ""));
            String vid = firstNonEmpty(o.optString("vehicle_id", ""), o.optString("vehicleId", ""), "gen5w-car");
            String vname = firstNonEmpty(o.optString("vehicle_name", ""), o.optString("vehicleName", ""), "Gen5W Vehicle");
            String tok = firstNonEmpty(o.optString("scoped_token", ""), o.optString("token", ""), o.optString("scopedToken", ""));
            String ca = firstNonEmpty(o.optString("custom_ca_pem", ""), o.optString("customCaPem", ""));
            List<QuickAction> actions = parseQuickActionsArray(o.optJSONArray("quick_actions"));
            return new HaConfig(url, vid, vname, tok, ca, actions);
        } catch (JSONException e) {
            return unconfigured();
        }
    }

    public static List<QuickAction> parseQuickActionsArray(JSONArray arr) {
        if (arr == null) return Collections.<QuickAction>emptyList();
        List<QuickAction> out = new ArrayList<QuickAction>();
        for (int i = 0; i < arr.length() && out.size() < 4; i++) {
            QuickAction qa = QuickAction.fromJson(arr.optJSONObject(i));
            if (qa != null) out.add(qa);
        }
        return out;
    }

    public static HaConfig loadFromFile(File file) {
        if (file == null || !file.isFile()) return unconfigured();
        try {
            return fromJsonString(readUtf8(file));
        } catch (IOException e) {
            return unconfigured();
        }
    }

    public static boolean saveToFileAtomic(File file, HaConfig cfg) {
        if (file == null || cfg == null) return false;
        File parent = file.getParentFile();
        if (parent != null && !parent.exists()) {
            parent.mkdirs();
        }
        File tmp = new File(file.getPath() + ".tmp");
        FileOutputStream fos = null;
        try {
            fos = new FileOutputStream(tmp);
            fos.write(cfg.toJsonString().getBytes("UTF-8"));
            fos.flush();
            try {
                fos.getFD().sync();
            } catch (Throwable ignored) {}
            fos.close();
            fos = null;
            tmp.setReadable(false, false);
            tmp.setWritable(false, false);
            tmp.setReadable(true, true);
            tmp.setWritable(true, true);
            if (!tmp.renameTo(file)) {
                file.delete();
                if (!tmp.renameTo(file)) return false;
            }
            return true;
        } catch (IOException e) {
            tmp.delete();
            return false;
        } finally {
            if (fos != null) {
                try { fos.close(); } catch (IOException ignored) {}
            }
        }
    }

    public static final class UsbImportResult {
        public final boolean imported;
        public final HaConfig config;
        public final String message;

        public UsbImportResult(boolean imported, HaConfig config, String message) {
            this.imported = imported;
            this.config = config;
            this.message = message;
        }
    }

    public static UsbImportResult tryImportFromUsbRoots(String[] mountRoots, File targetVaultFile) {
        String[] roots = (mountRoots == null || mountRoots.length == 0) ? DEFAULT_USB_MOUNTS : mountRoots;
        for (int i = 0; i < roots.length; i++) {
            String r = roots[i];
            if (r == null || r.isEmpty()) continue;
            File candidate = new File(r, USB_REL_PATH);
            if (!candidate.isFile()) continue;
            try {
                HaConfig parsed = fromJsonString(readUtf8(candidate));
                if (!parsed.isConfigured()) {
                    return new UsbImportResult(false, null, "Invalid HomeAssistant/config.json (missing valid ha_url or scoped_token)");
                }
                boolean saved = targetVaultFile == null || saveToFileAtomic(targetVaultFile, parsed);
                if (!saved) {
                    return new UsbImportResult(false, null, "Failed to persist Home Assistant config vault");
                }
                candidate.delete();
                return new UsbImportResult(true, parsed, "Imported Home Assistant config for " + parsed.haUrl);
            } catch (IOException e) {
                return new UsbImportResult(false, null, "Error reading HomeAssistant/config.json: " + e.getMessage());
            }
        }
        return new UsbImportResult(false, null, "");
    }

    public static String normalizeUrl(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        while (s.endsWith("/")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }

    public static String sanitizeVehicleId(String raw) {
        if (raw == null) return "gen5w-car";
        String s = raw.trim().toLowerCase(Locale.US).replaceAll("[^a-z0-9_-]", "-");
        while (s.contains("--")) s = s.replace("--", "-");
        s = s.replaceAll("^-+|-+$", "");
        if (s.length() < 3) return "gen5w-car";
        return s.length() > 32 ? s.substring(0, 32) : s;
    }

    private static String firstNonEmpty(String... vals) {
        if (vals == null) return "";
        for (int i = 0; i < vals.length; i++) {
            if (vals[i] != null && !vals[i].trim().isEmpty()) {
                return vals[i].trim();
            }
        }
        return "";
    }

    public static String parseHmgapidVersionOutput(String raw) {
        if (raw == null) return "";
        String line = raw.trim();
        int nl = line.indexOf('\n');
        if (nl >= 0) line = line.substring(0, nl).trim();
        if (line.regionMatches(true, 0, "hmgapid ", 0, 8)) {
            return line.substring(8).trim();
        }
        return line;
    }

    public static JSONObject parseInstalledModsJson(String stateJsonText, String fallbackHmgApiVersion) {
        JSONObject out = new JSONObject();
        try {
            if (stateJsonText == null || stateJsonText.trim().isEmpty()) {
                if (fallbackHmgApiVersion != null && !fallbackHmgApiVersion.trim().isEmpty()) {
                    out.put("hmgapi_version", fallbackHmgApiVersion.trim());
                    out.put("mods", new JSONObject());
                }
                return out;
            }
            JSONObject st = new JSONObject(stateJsonText);
            String hmgVer = firstNonEmpty(
                    st.optString("hmgapi", ""),
                    st.optString("hmgapi_version", ""),
                    st.optString("version", ""),
                    fallbackHmgApiVersion);
            out.put("hmgapi_version", hmgVer);
            JSONObject mods = st.optJSONObject("mods");
            JSONObject compact = new JSONObject();
            if (mods != null) {
                java.util.Iterator<String> it = mods.keys();
                while (it != null && it.hasNext()) {
                    String id = it.next();
                    if (id == null || id.isEmpty()) continue;
                    JSONObject m = mods.optJSONObject(id);
                    if (m != null) {
                        JSONObject info = new JSONObject();
                        info.put("version", m.optString("version", ""));
                        info.put("enabled", m.optBoolean("enabled", true));
                        compact.put(id, info);
                    }
                }
            }
            out.put("mods", compact);
        } catch (Throwable ignored) {}
        return out;
    }

    static String readUtf8(File f) throws IOException {
        FileInputStream fis = new FileInputStream(f);
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream((int) Math.min(65536L, Math.max(256L, f.length())));
            byte[] buf = new byte[4096];
            int n;
            while ((n = fis.read(buf)) >= 0) {
                out.write(buf, 0, n);
                if (out.size() > 262144) {
                    throw new IOException("Config file exceeds 256 KB safety limit");
                }
            }
            return new String(out.toByteArray(), "UTF-8");
        } finally {
            try { fis.close(); } catch (IOException ignored) {}
        }
    }
}
