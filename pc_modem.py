import argparse
import base64
import json
import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
import zlib
from tkinter import messagebox, ttk
from datetime import datetime

import numpy as np
import sounddevice as sd

BAUD_RATE = 300
SUPPORTED_BAUDS = (300, 600)
SAMPLE_RATES = (48000, 44100)
FREQ_SPACE = 1200.0
FREQ_MARK = 2400.0
SYNC_BYTE = 0xD5
SYNC_ACK = 0xD6
SYNC_NAK = 0xD7
MAX_PAYLOAD = 120
MAX_MESSAGE_BYTES = 8192

ACK_TIMEOUT_S = 3.5
TX_MAX_ATTEMPTS = 5
CHANNEL_IDLE_S = 0.20

TONE_FREQ = 1200.0
TONE_AMP = 0.5


def _settings_path() -> str:
    """Путь к файлу с последними выбранными аудиоустройствами."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AudioModemPC", "settings.json")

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


# ===================== СЖАТИЕ ТЕКСТА (ПК ↔ Android) =====================
# ESP32 прозрачно передаёт байты и ничего не знает о сжатии. Сжатое сообщение
# упаковывается в ASCII-строку с маркером "~Z1:" + base64(zlib(UTF-8)):
#   * base64 не содержит переводов строк/нулевых байтов, поэтому не ломает
#     строковый Bluetooth-протокол ESP32 (RECV:... / DATA:...);
#   * получатель, не знающий маркера, просто покажет строку как обычный текст;
#   * если декодирование не удалось, текст показывается без изменений.
COMPRESS_PREFIX = "~Z1:"
COMPRESS_MIN_BYTES = 32        # более короткие строки не сжимаем
MAX_DECOMPRESSED = 65536       # защита от «бомбы» при распаковке


def compress_text(text: str) -> str:
    """Сжать текст для передачи, если это уменьшает его размер."""
    raw = text.encode("utf-8")
    if len(raw) < COMPRESS_MIN_BYTES:
        return text
    try:
        comp = zlib.compress(raw, 9)
        enc = COMPRESS_PREFIX + base64.b64encode(comp).decode("ascii")
    except Exception:
        return text
    if len(enc) <= MAX_MESSAGE_BYTES and len(enc) < len(raw):
        return enc
    return text


def decompress_text(text: str) -> str:
    """Распаковать сжатый текст; при любой ошибке вернуть исходную строку."""
    if not text.startswith(COMPRESS_PREFIX):
        return text
    try:
        payload = base64.b64decode(text[len(COMPRESS_PREFIX):], validate=True)
        raw = zlib.decompress(payload)
        if len(raw) > MAX_DECOMPRESSED:
            return text
        return raw.decode("utf-8")
    except Exception:
        return text


class ModemCodec:
    def __init__(self, sample_rate: int, baud_rate: int = BAUD_RATE):
        self.sample_rate = float(sample_rate)
        self.baud_rate = int(baud_rate)
        self.samples_bit = int(round(self.sample_rate / self.baud_rate))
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

        # Опоры для быстрого скользящего поиска (свёртка)
        self._conv_ref_space = self.ref_space_full[::-1].astype(np.complex64)
        self._conv_ref_mark = self.ref_mark_full[::-1].astype(np.complex64)
        self._conv_space_core = self.ref_space_core[::-1].astype(np.complex64)
        self._conv_mark_core = self.ref_mark_core[::-1].astype(np.complex64)
        self._sum_core_space = complex(np.sum(self.ref_space_core))
        self._sum_core_mark = complex(np.sum(self.ref_mark_core))
        self._sum_ref_space = complex(np.sum(self.ref_space_full))
        self._sum_ref_mark = complex(np.sum(self.ref_mark_full))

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

    def slide_mag_full(self, samples: np.ndarray):
        """Векторизованный mag_full для всех позиций окна.

        Возвращает (m0, m1) — массивы длиной len(samples) - samples_bit + 1.
        Используется при поиске синхробайта, чтобы не гонять numpy-вызовы
        на каждую позицию (иначе колбэк не успевает за аудиопотоком).
        """
        x = np.asarray(samples, dtype=np.float32)
        sb = self.samples_bit
        n = len(x) - sb + 1
        if n <= 0:
            return np.zeros(0, dtype=np.float32), np.zeros(0, dtype=np.float32)
        csum = np.concatenate(([0.0], np.cumsum(x, dtype=np.float64)))
        means = (csum[sb:] - csum[:-sb]) / sb
        corr0 = np.convolve(x, self._conv_ref_space, mode="valid")
        corr1 = np.convolve(x, self._conv_ref_mark, mode="valid")
        m0 = np.abs(corr0 - means * self._sum_ref_space) / sb
        m1 = np.abs(corr1 - means * self._sum_ref_mark) / sb
        return m0.astype(np.float32), m1.astype(np.float32)

    def split_chunks(self, text: str) -> list[bytes]:
        raw = text.strip().encode("utf-8")
        if not raw:
            return []
        raw = raw[:MAX_MESSAGE_BYTES]
        return [raw[i:i + MAX_PAYLOAD] for i in range(0, len(raw), MAX_PAYLOAD)]

    def _generate_bit(self, bit_val: int, phase: float) -> tuple[np.ndarray, float]:
        freq = FREQ_MARK if bit_val else FREQ_SPACE
        t = np.arange(self.samples_bit, dtype=np.float32) / self.sample_rate
        samples = 0.7 * np.sin(phase + 2.0 * np.pi * freq * t)
        duration = self.samples_bit / self.sample_rate
        new_phase = (phase + 2.0 * np.pi * freq * duration) % (2.0 * np.pi)
        return samples.astype(np.float32), new_phase

    def _encode_frame(self, frame: bytes, append_silence: bool) -> np.ndarray:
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

    def build_signal(
        self,
        payload: bytes,
        seq: int = 0,
        more: bool = False,
        append_silence: bool = True,
    ) -> np.ndarray:
        if not payload:
            raise ValueError("Empty payload")
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("Payload too long")
        seq &= 0xFF
        length_byte = len(payload) | (0x80 if more else 0x00)
        crc = calc_crc8(bytes([seq, length_byte]) + payload)
        frame = (
            b"\x55" * 6
            + bytes([SYNC_BYTE, seq, length_byte])
            + payload
            + bytes([crc])
        )
        return self._encode_frame(frame, append_silence)

    def build_control_frame(
        self, kind: int, seq: int, append_silence: bool = True
    ) -> np.ndarray:
        seq &= 0xFF
        crc = calc_crc8(bytes([seq]))
        frame = b"\x55\x55" + bytes([kind, seq, crc])
        return self._encode_frame(frame, append_silence)


class FrameDecoder:
    """Покадровый AFSK-декодер с посимвольной (UART-style) синхронизацией.

    Каждый байт начинается со старт-бита (SPACE, 1200 Гц) и заканчивается
    стоп-битом (MARK, 2400 Гц). Старт-бит каждого байта заново ищется в
    начале буфера, поэтому дрейф часов (12 кГц ЦАП ESP32 против 48 кГц
    звуковой карты) не накапливается по длине пакета — а в v2 именно это
    портило длинные 120-байтные фрагменты: окно пика старт-бита съезжало к
    концу кадра и один из битов решался неверно.
    """

    def __init__(self, codec: ModemCodec, on_data, on_control=None, on_debug=None):
        self.codec = codec
        self.on_data = on_data
        self.on_control = on_control
        self.on_debug = on_debug
        self.samples_bit = codec.samples_bit
        self.frame_samples = codec.samples_bit * 10
        self.ring = np.zeros(0, dtype=np.float32)
        self.silence_samples = 0
        self.state = "WAIT_SYNC"
        self.seq = 0
        self.len_flags = 0
        self.expected_len = 0
        self.more = False
        self.ctrl_type = 0
        self.ctrl_seq = 0
        self.rx_buf = bytearray()
        self.frame_bytes = bytearray()
        self.preamble_bytes = bytearray()

    def _emit_debug(self, text: str):
        if self.on_debug is not None:
            self.on_debug(text)

    def _reset_frame(self):
        self.state = "WAIT_SYNC"
        self.seq = 0
        self.len_flags = 0
        self.expected_len = 0
        self.more = False
        self.ctrl_type = 0
        self.ctrl_seq = 0
        self.rx_buf.clear()
        self.frame_bytes.clear()
        self.preamble_bytes.clear()

    def reset(self):
        self.ring = np.zeros(0, dtype=np.float32)
        self.silence_samples = 0
        self._reset_frame()

    def feed(self, samples: np.ndarray):
        samples = np.asarray(samples, dtype=np.float32)
        if len(samples) == 0:
            return
        block_rms = float(np.sqrt(np.mean(samples ** 2)))
        if block_rms < SILENCE_RMS:
            self.silence_samples += len(samples)
            if self.silence_samples > int(self.codec.sample_rate * 0.20):
                if len(self.ring) > 0 or self.state != "WAIT_SYNC":
                    self.reset()
            return

        self.silence_samples = 0
        self.ring = np.concatenate((self.ring, samples))
        self._process_ring()

    def _decode_at_exact(self, pos: int):
        """Декодировать байт с началом старт-бита ровно в pos.

        Сначала проверяется стоп-бит (MARK): это отсекает ложные срабатывания
        на сплошном SPACE-тоне за одну операцию. Возвращает (value, pos)
        или None.
        """
        codec = self.codec
        sb = self.samples_bit
        ring = self.ring
        frame = self.frame_samples
        if pos < 0 or pos + frame > len(ring):
            return None
        s0, s1 = codec.mag_core(ring[pos + 9 * sb:pos + 10 * sb])
        if s1 <= s0 * STOP_RATIO:
            return None
        value = 0
        for bit_idx in range(8):
            p = pos + (bit_idx + 1) * sb
            b0, b1 = codec.mag_core(ring[p:p + sb])
            if (b0 + b1) < MIN_TONE_MAG * 0.7:
                return None
            if b1 > b0:
                value |= 1 << bit_idx
        return value, pos

    def _refine_start(self, center: int, half: int):
        """Уточнить начало старт-бита около center.

        Возвращает (value, pos) или None.

        Критерий симметричный:

            score(pos) = (m0_start - m1_start) + (m1_stop - m0_stop)

        где stop — окно на 9 бит правее старт-бита. Перед старт-битом всегда
        идёт стоп-бит (MARK), поэтому оба слагаемых имеют максимум ровно на
        истинной границе байта [T-trim, T+trim]. Одного только SPACE-старт-бита
        недостаточно: для байта 0x00 или 0x31, оканчивающегося нулями,
        SPACE-плато продолжается вправо, и граница байта «уезжает» — все
        следующие байты читаются со сдвигом (0x31 -> 0x8A/0x4C).
        Берём центр плато максимума.
        """
        codec = self.codec
        sb = self.samples_bit
        trim = codec.trim
        ring = self.ring
        frame = self.frame_samples
        lo = max(0, center - half)
        hi = min(len(ring) - frame, center + half)
        if hi < lo:
            return None
        seg_hi = hi + 10 * sb
        if seg_hi > len(ring):
            return None
        m0, m1 = codec.slide_mag_full(ring[lo:seg_hi])
        npos = hi - lo + 1
        if len(m0) < npos or len(m0) < 9 * sb + npos:
            return None
        stop = 9 * sb
        s0, s1 = m0[:npos], m1[:npos]
        t0, t1 = m0[stop:stop + npos], m1[stop:stop + npos]
        valid = (s0 + s1) > MIN_TONE_MAG
        valid &= s0 > s1
        valid &= t1 > t0 * STOP_RATIO
        score = np.where(valid, (s0 - s1) + (t1 - t0), -1.0)
        best = float(score.max())
        if best <= 0.0:
            return None
        tol = best * 0.05
        idx = np.flatnonzero(score >= best - tol)
        if len(idx) == 0:
            return None
        # Непрерывный участок плато, содержащий максимум
        peak = int(np.argmax(score))
        peak_pos = int(np.searchsorted(idx, peak))
        li = peak_pos
        while li > 0 and idx[li - 1] == idx[li] - 1:
            li -= 1
        ri = peak_pos
        while ri < len(idx) - 1 and idx[ri + 1] == idx[ri] + 1:
            ri += 1
        p_lo = lo + int(idx[li])
        p_hi = lo + int(idx[ri])
        clipped_left = p_lo <= lo
        clipped_right = p_hi >= hi
        if clipped_left and clipped_right:
            pos = (lo + hi) // 2
        elif clipped_left:
            pos = p_hi - trim
        elif clipped_right:
            pos = p_lo + trim
        else:
            pos = (p_lo + p_hi) // 2
        pos = max(0, min(pos, len(ring) - frame))

        # Оценка по плато может промахнуться на десяток сэмплов из-за
        # межсимвольной интерференции (RC-фильтр) и фоновых помех (50/100/240 Гц).
        # Поэтому перебираем все позиции окна [lo..hi] и берём ту, где все
        # 8 бит и стоп-бит читаются с максимальным минимальным запасом
        # (|m1 - m0|). Делается векторизованно: одна свёртка на всё окно.
        best_res = None
        best_margin = -1.0
        win = self._scan_margins(lo, hi, center)
        if win is not None:
            best_margin, idx = win
            q = lo + idx
            res, margin = self._decode_at_exact_margin(q)
            if res is not None:
                best_res = (res, q)
        if best_res is not None:
            value, q = best_res
            return value, q
        return self._decode_at_exact(pos)

    def _scan_margins(self, lo: int, hi: int, center: int):
        """Найти в [lo..hi] позицию с максимальным минимальным запасом бит.

        Возвращает (best_margin, offset_from_lo) или None. Векторизованная
        версия: для каждой позиции считает m0/m1 всех 10 бит через скользящую
        свёртку, margin = min(|m1-m0|) при условии валидного стопа (MARK).

        Среди позиций с запасом >= 85% от максимума выбирается ближайшая к
        center (ожидаемой границе байта): у байтов с длинными сериями нулей
        (0x00, 0xD0, ...) запас одинаков на всей серии, и без этой привязки
        argmax выбирал бы самую раннюю позицию — граница «уползала» назад
        на каждом байте.
        """
        codec = self.codec
        sb = self.samples_bit
        trim = codec.trim
        ring = self.ring
        frame = self.frame_samples
        hi = min(hi, len(ring) - frame)
        if hi < lo:
            return None
        hi = int(hi)
        lo = int(lo)
        # Массив позиций: каждая ячейка старт-бита — окно [p, p+sb)
        # Отсчёт бит k: pos + k*sb + trim, длина core_len.
        # Считаем m0/m1 для каждой позиции p ∈ [lo..hi] и каждого бита k.
        n = hi - lo + 1
        core = codec.core_len
        trim = codec.trim
        # Для каждого p и k нужна корреляция с ref_space_core/mark_core
        # на участке [p + k*sb + trim, +core). Можно получить скользящей
        # свёрткой по всему нужному отрезку и выборкой с шагом 1.
        seg_lo = lo + trim
        seg_hi = hi + 10 * sb
        if seg_hi > len(ring):
            seg_hi = len(ring)
        x = ring[seg_lo:seg_hi]
        if len(x) < core:
            return None
        # Вычитание среднего на каждом core-окне (как в mag_core): свёртка
        # с опорой плюс поправка на среднее (сумма опоры/len).
        csum = np.concatenate(([0.0], np.cumsum(x, dtype=np.float64)))
        means = (csum[core:] - csum[:-core]) / core
        c0 = np.convolve(x, codec._conv_space_core, mode="valid")
        c1 = np.convolve(x, codec._conv_mark_core, mode="valid")
        # c0[t] соответствует началу core-окна в seg_lo + t
        # для позиции p (offset i = p-lo) и бита k: t = i + k*sb (в координатах x)
        m0 = np.abs(c0 - means * codec._sum_core_space) / core
        m1 = np.abs(c1 - means * codec._sum_core_mark) / core
        # Индексы t для i=0..n-1
        nvalid = min(n, len(m0) - 9 * sb)
        if nvalid <= 0:
            return None
        base = np.arange(nvalid)
        margins = []
        ok = np.ones(nvalid, dtype=bool)
        for k in range(1, 9):
            t = base + k * sb
            d = np.abs(m1[t] - m0[t])
            ok &= (m0[t] + m1[t]) > MIN_TONE_MAG * 0.7
            margins.append(d)
        # стоп-бит k=9 должен быть MARK
        t = base + 9 * sb
        stop0 = m0[t]
        stop1 = m1[t]
        ok &= stop1 > stop0 * STOP_RATIO
        margins.append(stop1 - stop0)
        min_margin = np.min(np.vstack(margins), axis=0)
        min_margin = np.where(ok, min_margin, -1.0)
        if min_margin.size == 0:
            return None
        best = float(min_margin.max())
        if best <= 0.0:
            return None
        # Среди позиций с запасом >= 85% от максимума — ближайшая к center.
        good = np.flatnonzero(min_margin >= best * 0.85)
        if good.size == 0:
            good = np.array([int(np.argmax(min_margin))])
        target = center - lo
        idx = int(good[np.argmin(np.abs(good - target))])
        return float(min_margin[idx]), idx

    def _decode_at_exact_margin(self, pos: int):
        """Как _decode_at_exact, но возвращает (value, min_margin)."""
        codec = self.codec
        sb = self.samples_bit
        ring = self.ring
        frame = self.frame_samples
        if pos < 0 or pos + frame > len(ring):
            return None, -1.0
        s0, s1 = codec.mag_core(ring[pos + 9 * sb:pos + 10 * sb])
        if s1 <= s0 * STOP_RATIO:
            return None, -1.0
        min_margin = s1 - s0
        value = 0
        for bit_idx in range(8):
            p = pos + (bit_idx + 1) * sb
            b0, b1 = codec.mag_core(ring[p:p + sb])
            if (b0 + b1) < MIN_TONE_MAG * 0.7:
                return None, -1.0
            d = abs(b1 - b0)
            if d < min_margin:
                min_margin = d
            if b1 > b0:
                value |= 1 << bit_idx
        return value, min_margin

    def _find_first_byte(self, in_frame: bool):
        """Найти и декодировать байт в начале буфера.

        Внутри кадра старт-бит ждём около sb//4 (после среза). Вне кадра
        векторно ищем позиции, где старт-бит SPACE, а через 9 бит — стоп-бит
        MARK: это сразу отсекает шум и сплошные тона.
        Возвращает (value, pos) или None; при неудаче вне кадра выставляет
        self._advance — сколько сэмплов можно безопасно отбросить.
        """
        sb = self.samples_bit
        codec = self.codec
        ring = self.ring
        n = len(ring)
        frame = self.frame_samples
        if n < frame:
            return None

        if in_frame:
            # Окно должно быть шире плато (±trim) с запасом на дрейф частоты:
            # иначе плато всегда обрезано с двух сторон и его середина — просто
            # середина окна (дрейф не отслеживается).
            return self._refine_start(sb // 4, codec.trim + sb // 8)

        avail = n - frame
        scan = min(avail, sb * 2)
        if scan <= 0:
            self._advance = max(1, sb // 20)
            return None
        # Для проверки стоп-бита нужно 10 бит от начала кандидата
        chunk = ring[:min(n, scan + 10 * sb)]
        m0, m1 = codec.slide_mag_full(chunk)
        stop = 9 * sb
        npos = min(len(m0), len(m1)) - stop
        if npos <= 0:
            self._advance = max(1, sb // 20)
            return None
        start_space = (m0[:npos] + m1[:npos]) > MIN_TONE_MAG
        start_space &= m0[:npos] > m1[:npos] * START_RATIO
        stop_mark = m1[stop:stop + npos] > m0[stop:stop + npos] * STOP_RATIO
        cand = np.flatnonzero(start_space & stop_mark)
        if len(cand) == 0:
            self._advance = scan
            return None
        step = max(1, sb // 20)
        last = -10 ** 9
        best_res = None
        best_margin = -1.0
        for c in cand:
            pos = int(c)
            if pos - last < step:
                continue
            last = pos
            res = self._refine_start(pos, max(4, sb // 16))
            if res is not None:
                value, q = res
                _, margin = self._decode_at_exact_margin(q)
                if margin > best_margin:
                    best_margin = margin
                    best_res = (value, q)
                # Достаточно уверенный байт (в старт- и стоп-битах запас
                # почти максимален) — не тратим время на остальных кандидатов.
                if best_margin > 0.008:
                    break
        if best_res is not None:
            self._advance = 0
            return best_res
        self._advance = scan
        return None

    def _process_ring(self):
        sb = self.samples_bit
        frame_samples = self.frame_samples

        while len(self.ring) >= frame_samples + sb // 4:
            in_frame = self.state != "WAIT_SYNC"
            self._advance = 0
            self._sync_skip = 0
            res = self._find_first_byte(in_frame)
            if res is None:
                if in_frame:
                    # Потеряли байт внутри кадра — кадр битый, ждём новый SYNC
                    self._reset_frame()
                    continue
                # Вне кадра: пропускаем просмотренное окно целиком (а не по шагу),
                # чтобы на шуме не перечитывать одни и те же сэмплы.
                skip = self._advance if self._advance > 0 else max(1, sb // 20)
                self.ring = self.ring[skip:]
                continue
            value, sb_pos = res
            self._handle_byte(value)
            # Следующий байт начинается через 10 бит от старт-бита; оставляем
            # запас sb//4, чтобы при отрицательном дрейфе не отрезать его начало.
            cut = sb_pos + 10 * sb - sb // 4
            if cut < 1:
                cut = 1
            self.ring = self.ring[cut:]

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
                self.state = "WAIT_SEQ"
                self._emit_debug("[SYNC] 0xD5")
            elif value in (SYNC_ACK, SYNC_NAK):
                self.frame_bytes = bytearray(self.preamble_bytes)
                self.frame_bytes.append(value)
                self.preamble_bytes.clear()
                self.ctrl_type = value
                self.state = "CTRL_SEQ"
                self._emit_debug(
                    "[SYNC] " + ("0xD6 (ACK)" if value == SYNC_ACK else "0xD7 (NAK)")
                )
            else:
                self.preamble_bytes.clear()
                self._emit_debug(f"[BYTE] 0x{value:02X}")

        elif self.state == "WAIT_SEQ":
            self.frame_bytes.append(value)
            self.seq = value
            self.state = "WAIT_LEN"

        elif self.state == "WAIT_LEN":
            self.frame_bytes.append(value)
            self.len_flags = value
            length = value & 0x7F
            more = bool(value & 0x80)
            if 0 < length <= MAX_PAYLOAD:
                self.expected_len = length
                self.more = more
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
            payload = bytes(self.rx_buf)
            calc = calc_crc8(bytes([self.seq, self.len_flags]) + payload)
            raw_hex = self.frame_bytes.hex(" ").upper()
            ok = calc == value
            if ok:
                self._emit_debug(f"[RX HEX] {raw_hex}")
            else:
                self._emit_debug(
                    f"[CRC ERR] ожидалось 0x{calc:02X}, получено 0x{value:02X} "
                    f"[RX HEX] {raw_hex}"
                )
            seq, more = self.seq, self.more
            self._reset_frame()
            self.on_data(seq, more, payload, ok)

        elif self.state == "CTRL_SEQ":
            self.frame_bytes.append(value)
            self.ctrl_seq = value
            self.state = "CTRL_CRC"

        elif self.state == "CTRL_CRC":
            self.frame_bytes.append(value)
            calc = calc_crc8(bytes([self.ctrl_seq]))
            ok = calc == value
            kind, seq = self.ctrl_type, self.ctrl_seq
            self._emit_debug(
                f"[CTRL] {'ACK' if kind == SYNC_ACK else 'NAK'} seq={seq} "
                f"{'OK' if ok else 'CRC ERR'}"
            )
            self._reset_frame()
            if self.on_control is not None:
                self.on_control(kind, seq, ok)


class AudioModem:
    def __init__(self, ui_queue: queue.Queue):
        self.ui_queue = ui_queue
        self.debug_enabled = False
        self.connected = False
        self.rate = 0
        self.baud_rate = BAUD_RATE
        self.codec = None
        self.decoder = None
        self.in_stream = None
        self.out_stream = None
        self.current_rms = 0.0
        self.current_out_rms = 0.0
        self.test_tone = False
        self._tone_phase = 0.0
        self.tx_control = queue.Queue()
        self.tx_data = queue.Queue()
        self._tx_remainder = None
        self._ack_event = threading.Event()
        self._ack_kind = None
        self._ack_seq = None
        self._msg_queue = queue.Queue()
        self._stop_event = threading.Event()
        self._tx_thread = None
        self._tx_active = threading.Event()
        self._rx_expected_seq = 0
        self._rx_msg_buf = bytearray()
        self._lock = threading.Lock()
        self.compression_enabled = True

    def set_debug(self, enabled: bool):
        self.debug_enabled = bool(enabled)

    def set_compression(self, enabled: bool):
        self.compression_enabled = bool(enabled)

    def _wire_text(self, text: str) -> str:
        """Текст для передачи в эфир: сжатый, если сжатие включено и даёт выигрыш."""
        if self.compression_enabled:
            return compress_text(text)
        return text

    def _unwrap_text(self, text: str) -> str:
        """Текст из эфира: распаковка, если строка сжата (при выключенном сжатии
        сжатые входящие всё равно распознаём — они однозначно помечены маркером)."""
        return decompress_text(text)

    def set_test_tone(self, enabled: bool):
        enabled = bool(enabled)
        if enabled and not self.test_tone:
            self._tone_phase = 0.0
        self.test_tone = enabled

    def _emit_debug(self, text: str):
        if self.debug_enabled:
            self.ui_queue.put(("debug", text))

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
        if self.test_tone and self.rate > 0:
            n = frames
            t = self._tone_phase + (
                2.0 * np.pi * TONE_FREQ / self.rate
            ) * np.arange(n, dtype=np.float64)
            out[:] = (TONE_AMP * np.sin(t)).astype(np.float32)
            self._tone_phase = float(
                t[-1] + 2.0 * np.pi * TONE_FREQ / self.rate
            ) % (2.0 * np.pi) if n else self._tone_phase
            self.current_out_rms = float(
                np.sqrt(np.mean(out ** 2))
            ) if n else 0.0
            return
        pos = 0
        while pos < frames:
            if self._tx_remainder is not None:
                chunk = self._tx_remainder
                n = min(frames - pos, len(chunk))
                out[pos:pos + n] = chunk[:n]
                pos += n
                self._tx_remainder = None if n == len(chunk) else chunk[n:]
                continue
            chunk = None
            for q in (self.tx_control, self.tx_data):
                try:
                    chunk = q.get_nowait()
                    break
                except queue.Empty:
                    continue
            if chunk is None:
                out[pos:] = 0.0
                break
            self._tx_remainder = chunk
        self.current_out_rms = (
            float(np.sqrt(np.mean(out ** 2))) if frames else 0.0
        )

    def _on_decoded_message(self, message: str):
        self.ui_queue.put(("rx", message))

    def _on_decoder_debug(self, text: str):
        self._emit_debug(text)

    def _queue_control(self, kind: int, seq: int):
        codec = self.codec
        if codec is None:
            return
        try:
            self.tx_control.put_nowait(codec.build_control_frame(kind, seq))
        except Exception:
            pass

    def _handle_data_frame(self, seq: int, more: bool, payload: bytes, crc_ok: bool):
        if not crc_ok:
            self._queue_control(SYNC_NAK, self._rx_expected_seq)
            return
        if seq == 0:
            # Начало нового сообщения — сбрасываем незавершённый буфер
            self._rx_msg_buf.clear()
            self._rx_expected_seq = 0
        if seq == self._rx_expected_seq:
            if len(self._rx_msg_buf) + len(payload) > MAX_MESSAGE_BYTES:
                self._rx_msg_buf.clear()
                self._rx_expected_seq = 0
                self._emit_debug("[ARQ] Сообщение слишком длинное")
                self._queue_control(SYNC_NAK, 0)
                return
            self._rx_msg_buf.extend(payload)
            self._rx_expected_seq = (seq + 1) & 0xFF
            if not more:
                raw_text = bytes(self._rx_msg_buf).decode("utf-8", errors="replace")
                message = self._unwrap_text(raw_text)
                if message != raw_text:
                    self._emit_debug(
                        f"[RX] Распаковано: {len(raw_text)} → "
                        f"{len(message.encode('utf-8'))} байт"
                    )
                self._rx_msg_buf.clear()
                self._rx_expected_seq = 0
                self._on_decoded_message(message)
            self._queue_control(SYNC_ACK, seq)
        elif (
            self._rx_expected_seq != 0
            and seq == ((self._rx_expected_seq - 1) & 0xFF)
        ):
            self._queue_control(SYNC_ACK, seq)
        else:
            self._emit_debug(
                f"[ARQ] Неожиданный seq={seq}, ожидался {self._rx_expected_seq}"
            )
            self._queue_control(SYNC_NAK, self._rx_expected_seq)

    def _handle_control_frame(self, kind: int, seq: int, crc_ok: bool):
        if not crc_ok:
            return
        self._ack_kind = kind
        self._ack_seq = seq
        self._ack_event.set()

    def _interruptible_sleep(self, seconds: float):
        end = time.monotonic() + seconds
        while not self._stop_event.is_set():
            left = end - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.02, left))

    def _wait_channel_idle(self):
        quiet_start = None
        while not self._stop_event.is_set():
            if self.current_rms < SILENCE_RMS:
                if quiet_start is None:
                    quiet_start = time.monotonic()
                elif time.monotonic() - quiet_start >= CHANNEL_IDLE_S:
                    return
            else:
                quiet_start = None
            time.sleep(0.02)

    def _wait_playback_done(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while not self._stop_event.is_set():
            if self.tx_data.empty() and self._tx_remainder is None:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)
        return False

    def _wait_ack(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while not self._stop_event.is_set():
            if self._ack_event.is_set():
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            self._ack_event.wait(min(0.02, left))
        return False

    def _send_fragment_with_retries(self, chunk: bytes, seq: int, more: bool) -> bool:
        codec = self.codec
        for attempt in range(1, TX_MAX_ATTEMPTS + 1):
            if self._stop_event.is_set() or codec is None:
                return False
            self._wait_channel_idle()
            if self._stop_event.is_set():
                return False

            self._ack_kind = None
            self._ack_seq = None
            self._ack_event.clear()
            signal = codec.build_signal(
                chunk, seq=seq, more=more, append_silence=True
            )
            self.tx_data.put(signal)
            self._wait_playback_done(10.0)
            got = self._wait_ack(ACK_TIMEOUT_S)

            if got:
                kind, got_seq = self._ack_kind, self._ack_seq
                if kind == SYNC_ACK and got_seq == seq:
                    return True
                if kind == SYNC_NAK and got_seq == seq:
                    self._emit_debug(
                        f"[ARQ] NAK seq={seq}, попытка {attempt}/{TX_MAX_ATTEMPTS}"
                    )
                else:
                    self._emit_debug(
                        f"[ARQ] Неожиданный ответ kind={kind} seq={got_seq} "
                        f"(ожидался seq={seq})"
                    )
            else:
                self._emit_debug(
                    f"[ARQ] Таймаут ACK seq={seq}, попытка {attempt}/{TX_MAX_ATTEMPTS}"
                )

            if attempt < TX_MAX_ATTEMPTS:
                self._interruptible_sleep(random.uniform(0.2, 0.6))
        return False

    def _tx_worker(self):
        while not self._stop_event.is_set():
            try:
                text = self._msg_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._stop_event.is_set():
                break
            self._tx_active.set()
            try:
                codec = self.codec
                if codec is None:
                    continue
                wire_text = self._wire_text(text)
                chunks = codec.split_chunks(wire_text)
                if not chunks:
                    continue
                total = len(chunks)
                ok_all = True
                for i, chunk in enumerate(chunks):
                    if self._stop_event.is_set():
                        return
                    seq = i & 0xFF
                    more = i < total - 1
                    if not self._send_fragment_with_retries(chunk, seq, more):
                        ok_all = False
                        if not self._stop_event.is_set():
                            self.ui_queue.put((
                                "error",
                                f"Не удалось передать фрагмент {i + 1}/{total} "
                                f"(seq={seq}) после {TX_MAX_ATTEMPTS} попыток",
                            ))
                        break
                if ok_all and not self._stop_event.is_set():
                    self.ui_queue.put((
                        "system",
                        f"[TX] Отправлено {sum(len(c) for c in chunks)} байт, "
                        f"{total} пакет(ов)",
                    ))
            finally:
                self._tx_active.clear()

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

    def connect(self, in_dev: int, out_dev: int, baud_rate: int = BAUD_RATE):
        with self._lock:
            if self.connected:
                return
            last_error = None
            for rate in SAMPLE_RATES:
                codec = ModemCodec(rate, baud_rate)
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
                    self.tx_control = queue.Queue()
                    self.tx_data = queue.Queue()
                    self._tx_remainder = None
                    self._ack_event = threading.Event()
                    self._ack_kind = None
                    self._ack_seq = None
                    self._msg_queue = queue.Queue()
                    self._stop_event = threading.Event()
                    self._tx_active.clear()
                    self._rx_expected_seq = 0
                    self._rx_msg_buf.clear()
                    self.codec = codec
                    self.decoder = FrameDecoder(
                        codec,
                        self._handle_data_frame,
                        self._handle_control_frame,
                        self._on_decoder_debug,
                    )
                    self.in_stream = in_stream
                    self.out_stream = out_stream
                    self.rate = rate
                    self.baud_rate = codec.baud_rate
                    in_stream.start()
                    out_stream.start()
                    self.connected = True
                    self._tx_thread = threading.Thread(
                        target=self._tx_worker, daemon=True
                    )
                    self._tx_thread.start()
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
            self.test_tone = False
            self._stop_event.set()
            thread = self._tx_thread
            self._tx_thread = None
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.5)
            self._close_streams()
            self.codec = None
            self.decoder = None
            self.current_rms = 0.0
            self.current_out_rms = 0.0
            self.baud_rate = BAUD_RATE
            self.tx_control = queue.Queue()
            self.tx_data = queue.Queue()
            self._tx_remainder = None
            self._msg_queue = queue.Queue()
            self._ack_event.clear()
            self._rx_expected_seq = 0
            self._rx_msg_buf.clear()

    def is_transmitting(self) -> bool:
        return (
            self._tx_active.is_set()
            or not self._msg_queue.empty()
            or not self.tx_data.empty()
            or self._tx_remainder is not None
        )

    def send_text(self, text: str) -> tuple[bool, str]:
        if not self.connected or self.codec is None:
            return False, "Нет подключения"
        if not text.strip():
            return False, "Пустое сообщение"
        self._msg_queue.put(text)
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
        self._settings = self._load_settings()

        self.debug_var = tk.BooleanVar(value=initial_debug)
        self.compress_var = tk.BooleanVar(
            value=bool(self._settings.get("compress", True))
        )
        self.modem.set_compression(self.compress_var.get())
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
        self.input_combo.bind("<<ComboboxSelected>>", self._on_device_selected)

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
        self.output_combo.bind("<<ComboboxSelected>>", self._on_device_selected)

        self.connect_btn = ttk.Button(
            devices_frame, text="Подключить", command=self.toggle_connection
        )
        self.connect_btn.grid(row=1, column=2, padx=(8, 0), pady=3)

        ttk.Label(devices_frame, text="Скорость (бод):").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=3
        )
        saved_baud = self._settings.get("baud", BAUD_RATE)
        self.baud_var = tk.StringVar(value=str(saved_baud))
        self.baud_combo = ttk.Combobox(
            devices_frame,
            state="readonly",
            width=10,
            textvariable=self.baud_var,
            values=[str(b) for b in SUPPORTED_BAUDS],
        )
        self.baud_combo.grid(row=2, column=1, sticky="w", pady=3)
        self.baud_combo.bind("<<ComboboxSelected>>", self._on_baud_selected)
        ttk.Label(
            devices_frame,
            text="300 — надёжнее, 600 — быстрее (должна совпадать с ESP32)",
            foreground="#555555",
        ).grid(row=2, column=2, sticky="w", padx=(8, 0), pady=3)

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

        self.log_menu = tk.Menu(self.root, tearoff=0)
        self.log_menu.add_command(label="Копировать", command=self._copy_selection)
        self.log_menu.add_command(label="Копировать всё", command=self._copy_all)
        self.log_menu.add_separator()
        self.log_menu.add_command(label="Очистить", command=self._clear_log)
        self.log_text.bind("<Button-3>", self._show_log_menu)
        self.log_text.bind("<Button-2>", self._show_log_menu)
        self.log_text.bind("<Control-c>", lambda event: self._copy_selection() or "break")
        self.log_text.bind("<Control-a>", self._select_all_log)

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

        self.compress_check = ttk.Checkbutton(
            bottom,
            text="Сжатие",
            variable=self.compress_var,
            command=self._on_compress_toggle,
        )
        self.compress_check.grid(row=0, column=3, padx=(8, 0))

        self.tone_btn = ttk.Button(
            bottom,
            text="Тон 1200 Гц",
            command=self.toggle_test_tone,
            state="disabled",
        )
        self.tone_btn.grid(row=0, column=4, padx=(12, 0))

        self.clear_btn = ttk.Button(
            bottom, text="Очистить диалог", command=self.clear_dialog
        )
        self.clear_btn.grid(row=0, column=5, padx=(8, 0))

        self._log_system("Готово. Выберите устройства и нажмите «Подключить».")

    def _on_debug_toggle(self):
        enabled = self.debug_var.get()
        self.modem.set_debug(enabled)
        self._log_system(f"Режим Debug (HEX): {'включён' if enabled else 'выключен'}")

    def _on_compress_toggle(self):
        enabled = self.compress_var.get()
        self.modem.set_compression(enabled)
        self._save_settings()
        self._log_system(
            "Сжатие текста: "
            + ("включено" if enabled else "выключено (обычный текст)")
        )

    def toggle_test_tone(self):
        if not self.modem.connected:
            return
        enabled = not self.modem.test_tone
        if enabled and self.modem.is_transmitting():
            self._log_system("Идёт передача — тон недоступен")
            return
        self.modem.set_test_tone(enabled)
        self.tone_btn.config(
            text="Тон ВКЛ (стоп)" if enabled else "Тон 1200 Гц"
        )
        self._log_system(
            f"Тестовый тон 1200 Гц: {'включён' if enabled else 'выключен'}"
        )

    def _stop_test_tone(self):
        if self.modem.test_tone:
            self.modem.set_test_tone(False)
            self.tone_btn.config(text="Тон 1200 Гц")

    def clear_dialog(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._log_system("Диалог очищен")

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

    def _select_all_log(self, event=None):
        self.log_text.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _copy_selection(self, event=None):
        try:
            selected = self.log_text.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
        return "break"

    def _copy_all(self):
        content = self.log_text.get("1.0", "end-1c")
        if content:
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
        return "break"

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        return "break"

    def _show_log_menu(self, event):
        try:
            self.log_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.log_menu.grab_release()
        return "break"

    def _log_error(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self._log(f"[{stamp}] Ошибка: {text}", "error")

    def _format_device_label(self, index: int, device: dict, hostapis: list) -> str:
        host_name = hostapis[device["hostapi"]]["name"]
        return f"[{index}] {device['name']} — {host_name}"

    def _load_settings(self) -> dict:
        try:
            with open(_settings_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _selected_device_key(combo) -> str:
        label = combo.get()
        if "] " in label:
            return label.split("] ", 1)[1]
        return label

    def _save_settings(self):
        self._settings["input"] = self._selected_device_key(self.input_combo)
        self._settings["output"] = self._selected_device_key(self.output_combo)
        self._settings["baud"] = self._selected_baud()
        self._settings["compress"] = bool(self.compress_var.get())
        try:
            path = _settings_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._settings, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _on_device_selected(self, event=None):
        self._save_settings()

    def _selected_baud(self) -> int:
        try:
            baud = int(self.baud_var.get())
        except (TypeError, ValueError):
            return BAUD_RATE
        return baud if baud in SUPPORTED_BAUDS else BAUD_RATE

    def _on_baud_selected(self, event=None):
        self._save_settings()

    def _pick_saved_position(self, choices, saved_key):
        if not saved_key:
            return None
        for pos, (_, label) in enumerate(choices):
            key = label.split("] ", 1)[1] if "] " in label else label
            if key == saved_key:
                return pos
        return None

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

        saved_in_pos = None
        saved_out_pos = None
        if prev_in is None:
            saved_in_pos = self._pick_saved_position(
                self.input_choices, self._settings.get("input")
            )
        if prev_out is None:
            saved_out_pos = self._pick_saved_position(
                self.output_choices, self._settings.get("output")
            )

        in_pref = prev_in if prev_in is not None else default_in
        out_pref = prev_out if prev_out is not None else default_out

        if saved_in_pos is not None:
            in_pos = saved_in_pos
        else:
            in_pos = self._pick_position(
                self.input_choices,
                in_pref,
                ("high definition", "realtek", "microphone", "микрофон", "usb"),
            )
        if saved_out_pos is not None:
            out_pos = saved_out_pos
        else:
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
        baud = self._selected_baud()
        try:
            self.modem.connect(in_idx, out_idx, baud)
        except Exception as exc:
            self._log_error(f"не удалось подключиться: {exc}")
            messagebox.showerror(
                "Ошибка подключения",
                f"Не удалось открыть аудиоустройства:\n{exc}",
            )
            self.connect_btn.config(state="normal")
            return

        self._set_connected_ui(True)
        self._save_settings()
        in_label = self.input_combo.get()
        out_label = self.output_combo.get()
        self._log_system(
            f"Подключено ({self.modem.rate} Гц, {self.modem.baud_rate} бод). "
            f"Микрофон: {in_label}; Динамики: {out_label}"
        )

    def _set_connected_ui(self, connected: bool):
        self.connect_btn.config(
            text="Отключить" if connected else "Подключить", state="normal"
        )
        combo_state = "disabled" if connected else "readonly"
        self.input_combo.config(state=combo_state)
        self.output_combo.config(state=combo_state)
        self.baud_combo.config(state=combo_state)
        self.refresh_btn.config(state="disabled" if connected else "normal")
        self.msg_entry.config(state="normal" if connected else "disabled")
        self.send_btn.config(state="normal" if connected else "disabled")
        self.tone_btn.config(state="normal" if connected else "disabled")
        if not connected:
            self._stop_test_tone()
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
        self._stop_test_tone()

        raw_len = len(text.encode("utf-8"))
        wire_text = self.modem._wire_text(text)
        wire_len = len(wire_text.encode("utf-8"))
        ok, error = self.modem.send_text(text)
        if ok:
            self.msg_var.set("")
            self._log(f"Вы: {text}", "user")
            if wire_len < raw_len:
                self._log_system(
                    f"Сжатие: {raw_len} → {wire_len} байт "
                    f"({100 - wire_len * 100 // raw_len}% меньше)"
                )
            chunks = (wire_len + MAX_PAYLOAD - 1) // MAX_PAYLOAD
            if chunks > 1:
                est_sec = wire_len * 10 / self.modem.baud_rate * 1.6
                self._log_system(
                    f"Отправка: {wire_len} байт, {chunks} пакетов, ~{est_sec:.0f} с"
                )
            if wire_len > MAX_MESSAGE_BYTES:
                self._log_system(
                    f"Сообщение обрезано до {MAX_MESSAGE_BYTES} байт UTF-8"
                )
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
            elif kind == "system":
                self._log_system(str(payload))

        if self.modem.connected:
            busy = self.modem.is_transmitting() or self.modem.test_tone
            self.send_btn.config(state="disabled" if busy else "normal")
        else:
            self.send_btn.config(state="disabled")

        self.root.after(50, self._poll)

    def on_close(self):
        try:
            self._save_settings()
            self.modem.disconnect()
        finally:
            self.root.destroy()


def _self_test() -> int:
    def fail(message: str, code: int) -> int:
        if sys.stderr is not None:
            print(message, file=sys.stderr)
        return code

    try:
        devices = sd.query_devices()
        # 0. Сжатие/распаковка текста
        sample = ("Проверка сжатия текста. " * 20).strip()
        packed = compress_text(sample)
        if not packed.startswith(COMPRESS_PREFIX) or decompress_text(packed) != sample:
            return fail("SELF-TEST COMPRESS FAILED", 7)
        if decompress_text("обычный текст без сжатия") != "обычный текст без сжатия":
            return fail("SELF-TEST COMPRESS PLAIN FAILED", 7)
        if compress_text("коротко") != "коротко":
            return fail("SELF-TEST COMPRESS SHORT FAILED", 7)

        payload = "Тест AFSK 123".encode("utf-8")
        long_text = ("Длинное сообщение для проверки фрагментации. " * 12).strip()
        for baud in SUPPORTED_BAUDS:
            for rate in SAMPLE_RATES:
                codec = ModemCodec(rate, baud)
                tag = f"{rate} Hz, {baud} baud"

                # 1. Одиночный кадр данных с seq=0
                got_data = []
                decoder = FrameDecoder(
                    codec,
                    lambda seq, more, data, ok: got_data.append((seq, more, data, ok)),
                )
                signal = codec.build_signal(payload, seq=0, more=False)
                for start in range(0, len(signal), 480):
                    decoder.feed(signal[start:start + 480])
                if got_data != [(0, False, payload, True)]:
                    return fail(
                        f"SELF-TEST DECODE FAILED at {tag}: {got_data[:1]}", 2
                    )

                # 2. Фрагментация + ARQ-цикл, в т.ч. с потерей первого ACK
                def make_receiver():
                    state = {"expected": 0, "buf": bytearray(), "msgs": [], "ctrl": None}

                    def on_data(seq, more, data, crc_ok):
                        if not crc_ok:
                            state["ctrl"] = codec.build_control_frame(
                                SYNC_NAK, state["expected"], append_silence=False
                            )
                            return
                        if seq == state["expected"]:
                            if seq == 0:
                                state["buf"].clear()
                            state["buf"].extend(data)
                            state["expected"] = (seq + 1) & 0xFF
                            if not more:
                                state["msgs"].append(
                                    decompress_text(
                                        bytes(state["buf"]).decode("utf-8")
                                    )
                                )
                                state["buf"].clear()
                                state["expected"] = 0
                            state["ctrl"] = codec.build_control_frame(
                                SYNC_ACK, seq, append_silence=False
                            )
                        elif (
                            state["expected"] != 0
                            and seq == ((state["expected"] - 1) & 0xFF)
                        ):
                            state["ctrl"] = codec.build_control_frame(
                                SYNC_ACK, seq, append_silence=False
                            )
                        else:
                            state["ctrl"] = codec.build_control_frame(
                                SYNC_NAK, state["expected"], append_silence=False
                            )

                    return state, on_data

                for drop_first_ack in (False, True):
                    rx_state, rx_on_data = make_receiver()
                    rx_decoder = FrameDecoder(codec, rx_on_data)
                    tx_controls = []
                    tx_decoder = FrameDecoder(
                        codec,
                        lambda *args: None,
                        lambda kind, seq, ok: tx_controls.append((kind, seq, ok)),
                    )
                    chunks = codec.split_chunks(compress_text(long_text))
                    dropped = False
                    for i, chunk in enumerate(chunks):
                        seq = i & 0xFF
                        more = i < len(chunks) - 1
                        acked = False
                        for _attempt in range(TX_MAX_ATTEMPTS):
                            rx_state["ctrl"] = None
                            tx_controls.clear()
                            sig = codec.build_signal(
                                chunk, seq=seq, more=more, append_silence=False
                            )
                            for start in range(0, len(sig), 480):
                                rx_decoder.feed(sig[start:start + 480])
                            ctrl = rx_state["ctrl"]
                            if ctrl is None:
                                return fail(
                                    f"SELF-TEST NO ACK at {tag}, seq={seq}", 4
                                )
                            if drop_first_ack and not dropped:
                                dropped = True
                                continue
                            for start in range(0, len(ctrl), 480):
                                tx_decoder.feed(ctrl[start:start + 480])
                            if not tx_controls or not tx_controls[-1][2]:
                                return fail(
                                    f"SELF-TEST BAD CTRL at {tag}: {tx_controls}",
                                    5,
                                )
                            kind, got_seq, _ok = tx_controls[-1]
                            if kind == SYNC_ACK and got_seq == seq:
                                acked = True
                                break
                        if not acked:
                            return fail(
                                f"SELF-TEST ARQ FAILED at {tag}, seq={seq}", 6
                            )
                    if rx_state["msgs"] != [long_text]:
                        return fail(
                            f"SELF-TEST FRAGMENT FAILED at {tag}: "
                            f"got {len(rx_state['msgs'])} msg(s)",
                            3,
                        )
        if sys.stdout is not None:
            print(f"SELF-TEST OK, devices={len(devices)}")
        return 0
    except Exception as exc:
        return fail(f"SELF-TEST FAILED: {exc}", 1)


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
