package dev.lemoyne.homeassistant;

import hmgapi.client.HmgApi;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;

/**
 * Merges live {@link HmgApi} vehicle readings, {@link HaDaemon} Micom/{@code tm_hscan_service}
 * metrics, {@link HomeWifiRoute} Wi-Fi/ADB status, and installed HMG-API mod metadata into
 * structured JSON state frames, and executes verified Home Assistant commands with 12V Battery
 * Guardian and Valet Pause safety guards.
 */
public final class VehicleController {

    public static final int MAX_BATCH_KEYS = 8;

    public static final String[] READ_KEYS = {
        "gear.park",
        "speed",
        "moving",
        "hv.ready",
        "hv.soc",
        "hv.battery_temp_min",
        "hv.conditioning_active",
        "conditioning.state",
        "charging",
        "battery12v.soc",
        "battery12v.sensor_state",
        "battery12v.sensor_invalid",
        "battery12v.sensor_error",
        "battery12v.saver",
        "odometer",
        "outside_temp",
        "outside_temp_f",
        "wheel_heat",
        "defogger",
        "seat_heat.driver",
        "seat_heat.passenger",
        "seat_heat.rear_left",
        "seat_heat.rear_right",
        "seat_vent.driver",
        "seat_vent.passenger",
        "seat_state.driver",
        "seat_state.passenger",
        "parking_brake"
    };

    public static final class Policy {
        public final boolean valetPause;
        public final int min12vSoc;
        public final boolean allowLock;
        public final boolean allowClimate;
        public final boolean allowCharge;

        public Policy(boolean valetPause, int min12vSoc, boolean allowLock, boolean allowClimate, boolean allowCharge) {
            this.valetPause = valetPause;
            this.min12vSoc = Math.max(55, Math.min(90, min12vSoc));
            this.allowLock = allowLock;
            this.allowClimate = allowClimate;
            this.allowCharge = allowCharge;
        }
    }

    private VehicleController() {}

    public static Policy readPolicyFromHmgApi(HmgApi api) {
        try {
            if (api != null && api.available()) {
                JSONObject s = api.settings();
                if (s != null) {
                    return new Policy(
                            s.optBoolean("valet_pause", false),
                            s.optInt("min_12v_soc", 72),
                            s.optBoolean("allow_lock_control", true),
                            s.optBoolean("allow_climate_control", true),
                            s.optBoolean("allow_charge_control", true));
                }
            }
        } catch (Throwable ignored) {}
        return new Policy(false, 72, true, true, true);
    }

