package dev.lemoyne.homeassistant;

import org.json.JSONObject;

import java.io.File;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Enumeration;
import java.util.List;

/**
 * Pure Home-Wi-Fi route &amp; DNS resolver bridge for {@code hmgapi-homeassistant}.
 *
 * <p>Reads HMG-API's zero-SSID public Wi-Fi status ({@code /data/hmgapi/public/wifi.json}) plus
 * {@code wlan0}'s active IPv4 lease and {@code dhcp.wlan0.dns1}/{@code dns2} properties so all
 * HTTP and WebSocket connections bind strictly to {@code wlan0} ({@code table 95}) and resolve
 * Caddy split-DNS hostnames through the local LAN router — never touching cellular {@code rmnet0}.</p>
 */
public final class HomeWifiRoute {

    public static final File PUBLIC_WIFI_JSON = new File("/data/hmgapi/public/wifi.json");

    public static final class Snapshot {
        public final boolean homeWifiUp;
        public final String wlanIp;
        public final int rssiDbm;
        public final boolean adbActive;
        public final String adbEndpoint;
        public final List<String> dnsServers;
        public final InetAddress bindAddress;

        public Snapshot(
                boolean homeWifiUp,
                String wlanIp,
                int rssiDbm,
                boolean adbActive,
                String adbEndpoint,
                List<String> dnsServers,
                InetAddress bindAddress) {
            this.homeWifiUp = homeWifiUp;
            this.wlanIp = wlanIp == null ? "" : wlanIp;
            this.rssiDbm = rssiDbm;
            this.adbActive = adbActive;
            this.adbEndpoint = adbEndpoint == null ? "" : adbEndpoint;
            this.dnsServers = dnsServers == null
                    ? Collections.<String>emptyList()
                    : Collections.unmodifiableList(new ArrayList<String>(dnsServers));
            this.bindAddress = bindAddress;
        }

        public TlsHttpClient.BindOptions toBindOptions(int dnsTimeoutMs) {
            TlsHttpClient.HostResolver resolver = dnsServers.isEmpty()
                    ? null
                    : new HomeWifiDnsResolver(bindAddress, dnsServers, dnsTimeoutMs, 2);
            return new TlsHttpClient.BindOptions(bindAddress, resolver, "HomeWiFi");
        }
    }

    private HomeWifiRoute() {}

    public static Snapshot sample() {
        return sampleFromFiles(PUBLIC_WIFI_JSON);
    }

    public static Snapshot sampleFromFiles(File wifiJsonFile) {
        boolean stateUp = false;
        int rssi = 0;
        boolean adbActive = false;
        String adbEndpoint = "";
        String jsonIp = "";
        List<String> dns = new ArrayList<String>(4);

        if (wifiJsonFile != null && wifiJsonFile.isFile()) {
            try {
                JSONObject w = new JSONObject(HaConfig.readUtf8(wifiJsonFile));
                String st = w.optString("state", "");
                stateUp = "up".equalsIgnoreCase(st) || "connected".equalsIgnoreCase(st);
                rssi = w.optInt("rssi", 0);
                adbActive = w.optBoolean("adbActive", false);
                adbEndpoint = w.optString("adbEndpoint", "");
                jsonIp = w.optString("ip", "");
                addIfIpv4(dns, w.optString("dns1", ""));
                addIfIpv4(dns, w.optString("dns2", ""));
                addIfIpv4(dns, w.optString("gateway", ""));
            } catch (Exception ignored) {}
        }

        InetAddress wlanAddr = findWlan0Ipv4();
        String ip = wlanAddr != null ? wlanAddr.getHostAddress() : jsonIp;
        if (wlanAddr == null && HomeWifiDnsResolver.isIpv4Literal(jsonIp)) {
            try {
                wlanAddr = InetAddress.getByName(jsonIp);
            } catch (Exception ignored) {}
        }

        addIfIpv4(dns, readSystemProp("dhcp.wlan0.dns1"));
        addIfIpv4(dns, readSystemProp("dhcp.wlan0.dns2"));
        addIfIpv4(dns, readSystemProp("dhcp.wlan0.gateway"));
        if (dns.isEmpty() && HomeWifiDnsResolver.isIpv4Literal(ip)) {
            int lastDot = ip.lastIndexOf('.');
            if (lastDot > 0) {
                addIfIpv4(dns, ip.substring(0, lastDot + 1) + "1");
            }
        }

        if (!adbActive) {
            String port = readSystemProp("service.adb.tcp.port");
            if (!port.isEmpty() && !"0".equals(port) && !"-1".equals(port) && !ip.isEmpty()) {
                adbActive = true;
                adbEndpoint = ip + ":" + port;
            }
        } else if (adbEndpoint.isEmpty() && !ip.isEmpty()) {
            adbEndpoint = ip + ":5555";
        }

        boolean ready = stateUp && !ip.isEmpty() && !ip.startsWith("127.");
        return new Snapshot(ready, ip, rssi, adbActive, adbEndpoint, dns, wlanAddr);
    }

    private static void addIfIpv4(List<String> list, String candidate) {
        if (candidate == null) return;
        String ip = candidate.trim();
        if (HomeWifiDnsResolver.isIpv4Literal(ip) && !"0.0.0.0".equals(ip) && !list.contains(ip)) {
            list.add(ip);
        }
    }

    private static InetAddress findWlan0Ipv4() {
        try {
            NetworkInterface nif = NetworkInterface.getByName("wlan0");
            if (nif == null || !nif.isUp()) return null;
            Enumeration<InetAddress> addrs = nif.getInetAddresses();
            while (addrs.hasMoreElements()) {
                InetAddress a = addrs.nextElement();
                if (a instanceof Inet4Address && !a.isLoopbackAddress()) {
                    String s = a.getHostAddress();
                    // Ignore SoftAP subnet (typically 192.168.43.1 / 192.168.49.1 on Gen5W when AP is active)
                    if (!"192.168.43.1".equals(s) && !"192.168.49.1".equals(s)) {
                        return a;
                    }
                }
            }
        } catch (Throwable ignored) {}
        return null;
    }

    static String readSystemProp(String key) {
        try {
            Class<?> sp = Class.forName("android.os.SystemProperties");
            Object v = sp.getMethod("get", String.class, String.class).invoke(null, key, "");
            return v == null ? "" : v.toString().trim();
        } catch (Throwable ignored) {
            return "";
        }
    }
}
