package com.audiomodem.spp;

/** Разобранная строка, пришедшая от ESP32 (или локальное событие). */
public final class LineEvent {

    public enum Type {
        EMPTY,
        PONG,
        DEBUG_ON,
        DEBUG_OFF,
        MODE_SETUP,
        MODE_WORK,
        TONE_ON,
        TONE_OFF,
        VOLUME,
        BAUD,
        BAUD_ERROR,
        TX_SENT,
        TX_FAIL,
        BUSY,
        TOO_LONG,
        NO_MEM,
        RECV,
        DEBUG_BYTES,
        DEBUG_NO_BYTES,
        ARQ_NAK,
        ARQ_TIMEOUT,
        OTHER
    }

    public final Type type;
    public final String raw;
    /** Числовое значение для VOLUME/BAUD/BAUD_ERROR/ARQ (seq). */
    public final int intValue;
    /** Текст для RECV/DEBUG_BYTES/OTHER. */
    public final String text;

    public LineEvent(Type type, String raw, int intValue, String text) {
        this.type = type;
        this.raw = raw;
        this.intValue = intValue;
        this.text = text;
    }

    public boolean isDebug() {
        return type == Type.DEBUG_BYTES
                || type == Type.DEBUG_NO_BYTES
                || type == Type.ARQ_NAK
                || type == Type.ARQ_TIMEOUT;
    }

    public boolean isError() {
        return type == Type.BAUD_ERROR
                || type == Type.TX_FAIL
                || type == Type.BUSY
                || type == Type.TOO_LONG
                || type == Type.NO_MEM;
    }
}