    public static JSONObject buildFullStateMessage(
            HaConfig cfg,
            HomeWifiRoute.Snapshot wifi,
            HmgApi api,
            JSONObject daemonSnap,
            Policy policy) throws JSONException {
        Map<String, String> hmgReadings = new LinkedHashMap<String, String>();
        if (api != null) {
            try {
                if (api.available()) {
                    hmgReadings.putAll(readBatched(api, READ_KEYS));
                }
            } catch (Throwable ignored) {}
        }

        JSONObject msg = new JSONObject();
        msg.put("type", "state");
        msg.put("vehicle_id", cfg != null ? cfg.vehicleId : "gen5w-car");
        msg.put("vehicle_name", cfg != null ? cfg.vehicleName : "Gen5W Vehicle");
        msg.put("mod_version", HaDaemon.VERSION);
        msg.put("timestamp_ms", System.currentTimeMillis());
        msg.put("valet_paused", policy != null && policy.valetPause);

        // Network & Wireless ADB status
        JSONObject net = new JSONObject();
        if (wifi != null) {
            net.put("wifi_ip", wifi.wlanIp);
            net.put("wifi_rssi", wifi.rssiDbm);
            net.put("adb_active", wifi.adbActive);
            net.put("adb_endpoint", wifi.adbEndpoint);
        }
        msg.put("network", net);

        // Core vehicle telemetry
        JSONObject v = new JSONObject();
        putBoolFromRaw(v, "parked", hmgReadings.get("gear.park"));
        putBoolFromRaw(v, "moving", hmgReadings.get("moving"));
        putBoolFromRaw(v, "hv_ready", hmgReadings.get("hv.ready"));
        putBoolFromRaw(v, "parking_brake", hmgReadings.get("parking_brake"));
        putFloatFromRaw(v, "speed_kmh", hmgReadings.get("speed"));
        putFloatFromRaw(v, "hv_soc", hmgReadings.get("hv.soc"));
        putFloatFromRaw(v, "hv_pack_temp_min_c", hmgReadings.get("hv.battery_temp_min"));
        putBoolFromRaw(v, "conditioning_active", hmgReadings.get("hv.conditioning_active"));
        String condState = hmgReadings.get("conditioning.state");
        if (condState != null && !"-".equals(condState)) v.put("conditioning_state", condState);
        putIntFromRaw(v, "soc_12v", hmgReadings.get("battery12v.soc"));
        putIntFromRaw(v, "b12_sensor_state", hmgReadings.get("battery12v.sensor_state"));
        putIntFromRaw(v, "b12_sensor_invalid", hmgReadings.get("battery12v.sensor_invalid"));
        putIntFromRaw(v, "b12_sensor_error", hmgReadings.get("battery12v.sensor_error"));
        putBoolFromRaw(v, "saver_12v", hmgReadings.get("battery12v.saver"));
        putFloatFromRaw(v, "odometer", hmgReadings.get("odometer"));
        putFloatFromRaw(v, "outside_temp_c", hmgReadings.get("outside_temp"));
        putFloatFromRaw(v, "outside_temp_f", hmgReadings.get("outside_temp_f"));
        putStringIfPresent(v, "wheel_heat", hmgReadings.get("wheel_heat"));
        putStringIfPresent(v, "defogger", hmgReadings.get("defogger"));
        putStringIfPresent(v, "seat_heat_driver", hmgReadings.get("seat_heat.driver"));
        putStringIfPresent(v, "seat_heat_passenger", hmgReadings.get("seat_heat.passenger"));
        putStringIfPresent(v, "seat_vent_driver", hmgReadings.get("seat_vent.driver"));
        putStringIfPresent(v, "seat_vent_passenger", hmgReadings.get("seat_vent.passenger"));

        String rawChg = hmgReadings.get("charging");
        if (rawChg != null && !"-".equals(rawChg)) {
            boolean chg = !"0".equals(rawChg) && !"off".equalsIgnoreCase(rawChg) && !"false".equalsIgnoreCase(rawChg);
            v.put("charging", chg);
        }

        // Overlay privileged Binder & GPS readings from HaDaemon when available
        if (daemonSnap != null) {
            if (!v.has("hv_soc") && daemonSnap.has("hv_soc")) v.put("hv_soc", daemonSnap.optDouble("hv_soc"));
            if (daemonSnap.has("hv_soh")) v.put("hv_soh", daemonSnap.optInt("hv_soh"));
            if (daemonSnap.has("hv_energy_kwh")) v.put("hv_energy_kwh", daemonSnap.optDouble("hv_energy_kwh"));
            if (daemonSnap.has("hv_capacity_kwh")) v.put("hv_capacity_kwh", daemonSnap.optDouble("hv_capacity_kwh"));
            if (daemonSnap.has("ac_charge_kw")) v.put("ac_charge_kw", daemonSnap.optDouble("ac_charge_kw"));
            if (daemonSnap.has("ldc_12v_charging")) v.put("ldc_12v_charging", daemonSnap.optBoolean("ldc_12v_charging"));
            if (daemonSnap.has("dte_km")) v.put("dte_km", daemonSnap.optInt("dte_km"));
            if (!v.has("odometer") && daemonSnap.has("odometer")) v.put("odometer", daemonSnap.optDouble("odometer"));
            if (daemonSnap.has("remain_charge_min")) v.put("remain_charge_min", daemonSnap.optLong("remain_charge_min"));
            if (!v.has("soc_12v") && daemonSnap.has("soc_12v")) v.put("soc_12v", daemonSnap.optInt("soc_12v"));
            if (!v.has("b12_sensor_state") && daemonSnap.has("b12_sensor_state")) {
                v.put("b12_sensor_state", daemonSnap.optInt("b12_sensor_state"));
            }
            if (!v.has("b12_sensor_invalid") && daemonSnap.has("b12_sensor_invalid")) {
                v.put("b12_sensor_invalid", daemonSnap.optInt("b12_sensor_invalid"));
            }
            if (!v.has("b12_sensor_error") && daemonSnap.has("b12_sensor_error")) {
                v.put("b12_sensor_error", daemonSnap.optInt("b12_sensor_error"));
            }
            if (!v.has("saver_12v") && daemonSnap.has("saver_12v")) {
                v.put("saver_12v", daemonSnap.optBoolean("saver_12v"));
            }
            if (daemonSnap.has("plugged_in")) v.put("plugged_in", daemonSnap.optBoolean("plugged_in"));
            if (daemonSnap.has("charging")) v.put("charging", daemonSnap.optBoolean("charging"));
            if (daemonSnap.has("doors_locked")) v.put("doors_locked", daemonSnap.optBoolean("doors_locked"));
            if (daemonSnap.has("hvac_on")) v.put("hvac_on", daemonSnap.optBoolean("hvac_on"));
            if (daemonSnap.optBoolean("tmu_wheel_heat", false)) v.put("wheel_heat", "1");
            if (daemonSnap.has("cabin_set_temp_raw")) v.put("cabin_set_temp_raw", daemonSnap.optInt("cabin_set_temp_raw"));
            if (daemonSnap.has("ac_target_soc")) v.put("ac_target_soc", daemonSnap.optInt("ac_target_soc"));
            if (daemonSnap.has("dc_target_soc")) v.put("dc_target_soc", daemonSnap.optInt("dc_target_soc"));
            v.put("power_mode", daemonSnap.optString("power_mode", "checkin"));
            v.put("pwrkeep_held", daemonSnap.optBoolean("pwrkeep_held", false));
            v.put("spool_count", daemonSnap.optInt("spool_count", 0));

            // Optional BLE battery monitor terminal voltage overlay (BVM02, Ancel BM300 Pro/BM7, BM6, BM2)
            if (daemonSnap.has("bvm02_voltage_v")) v.put("bvm02_voltage_v", daemonSnap.optDouble("bvm02_voltage_v"));
            if (daemonSnap.has("bvm02_soc_pct")) v.put("bvm02_soc_pct", daemonSnap.optInt("bvm02_soc_pct"));
            if (daemonSnap.has("bvm02_status")) v.put("bvm02_status", daemonSnap.optString("bvm02_status"));
            if (daemonSnap.has("bvm02_temp_c")) v.put("bvm02_temp_c", daemonSnap.optInt("bvm02_temp_c"));
            if (daemonSnap.has("bvm02_reading_at_ms")) v.put("bvm02_reading_at_ms", daemonSnap.optLong("bvm02_reading_at_ms"));
            if (daemonSnap.has("bvm02_synced_at_ms")) v.put("bvm02_synced_at_ms", daemonSnap.optLong("bvm02_synced_at_ms"));
            if (daemonSnap.has("bvm02_fw")) v.put("bvm02_fw", daemonSnap.optDouble("bvm02_fw"));
            if (daemonSnap.has("bvm02_mac")) v.put("bvm02_mac", daemonSnap.optString("bvm02_mac"));
            if (daemonSnap.has("bvm02_name")) v.put("bvm02_name", daemonSnap.optString("bvm02_name"));
            if (daemonSnap.has("bvm02_protocol")) v.put("bvm02_protocol", daemonSnap.optString("bvm02_protocol"));
            if (daemonSnap.has("bvm02_protocol_label")) v.put("bvm02_protocol_label", daemonSnap.optString("bvm02_protocol_label"));
            if (daemonSnap.has("bvm02_history_count")) v.put("bvm02_history_count", daemonSnap.optInt("bvm02_history_count"));
            if (daemonSnap.has("bvm02_is_24v")) v.put("bvm02_is_24v", daemonSnap.optBoolean("bvm02_is_24v"));

            if (!(policy != null && policy.valetPause)
                    && daemonSnap.has("gps_lat") && daemonSnap.has("gps_lon")) {
                JSONObject gps = new JSONObject();
                gps.put("lat", daemonSnap.optDouble("gps_lat"));
                gps.put("lon", daemonSnap.optDouble("gps_lon"));
                if (daemonSnap.has("gps_accuracy_m")) gps.put("accuracy_m", daemonSnap.optInt("gps_accuracy_m"));
                if (daemonSnap.has("gps_heading")) gps.put("heading", daemonSnap.optInt("gps_heading"));
                msg.put("gps", gps);
            }
        }
        msg.put("vehicle", v);

        // Installed HMG-API version & mod list
        msg.put("installed_mods", readInstalledModsJson(HaDaemon.STATE_JSON_FILE, api, daemonSnap));
        return msg;
    }

