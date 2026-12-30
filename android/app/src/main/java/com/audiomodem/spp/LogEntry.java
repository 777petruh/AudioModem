package com.audiomodem.spp;

/** Запись журнала: входящее/исходящее сообщение или системное событие. */
public final class LogEntry {
    public static final int KIND_USER = 0;    // исходящее сообщение пользователя
    public static final int KIND_RX = 1;      // RECV: текст с ПК
    public static final int KIND_SYSTEM = 2;  // служебные ответы ESP32 / команды
    public static final int KIND_ERROR = 3;   // ERR:*
    public static final int KIND_DEBUG = 4;   // BYTES / NO_BYTES / ARQ
    public static final int KIND_LOCAL = 5;   // локальные события приложения (без провода)

    public final long timestamp;
    public final int kind;
    /** Текст для отображения в терминале. */
    public final String text;
    /** Исходная строка на проводе (без завершающего \n); null для KIND_LOCAL. */
    public final String wire;
    /** Направление для вкладки «Отладка»: true — исходящая (→), false — входящая (←). */
    public final boolean outgoing;
    /** Состояние «развёрнуто» для длинных записей в терминале (только UI). */
    public boolean expanded;

    public LogEntry(long timestamp, int kind, String text, String wire, boolean outgoing) {
        this.timestamp = timestamp;
        this.kind = kind;
        this.text = text;
        this.wire = wire;
        this.outgoing = outgoing;
    }
}
