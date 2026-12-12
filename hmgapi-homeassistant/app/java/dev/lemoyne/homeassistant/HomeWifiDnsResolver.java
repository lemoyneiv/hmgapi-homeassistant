package dev.lemoyne.homeassistant;

import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.IDN;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Pure-Java RFC 1035 IPv4 {@code A}-record DNS client bound to the Gen5W head unit's
 * {@code wlan0} address when HMG-API Home Wi-Fi ({@code table 95}) is active.
 *
 * <p>Why this exists: when {@code hmgapi-openlink} is granted {@code overrides.allow_cellular}
 * so LTE works away from home, Android's {@code netd} keeps default DNS on {@code rmnet0} (LTE).
 * Sending RFC 1035 queries directly from a socket bound to {@code wlan0}'s IPv4 address to
 * {@code dhcp.wlan0.dns1}/{@code dns2} (routed via {@code table 95}) guarantees zero cellular DNS
 * traffic at home and works in underground/metal garages where LTE has zero signal.</p>
 */
public final class HomeWifiDnsResolver implements TlsHttpClient.HostResolver {

    private static final SecureRandom RNG = new SecureRandom();
    private static final int TYPE_A = 1;
    private static final int CLASS_IN = 1;

    private final InetAddress localBindAddress;
    private final List<InetSocketAddress> servers;
    private final int timeoutMs;
    private final int maxConsecutiveTimeouts;

    public HomeWifiDnsResolver(InetAddress localBindAddress, List<String> dnsServerIps, int timeoutMs) {
        this(localBindAddress, dnsServerIps, timeoutMs, 0);
    }

    public HomeWifiDnsResolver(
            InetAddress localBindAddress,
            List<String> dnsServerIps,
            int timeoutMs,
            int maxConsecutiveTimeouts) {
        this.localBindAddress = localBindAddress;
        this.timeoutMs = Math.max(500, timeoutMs);
        this.maxConsecutiveTimeouts = Math.max(0, maxConsecutiveTimeouts);
        List<InetSocketAddress> list = new ArrayList<InetSocketAddress>(4);
        if (dnsServerIps != null) {
            for (int i = 0; i < dnsServerIps.size(); i++) {
                String raw = dnsServerIps.get(i);
                if (raw == null) continue;
                String ip = raw.trim();
                if (ip.isEmpty() || !isIpv4Literal(ip)) continue;
                try {
                    InetSocketAddress isa = new InetSocketAddress(InetAddress.getByName(ip), 53);
                    if (!list.contains(isa)) {
                        list.add(isa);
                    }
                } catch (IOException ignored) {}
            }
        }
        this.servers = Collections.unmodifiableList(list);
    }

    public HomeWifiDnsResolver(
            InetAddress localBindAddress,
            InetSocketAddress[] customEndpoints,
            int timeoutMs) {
        this(localBindAddress, customEndpoints, timeoutMs, 0);
    }

    public HomeWifiDnsResolver(
            InetAddress localBindAddress,
            InetSocketAddress[] customEndpoints,
            int timeoutMs,
            int maxConsecutiveTimeouts) {
        this.localBindAddress = localBindAddress;
        this.timeoutMs = Math.max(250, timeoutMs);
        this.maxConsecutiveTimeouts = Math.max(0, maxConsecutiveTimeouts);
        List<InetSocketAddress> list = new ArrayList<InetSocketAddress>(
                customEndpoints == null ? 0 : customEndpoints.length);
        if (customEndpoints != null) {
            for (int i = 0; i < customEndpoints.length; i++) {
                if (customEndpoints[i] != null) {
                    list.add(customEndpoints[i]);
                }
            }
        }
        this.servers = Collections.unmodifiableList(list);
    }

