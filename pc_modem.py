import argparse
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from datetime import datetime

import numpy as np
import sounddevice as sd

BAUD_RATE = 300
SAMPLE_RATES = (48000, 44100)
FREQ_SPACE = 1200.0
FREQ_MARK = 2400.0
SYNC_BYTE = 0xD5
MAX_PAYLOAD = 120

MIN_TONE_MAG = 0.012
START_RATIO = 1.30
STOP_RATIO = 1.15
SILENCE_RMS = 0.007


def calc_crc8(data: bytes) -> int:
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


class ModemCodec:
    def __init__(self, sample_rate: int):
        self.sample_rate = float(sample_rate)
        self.samples_bit = int(round(self.sample_rate / BAUD_RATE))
        self.trim = self.samples_bit // 5
        self.core_len = self.samples_bit - 2 * self.trim
        self.frame_samples = self.samples_bit * 10

        n_full = np.arange(self.samples_bit, dtype=np.float32)
        n_core = np.arange(self.core_len, dtype=np.float32)

        self.ref_space_full = np.exp(
            -2j * np.pi * FREQ_SPACE * n_full / self.sample_rate
        ).astype(np.complex64)
        self.ref_mark_full = np.exp(
            -2j * np.pi * FREQ_MARK * n_full / self.sample_rate
        ).astype(np.complex64)
        self.ref_space_core = np.exp(
            -2j * np.pi * FREQ_SPACE * n_core / self.sample_rate
        ).astype(np.complex64)
        self.ref_mark_core = np.exp(
            -2j * np.pi * FREQ_MARK * n_core / self.sample_rate
        ).astype(np.complex64)

    def mag_full(self, samples: np.ndarray) -> tuple[float, float]:
        x = np.asarray(samples, dtype=np.float32)
        if len(x) != self.samples_bit:
            return 0.0, 0.0
        x = x - np.mean(x)
        m0 = abs(np.dot(x, self.ref_space_full)) / self.samples_bit
        m1 = abs(np.dot(x, self.ref_mark_full)) / self.samples_bit
        return float(m0), float(m1)

    def mag_core(self, bit_samples: np.ndarray) -> tuple[float, float]:
        x = np.asarray(bit_samples, dtype=np.float32)
        if len(x) != self.samples_bit:
            return 0.0, 0.0
        x = x[self.trim:self.trim + self.core_len]
        x = x - np.mean(x)
        m0 = abs(np.dot(x, self.ref_space_core)) / self.core_len
        m1 = abs(np.dot(x, self.ref_mark_core)) / self.core_len
        return float(m0), float(m1)

    def encode_payload(self, text: str) -> bytes:
        raw = text.strip().encode("utf-8")
        if not raw:
            return b""
        if len(raw) <= MAX_PAYLOAD:
            return raw
        raw = raw[:MAX_PAYLOAD]
        while raw:
            try:
                raw.decode("utf-8")
                break
            except UnicodeDecodeError:
                raw = raw[:-1]
        return raw

    def _generate_bit(self, bit_val: int, phase: float) -> tuple[np.ndarray, float]:
        freq = FREQ_MARK if bit_val else FREQ_SPACE
        t = np.arange(self.samples_bit, dtype=np.float32) / self.sample_rate
        samples = 0.7 * np.sin(phase + 2.0 * np.pi * freq * t)
        duration = self.samples_bit / self.sample_rate
        new_phase = (phase + 2.0 * np.pi * freq * duration) % (2.0 * np.pi)
        return samples.astype(np.float32), new_phase

    def build_signal(self, payload: bytes, append_silence: bool = True) -> np.ndarray:
        if not payload:
            raise ValueError("Empty payload")
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("Payload too long")
        crc = calc_crc8(payload)
        frame = (
            b"\x55" * 6
            + bytes([SYNC_BYTE, len(payload)])
            + payload
            + bytes([crc])
        )

        chunks = []
        phase = 0.0
        for byte in frame:
            s, phase = self._generate_bit(0, phase)
            chunks.append(s)
            for bit_idx in range(8):
                s, phase = self._generate_bit((byte >> bit_idx) & 1, phase)
                chunks.append(s)
            s, phase = self._generate_bit(1, phase)
            chunks.append(s)

        s, _ = self._generate_bit(1, phase)
        chunks.append(s)
        if append_silence:
            chunks.append(np.zeros(int(self.sample_rate * 0.25), dtype=np.float32))
        return np.concatenate(chunks)


