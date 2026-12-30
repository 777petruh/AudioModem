package com.audiomodem.spp;

/** Разбор строк, которые ESP32 отправляет в терминал телефона. */
public final class LineParser {
    private LineParser() {}

    public static LineEvent parse(String line) {
        if (line == null) return new LineEvent(LineEvent.Type.EMPTY, "", 0, "");
        String s = line;
        if (s.endsWith("\r")) s = s.substring(0, s.length() - 1);
        String raw = s;
        s = s.trim();
        if (s.isEmpty()) return new LineEvent(LineEvent.Type.EMPTY, raw, 0, "");

        LineEvent.Type t = LineEvent.Type.OTHER;
        int value = 0;
        String text = "";

        if (s.equals("PONG")) {
            t = LineEvent.Type.PONG;
        } else if (s.equals("OK:DEBUG=ON")) {
            t = LineEvent.Type.DEBUG_ON;
        } else if (s.equals("OK:DEBUG=OFF")) {
            t = LineEvent.Type.DEBUG_OFF;
        } else if (s.equals("OK:MODE=SETUP")) {
            t = LineEvent.Type.MODE_SETUP;
        } else if (s.equals("OK:MODE=WORK")) {
            t = LineEvent.Type.MODE_WORK;
        } else if (s.equals("OK:TONE=ON")) {
            t = LineEvent.Type.TONE_ON;
        } else if (s.equals("OK:TONE=OFF")) {
            t = LineEvent.Type.TONE_OFF;
        } else if (s.startsWith("OK:VOL=")) {
            t = LineEvent.Type.VOLUME;
            value = parseIntSafe(s.substring(7), -1);
        } else if (s.startsWith("OK:BAUD=")) {
            t = LineEvent.Type.BAUD;
            value = parseIntSafe(s.substring(8), -1);
        } else if (s.startsWith("BAUD=")) {
            t = LineEvent.Type.BAUD;
            value = parseIntSafe(s.substring(5), -1);
        } else if (s.startsWith("ERR:BAUD")) {
            t = LineEvent.Type.BAUD_ERROR;
            value = parseIntInParens(s);
        } else if (s.equals("OK:SENT")) {
            t = LineEvent.Type.TX_SENT;
        } else if (s.equals("ERR:TX_FAIL")) {
            t = LineEvent.Type.TX_FAIL;
        } else if (s.equals("ERR:BUSY")) {
            t = LineEvent.Type.BUSY;
        } else if (s.equals("ERR:TOO_LONG")) {
            t = LineEvent.Type.TOO_LONG;
        } else if (s.equals("ERR:NO_MEM")) {
            t = LineEvent.Type.NO_MEM;
        } else if (s.startsWith("RECV:")) {
            t = LineEvent.Type.RECV;
            text = s.substring(5);
        } else if (s.startsWith("BYTES:")) {
            t = LineEvent.Type.DEBUG_BYTES;
            text = s.substring(6).trim();
        } else if (s.startsWith("NO_BYTES")) {
            t = LineEvent.Type.DEBUG_NO_BYTES;
            text = s;
        } else if (s.startsWith("ARQ:NAK")) {
            t = LineEvent.Type.ARQ_NAK;
            value = parseIntAfter(s, "seq=");
            text = s;
        } else if (s.startsWith("ARQ:TIMEOUT")) {
            t = LineEvent.Type.ARQ_TIMEOUT;
            value = parseIntAfter(s, "seq=");
            text = s;
        } else {
            text = s;
        }
        return new LineEvent(t, raw, value, text);
    }

    static int parseIntSafe(String s, int def) {
        try {
            return Integer.parseInt(s.trim());
        } catch (NumberFormatException e) {
            return def;
        }
    }

    private static int parseIntInParens(String s) {
        int open = s.indexOf('(');
        int close = s.indexOf(')', open + 1);
        if (open < 0 || close < 0) return -1;
        return parseIntSafe(s.substring(open + 1, close), -1);
    }

    private static int parseIntAfter(String s, String key) {
        int i = s.indexOf(key);
        if (i < 0) return -1;
        int start = i + key.length();
        int end = start;
        while (end < s.length() && Character.isDigit(s.charAt(end))) end++;
        return parseIntSafe(s.substring(start, end), -1);
    }
}
