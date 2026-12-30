package com.audiomodem.spp;

import java.util.ArrayList;
import java.util.List;

/** Общий журнал (терминал + отладочный HEX-лог), переживает пересоздание Activity. */
public final class LogStore {
    public interface Listener {
        void onEntryAdded(LogEntry entry);
        void onCleared();
    }

    private static final int MAX_ENTRIES = 3000;
    private static final LogStore INSTANCE = new LogStore();

    private final List<LogEntry> entries = new ArrayList<>();
    private final List<Listener> listeners = new ArrayList<>();

    private LogStore() {}

    public static LogStore get() {
        return INSTANCE;
    }

    public synchronized void add(LogEntry entry) {
        entries.add(entry);
        if (entries.size() > MAX_ENTRIES) {
            entries.subList(0, entries.size() - MAX_ENTRIES).clear();
        }
        for (Listener l : new ArrayList<>(listeners)) l.onEntryAdded(entry);
    }

    public synchronized void clear() {
        entries.clear();
        for (Listener l : new ArrayList<>(listeners)) l.onCleared();
    }

    public synchronized List<LogEntry> snapshot() {
        return new ArrayList<>(entries);
    }

    public synchronized void addListener(Listener l) {
        if (!listeners.contains(l)) listeners.add(l);
    }

    public synchronized void removeListener(Listener l) {
        listeners.remove(l);
    }
}