class FrameDecoder:
    def __init__(self, codec: ModemCodec, on_message, on_debug=None):
        self.codec = codec
        self.on_message = on_message
        self.on_debug = on_debug
        self.step_search = max(1, codec.samples_bit // 40)
        self.frame_samples = codec.samples_bit * 10
        self.ring = np.zeros(0, dtype=np.float32)
        self.silence_samples = 0
        self.state = "WAIT_SYNC"
        self.expected_len = 0
        self.rx_buf = bytearray()
        self.frame_bytes = bytearray()
        self.preamble_bytes = bytearray()
        self.searching_peak = False
        self.best_diff = 0.0
        self.declining_steps = 0

    def _emit_debug(self, text: str):
        if self.on_debug is not None:
            self.on_debug(text)

    def _reset_frame(self):
        self.state = "WAIT_SYNC"
        self.expected_len = 0
        self.rx_buf.clear()
        self.frame_bytes.clear()
        self.preamble_bytes.clear()

    def reset(self):
        self.ring = np.zeros(0, dtype=np.float32)
        self.silence_samples = 0
        self.searching_peak = False
        self.best_diff = 0.0
        self.declining_steps = 0
        self._reset_frame()

    def feed(self, samples: np.ndarray):
        samples = np.asarray(samples, dtype=np.float32)
        if len(samples) == 0:
            return
        block_rms = float(np.sqrt(np.mean(samples ** 2)))
        if block_rms < SILENCE_RMS:
            self.silence_samples += len(samples)
            if self.silence_samples > int(self.codec.sample_rate * 0.20):
                if len(self.ring) > 0 or self.state != "WAIT_SYNC" or self.searching_peak:
                    self.reset()
            return

        self.silence_samples = 0
        self.ring = np.concatenate((self.ring, samples))
        self._process_ring()

    def _try_decode_byte(self) -> bool:
        codec = self.codec
        sb = codec.samples_bit
        value = 0
        valid = True

        for bit_idx in range(8):
            pos = (bit_idx + 1) * sb
            b0, b1 = codec.mag_core(self.ring[pos:pos + sb])
            if (b0 + b1) < MIN_TONE_MAG * 0.7:
                valid = False
                break
            if b1 > b0:
                value |= 1 << bit_idx

        if not valid:
            return False

        stop_pos = 9 * sb
        stop0, stop1 = codec.mag_core(self.ring[stop_pos:stop_pos + sb])
        if stop1 <= stop0 * STOP_RATIO:
            return False

        self._handle_byte(value)
        return True

    def _handle_byte(self, value: int):
        if self.state == "WAIT_SYNC":
            if value == 0x55:
                self.preamble_bytes.append(value)
                if len(self.preamble_bytes) > 16:
                    del self.preamble_bytes[0]
            elif value == SYNC_BYTE:
                self.frame_bytes = bytearray(self.preamble_bytes)
                self.frame_bytes.append(value)
                self.preamble_bytes.clear()
                self.state = "WAIT_LEN"
                self.expected_len = 0
                self.rx_buf.clear()
                self._emit_debug("[SYNC] 0xD5")
            else:
                self.preamble_bytes.clear()
                self._emit_debug(f"[BYTE] 0x{value:02X}")

        elif self.state == "WAIT_LEN":
            self.frame_bytes.append(value)
            if 0 < value <= MAX_PAYLOAD:
                self.expected_len = value
                self.rx_buf.clear()
                self.state = "READ_PAYLOAD"
            else:
                self._emit_debug(f"[ERR LEN] 0x{value:02X}")
                self._reset_frame()

        elif self.state == "READ_PAYLOAD":
            self.frame_bytes.append(value)
            self.rx_buf.append(value)
            if len(self.rx_buf) >= self.expected_len:
                self.state = "READ_CRC"

        elif self.state == "READ_CRC":
            self.frame_bytes.append(value)
            calc = calc_crc8(bytes(self.rx_buf))
            raw_hex = self.frame_bytes.hex(" ").upper()
            if calc == value:
                message = bytes(self.rx_buf).decode("utf-8", errors="replace")
                self._emit_debug(f"[RX HEX] {raw_hex}")
                self.on_message(message)
            else:
                self._emit_debug(
                    f"[CRC ERR] ожидалось 0x{calc:02X}, получено 0x{value:02X} "
                    f"[RX HEX] {raw_hex}"
                )
            self._reset_frame()

    def _process_ring(self):
        codec = self.codec
        sb = codec.samples_bit
        frame_samples = self.frame_samples

        while len(self.ring) >= frame_samples + sb // 4:
            s0, s1 = codec.mag_full(self.ring[:sb])
            diff = s0 - s1

            if (s0 + s1) > MIN_TONE_MAG and s0 > s1 * START_RATIO:
                if not self.searching_peak:
                    self.searching_peak = True
                    self.best_diff = diff
                    self.declining_steps = 0
                else:
                    if diff > self.best_diff:
                        self.best_diff = diff
                        self.declining_steps = 0
                    else:
                        self.declining_steps += 1

                if self.declining_steps >= 1:
                    decoded = self._try_decode_byte()
                    self.searching_peak = False
                    if decoded:
                        self.ring = self.ring[frame_samples - sb // 4:]
                        continue
            else:
                self.searching_peak = False

            self.ring = self.ring[self.step_search:]


class AudioModem:
    def __init__(self, ui_queue: queue.Queue):
        self.ui_queue = ui_queue
        self.debug_enabled = False
        self.connected = False
        self.rate = 0
        self.codec = None
        self.decoder = None
        self.in_stream = None
        self.out_stream = None
        self.current_rms = 0.0
        self.current_out_rms = 0.0
        self.tx_queue = queue.Queue()
        self._tx_remainder = None
        self._lock = threading.Lock()

    def set_debug(self, enabled: bool):
        self.debug_enabled = bool(enabled)

    def _input_callback(self, indata, frames, time_info, status):
        if status and self.debug_enabled:
            self.ui_queue.put(("debug", f"[Audio in] {status}"))
        samples = indata[:, 0].astype(np.float32, copy=False)
        self.current_rms = (
            float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0.0
        )
        decoder = self.decoder
        if decoder is not None:
            try:
                decoder.feed(samples)
            except Exception as exc:
                if self.debug_enabled:
                    self.ui_queue.put(("debug", f"[DECODER ERR] {exc}"))

    def _output_callback(self, outdata, frames, time_info, status):
        if status and self.debug_enabled:
            self.ui_queue.put(("debug", f"[Audio out] {status}"))
        out = outdata[:, 0]
        pos = 0
        while pos < frames:
            if self._tx_remainder is not None:
                chunk = self._tx_remainder
                n = min(frames - pos, len(chunk))
                out[pos:pos + n] = chunk[:n]
                pos += n
                self._tx_remainder = None if n == len(chunk) else chunk[n:]
                continue
            try:
                self._tx_remainder = self.tx_queue.get_nowait()
            except queue.Empty:
                out[pos:] = 0.0
                break
        self.current_out_rms = (
            float(np.sqrt(np.mean(out ** 2))) if frames else 0.0
        )

    def _on_decoded_message(self, message: str):
        self.ui_queue.put(("rx", message))

    def _on_decoder_debug(self, text: str):
        if self.debug_enabled:
            self.ui_queue.put(("debug", text))

    def _close_streams(self):
        for stream in (self.in_stream, self.out_stream):
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        self.in_stream = None
        self.out_stream = None

    def connect(self, in_dev: int, out_dev: int):
        with self._lock:
            if self.connected:
                return
            last_error = None
            for rate in SAMPLE_RATES:
                codec = ModemCodec(rate)
                in_stream = None
                out_stream = None
                try:
                    in_stream = sd.InputStream(
                        samplerate=rate,
                        device=in_dev,
                        channels=1,
                        dtype="float32",
                        callback=self._input_callback,
                        blocksize=480,
                    )
                    out_stream = sd.OutputStream(
                        samplerate=rate,
                        device=out_dev,
                        channels=1,
                        dtype="float32",
                        callback=self._output_callback,
                        blocksize=480,
                    )
                    self.codec = codec
                    self.decoder = FrameDecoder(
                        codec, self._on_decoded_message, self._on_decoder_debug
                    )
                    self.tx_queue = queue.Queue()
                    self._tx_remainder = None
                    self.in_stream = in_stream
                    self.out_stream = out_stream
                    self.rate = rate
                    in_stream.start()
                    out_stream.start()
                    self.connected = True
                    return
                except Exception as exc:
                    last_error = exc
                    for stream in (in_stream, out_stream):
                        if stream is not None:
                            try:
                                stream.stop()
                            except Exception:
                                pass
                            try:
                                stream.close()
                            except Exception:
                                pass
                    self.in_stream = None
                    self.out_stream = None
                    self.codec = None
                    self.decoder = None
            raise last_error if last_error is not None else RuntimeError("Нет аудиоустройств")

    def disconnect(self):
        with self._lock:
            self.connected = False
            self._close_streams()
            self.codec = None
            self.decoder = None
            self.current_rms = 0.0
            self.current_out_rms = 0.0
            self.tx_queue = queue.Queue()
            self._tx_remainder = None

    def is_transmitting(self) -> bool:
        return self._tx_remainder is not None or not self.tx_queue.empty()

    def send_text(self, text: str) -> tuple[bool, str]:
        if not self.connected or self.codec is None:
            return False, "Нет подключения"
        payload = self.codec.encode_payload(text)
        if not payload:
            return False, "Пустое сообщение"
        signal = self.codec.build_signal(payload)
        self.tx_queue.put(signal)
        return True, ""


class ModemApp:
    def __init__(self, root: tk.Tk, initial_debug: bool = False):
        self.root = root
        self.root.title("ESP32 Audio Modem")
        self.root.geometry("900x660")
        self.root.minsize(720, 520)

        self.ui_queue = queue.Queue()
        self.modem = AudioModem(self.ui_queue)
        self.modem.set_debug(initial_debug)

        self.input_choices = []
        self.output_choices = []
        self._meter_level = 0.0
        self._out_meter_level = 0.0

        self.debug_var = tk.BooleanVar(value=initial_debug)
        self.msg_var = tk.StringVar()
        self.level_var = tk.StringVar(value="0%")
        self.out_level_var = tk.StringVar(value="0%")
        self.status_var = tk.StringVar(value="Отключено")

        self._build_ui()
        self.refresh_devices()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(50, self._poll)

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)

        devices_frame = ttk.LabelFrame(main, text="Аудиоустройства", padding=8)
        devices_frame.pack(fill="x")
        devices_frame.columnconfigure(1, weight=1)

        ttk.Label(devices_frame, text="Микрофон (вход ПК):").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=3
        )
        self.input_combo = ttk.Combobox(
            devices_frame, state="readonly", width=60
        )
        self.input_combo.grid(row=0, column=1, sticky="ew", pady=3)

        self.refresh_btn = ttk.Button(
            devices_frame, text="Обновить", command=self.refresh_devices
        )
        self.refresh_btn.grid(row=0, column=2, padx=(8, 0), pady=3)

        ttk.Label(devices_frame, text="Динамики (выход ПК):").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=3
        )
        self.output_combo = ttk.Combobox(
            devices_frame, state="readonly", width=60
        )
        self.output_combo.grid(row=1, column=1, sticky="ew", pady=3)

        self.connect_btn = ttk.Button(
            devices_frame, text="Подключить", command=self.toggle_connection
        )
        self.connect_btn.grid(row=1, column=2, padx=(8, 0), pady=3)

        level_frame = ttk.Frame(main)
        level_frame.pack(fill="x", pady=(10, 8))

        ttk.Label(level_frame, text="Уровень входа:").grid(
            row=0, column=0, sticky="w"
        )
        self.meter_canvas = tk.Canvas(
            level_frame, width=280, height=16, bg="#e0e0e0", highlightthickness=0
        )
        self.meter_canvas.grid(row=0, column=1, padx=8, pady=(0, 4))
        self.meter_fill = self.meter_canvas.create_rectangle(
            0, 0, 0, 16, fill="#2ecc71", width=0
        )
        ttk.Label(level_frame, textvariable=self.level_var, width=6).grid(
            row=0, column=2, sticky="w"
        )

        ttk.Label(level_frame, text="Уровень выхода:").grid(
            row=1, column=0, sticky="w"
        )
        self.out_meter_canvas = tk.Canvas(
            level_frame, width=280, height=16, bg="#e0e0e0", highlightthickness=0
        )
        self.out_meter_canvas.grid(row=1, column=1, padx=8)
        self.out_meter_fill = self.out_meter_canvas.create_rectangle(
            0, 0, 0, 16, fill="#2ecc71", width=0
        )
        ttk.Label(level_frame, textvariable=self.out_level_var, width=6).grid(
            row=1, column=2, sticky="w"
        )
        ttk.Label(
            level_frame, textvariable=self.status_var, foreground="#555555"
        ).grid(row=0, column=3, rowspan=2, sticky="e", padx=(12, 0))
        level_frame.columnconfigure(3, weight=1)

        chat_frame = ttk.Frame(main)
        chat_frame.pack(fill="both", expand=True)

        self.log_text = tk.Text(
            chat_frame,
            state="disabled",
            wrap="word",
            bg="#fbfbfb",
            fg="#222222",
            relief="solid",
            borderwidth=1,
            font=("Segoe UI", 10),
            padx=8,
            pady=6,
        )
        scroll = ttk.Scrollbar(
            chat_frame, orient="vertical", command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        self.log_text.tag_configure("user", foreground="#1565c0")
        self.log_text.tag_configure("phone", foreground="#2e7d32")
        self.log_text.tag_configure("system", foreground="#757575")
        self.log_text.tag_configure("error", foreground="#c62828")
        self.log_text.tag_configure(
            "debug", foreground="#6a1b9a", font=("Consolas", 9)
        )

        bottom = ttk.Frame(main)
        bottom.pack(fill="x", pady=(8, 0))
        bottom.columnconfigure(0, weight=1)

        self.msg_entry = ttk.Entry(
            bottom, textvariable=self.msg_var, state="disabled"
        )
        self.msg_entry.grid(row=0, column=0, sticky="ew")
        self.msg_entry.bind("<Return>", self.send_message)

        self.send_btn = ttk.Button(
            bottom, text="Отправить", command=self.send_message, state="disabled"
        )
        self.send_btn.grid(row=0, column=1, padx=(8, 0))

        self.debug_check = ttk.Checkbutton(
            bottom,
            text="Debug (HEX)",
            variable=self.debug_var,
            command=self._on_debug_toggle,
        )
        self.debug_check.grid(row=0, column=2, padx=(12, 0))

        self._log_system("Готово. Выберите устройства и нажмите «Подключить».")
    
    def _on_debug_toggle(self):
        enabled = self.debug_var.get()
        self.modem.set_debug(enabled)
        self._log_system(f"Режим Debug (HEX): {'включён' if enabled else 'выключен'}")

    def _log(self, text: str, tag: str = "system"):
        self.log_text.configure(state="normal")
        current = self.log_text.get("1.0", "end-1c")
        if current:
            self.log_text.insert("end", "\n")
        self.log_text.insert("end", text, tag)
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def _log_system(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self._log(f"[{stamp}] {text}", "system")

    def _log_error(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self._log(f"[{stamp}] Ошибка: {text}", "error")

    def _format_device_label(self, index: int, device: dict, hostapis: list) -> str:
        host_name = hostapis[device["hostapi"]]["name"]
        return f"[{index}] {device['name']} — {host_name}"

    def _pick_position(self, choices, preferred_index, keywords):
        if preferred_index is not None:
            for pos, (idx, _) in enumerate(choices):
                if idx == preferred_index:
                    return pos
        for pos, (_, label) in enumerate(choices):
            low = label.lower()
            if any(word in low for word in keywords):
                return pos
        return 0 if choices else None

    def refresh_devices(self):
        prev_in = self._selected_device(self.input_combo, self.input_choices)
        prev_out = self._selected_device(self.output_combo, self.output_choices)
        try:
            devices = sd.query_devices()
            hostapis = sd.query_hostapis()
        except Exception as exc:
            self._log_error(f"не удалось получить список устройств: {exc}")
            return

        try:
            default_in, default_out = sd.default.device
        except Exception:
            default_in, default_out = None, None

        self.input_choices = [
            (idx, self._format_device_label(idx, dev, hostapis))
            for idx, dev in enumerate(devices)
            if dev["max_input_channels"] > 0
        ]
        self.output_choices = [
            (idx, self._format_device_label(idx, dev, hostapis))
            for idx, dev in enumerate(devices)
            if dev["max_output_channels"] > 0
        ]

        self.input_combo["values"] = [label for _, label in self.input_choices]
        self.output_combo["values"] = [label for _, label in self.output_choices]

        in_pref = prev_in if prev_in is not None else default_in
        out_pref = prev_out if prev_out is not None else default_out

        in_pos = self._pick_position(
            self.input_choices,
            in_pref,
            ("high definition", "realtek", "microphone", "микрофон", "usb"),
        )
        out_pos = self._pick_position(
            self.output_choices,
            out_pref,
            ("high definition", "realtek", "speakers", "динамики", "headphones"),
        )

        if in_pos is not None:
            self.input_combo.current(in_pos)
        else:
            self.input_combo.set("")
        if out_pos is not None:
            self.output_combo.current(out_pos)
        else:
            self.output_combo.set("")

        if not self.modem.connected:
            self.connect_btn.config(
                state="normal" if (in_pos is not None and out_pos is not None) else "disabled"
            )

    def _selected_device(self, combo, choices):
        pos = combo.current()
        if 0 <= pos < len(choices):
            return choices[pos][0]
        return None

    def toggle_connection(self):
        if self.modem.connected:
            self.modem.disconnect()
            self._set_connected_ui(False)
            self._update_meter(0.0, immediate=True)
            self._update_out_meter(0.0, immediate=True)
            self._log_system("Отключено")
            return

        in_idx = self._selected_device(self.input_combo, self.input_choices)
        out_idx = self._selected_device(self.output_combo, self.output_choices)
        if in_idx is None or out_idx is None:
            messagebox.showwarning(
                "Подключение", "Выберите микрофон и устройство вывода."
            )
            return

        self.connect_btn.config(state="disabled")
        self.root.update_idletasks()
        try:
            self.modem.connect(in_idx, out_idx)
        except Exception as exc:
            self._log_error(f"не удалось подключиться: {exc}")
            messagebox.showerror(
                "Ошибка подключения",
                f"Не удалось открыть аудиоустройства:\n{exc}",
            )
            self.connect_btn.config(state="normal")
            return

        self._set_connected_ui(True)
        in_label = self.input_combo.get()
        out_label = self.output_combo.get()
        self._log_system(
            f"Подключено ({self.modem.rate} Гц, {BAUD_RATE} бод). "
            f"Микрофон: {in_label}; Динамики: {out_label}"
        )

    def _set_connected_ui(self, connected: bool):
        self.connect_btn.config(
            text="Отключить" if connected else "Подключить", state="normal"
        )
        combo_state = "disabled" if connected else "readonly"
        self.input_combo.config(state=combo_state)
        self.output_combo.config(state=combo_state)
        self.refresh_btn.config(state="disabled" if connected else "normal")
        self.msg_entry.config(state="normal" if connected else "disabled")
        self.send_btn.config(state="normal" if connected else "disabled")
        if connected:
            self.status_var.set(f"Подключено ({self.modem.rate} Гц)")
            self.msg_entry.focus_set()
        else:
            self.status_var.set("Отключено")
        self._update_meter(0.0, immediate=True)
        self._update_out_meter(0.0, immediate=True)
        self.modem.set_debug(self.debug_var.get())

    def send_message(self, event=None):
        text = self.msg_var.get().strip()
        if not text:
            return "break"
        if not self.modem.connected:
            self._log_system("Нет подключения")
            return "break"
        if self.modem.is_transmitting():
            self._log_system("Идёт передача, подождите...")
            return "break"

        raw_len = len(text.encode("utf-8"))
        ok, error = self.modem.send_text(text)
        if ok:
            self.msg_var.set("")
            self._log(f"Вы: {text}", "user")
            if raw_len > MAX_PAYLOAD:
                self._log_system("Сообщение обрезано до 120 байт UTF-8")
        else:
            self._log_error(error)
        return "break"

    def _draw_meter(self, canvas, fill, var, rms: float, level: float):
        full_scale = 0.40
        target = max(0.0, min(1.0, rms / full_scale))
        width = canvas.winfo_width()
        if width <= 1:
            width = int(canvas.cget("width"))
        height = int(canvas.cget("height"))
        fill_width = int((width - 2) * level)
        canvas.coords(fill, 1, 1, 1 + fill_width, height - 1)

        if rms >= 0.38:
            color = "#e74c3c"
        elif rms >= 0.008:
            color = "#2ecc71"
        else:
            color = "#8a8a8a"
        canvas.itemconfig(fill, fill=color)
        percent = min(100, int(target * 100))
        var.set(f"{percent}%")

    def _update_meter(self, rms: float, immediate: bool = False):
        full_scale = 0.40
        target = max(0.0, min(1.0, rms / full_scale))
        if immediate:
            self._meter_level = target
        else:
            self._meter_level = 0.65 * self._meter_level + 0.35 * target
        self._draw_meter(
            self.meter_canvas, self.meter_fill, self.level_var, rms, self._meter_level
        )

    def _update_out_meter(self, rms: float, immediate: bool = False):
        full_scale = 0.40
        target = max(0.0, min(1.0, rms / full_scale))
        if immediate:
            self._out_meter_level = target
        else:
            self._out_meter_level = 0.65 * self._out_meter_level + 0.35 * target
        self._draw_meter(
            self.out_meter_canvas,
            self.out_meter_fill,
            self.out_level_var,
            rms,
            self._out_meter_level,
        )

    def _poll(self):
        rms = self.modem.current_rms if self.modem.connected else 0.0
        out_rms = self.modem.current_out_rms if self.modem.connected else 0.0
        self._update_meter(rms)
        self._update_out_meter(out_rms)

        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "rx":
                self._log(f"Телефон: {payload}", "phone")
            elif kind == "debug":
                if self.debug_var.get():
                    self._log(str(payload), "debug")
            elif kind == "error":
                self._log_error(str(payload))

        if self.modem.connected:
            self.send_btn.config(
                state="disabled" if self.modem.is_transmitting() else "normal"
            )
        else:
            self.send_btn.config(state="disabled")

        self.root.after(50, self._poll)

    def on_close(self):
        try:
            self.modem.disconnect()
        finally:
            self.root.destroy()


def _self_test() -> int:
    try:
        devices = sd.query_devices()
        payload = "Тест AFSK 123".encode("utf-8")
        for rate in SAMPLE_RATES:
            codec = ModemCodec(rate)
            signal = codec.build_signal(payload)
            received = []
            decoder = FrameDecoder(codec, received.append)
            for start in range(0, len(signal), 480):
                decoder.feed(signal[start:start + 480])
            if received != [payload.decode("utf-8")]:
                if sys.stderr is not None:
                    print(
                        f"SELF-TEST DECODE FAILED at {rate} Hz: {received}",
                        file=sys.stderr,
                    )
                return 2
        if sys.stdout is not None:
            print(f"SELF-TEST OK, devices={len(devices)}")
        return 0
    except Exception as exc:
        if sys.stderr is not None:
            print(f"SELF-TEST FAILED: {exc}", file=sys.stderr)
        return 1


def main():
    parser = argparse.ArgumentParser(description="ESP32 Audio Modem — ПК")
    parser.add_argument(
        "--debug", action="store_true", help="Запустить с включённым Debug (HEX)"
    )
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.self_test:
        raise SystemExit(_self_test())

    root = tk.Tk()
    ModemApp(root, initial_debug=args.debug)
    root.mainloop()


if __name__ == "__main__":
    main()
