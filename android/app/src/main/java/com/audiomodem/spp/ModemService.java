package com.audiomodem.spp;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothSocket;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.os.Binder;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;

import androidx.core.app.NotificationCompat;
import androidx.core.app.ServiceCompat;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Фоновая служба: держит SPP-соединение с ESP32, разбирает строки и хранит состояние модема. */
public class ModemService extends Service {

    /** Стандартный UUID Bluetooth SPP. */
    public static final UUID SPP_UUID = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB");

    public static final int TX_IDLE = 0;
    public static final int TX_SENDING = 1;
    public static final int TX_SENT = 2;
    public static final int TX_FAIL = 3;

    private static final String CHANNEL_ID = "modem_spp";
    private static final int NOTIF_ID = 1;

    public interface Listener {
        void onStateChanged();
    }

    /** Снимок состояния для UI. */
    public static final class State {
        public boolean connected;
        public String deviceName = "";
        public boolean debugEnabled;
        public boolean setupMode;
        public boolean toneActive;
        public int baud = 300;
        public int volume = -1;        // -1 — ещё неизвестно
        public int txState = TX_IDLE;
        public int sentCount;
        public int receivedCount;
        public String lastError = "";
    }

    public class LocalBinder extends Binder {
        public ModemService getService() {
            return ModemService.this;
        }
    }

    /** Результат отправки сообщения. */
    public static final int SEND_OK = 0;
    public static final int SEND_NOT_CONNECTED = 1;
    public static final int SEND_EMPTY = 2;
    public static final int SEND_TOO_LONG = 3;

    private final IBinder binder = new LocalBinder();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final List<Listener> listeners = new ArrayList<>();
    private final State state = new State();

    private volatile SppConnection connection;
    private SharedPreferences prefs;

    @Override
    public void onCreate() {
        super.onCreate();
        prefs = getSharedPreferences("modem", MODE_PRIVATE);
        state.debugEnabled = prefs.getBoolean("debug", false);
        createNotificationChannel();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return binder;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        disconnect();
        executor.shutdownNow();
        super.onDestroy();
    }

    // ================== НАБЛЮДАТЕЛИ ==================

    public void addListener(Listener l) {
        if (!listeners.contains(l)) listeners.add(l);
    }

    public void removeListener(Listener l) {
        listeners.remove(l);
    }

    private void notifyChanged() {
        for (Listener l : new ArrayList<>(listeners)) l.onStateChanged();
    }

    public synchronized State getStateCopy() {
        State s = new State();
        s.connected = state.connected;
        s.deviceName = state.deviceName;
        s.debugEnabled = state.debugEnabled;
        s.setupMode = state.setupMode;
        s.toneActive = state.toneActive;
        s.baud = state.baud;
        s.volume = state.volume;
        s.txState = state.txState;
        s.sentCount = state.sentCount;
        s.receivedCount = state.receivedCount;
        s.lastError = state.lastError;
        return s;
    }

    public boolean isConnected() {
        return state.connected;
    }

    // ================== ПОДКЛЮЧЕНИЕ ==================

    public void connect(BluetoothDevice device) {
        if (state.connected) return;
        final String name = device.getName() != null ? device.getName() : device.getAddress();
        // Поднять foreground немедленно: у startForegroundService есть 5 с до системного ANR,
        // а socket.connect() может занять больше времени (или не удаться).
        startForegroundNotification(name);
        main.post(() -> {
            state.deviceName = name;
            state.txState = TX_IDLE;
            state.lastError = "";
            notifyChanged();
        });
        executor.execute(() -> {
            BluetoothSocket socket = null;
            try {
                // Discovery не запускаем, поэтому BLUETOOTH_SCAN не нужен
                // (cancelDiscovery() без него выбрасывает SecurityException на Android 12+).
                socket = device.createRfcommSocketToServiceRecord(SPP_UUID);
                socket.connect();
            } catch (IOException | SecurityException e) {
                try {
                    if (socket != null) socket.close();
                } catch (IOException ignored) {
                }
                final String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                addLocalEntry("Не удалось подключиться: " + msg, true);
                main.post(() -> {
                    state.connected = false;
                    state.lastError = msg;
                    notifyChanged();
                    stopForegroundAndSelf();
                });
                return;
            }
            final BluetoothSocket ready = socket;
            main.post(() -> {
                if (connection != null) {
                    // Пока шло подключение, пользователь нажал «Отключить».
                    try {
                        ready.close();
                    } catch (IOException ignored) {
                    }
                    return;
                }
                SppConnection conn = new SppConnection(ready, new SppConnection.Listener() {
                    @Override
                    public void onLine(String line) {
                        main.post(() -> handleLine(line));
                    }

                    @Override
                    public void onClosed(String reason) {
                        main.post(() -> handleClosed(reason));
                    }
                });
                connection = conn;
                state.connected = true;
                state.lastError = "";
                addLocalEntry("Подключено к " + name, false);
                notifyChanged();
                conn.start();
                // Синхронизация состояния с ESP32
                conn.sendLine("CMD:BAUD?");
                if (state.debugEnabled) conn.sendLine("CMD:DEBUG=1");
            });
        });
    }

