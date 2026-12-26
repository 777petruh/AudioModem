import argparse
import threading
import numpy as np
import sounddevice as sd

INPUT_DEVICE = None
OUTPUT_DEVICE = None

SAMPLE_RATE = 48000
BAUD_RATE = 300
SAMPLES_BIT = SAMPLE_RATE // BAUD_RATE  # 160 сэмплов на бит

FREQ_SPACE = 1200.0  # Логический "0"
FREQ_MARK = 2400.0   # Логическая "1"
SYNC_BYTE = 0xD5
MAX_PAYLOAD = 120

MIN_TONE_MAG = 0.012
START_RATIO = 1.30
STOP_RATIO = 1.15

# Берем центральные 60% бита (96 сэмплов из 160), игнорируя переходные фронты по краям
TRIM = SAMPLES_BIT // 5            # 32 сэмпла с каждого края
CORE_LEN = SAMPLES_BIT - 2 * TRIM  # 96 сэмплов в центре

_n_full = np.arange(SAMPLES_BIT, dtype=np.float32)
_REF_SPACE_FULL = np.exp(-2j * np.pi * (SAMPLES_BIT * FREQ_SPACE / SAMPLE_RATE) * _n_full / SAMPLES_BIT).astype(np.complex64)
_REF_MARK_FULL = np.exp(-2j * np.pi * (SAMPLES_BIT * FREQ_MARK / SAMPLE_RATE) * _n_full / SAMPLES_BIT).astype(np.complex64)

_n_core = np.arange(CORE_LEN, dtype=np.float32)
_REF_SPACE_CORE = np.exp(-2j * np.pi * (CORE_LEN * FREQ_SPACE / SAMPLE_RATE) * _n_core / CORE_LEN).astype(np.complex64)
_REF_MARK_CORE = np.exp(-2j * np.pi * (CORE_LEN * FREQ_MARK / SAMPLE_RATE) * _n_core / CORE_LEN).astype(np.complex64)

def calc_crc8(data: bytes) -> int:
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc

def mag_full(samples: np.ndarray) -> tuple[float, float]:
    x = samples - np.mean(samples)
    return float(abs(np.dot(x, _REF_SPACE_FULL)) / SAMPLES_BIT), float(abs(np.dot(x, _REF_MARK_FULL)) / SAMPLES_BIT)

def mag_core(bit_samples: np.ndarray) -> tuple[float, float]:
    x = bit_samples[TRIM:TRIM + CORE_LEN]
    x = x - np.mean(x)
    return float(abs(np.dot(x, _REF_SPACE_CORE)) / CORE_LEN), float(abs(np.dot(x, _REF_MARK_CORE)) / CORE_LEN)

# ================= ПЕРЕДАЧА (ПК -> ESP32) =================
def generate_bit(bit_val: int, phase: float) -> tuple[np.ndarray, float]:
    freq = FREQ_MARK if bit_val else FREQ_SPACE
    t = np.arange(SAMPLES_BIT, dtype=np.float32) / SAMPLE_RATE
    samples = 0.7 * np.sin(phase + 2.0 * np.pi * freq * t)
    new_phase = (phase + 2.0 * np.pi * freq * (SAMPLES_BIT / SAMPLE_RATE)) % (2.0 * np.pi)
    return samples.astype(np.float32), new_phase

def send_text_to_esp(text: str, out_dev, debug: bool = False):
    payload = text.strip().encode("utf-8")[:MAX_PAYLOAD]
    if not payload:
        return

    crc = calc_crc8(payload)
    frame_bytes = b"\x55\x55\x55\x55\x55\x55" + bytes([SYNC_BYTE, len(payload)]) + payload + bytes([crc])

    if debug:
        hex_str = " ".join(f"{b:02X}" for b in frame_bytes)
        print(f"[TX] {hex_str}", flush=True)

    chunks = []
    phase = 0.0
    for byte in frame_bytes:
        s, phase = generate_bit(0, phase)
        chunks.append(s)
        for bit_idx in range(8):
            s, phase = generate_bit((byte >> bit_idx) & 1, phase)
            chunks.append(s)
        s, phase = generate_bit(1, phase)
        chunks.append(s)

    # Защитный хвостовой стоп-бит + 250 мс тишины, чтобы драйвер Windows не обрезал хвост пакета
    s, _ = generate_bit(1, phase)
    chunks.append(s)
    chunks.append(np.zeros(int(SAMPLE_RATE * 0.25), dtype=np.float32))

    signal = np.concatenate(chunks)
    sd.play(signal, samplerate=SAMPLE_RATE, device=out_dev, blocking=True)