    @Override
    public InetAddress resolve(String host) throws IOException {
        if (host == null || host.trim().isEmpty()) {
            throw new IOException("Empty hostname");
        }
        String clean = host.trim();
        if (isIpv4Literal(clean)) {
            return InetAddress.getByName(clean);
        }
        if (servers.isEmpty()) {
            throw new IOException("No Home Wi-Fi DNS servers configured for wlan0");
        }

        String asciiHost;
        try {
            asciiHost = IDN.toASCII(clean);
        } catch (Exception e) {
            asciiHost = clean;
        }
        while (asciiHost.endsWith(".")) {
            asciiHost = asciiHost.substring(0, asciiHost.length() - 1);
        }

        IOException lastErr = null;
        int consecutiveTimeouts = 0;
        for (int i = 0; i < servers.size(); i++) {
            InetSocketAddress srv = servers.get(i);
            int txId = RNG.nextInt(0xFFFF) & 0xFFFF;
            byte[] query = buildQueryPacket(txId, asciiHost);
            try {
                InetAddress ans = queryServer(srv, txId, query);
                if (ans != null) {
                    return ans;
                }
                consecutiveTimeouts = 0;
            } catch (java.net.SocketTimeoutException ste) {
                lastErr = ste;
                consecutiveTimeouts++;
                if (maxConsecutiveTimeouts > 0 && consecutiveTimeouts >= maxConsecutiveTimeouts) {
                    break;
                }
            } catch (IOException e) {
                lastErr = e;
                consecutiveTimeouts = 0;
            }
        }
        if (lastErr != null) {
            throw lastErr;
        }
        throw new IOException("No IPv4 A record found for " + clean + " via Home Wi-Fi DNS");
    }

    private InetAddress queryServer(InetSocketAddress server, int txId, byte[] query)
            throws IOException {
        boolean retryTcp = false;
        IOException udpErr = null;
        DatagramSocket udp = null;
        try {
            udp = localBindAddress != null
                    ? new DatagramSocket(new InetSocketAddress(localBindAddress, 0))
                    : new DatagramSocket();
            udp.setSoTimeout(timeoutMs);
            DatagramPacket out = new DatagramPacket(query, query.length, server);
            udp.send(out);

            byte[] buf = new byte[1500];
            DatagramPacket in = new DatagramPacket(buf, buf.length);
            udp.receive(in);
            int len = in.getLength();
            byte[] pkt = new byte[len];
            System.arraycopy(buf, in.getOffset(), pkt, 0, len);

            if (len >= 12 && readU16(pkt, 0) == txId && (pkt[2] & 0x02) != 0) {
                // TC=1 (Truncated): RFC 1035 §4.2.2 retry over TCP
                retryTcp = true;
            } else {
                return parseAnswerPacket(txId, pkt);
            }
        } catch (IOException e) {
            udpErr = e;
            retryTcp = !(e instanceof java.net.SocketTimeoutException);
        } finally {
            if (udp != null) {
                try {
                    udp.close();
                } catch (Throwable ignored) {}
            }
        }

        if (retryTcp) {
            try {
                byte[] tcpPkt = queryTcp(server, query);
                return parseAnswerPacket(txId, tcpPkt);
            } catch (IOException tcpEx) {
                throw udpErr != null ? udpErr : tcpEx;
            }
        }
        if (udpErr != null) {
            throw udpErr;
        }
        return null;
    }

    private byte[] queryTcp(InetSocketAddress server, byte[] query) throws IOException {
        Socket sock = new Socket();
        try {
            if (localBindAddress != null) {
                sock.bind(new InetSocketAddress(localBindAddress, 0));
            }
            sock.connect(server, timeoutMs);
            sock.setSoTimeout(timeoutMs);
            sock.setTcpNoDelay(true);
            DataOutputStream dos = new DataOutputStream(sock.getOutputStream());
            dos.writeShort(query.length);
            dos.write(query);
            dos.flush();

            DataInputStream dis = new DataInputStream(sock.getInputStream());
            int respLen = dis.readUnsignedShort();
            if (respLen < 12 || respLen > 65535) {
                throw new IOException("Invalid TCP DNS response length: " + respLen);
            }
            byte[] resp = new byte[respLen];
            dis.readFully(resp);
            return resp;
        } finally {
            try {
                sock.close();
            } catch (Throwable ignored) {}
        }
    }

    static byte[] buildQueryPacket(int txId, String host) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream(96);
        writeU16(out, txId & 0xFFFF);
        writeU16(out, 0x0100); // QR=0, OPCODE=0, RD=1
        writeU16(out, 1);      // QDCOUNT=1
        writeU16(out, 0);      // ANCOUNT=0
        writeU16(out, 0);      // NSCOUNT=0
        writeU16(out, 0);      // ARCOUNT=0