    public static JSONObject executeCommand(
            JSONObject cmdObj,
            HmgApi api,
            JSONObject daemonSnap,
            Policy policy) throws JSONException {
        String cmdId = cmdObj.optString("id", "");
        String action = cmdObj.optString("command", "").trim().toLowerCase(Locale.US);
        JSONObject params = cmdObj.optJSONObject("params");
        if (params == null) params = new JSONObject();

        if (policy != null && policy.valetPause && !"sleep_now".equals(action)) {
            return ack(cmdId, action, false, "VALET_PAUSED", "Rejected while Valet / Service Pause is active");
        }

        int soc12v = daemonSnap != null ? daemonSnap.optInt("soc_12v", -1) : -1;
        boolean ignOn = daemonSnap != null && daemonSnap.optBoolean("ignition_on", false);
        boolean charging = daemonSnap != null && daemonSnap.optBoolean("charging", false);
        if (policy != null && !ignOn && !charging && soc12v > 0 && soc12v < policy.min12vSoc
                && !"sleep_now".equals(action) && !"lock".equals(action)) {
            return ack(cmdId, action, false, "LOW_12V_GUARDIAN",
                    "Blocked by 12V Battery Guardian (" + soc12v + "% < " + policy.min12vSoc + "% floor)");
        }

        try {
            if ("lock".equals(action) || "unlock".equals(action)) {
                if (policy != null && !policy.allowLock) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Door lock control disabled in mod settings");
                }
                JSONObject r = HaDaemon.callLoopback(
                        new JSONObject().put("op", "actuate_lock").put("lock", "lock".equals(action)), 5000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "MICOM_ERR", r != null ? r.optString("detail") : "daemon unreachable");
            }

            if ("climate_start".equals(action) || "climate_stop".equals(action)) {
                if (policy != null && !policy.allowClimate) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Climate control disabled in mod settings");
                }
                boolean on = "climate_start".equals(action);
                JSONObject req = new JSONObject()
                        .put("op", "actuate_climate")
                        .put("on", on)
                        .put("defrost", params.optBoolean("defrost", false));
                if (params.has("temp_c")) req.put("temp_c", params.optDouble("temp_c"));
                if (params.has("duration_min")) req.put("duration_min", params.optInt("duration_min", 15));
                JSONObject r = HaDaemon.callLoopback(req, 35000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "HSCAN_ERR", r != null ? r.optString("detail") : "daemon unreachable");
            }

