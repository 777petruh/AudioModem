"""Симулятор приёмника RX ESP32 (точная модель декодера из ESP32_AudioModem_SPP.ino).

Запуск: py tools/sim_rx/sim_rx.py из корня проекта (или из этой папки).

Моделирует:
  - кольцевой буфер (writeIdx/readIdx, без обрезки префикса);
  - состояние захвата synced с float nextBytePos;
  - в захваченном режиме: кандидаты в пределах +-tol, выбирается ближайший
    к ожидаемой позиции среди тех, у кого запас >= 85% от максимального;
  - в свободном поиске: два прохода по окну до 2 бит, берётся самый ранний
    кандидат с запасом >= 85% от максимального;
  - корреляционный демодулятор: окно = 70% бита, отношение энергий на
    2400 Гц и 1200 Гц (ДПФ), АЦП 20 кГц.

Позволяет проверить декодер на 300/600 бод при разной рассинхронизации
часов (+-0.5%) и шуме без прошивки платы. Протокол кадра (0x55 x6, 0xD5,
SEQ, LEN|MORE, payload, CRC8) формируется здесь же — совпадает с ПК-кодеком
pc_modem.py, чьи calc_crc8 и ModemCodec используются как эталон.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np
import pc_modem as pm

RX_FS = 20000
F_SPACE = 1200.0
F_MARK = 2400.0
BUF_SIZE = 2048


def pc_tx(frame_bytes, baud, fs=48000):
    sb = int(round(fs / baud))
    phase = 0.0
    out = []
    for byte in frame_bytes:
        for b in [0] + [(byte >> i) & 1 for i in range(8)] + [1]:
            f = F_MARK if b else F_SPACE
            out.append(0.7 * np.sin(phase + 2 * np.pi * f * np.arange(sb) / fs))
            phase = (phase + 2 * np.pi * f * sb / fs) % (2 * np.pi)
    return np.concatenate(out)


def to_adc(sig48, skew=0.0, gain=1800.0, noise=0.0, seed=1, fs48=48000):
    fs20 = RX_FS * (1 + skew)
    n = int(len(sig48) * fs20 / fs48)
    t = np.arange(n) * fs48 / fs20
    s = np.interp(t, np.arange(len(sig48)), sig48) * gain
    if noise:
        s = s + np.random.default_rng(seed).normal(0, noise, len(s))
    return np.round(s).astype(np.int64)


class Rx:
    def __init__(self, baud):
        self.baud = baud
        self.bitLen = RX_FS / float(baud)
        self.core = int(self.bitLen * 0.70 + 0.5)
        self.trim = int((self.bitLen - self.core) * 0.5 + 0.5)
        self.frame = int(10.0 * self.bitLen + 0.5)
        self.stopOff = int(9.0 * self.bitLen + 0.5)
        self.tol = int(self.bitLen * 0.12)
        if self.tol < 3:
            self.tol = 3
        t = np.arange(self.core) / RX_FS
        self.cs = np.cos(2 * np.pi * F_SPACE * t)
        self.ss = np.sin(2 * np.pi * F_SPACE * t)
        self.cm = np.cos(2 * np.pi * F_MARK * t)
        self.sm = np.sin(2 * np.pi * F_MARK * t)

    def bit_ratio(self, ring, start, write_idx):
        core = self.core
        if start < 0 or start + core > write_idx:
            return None
        idx = (np.arange(start, start + core)) & (BUF_SIZE - 1)
        seg = ring[idx]
        if seg.max() - seg.min() < 550:
            return None
        x = seg - seg.mean()
        es = (x @ self.cs) ** 2 + (x @ self.ss) ** 2
        em = (x @ self.cm) ** 2 + (x @ self.sm) ** 2
        tot = es + em
        if tot < 1.0:
            return None
        return (em - es) / tot

    def check_byte(self, ring, pos, write_idx):
        r = self.bit_ratio(ring, pos + self.trim, write_idx)
        if r is None or r > -0.35:
            return None
        m = -r - 0.35
        rs = self.bit_ratio(ring, pos + self.stopOff + self.trim - 1, write_idx)
        if rs is None or rs < 0.35:
            return None
        m = min(m, rs - 0.35)
        v = 0
        for b in range(8):
            off = int((b + 1) * self.bitLen + 0.5) + self.trim
            rb = self.bit_ratio(ring, pos + off, write_idx)
            if rb is None:
                return None
            bm = abs(rb) - 0.35
            if bm < 0:
                return None
            if bm < m:
                m = bm
            if rb > 0:
                v |= 1 << b
        return v, m


class EspRx:
    def __init__(self, baud):
        self.rx = Rx(baud)
        self.ring = np.zeros(BUF_SIZE, dtype=np.int64)
        self.writeIdx = 0
        self.readIdx = 0
        self.nextBytePos = 0.0
        self.synced = False
        self.out = bytearray()
        self.losts = 0

    def feed(self, samples):
        rx = self.rx
        mask = BUF_SIZE - 1
        for s in samples:
            self.ring[self.writeIdx & mask] = int(s)
            self.writeIdx += 1
        # overflow protection (same as firmware)
        if self.writeIdx - self.readIdx > BUF_SIZE - 128:
            self.readIdx = self.writeIdx - rx.frame
        need = rx.stopOff + rx.trim + rx.core + 1
        guard = 0
        while self.writeIdx - self.readIdx >= need:
            guard += 1
            if guard > 10000:
                raise RuntimeError("infinite loop")
            have = False
            byteVal = 0
            bytePos = 0
            if self.synced:
                if float(self.readIdx) - self.nextBytePos > rx.tol:
                    self.synced = False
                    continue
                expPos = int(self.nextBytePos + 0.5)
                lo = expPos - rx.tol
                if self.readIdx > lo:
                    lo = self.readIdx
                hi = expPos + rx.tol
                if self.writeIdx - need < hi:
                    hi = self.writeIdx - need
                if hi < lo:
                    break
                cands = []
                best = 0.0
                for p in range(lo, hi + 1):
                    r = rx.check_byte(self.ring, p, self.writeIdx)
                    if r is not None:
                        cands.append((p, r[0], r[1]))
                        if r[1] > best:
                            best = r[1]
                if cands:
                    thr = best * 0.85
                    good = [c for c in cands if c[2] >= thr]
                    p, v, _ = min(good, key=lambda c: abs(c[0] - self.nextBytePos))
                    bytePos, byteVal, have = p, v, True
                else:
                    self.synced = False
                    self.losts += 1
                    back = expPos - rx.tol
                    if back > 0 and self.readIdx < back:
                        self.readIdx = back
                    continue
            else:
                lo = self.readIdx
                hi = self.writeIdx - need
                scanEnd = lo + int(2.0 * rx.bitLen)
                if hi > scanEnd:
                    hi = scanEnd
                if hi < lo:
                    break
                best = 0.0
                for p in range(lo, hi + 1):
                    r = rx.check_byte(self.ring, p, self.writeIdx)
                    if r is not None and r[1] > best:
                        best = r[1]
                if best <= 0:
                    self.readIdx = hi + 1
                    break
                thr = best * 0.85
                for p in range(lo, hi + 1):
                    r = rx.check_byte(self.ring, p, self.writeIdx)
                    if r is not None and r[1] >= thr:
                        bytePos, byteVal, have = p, r[0], True
                        break
                if not have:
                    self.readIdx = hi + 1
                    break
            if not have:
                break
            self.synced = True
            self.nextBytePos = float(bytePos) + 10.0 * rx.bitLen
            self.readIdx = bytePos + 1
            self.out.append(byteVal)
            # emulate frame-layer reset of decoder on noise is outside scope


def make_data_frame(payload, seq=0, more=False):
    lenb = len(payload) | (0x80 if more else 0)
    crc = pm.calc_crc8(bytes([seq, lenb]) + payload)
    return b'\x55' * 6 + bytes([0xD5, seq, lenb]) + payload + bytes([crc])


def run(baud, frame, noise=0.0, skew=0.0, seed=1, chunk=256):
    adc = to_adc(pc_tx(frame, baud), noise=noise, skew=skew, seed=seed)
    d = EspRx(baud)
    for s in range(0, len(adc), chunk):
        d.feed(adc[s:s + chunk])
    return d, bytes(d.out)


if __name__ == "__main__":
    rng = np.random.default_rng(42)
    rand1 = bytes(rng.integers(0, 256, 120).tolist())
    rand2 = bytes(rng.integers(0, 256, 120).tolist())
    frames = [
        make_data_frame(rand1, 0, True),
        make_data_frame(rand2, 1, False),
        make_data_frame(bytes(range(0, 120)), 2, True),
        make_data_frame(bytes(range(120, 240)), 3, False),
        b'\x55\x55' + bytes([0xD6, 5, pm.calc_crc8(bytes([5]))]),
    ]
    for baud in (300, 600):
        P = Rx(baud)
        print(f"=== baud={baud} bit={P.bitLen:.3f} core={P.core} trim={P.trim} tol={P.tol} stopOff={P.stopOff} frame={P.frame}")
        for skew in (-0.005, 0.0, 0.005):
            row = []
            for noise in (0, 100, 150, 200):
                ok = 0
                for fi, fr in enumerate(frames):
                    d, vals = run(baud, fr, noise, skew, seed=fi + 50)
                    if vals == fr:
                        ok += 1
                row.append(f"{noise}:{ok}/{len(frames)}")
            print(f" skew={skew:+.3f} " + " ".join(row), flush=True)
