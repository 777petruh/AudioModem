package com.audiomodem.spp;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.zip.Deflater;
import java.util.zip.Inflater;

/**
 * Сжатие текста между Android и ПК (ESP32 передаёт байты прозрачно и о сжатии не знает).
 * Сжатое сообщение — ASCII-строка "~Z1:" + Base64(zlib(UTF-8)).
 * Формат совместим с pc_modem.py (Python zlib + base64).
 */
public final class TextCompression {
    public static final String PREFIX = "~Z1:";
    /** Строки короче этого размера не сжимаем — выгоды нет. */
    public static final int MIN_BYTES = 32;
    /** Защита от «бомбы» при распаковке. */
    public static final int MAX_DECOMPRESSED = 65536;

    private TextCompression() {}

    /** Сжать текст, если это уменьшает размер и результат укладывается в лимит. */
    public static String compress(String text) {
        if (text == null) return null;
        try {
            byte[] raw = text.getBytes(StandardCharsets.UTF_8);
            if (raw.length < MIN_BYTES) return text;
            Deflater def = new Deflater(Deflater.BEST_COMPRESSION);
            byte[] packed;
            try {
                def.setInput(raw);
                def.finish();
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buf = new byte[1024];
                while (!def.finished()) {
                    int n = def.deflate(buf);
                    if (n <= 0) break;
                    out.write(buf, 0, n);
                }
                packed = out.toByteArray();
            } finally {
                def.end();
            }
            String enc = PREFIX + Base64.getEncoder().encodeToString(packed);
            int encLen = enc.getBytes(StandardCharsets.UTF_8).length;
            if (encLen <= ModemProtocol.MAX_MESSAGE_BYTES && encLen < raw.length) {
                return enc;
            }
        } catch (Exception ignored) {
        }
        return text;
    }

    /** Распаковать сжатый текст; при любой ошибке вернуть исходную строку. */
    public static String decompress(String text) {
        if (text == null || !text.startsWith(PREFIX)) return text;
        Inflater inf = null;
        try {
            byte[] comp = Base64.getDecoder().decode(text.substring(PREFIX.length()));
            inf = new Inflater();
            inf.setInput(comp);
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[1024];
            int total = 0;
            while (!inf.finished()) {
                int n = inf.inflate(buf);
                if (n == 0) {
                    if (inf.needsInput() || inf.needsDictionary()) break;
                    continue;
                }
                total += n;
                if (total > MAX_DECOMPRESSED) return text;
                out.write(buf, 0, n);
            }
            if (!inf.finished()) return text;
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception e) {
            return text;
        } finally {
            if (inf != null) inf.end();
        }
    }
}