            if ("wheel_heat".equals(action)) {
                if (policy != null && !policy.allowClimate) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Climate control disabled");
                }
                boolean on = params.optBoolean("on", false);
                String mode = on ? "on" : "off";
                String usmRes = "skipped";
                try {
                    api.command("wheel_heat", mode);
                    usmRes = "OK";
                } catch (Throwable t) {
                    usmRes = String.valueOf(t.getMessage());
                }
                JSONObject r = HaDaemon.callLoopback(
                        new JSONObject().put("op", "actuate_wheel_heat").put("on", on), 5000);
                boolean tmuOk = r != null && r.optBoolean("ok", false);
                String detail = "wheel_heat=" + mode + " [usm=" + usmRes + ", " + (r != null ? r.optString("detail") : "tmu=unreachable") + "]";
                boolean ok = "OK".equals(usmRes) || tmuOk;
                return ack(cmdId, action, ok, ok ? "OK" : "ERR", detail);
            }

            if ("seat_heat".equals(action) || "seat_vent".equals(action)) {
                if (policy != null && !policy.allowClimate) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Climate control disabled");
                }
                String seat = params.optString("seat", "driver");
                String level = params.optString("level", "off");
                api.command(action, seat, level);
                return ack(cmdId, action, true, "OK", action + "." + seat + "=" + level);
            }

            if ("charge_door".equals(action)) {
                if (policy != null && !policy.allowCharge) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Charge control disabled");
                }
                String dir = params.optString("state", "open");
                api.command("charge_door", "close".equalsIgnoreCase(dir) ? "close" : "open");
                return ack(cmdId, action, true, "OK", "charge_door=" + dir);
            }

            if ("conditioning".equals(action)) {
                if (policy != null && !policy.allowCharge) {
                    return ack(cmdId, action, false, "POLICY_DENIED", "Charge/conditioning control disabled");
                }
                String mode = params.optBoolean("on", true) ? "start" : "stop";
                api.command("conditioning", mode);
                return ack(cmdId, action, true, "OK", "conditioning=" + mode);
            }

            if ("keep_awake".equals(action)) {
                int mins = params.optInt("minutes", 30);
                JSONObject r = HaDaemon.callLoopback(
                        new JSONObject().put("op", "keep_awake").put("minutes", mins), 4000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "ERR", r != null ? r.optString("detail") : "");
            }

            if ("sleep_now".equals(action)) {
                JSONObject r = HaDaemon.callLoopback(new JSONObject().put("op", "sleep_now"), 4000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "ERR", r != null ? r.optString("detail") : "");
            }

            if ("schedule_wake".equals(action)) {
                JSONObject req = new JSONObject()
                        .put("op", "schedule_wake")
                        .put("enable", params.optBoolean("enable", true))
                        .put("hour", params.optInt("hour", -1))
                        .put("minute", params.optInt("minute", -1));
                JSONObject r = HaDaemon.callLoopback(req, 4000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "ERR", r != null ? r.optString("detail") : "");
            }

            if ("sync_now".equals(action)) {
                HaDaemon.callLoopback(new JSONObject().put("op", "flush_segment").put("reason", "HA_SYNC_NOW"), 5000);
                return ack(cmdId, action, true, "OK", "Flushed telemetry segment for immediate upload");
            }

            if ("inspect_hscan".equals(action)) {
                JSONObject r = HaDaemon.callLoopback(new JSONObject().put("op", "inspect_hscan"), 5000);
                boolean ok = r != null && r.optBoolean("ok", false);
                return ack(cmdId, action, ok, ok ? "OK" : "ERR", r != null ? r.toString() : "unavailable");
            }

            if ("set_charge_limit".equals(action)) {
                return ack(cmdId, action, false, "READ_ONLY_PENDING_VERIFY",
                        "AC/DC charge limit reading is live; CAN write awaits IHEVService.setTargetSOC signature verification");
            }

            return ack(cmdId, action, false, "UNSUPPORTED_COMMAND", "Unknown command: " + action);
        } catch (Throwable t) {
            return ack(cmdId, action, false, "EXEC_ERROR", String.valueOf(t.getMessage()));
        }
    }

    private static JSONObject ack(String id, String command, boolean ok, String code, String detail) throws JSONException {
        JSONObject a = new JSONObject();
        a.put("type", "command_ack");
        a.put("id", id);
        a.put("command", command);
        a.put("ok", ok);
        a.put("code", code);
        a.put("detail", detail == null ? "" : detail);
        a.put("timestamp_ms", System.currentTimeMillis());
        return a;
    }

    private static volatile String cachedHmgApiVersion = "";
    private static volatile long cachedStateSerial = -1L;

    public static JSONObject readInstalledModsJson(File stateJsonFile) {
        return readInstalledModsJson(stateJsonFile, null, null);
    }

    public static JSONObject readInstalledModsJson(File stateJsonFile, HmgApi api, JSONObject daemonSnap) {
        try {
            String rawState = (stateJsonFile != null && stateJsonFile.isFile())
                    ? HaConfig.readUtf8(stateJsonFile) : "";
            long serial = -1L;
            if (!rawState.isEmpty()) {
                try {
                    serial = new JSONObject(rawState).optLong("serial", -1L);
                } catch (Throwable ignored) {}
            }
            String fallback = daemonSnap != null ? daemonSnap.optString("hmgapi_version", "").trim() : "";
            if (fallback.isEmpty() && api != null) {
                if (cachedHmgApiVersion.isEmpty() || (serial > 0L && serial != cachedStateSerial)) {
                    try {
                        HmgApi.Result res = api.call("version");
                        if (res != null && res.code == 0) {
                            String parsed = HaConfig.parseHmgapidVersionOutput(res.text);
                            if (!parsed.isEmpty()) {
                                cachedHmgApiVersion = parsed;
                                cachedStateSerial = serial;
                            }
                        }
                    } catch (Throwable ignored) {}
                }
                fallback = cachedHmgApiVersion;
            } else if (!fallback.isEmpty()) {
                cachedHmgApiVersion = fallback;
                if (serial > 0L) cachedStateSerial = serial;
            } else {
                fallback = cachedHmgApiVersion;
            }
            return HaConfig.parseInstalledModsJson(rawState, fallback);
        } catch (Throwable ignored) {
            return new JSONObject();
        }
    }

    private static Map<String, String> readBatched(HmgApi api, String[] keys) throws IOException {
        Map<String, String> out = new LinkedHashMap<String, String>();
        for (int i = 0; i < keys.length; i += MAX_BATCH_KEYS) {
            int end = Math.min(keys.length, i + MAX_BATCH_KEYS);
            String[] batch = Arrays.copyOfRange(keys, i, end);
            try {
                Map<String, String> part = api.vehicle(batch);
                if (part != null) out.putAll(part);
            } catch (HmgApi.HmgApiException e) {
                for (int k = 0; k < batch.length; k++) {
                    try {
                        Map<String, String> one = api.vehicle(batch[k]);
                        if (one != null) out.putAll(one);
                    } catch (Throwable ignored) {}
                }
            }
        }
        return out;
    }

    private static void putBoolFromRaw(JSONObject dst, String key, String raw) throws JSONException {
        if (raw == null || raw.isEmpty() || "-".equals(raw)) return;
        dst.put(key, "1".equals(raw) || "true".equalsIgnoreCase(raw) || "on".equalsIgnoreCase(raw));
    }

    private static void putIntFromRaw(JSONObject dst, String key, String raw) throws JSONException {
        if (raw == null || raw.isEmpty() || "-".equals(raw)) return;
        try {
            dst.put(key, Math.round(Float.parseFloat(raw.trim())));
        } catch (NumberFormatException ignored) {}
    }

    private static void putFloatFromRaw(JSONObject dst, String key, String raw) throws JSONException {
        if (raw == null || raw.isEmpty() || "-".equals(raw)) return;
        try {
            float f = Float.parseFloat(raw.trim());
            if (!Float.isNaN(f) && Math.abs(f + 40f) > 0.05f) {
                dst.put(key, Math.round(f * 100.0) / 100.0);
            }
        } catch (NumberFormatException ignored) {}
    }

    private static void putStringIfPresent(JSONObject dst, String key, String raw) throws JSONException {
        if (raw == null || raw.isEmpty() || "-".equals(raw)) return;
        dst.put(key, raw.trim());
    }
}