        String[] labels = host.split("\\.");
        if (labels.length == 0) {
            throw new IOException("Invalid DNS name: " + host);
        }
        for (int i = 0; i < labels.length; i++) {
            byte[] lb = labels[i].getBytes("US-ASCII");
            if (lb.length == 0 || lb.length > 63) {
                throw new IOException("Invalid DNS label in " + host);
            }
            out.write(lb.length);
            out.write(lb);
        }
        out.write(0);          // Root label
        writeU16(out, TYPE_A);
        writeU16(out, CLASS_IN);
        return out.toByteArray();
    }

    static InetAddress parseAnswerPacket(int expectedTxId, byte[] pkt) throws IOException {
        if (pkt == null || pkt.length < 12) {
            throw new IOException("Short DNS response");
        }
        int txId = readU16(pkt, 0);
        if (txId != (expectedTxId & 0xFFFF)) {
            throw new IOException("DNS transaction ID mismatch");
        }
        int flags = readU16(pkt, 2);
        if ((flags & 0x8000) == 0) {
            throw new IOException("DNS packet is not a response");
        }
        int rcode = flags & 0x000F;
        if (rcode != 0) {
            throw new IOException("DNS RCODE " + rcode);
        }

        int qdCount = readU16(pkt, 4);
        int anCount = readU16(pkt, 6);
        int pos = 12;

        for (int q = 0; q < qdCount; q++) {
            pos = skipDnsName(pkt, pos);
            if (pos + 4 > pkt.length) {
                throw new IOException("Truncated DNS question");
            }
            pos += 4;
        }

        for (int a = 0; a < anCount; a++) {
            pos = skipDnsName(pkt, pos);
            if (pos + 10 > pkt.length) {
                throw new IOException("Truncated DNS RR header");
            }
            int type = readU16(pkt, pos);
            int cls = readU16(pkt, pos + 2);
            int rdLen = readU16(pkt, pos + 8);
            pos += 10;
            if (pos + rdLen > pkt.length) {
                throw new IOException("Truncated DNS RDATA");
            }
            if (type == TYPE_A && cls == CLASS_IN && rdLen == 4) {
                byte[] ip4 = new byte[4];
                System.arraycopy(pkt, pos, ip4, 0, 4);
                return InetAddress.getByAddress(ip4);
            }
            pos += rdLen;
        }
        return null;
    }

    private static int skipDnsName(byte[] pkt, int offset) throws IOException {
        int pos = offset;
        int jumps = 0;
        while (pos < pkt.length) {
            int len = pkt[pos] & 0xFF;
            if (len == 0) {
                return pos + 1;
            }
            if ((len & 0xC0) == 0xC0) {
                if (pos + 1 >= pkt.length) {
                    throw new IOException("Truncated DNS compression pointer");
                }
                return pos + 2;
            }
            if ((len & 0xC0) != 0) {
                throw new IOException("Unsupported DNS label type");
            }
            pos += 1 + len;
            if (++jumps > 128) {
                throw new IOException("DNS label loop");
            }
        }
        throw new IOException("Unterminated DNS name");
    }

    static boolean isIpv4Literal(String s) {
        if (s == null || s.isEmpty()) return false;
        String[] parts = s.split("\\.", -1);
        if (parts.length != 4) return false;
        for (int i = 0; i < 4; i++) {
            String p = parts[i];
            if (p.isEmpty() || p.length() > 3) return false;
            int val = 0;
            for (int j = 0; j < p.length(); j++) {
                char c = p.charAt(j);
                if (c < '0' || c > '9') return false;
                val = val * 10 + (c - '0');
            }
            if (val > 255) return false;
        }
        return true;
    }

    private static int readU16(byte[] b, int off) {
        return ((b[off] & 0xFF) << 8) | (b[off + 1] & 0xFF);
    }

    private static void writeU16(ByteArrayOutputStream out, int v) {
        out.write((v >>> 8) & 0xFF);
        out.write(v & 0xFF);
    }
}
