package dev.lemoyne.homeassistant;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Pure-Java RFC 6455 WebSocket + HTTP archive uploader built atop {@link TlsHttpClient}.
 *
 * <p>Works identically over plain LAN ({@code http://} / {@code ws://}) and Caddy 2 split-DNS
 * ({@code https://} / {@code wss://} via TLS 1.2 ECDHE-AES-GCM on Android 4.4 KitKat).</p>
 */
public final class HaWebSocketClient {

    private static final String WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    private static final SecureRandom RNG = new SecureRandom();
    private static final int MAX_WS_FRAME_BYTES = 2 * 1024 * 1024;

    public static final int OPCODE_CONTINUATION = 0x0;
    public static final int OPCODE_TEXT         = 0x1;
    public static final int OPCODE_BINARY       = 0x2;
    public static final int OPCODE_CLOSE        = 0x8;
    public static final int OPCODE_PING         = 0x9;
    public static final int OPCODE_PONG         = 0xA;

    public interface Listener {
        void onOpen(HaWebSocketClient client);
        void onJsonMessage(HaWebSocketClient client, JSONObject message);
        void onClosed(HaWebSocketClient client, String reason);
    }

    private final HaConfig config;
    private final TlsHttpClient.BindOptions bindOptions;
    private final TlsHttpClient httpClient;
    private final Object writeLock = new Object();

    private volatile TlsHttpClient.DuplexStream stream;
    private volatile boolean closed = false;

    public HaWebSocketClient(HaConfig config, TlsHttpClient.BindOptions bindOptions) {
        this(config, bindOptions, 8000, 45000);
    }

    public HaWebSocketClient(
            HaConfig config,
            TlsHttpClient.BindOptions bindOptions,
            int connectTimeoutMs,
            int readTimeoutMs) {
        this.config = config;
        this.bindOptions = bindOptions;
        List<X509Certificate> extra = PinnedRoots.parsePemCertificates(config != null ? config.customCaPem : "");
        this.httpClient = new TlsHttpClient(connectTimeoutMs, readTimeoutMs, extra, true);
    }

    public void runBlocking(Listener listener) throws IOException {
        if (config == null || !config.isConfigured()) {
            throw new IOException("Home Assistant is not configured");
        }
        HaConfig.ParsedEndpoint ep = config.parseEndpoint();
        if (ep == null) {
            throw new IOException("Invalid Home Assistant URL: " + config.haUrl);
        }

        byte[] rawKey = new byte[16];
        RNG.nextBytes(rawKey);
        String wsKey = base64Encode(rawKey);
        String expectedAccept = computeAcceptKey(wsKey);

        TlsHttpClient.DuplexStream ds = httpClient.openDuplexStream(
                ep.useTls, ep.host, ep.port, ep.host, bindOptions);
        this.stream = ds;
        try {
            String wsPath = ep.apiPath("/api/gen5w/ws");
            int defaultPort = ep.useTls ? 443 : 80;
            String hostHdr = (ep.port == defaultPort) ? ep.host : (ep.host + ":" + ep.port);

            StringBuilder req = new StringBuilder(512);
            req.append("GET ").append(wsPath).append(" HTTP/1.1\r\n");
            req.append("Host: ").append(hostHdr).append("\r\n");
            req.append("Upgrade: websocket\r\n");
            req.append("Connection: Upgrade\r\n");
            req.append("Sec-WebSocket-Key: ").append(wsKey).append("\r\n");
            req.append("Sec-WebSocket-Version: 13\r\n");
            req.append("Authorization: Bearer ").append(config.scopedToken).append("\r\n");
            req.append("X-Gen5W-Vehicle: ").append(config.vehicleId).append("\r\n");
            req.append("User-Agent: hmgapi-homeassistant/0.1.0\r\n\r\n");

            synchronized (writeLock) {
                ds.out.write(req.toString().getBytes("UTF-8"));
                ds.out.flush();
            }

            String statusLine = readHeaderLine(ds.in);
            if (statusLine == null || (!statusLine.contains(" 101 ") && !statusLine.endsWith(" 101"))) {
                throw new IOException("WebSocket upgrade rejected: " + statusLine);
            }
            String gotAccept = "";
            while (true) {
                String hdr = readHeaderLine(ds.in);
                if (hdr == null || hdr.isEmpty()) break;
                int c = hdr.indexOf(':');
                if (c > 0) {
                    String k = hdr.substring(0, c).trim().toLowerCase(Locale.US);
                    String v = hdr.substring(c + 1).trim();
                    if ("sec-websocket-accept".equals(k)) {
                        gotAccept = v;
                    }
                }
            }
            if (!expectedAccept.equals(gotAccept)) {
                throw new IOException("Invalid Sec-WebSocket-Accept from server");
            }

            // Switch socket read timeout to 65s (server or client pings every 25s)
            ds.setReadTimeout(65000);
            if (listener != null) {
                listener.onOpen(this);
            }

            ByteArrayOutputStream fragBuf = null;
            int fragOpcode = 0;

            while (!closed) {
                int b0 = ds.in.read();
                if (b0 < 0) break;
                int b1 = ds.in.read();
                if (b1 < 0) throw new EOFException("Truncated WebSocket frame header");

                boolean fin = (b0 & 0x80) != 0;
                int opcode = b0 & 0x0F;
                boolean masked = (b1 & 0x80) != 0;
                long len = b1 & 0x7F;
                if (len == 126) {
                    byte[] ext = readExact(ds.in, 2);
                    len = ((ext[0] & 0xFF) << 8) | (ext[1] & 0xFF);
                } else if (len == 127) {
                    byte[] ext = readExact(ds.in, 8);
                    len = 0L;
                    for (int i = 0; i < 8; i++) {
                        len = (len << 8) | (ext[i] & 0xFF);
                    }
                }
                if (len < 0 || len > MAX_WS_FRAME_BYTES) {
                    throw new IOException("WebSocket frame exceeds 2 MB safety limit: " + len);
                }
                byte[] maskKey = masked ? readExact(ds.in, 4) : null;
                byte[] payload = readExact(ds.in, (int) len);
                if (masked && maskKey != null) {
                    for (int i = 0; i < payload.length; i++) {
                        payload[i] ^= maskKey[i & 3];
                    }
                }

                if (opcode == OPCODE_PING) {
                    sendFrame(OPCODE_PONG, payload);
                    continue;
                }
                if (opcode == OPCODE_PONG) {
                    continue;
                }
                if (opcode == OPCODE_CLOSE) {
                    closed = true;
                    try {
                        sendFrame(OPCODE_CLOSE, new byte[0]);
                    } catch (Throwable ignored) {}
                    break;
                }

                if (opcode == OPCODE_CONTINUATION) {
                    if (fragBuf != null) {
                        fragBuf.write(payload);
                        if (fin) {
                            byte[] full = fragBuf.toByteArray();
                            int op = fragOpcode;
                            fragBuf = null;
                            if (op == OPCODE_TEXT) dispatchText(listener, full);
                        }
                    }
                } else if (!fin) {
                    fragOpcode = opcode;
                    fragBuf = new ByteArrayOutputStream(payload.length * 2);
                    fragBuf.write(payload);
                } else if (opcode == OPCODE_TEXT) {
                    dispatchText(listener, payload);
                }
            }
            if (listener != null) {
                listener.onClosed(this, "eof");
            }
        } finally {
            closed = true;
            ds.closeQuietly();
        }
    }

    private void dispatchText(Listener listener, byte[] utf8) {
        if (listener == null) return;
        try {
            JSONObject obj = new JSONObject(new String(utf8, "UTF-8"));
            listener.onJsonMessage(this, obj);
        } catch (Exception ignored) {}
    }

    public void sendJson(JSONObject obj) throws IOException {
        if (obj == null) return;
        sendFrame(OPCODE_TEXT, obj.toString().getBytes("UTF-8"));
    }

    public void sendPing() throws IOException {
        sendFrame(OPCODE_PING, "gen5w".getBytes("US-ASCII"));
    }

    public void sendFrame(int opcode, byte[] payload) throws IOException {
        TlsHttpClient.DuplexStream ds = this.stream;
        if (closed || ds == null) {
            throw new IOException("WebSocket is closed");
        }
        byte[] data = payload == null ? new byte[0] : payload;
        byte[] mask = new byte[4];
        RNG.nextBytes(mask);

        ByteArrayOutputStream frame = new ByteArrayOutputStream(14 + data.length);
        frame.write(0x80 | (opcode & 0x0F));
        if (data.length < 126) {
            frame.write(0x80 | data.length);
        } else if (data.length <= 0xFFFF) {
            frame.write(0x80 | 126);
            frame.write((data.length >>> 8) & 0xFF);
            frame.write(data.length & 0xFF);
        } else {
            frame.write(0x80 | 127);
            long l = data.length;
            for (int i = 7; i >= 0; i--) {
                frame.write((int) ((l >>> (i * 8)) & 0xFF));
            }
        }
        frame.write(mask);
        byte[] maskedData = new byte[data.length];
        for (int i = 0; i < data.length; i++) {
            maskedData[i] = (byte) (data[i] ^ mask[i & 3]);
        }
        frame.write(maskedData);

        byte[] raw = frame.toByteArray();
        synchronized (writeLock) {
            ds.out.write(raw);
            ds.out.flush();
        }
    }

    public void close() {
        closed = true;
        TlsHttpClient.DuplexStream ds = this.stream;
        if (ds != null) {
            ds.closeQuietly();
        }
    }

    public TlsHttpClient.HttpResponse uploadArchive(
            String archiveKind,
            String fileName,
            byte[] tarGzBytes) throws IOException {
        HaConfig.ParsedEndpoint ep = config.parseEndpoint();
        if (ep == null) throw new IOException("Invalid Home Assistant URL");
        Map<String, String> hdrs = new LinkedHashMap<String, String>();
        hdrs.put("Authorization", "Bearer " + config.scopedToken);
        hdrs.put("Content-Type", "application/gzip");
        hdrs.put("X-Gen5W-Vehicle", config.vehicleId);
        hdrs.put("X-Gen5W-Kind", archiveKind == null ? "telemetry" : archiveKind);
        hdrs.put("X-Gen5W-Filename", fileName == null ? "telemetry.tar.gz" : fileName);
        return httpClient.execute(
                ep.useTls,
                "POST",
                ep.host,
                ep.port,
                ep.host,
                ep.apiPath("/api/gen5w/upload"),
                hdrs,
                tarGzBytes,
                bindOptions);
    }

    public TlsHttpClient.HttpResponse postEvent(JSONObject payload) throws IOException {
        HaConfig.ParsedEndpoint ep = config.parseEndpoint();
        if (ep == null) throw new IOException("Invalid Home Assistant URL");
        Map<String, String> hdrs = new LinkedHashMap<String, String>();
        hdrs.put("Authorization", "Bearer " + config.scopedToken);
        hdrs.put("Content-Type", "application/json; charset=utf-8");
        hdrs.put("X-Gen5W-Vehicle", config.vehicleId);
        return httpClient.execute(
                ep.useTls,
                "POST",
                ep.host,
                ep.port,
                ep.host,
                ep.apiPath("/api/gen5w/event"),
                hdrs,
                payload.toString().getBytes("UTF-8"),
                bindOptions);
    }

    public TlsHttpClient.HttpResponse uploadBvm02History(JSONObject payload) throws IOException {
        HaConfig.ParsedEndpoint ep = config.parseEndpoint();
        if (ep == null) throw new IOException("Invalid Home Assistant URL");
        Map<String, String> hdrs = new LinkedHashMap<String, String>();
        hdrs.put("Authorization", "Bearer " + config.scopedToken);
        hdrs.put("Content-Type", "application/json; charset=utf-8");
        hdrs.put("X-Gen5W-Vehicle", config.vehicleId);
        return httpClient.execute(
                ep.useTls,
                "POST",
                ep.host,
                ep.port,
                ep.host,
                ep.apiPath("/api/gen5w/bvm02/history"),
                hdrs,
                payload.toString().getBytes("UTF-8"),
                bindOptions);
    }

    public static String computeAcceptKey(String secWebSocketKey) {
        try {
            MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
            byte[] digest = sha1.digest((secWebSocketKey.trim() + WS_GUID).getBytes("US-ASCII"));
            return base64Encode(digest);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    private static final char[] B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/".toCharArray();

    public static String base64Encode(byte[] in) {
        if (in == null || in.length == 0) return "";
        StringBuilder sb = new StringBuilder(((in.length + 2) / 3) * 4);
        int i = 0;
        while (i < in.length) {
            int b0 = in[i++] & 0xFF;
            int b1 = (i < in.length) ? (in[i++] & 0xFF) : -1;
            int b2 = (i < in.length) ? (in[i++] & 0xFF) : -1;
            sb.append(B64[b0 >>> 2]);
            sb.append(B64[((b0 & 0x03) << 4) | (b1 < 0 ? 0 : (b1 >>> 4))]);
            sb.append(b1 < 0 ? '=' : B64[((b1 & 0x0F) << 2) | (b2 < 0 ? 0 : (b2 >>> 6))]);
            sb.append(b2 < 0 ? '=' : B64[b2 & 0x3F]);
        }
        return sb.toString();
    }

    private static String readHeaderLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream(128);
        while (true) {
            int b = in.read();
            if (b < 0) return buf.size() == 0 ? null : new String(buf.toByteArray(), "US-ASCII");
            if (b == '\n') break;
            if (b != '\r') {
                buf.write(b);
                if (buf.size() > 8192) throw new IOException("HTTP header line too long");
            }
        }
        return new String(buf.toByteArray(), "US-ASCII");
    }

    private static byte[] readExact(InputStream in, int len) throws IOException {
        byte[] out = new byte[len];
        int off = 0;
        while (off < len) {
            int n = in.read(out, off, len - off);
            if (n < 0) throw new EOFException("EOF reading WebSocket payload");
            off += n;
        }
        return out;
    }
}
