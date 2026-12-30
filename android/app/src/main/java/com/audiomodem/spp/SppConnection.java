package com.audiomodem.spp;

import android.bluetooth.BluetoothSocket;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicBoolean;

/** Обёртка над Bluetooth Classic RFCOMM-сокетом: чтение строк и очередь записи. */
public final class SppConnection {

    public interface Listener {
        /** Строка без завершающего \n (и \r). Вызывается из потока чтения. */
        void onLine(String line);

        /** Соединение закрыто (по инициативе любой стороны или из-за ошибки). */
        void onClosed(String reason);
    }

    private static final int MAX_LINE = 16 * 1024;

    private final BluetoothSocket socket;
    private final Listener listener;
    private final BlockingQueue<String> writeQueue = new LinkedBlockingQueue<>();
    private final AtomicBoolean closed = new AtomicBoolean(false);
    private volatile Thread readerThread;
    private volatile Thread writerThread;

    public SppConnection(BluetoothSocket socket, Listener listener) {
        this.socket = socket;
        this.listener = listener;
    }

    public void start() {
        final InputStream in;
        final OutputStream out;
        try {
            in = socket.getInputStream();
            out = socket.getOutputStream();
        } catch (IOException e) {
            close("Ошибка сокета: " + e.getMessage());
            return;
        }
        readerThread = new Thread(() -> readLoop(in), "SppReader");
        readerThread.setDaemon(true);
        readerThread.start();
        writerThread = new Thread(() -> writeLoop(out), "SppWriter");
        writerThread.setDaemon(true);
        writerThread.start();
    }

    /** Поставить строку в очередь отправки (добавляется \n). */
    public void sendLine(String line) {
        if (closed.get()) return;
        writeQueue.offer(line + "\n");
    }

    public boolean isClosed() {
        return closed.get();
    }

    private void readLoop(InputStream in) {
        byte[] buf = new byte[512];
        StringBuilder acc = new StringBuilder();
        String reason = "Соединение закрыто";
        try {
            while (!closed.get()) {
                int n = in.read(buf);
                if (n < 0) {
                    reason = "ESP32 закрыл соединение";
                    break;
                }
                for (int i = 0; i < n; i++) {
                    char c = (char) (buf[i] & 0xFF);
                    if (c == '\n') {
                        String line = acc.toString();
                        if (line.endsWith("\r")) line = line.substring(0, line.length() - 1);
                        acc.setLength(0);
                        listener.onLine(line);
                    } else if (c != '\r') {
                        if (acc.length() < MAX_LINE) acc.append(c);
                    }
                }
            }
        } catch (IOException e) {
            if (!closed.get()) reason = "Разрыв связи: " + e.getMessage();
        } finally {
            close(reason);
        }
    }

    private void writeLoop(OutputStream out) {
        try {
            while (!closed.get()) {
                String line = writeQueue.take();
                byte[] data = line.getBytes(StandardCharsets.UTF_8);
                // ESP32 (Arduino BluetoothSerial) имеет RX-очередь 512 байт; при залповой
                // отправке длинной строки она переполняется и байты теряются. Пишем кусками
                // с паузами, чтобы ESP32 успевала вычитывать очередь (loopTask).
                final int chunk = 96;
                final int pauseMs = 12;
                for (int off = 0; off < data.length; off += chunk) {
                    int len = Math.min(chunk, data.length - off);
                    out.write(data, off, len);
                    out.flush();
                    if (off + len < data.length) {
                        Thread.sleep(pauseMs);
                    }
                }
            }
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        } catch (IOException e) {
            close("Ошибка записи: " + e.getMessage());
        }
    }

    public void close(String reason) {
        if (!closed.compareAndSet(false, true)) return;
        writeQueue.clear();
        try {
            socket.close();
        } catch (IOException ignored) {
        }
        Thread w = writerThread;
        if (w != null) w.interrupt();
        listener.onClosed(reason);
    }
}
