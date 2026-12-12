package dev.lemoyne.homeassistant;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.zip.GZIPOutputStream;

/**
 * Minimal pure-Java POSIX ustar {@code .tar.gz} builder so scrubbed Phase 0 telematics stack
 * introspection and wake latency reports upload as compact single-commit archives to
 * {@code lemoyneiv/openlink-logs} over {@code rmnet*} LTE.
 */
public final class TarGzArchive {

    private final Map<String, byte[]> entries = new LinkedHashMap<String, byte[]>();

    public TarGzArchive addUtf8(String fileName, String content) {
        try {
            entries.put(fileName, (content == null ? "" : content).getBytes("UTF-8"));
        } catch (IOException e) {
            throw new IllegalStateException(e);
        }
        return this;
    }

    public TarGzArchive addBytes(String fileName, byte[] data) {
        entries.put(fileName, data == null ? new byte[0] : data);
        return this;
    }

    public byte[] buildTarGz(long mtimeEpochSec) throws IOException {
        ByteArrayOutputStream rawOut = new ByteArrayOutputStream(4096);
        GZIPOutputStream gz = new GZIPOutputStream(rawOut);
        try {
            long ts = mtimeEpochSec > 0L ? mtimeEpochSec : (System.currentTimeMillis() / 1000L);
            for (Map.Entry<String, byte[]> e : entries.entrySet()) {
                byte[] data = e.getValue();
                byte[] header = buildUstarHeader(e.getKey(), data.length, ts);
                gz.write(header);
                gz.write(data);
                int rem = data.length % 512;
                if (rem != 0) {
                    gz.write(new byte[512 - rem]);
                }
            }
            gz.write(new byte[1024]); // Two 512-byte zero blocks terminate tar archive
            gz.finish();
        } finally {
            gz.close();
        }
        return rawOut.toByteArray();
    }

    private static byte[] buildUstarHeader(String name, int size, long mtimeSec) throws IOException {
        byte[] h = new byte[512];
        String safeName = name.length() > 99 ? name.substring(name.length() - 99) : name;
        writeAscii(h, 0, 100, safeName);
        writeOctal(h, 100, 8, 0644L);
        writeOctal(h, 108, 8, 0L);
        writeOctal(h, 116, 8, 0L);
        writeOctal(h, 124, 12, size);
        writeOctal(h, 136, 12, mtimeSec);
        for (int i = 148; i < 156; i++) {
            h[i] = ' ';
        }
        h[156] = '0';
        writeAscii(h, 257, 6, "ustar");
        h[263] = '0';
        h[264] = '0';

        int sum = 0;
        for (int i = 0; i < 512; i++) {
            sum += (h[i] & 0xFF);
        }
        String chk = String.format(Locale.US, "%06o", Integer.valueOf(sum));
        byte[] cb = chk.getBytes("US-ASCII");
        System.arraycopy(cb, 0, h, 148, Math.min(6, cb.length));
        h[154] = 0;
        h[155] = ' ';
        return h;
    }

    private static void writeAscii(byte[] dst, int off, int maxLen, String s) throws IOException {
        byte[] b = s.getBytes("US-ASCII");
        System.arraycopy(b, 0, dst, off, Math.min(maxLen - 1, b.length));
    }

    private static void writeOctal(byte[] dst, int off, int fieldLen, long val) throws IOException {
        int digits = fieldLen - 1;
        String oct = String.format(Locale.US, "%0" + digits + "o", Long.valueOf(val));
        byte[] b = oct.getBytes("US-ASCII");
        System.arraycopy(b, 0, dst, off, Math.min(digits, b.length));
        dst[off + digits] = 0;
    }
}