# ================= ПРИЕМ (ESP32 -> ПК) =================
def listen_from_esp(in_dev, debug: bool = False):
    ring = np.zeros(0, dtype=np.float32)
    silence_samples = 0

    state = "WAIT_SYNC"
    expected_len = 0
    rx_buf = bytearray()

    searching_peak = False
    best_diff = 0.0
    declining_steps = 0

    FRAME_SAMPLES = SAMPLES_BIT * 10
    STEP_SEARCH = max(1, SAMPLES_BIT // 40)  # Шаг 4 сэмпла (0.08 мс) для точного пика

    def audio_callback(indata, frames, time_info, status):
        nonlocal ring, silence_samples, state, expected_len, rx_buf
        nonlocal searching_peak, best_diff, declining_steps

        if status and debug:
            print(f"\n[Audio status] {status}", flush=True)

        samples = indata[:, 0].astype(np.float32, copy=False)
        block_rms = float(np.sqrt(np.mean(samples ** 2)))

        if block_rms < 0.007:
            silence_samples += len(samples)
            if silence_samples > int(SAMPLE_RATE * 0.20):
                if len(ring) > 0:
                    ring = np.zeros(0, dtype=np.float32)
                    state = "WAIT_SYNC"
                    rx_buf.clear()
                    searching_peak = False
            return
        else:
            if debug and silence_samples > int(SAMPLE_RATE * 0.20):
                print(f"\n[СИГНАЛ] Обнаружен звук (RMS={block_rms:.4f})", flush=True)
            silence_samples = 0

        ring = np.concatenate((ring, samples))

        while len(ring) >= FRAME_SAMPLES + SAMPLES_BIT // 4:
            s0, s1 = mag_full(ring[:SAMPLES_BIT])
            diff = s0 - s1

            if (s0 + s1) > MIN_TONE_MAG and s0 > s1 * START_RATIO:
                if not searching_peak:
                    searching_peak = True
                    best_diff = diff
                    declining_steps = 0
                else:
                    if diff > best_diff:
                        best_diff = diff
                        declining_steps = 0
                    else:
                        declining_steps += 1

                # Как только прошли максимум на 1 шаг (4 сэмпла), окно стоит точно по старт-биту
                if declining_steps >= 1:
                    value = 0
                    valid = True

                    for bit_idx in range(8):
                        pos = (bit_idx + 1) * SAMPLES_BIT
                        b0, b1 = mag_core(ring[pos:pos + SAMPLES_BIT])
                        if (b0 + b1) < MIN_TONE_MAG * 0.7:
                            valid = False
                            break
                        if b1 > b0:
                            value |= (1 << bit_idx)

                    stop_pos = 9 * SAMPLES_BIT
                    stop0, stop1 = mag_core(ring[stop_pos:stop_pos + SAMPLES_BIT])

                    if valid and stop1 > stop0 * STOP_RATIO:
                        if debug:
                            print(f"[BYTE] 0x{value:02X} ({chr(value) if 32 <= value <= 126 else '.'})", end=" ", flush=True)

                        if state == "WAIT_SYNC":
                            if value == SYNC_BYTE:
                                state = "WAIT_LEN"
                        elif state == "WAIT_LEN":
                            if 0 < value <= MAX_PAYLOAD:
                                expected_len = value
                                rx_buf.clear()
                                state = "READ_PAYLOAD"
                            else:
                                state = "WAIT_SYNC"
                        elif state == "READ_PAYLOAD":
                            rx_buf.append(value)
                            if len(rx_buf) >= expected_len:
                                state = "READ_CRC"
                        elif state == "READ_CRC":
                            calc = calc_crc8(bytes(rx_buf))
                            if calc == value:
                                msg = bytes(rx_buf).decode("utf-8", errors="replace")
                                print(f"\n[От телефона]: {msg}")
                                print("Введите ответ: ", end="", flush=True)
                            elif debug:
                                print(f"\n[CRC ERR] Ожидалось 0x{calc:02X}, получено 0x{value:02X}")
                            state = "WAIT_SYNC"
                            rx_buf.clear()

                        # Сдвигаем окно на 9.75 бита, чтобы заново поймать пик следующего старт-бита
                        # и тем самым компенсировать любой дрейф частот между ESP32 и ПК
                        ring = ring[FRAME_SAMPLES - (SAMPLES_BIT // 4):]
                        searching_peak = False
                        continue
                    else:
                        searching_peak = False
            else:
                searching_peak = False

            ring = ring[STEP_SEARCH:]

    if debug:
        print("[RX] Аудиовход запущен (48 кГц + автоподстройка фазы)", flush=True)

    with sd.InputStream(
        samplerate=SAMPLE_RATE,
        device=in_dev,
        channels=1,
        dtype="float32",
        callback=audio_callback,
        blocksize=480,
    ):
        threading.Event().wait()

def select_devices():
    devices = sd.query_devices()
    in_dev = INPUT_DEVICE
    out_dev = OUTPUT_DEVICE

    if in_dev is None:
        for idx, dev in enumerate(devices):
            if dev["max_input_channels"] > 0 and "High Definition Audio" in dev["name"]:
                in_dev = idx
                break
    if out_dev is None:
        for idx, dev in enumerate(devices):
            if dev["max_output_channels"] > 0 and "High Definition Audio" in dev["name"]:
                out_dev = idx
                break
    return in_dev, out_dev

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Аудиомодем ПК")
    parser.add_argument("-d", "--debug", action="store_true", help="Выводить отладочную информацию")
    args = parser.parse_args()

    in_device, out_device = select_devices()
    print(f"=== Аудиомодем ПК готов (300 baud + DPLL + CRC8){' [DEBUG]' if args.debug else ''} ===")
    print(f"RX (Микрофон): [{in_device}] {sd.query_devices(in_device)['name']}")
    print(f"TX (Динамики): [{out_device}] {sd.query_devices(out_device)['name']}")
    print("====================================================")
    threading.Thread(target=listen_from_esp, args=(in_device, args.debug), daemon=True).start()
    while True:
        msg = input("Введите ответ: ")
        if msg:
            send_text_to_esp(msg, out_device, debug=args.debug)
