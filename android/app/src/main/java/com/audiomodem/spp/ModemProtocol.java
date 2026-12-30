package com.audiomodem.spp;

/**
 * Протокол AFSK-модема ESP32 (v2 с ARQ).
 * Кадр данных: [0x55 x6] [0xD5] [SEQ] [LEN|0x80(MORE)] [данные 1..120] [CRC8].
 * Управляющий кадр: [0x55 x2] [0xD6 ACK | 0xD7 NAK] [SEQ] [CRC8(SEQ)].
 */
public final class ModemProtocol {
    public static final int SYNC_BYTE = 0xD5;
    public static final int SYNC_ACK = 0xD6;
    public static final int SYNC_NAK = 0xD7;
    public static final int PREAMBLE_BYTE = 0x55;
    public static final int MAX_PAYLOAD = 120;
    public static final int MAX_MESSAGE_BYTES = 8192;
    public static final int[] SUPPORTED_BAUDS = {300, 600};
    public static final int MIN_VOL = 10;
    public static final int MAX_VOL = 127;

    private ModemProtocol() {}

    public static int crc8(byte[] data, int offset, int length) {
        int crc = 0;
        for (int i = 0; i < length; i++) {
            crc ^= data[offset + i] & 0xFF;
            for (int b = 0; b < 8; b++) {
                crc = ((crc & 0x80) != 0) ? (((crc << 1) ^ 0x07) & 0xFF) : ((crc << 1) & 0xFF);
            }
        }
        return crc;
    }

    public static int frameCrc8(int seq, int lenFlags, byte[] payload, int offset, int length) {
        int crc = 0;
        crc = crcStep(crc, seq & 0xFF);
        crc = crcStep(crc, lenFlags & 0xFF);
        for (int i = 0; i < length; i++) {
            crc = crcStep(crc, payload[offset + i] & 0xFF);
        }
        return crc;
    }

    private static int crcStep(int crc, int value) {
        crc ^= value;
        for (int b = 0; b < 8; b++) {
            crc = ((crc & 0x80) != 0) ? (((crc << 1) ^ 0x07) & 0xFF) : ((crc << 1) & 0xFF);
        }
        return crc;
    }

    /** Разбиение текста на фрагменты по 120 байт UTF-8 (как на ESP32 и ПК). */
    public static java.util.List<byte[]> splitChunks(byte[] utf8) {
        java.util.List<byte[]> chunks = new java.util.ArrayList<>();
        if (utf8 == null) return chunks;
        int total = Math.min(utf8.length, MAX_MESSAGE_BYTES);
        for (int off = 0; off < total; off += MAX_PAYLOAD) {
            int len = Math.min(MAX_PAYLOAD, total - off);
            byte[] chunk = new byte[len];
            System.arraycopy(utf8, off, chunk, 0, len);
            chunks.add(chunk);
        }
        return chunks;
    }

    /** Сборка кадра данных в байтовый поток (без преамбулы управления). */
    public static byte[] buildDataFrame(int seq, boolean more, byte[] payload) {
        int len = Math.min(payload.length, MAX_PAYLOAD);
        byte[] frame = new byte[6 + 3 + len + 1];
        int p = 0;
        for (int i = 0; i < 6; i++) frame[p++] = PREAMBLE_BYTE;
        int lenFlags = len | (more ? 0x80 : 0x00);
        frame[p++] = (byte) SYNC_BYTE;
        frame[p++] = (byte) (seq & 0xFF);
        frame[p++] = (byte) lenFlags;
        System.arraycopy(payload, 0, frame, p, len);
        p += len;
        frame[p] = (byte) frameCrc8(seq, lenFlags, payload, 0, len);
        return frame;
    }

    public static byte[] buildControlFrame(int kind, int seq) {
        int s = seq & 0xFF;
        byte[] frame = new byte[2 + 3];
        frame[0] = PREAMBLE_BYTE;
        frame[1] = PREAMBLE_BYTE;
        frame[2] = (byte) kind;
        frame[3] = (byte) s;
        frame[4] = (byte) crc8(new byte[]{(byte) s}, 0, 1);
        return frame;
    }

    public static int clampVolume(int v) {
        return Math.max(MIN_VOL, Math.min(MAX_VOL, v));
    }
}