    public void disconnect() {
        SppConnection conn = connection;
        if (conn != null) {
            conn.close("Отключено пользователем");
        }
        main.post(() -> {
            if (state.connected) {
                state.connected = false;
                notifyChanged();
            }
            stopForegroundAndSelf();
        });
    }

    private void handleClosed(String reason) {
        SppConnection conn = connection;
        connection = null;
        if (conn != null) {
            // Причина уже обработана в close()
        }
        if (state.connected) {
            state.connected = false;
            state.txState = TX_IDLE;
            state.toneActive = false;
            state.setupMode = false;
            addLocalEntry(reason, true);
            notifyChanged();
        }
        stopForegroundAndSelf();
    }

    private void stopForegroundAndSelf() {
        if (!state.connected) {
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE);
            stopSelf();
        }
    }

    // ================== ПРИЁМ СТРОК ==================

    private void handleLine(String line) {
        LineEvent ev = LineParser.parse(line);
        if (ev.type == LineEvent.Type.EMPTY) return;

        switch (ev.type) {
            case PONG:
                addLocalEntry("PONG — связь по Bluetooth есть", false);
                break;
            case DEBUG_ON:
                state.debugEnabled = true;
                prefs.edit().putBoolean("debug", true).apply();
                addLocalEntry("Режим отладки ESP32 включён", false);
                break;
            case DEBUG_OFF:
                state.debugEnabled = false;
                prefs.edit().putBoolean("debug", false).apply();
                addLocalEntry("Режим отладки ESP32 выключен", false);
                break;
            case MODE_SETUP:
                state.setupMode = true;
                state.toneActive = false;
                addLocalEntry("Режим калибровки включён", false);
                break;
            case MODE_WORK:
                state.setupMode = false;
                state.toneActive = false;
                addLocalEntry("Рабочий режим", false);
                break;
            case TONE_ON:
                state.toneActive = true;
                addLocalEntry("Тестовый тон 1200 Гц включён", false);
                break;
            case TONE_OFF:
                state.toneActive = false;
                addLocalEntry("Тестовый тон выключен", false);
                break;
            case VOLUME:
                if (ev.intValue >= 0) state.volume = ev.intValue;
                addLocalEntry("Громкость ЦАП = " + ev.intValue, false);
                break;
            case BAUD:
                if (ev.intValue > 0) state.baud = ev.intValue;
                addLocalEntry("Скорость модема = " + ev.intValue + " бод", false);
                break;
            case BAUD_ERROR:
                state.lastError = "недопустимая скорость, текущая " + ev.intValue;
                addLocalEntry("ERR:BAUD — недопустимая скорость, текущая " + ev.intValue, true);
                break;
            case TX_SENT:
                state.txState = TX_SENT;
                state.sentCount++;
                addLocalEntry("OK:SENT — сообщение доставлено на ПК", false);
                break;
            case TX_FAIL:
                state.txState = TX_FAIL;
                state.lastError = "TX_FAIL";
                addLocalEntry("ERR:TX_FAIL — не удалось доставить сообщение", true);
                break;
            case BUSY:
                if (state.txState == TX_SENDING) state.txState = TX_FAIL;
                addLocalEntry("ERR:BUSY — очередь ESP32 занята", true);
                break;
            case TOO_LONG:
                if (state.txState == TX_SENDING) state.txState = TX_FAIL;
                addLocalEntry("ERR:TOO_LONG — сообщение длиннее 8192 байт", true);
                break;
            case NO_MEM:
                if (state.txState == TX_SENDING) state.txState = TX_FAIL;
                addLocalEntry("ERR:NO_MEM — не хватает памяти на ESP32", true);
                break;
            case RECV:
                state.receivedCount++;
                LogStore.get().add(new LogEntry(System.currentTimeMillis(), LogEntry.KIND_RX,
                        TextCompression.decompress(ev.text), line, false));
                break;
            case DEBUG_BYTES:
                LogStore.get().add(new LogEntry(System.currentTimeMillis(), LogEntry.KIND_DEBUG,
                        "BYTES:" + ev.text, line, false));
                break;
            case DEBUG_NO_BYTES:
            case ARQ_NAK:
            case ARQ_TIMEOUT:
                LogStore.get().add(new LogEntry(System.currentTimeMillis(), LogEntry.KIND_DEBUG,
                        ev.raw, line, false));
                break;
            default:
                addLocalEntry(ev.raw, false);
                break;
        }
        notifyChanged();
    }

    private void addLocalEntry(String text, boolean error) {
        LogStore.get().add(new LogEntry(System.currentTimeMillis(),
                error ? LogEntry.KIND_ERROR : LogEntry.KIND_SYSTEM, text, null, false));
    }

    // ================== ОТПРАВКА ==================

    /** Отправить команду ESP32 (строка без \n; добавляется автоматически). */
    public boolean sendCommand(String command) {
        SppConnection conn = connection;
        if (conn == null || !state.connected) return false;
        String cmd = command.trim();
        if (cmd.isEmpty()) return false;
        conn.sendLine(cmd);
        LogStore.get().add(new LogEntry(System.currentTimeMillis(), LogEntry.KIND_SYSTEM,
                "→ " + cmd, cmd, true));
        return true;
    }

    /**
     * Отправить текстовое сообщение на ПК через ESP32.
     * Переходы строк не разрывают сообщение на несколько: протокол ESP32 строковый (\n —
     * разделитель команд), поэтому переводы строк заменяются на пробел, и текст уходит
     * одним сообщением целиком.
     */
    public int sendMessage(String text) {
        SppConnection conn = connection;
        if (conn == null || !state.connected) return SEND_NOT_CONNECTED;
        if (text == null) return SEND_EMPTY;
        // Заменяем переводы строк (в т.ч. \r\n) на пробел; пустые строки схлопываются.
        String line = normalizeForWire(text);
        if (line.isEmpty()) return SEND_EMPTY;

        // Сжатие применяется, только если оно уменьшает размер (см. TextCompression).
        String payload = TextCompression.compress(line);
        byte[] wireBytes = payload.getBytes(StandardCharsets.UTF_8);
        if (wireBytes.length > ModemProtocol.MAX_MESSAGE_BYTES) return SEND_TOO_LONG;
        boolean usePrefix = prefs.getBoolean("data_prefix", true);
        String wire = (usePrefix ? "DATA:" : "") + payload;
        conn.sendLine(wire);
        LogStore.get().add(new LogEntry(System.currentTimeMillis(), LogEntry.KIND_USER,
                line, wire, true));
        state.txState = TX_SENDING;
        state.lastError = "";
        notifyChanged();
        return SEND_OK;
    }

    /** Подготовка многострочного текста к отправке: переводы строк → один пробел. */
    public static String normalizeForWire(String text) {
        if (text == null) return "";
        return text.replaceAll("\\s+", " ").trim();
    }

    /** Количество байт UTF-8 в тексте (для индикации лимита). */
    public static int utf8Length(String text) {
        return text.getBytes(StandardCharsets.UTF_8).length;
    }

    public boolean isDataPrefixEnabled() {
        return prefs.getBoolean("data_prefix", true);
    }

    public void setDataPrefixEnabled(boolean enabled) {
        prefs.edit().putBoolean("data_prefix", enabled).apply();
        notifyChanged();
    }

    /** Включить/выключить режим отладки на ESP32. */
    public void requestDebug(boolean enabled) {
        state.debugEnabled = enabled;
        prefs.edit().putBoolean("debug", enabled).apply();
        SppConnection conn = connection;
        if (conn != null && state.connected) {
            conn.sendLine(enabled ? "CMD:DEBUG=1" : "CMD:DEBUG=0");
        }
        notifyChanged();
    }

    public boolean isDebugEnabled() {
        return state.debugEnabled;
    }

    // ================== УВЕДОМЛЕНИЕ ==================

    private void createNotificationChannel() {
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm == null) return;
        NotificationChannel ch = new NotificationChannel(CHANNEL_ID,
                getString(R.string.channel_name), NotificationManager.IMPORTANCE_LOW);
        ch.setDescription(getString(R.string.channel_desc));
        nm.createNotificationChannel(ch);
    }

    private void startForegroundNotification(String deviceName) {
        Intent intent = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 0, intent,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification notification = new NotificationCompat.Builder(this, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_notification)
                .setContentTitle(getString(R.string.notif_title))
                .setContentText(getString(R.string.notif_text, deviceName))
                .setContentIntent(pi)
                .setOngoing(true)
                .build();
        int type = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                ? ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE : 0;
        ServiceCompat.startForeground(this, NOTIF_ID, notification, type);
    }
}
