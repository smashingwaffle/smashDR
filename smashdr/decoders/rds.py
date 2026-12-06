"""
rds.py - RDS / RBDS (the data car radios show on FM broadcast): station name, song text, genre.

Input: the WFM discriminator output (the "MPX" baseband) at 240 kHz, straight from Demod.
RDS is a 57 kHz subcarrier (3x the 19 kHz stereo pilot) carrying 1187.5 bit/s, differentially
coded, biphase (Manchester) BPSK.

    57 kHz mix -> lowpass + /10 (24 kHz) -> lowpass 2.6 kHz -> resample to 19 kHz (16 samples/bit)
    -> carrier phase from the squared signal (BPSK) -> biphase matched filter -> bit timing
    -> differential decode -> 26-bit blocks (16 data + 10 check, offsets A B C C' D) -> groups

Groups used: 0A/0B (PS, 8-char station name), 2A/2B (RadioText, 64 chars: usually song and
artist), 3A (ODA: finds RadioText+), RT+ (title / artist tags inside RadioText). US RBDS: the
PI code maps to the call sign (KCBS ...) and the programme-type names are the RBDS list.

    rx = RdsRx()
    for mpx in blocks: info = rx.process(mpx)   # dict when something changed, else None
"""

import numpy as np

from smashdr.core.dsp import lowpass_taps

MPX_RATE = 240_000
SUB_HZ = 57_000
BIT_RATE = 1187.5
SPB = 16                                 # samples per bit at 19 kHz
POLY = 0x5B9                             # x^10+x^8+x^7+x^5+x^4+x^3+1
OFFSETS = {0x0FC: "A", 0x198: "B", 0x168: "C", 0x350: "C'", 0x1B4: "D"}
NEXT = {"A": "B", "B": "C", "C": "D", "C'": "D", "D": "A"}
RTPLUS_AID = 0x4BD7

PTY_RBDS = ["", "News", "Information", "Sports", "Talk", "Rock", "Classic Rock", "Adult Hits",
            "Soft Rock", "Top 40", "Country", "Oldies", "Soft", "Nostalgia", "Jazz", "Classical",
            "Rhythm and Blues", "Soft R&B", "Foreign Language", "Religious Music",
            "Religious Talk", "Personality", "Public", "College", "Spanish Talk", "Spanish Music",
            "Hip Hop", "", "", "Weather", "Emergency Test", "Emergency"]


def _crc10(data16):
    reg = data16 << 10
    for b in range(25, 9, -1):
        if reg & (1 << b):
            reg ^= POLY << (b - 10)
    return reg & 0x3FF


_CRC = None


def _crc_table():
    global _CRC
    if _CRC is None:
        _CRC = np.array([_crc10(d) for d in range(65536)], dtype=np.uint16)
    return _CRC


def block_word(data16, name):
    """26-bit block for the encoder / tests."""
    off = {v: k for k, v in OFFSETS.items()}[name]
    return (int(data16) << 10) | (int(_crc_table()[data16]) ^ off)


def pi_to_call(pi):
    """US RBDS: PI code -> call sign (4-letter K/W calls; None if not derivable)."""
    if 4096 <= pi <= 21671:
        first, n = "K", pi - 4096
    elif 21672 <= pi <= 39247:
        first, n = "W", pi - 21672
    else:
        return None
    a, b, c = n // 676, (n // 26) % 26, n % 26
    return first + chr(65 + a) + chr(65 + b) + chr(65 + c)


def _ch(c):
    return chr(c) if 0x20 <= c < 0x7F else ("" if c in (0, 0x0D) else " ")


class RdsRx:
    def __init__(self):
        self.n = 0                                       # 240 kHz sample counter (mixer phase)
        self.f1 = lowpass_taps(81, 8_000 / MPX_RATE)
        self.h1 = np.zeros(80, np.complex64)
        self.dec = 0
        self.f2 = lowpass_taps(129, 2_600 / 24_000)
        self.h2 = np.zeros(128, np.complex64)
        self.r_buf = np.zeros(0, np.complex64)           # 24 kHz, not yet resampled
        self.r_t = 0.0
        self.theta = None
        self.s_buf = np.zeros(0, np.float32)             # 19 kHz real, not yet sliced
        self.last_bit = 0
        self.bits = []
        self.synced = False
        self.expect = None
        self.blocks = {}
        self.bad = 0
        self.reset_text()

    def reset_text(self):
        self.pi = None
        self.pty = None
        self.ps = [None] * 8
        self.ps_mask = 0
        self.ps_shown = ""
        self.ps_changes = []                         # group numbers when PS text changed
        self.ps_words = []                           # recent PS chunks (stations that scroll PS)
        self.ngroup = 0
        self.rt = [None] * 64
        self.rt_ab = None
        self.rt_shown = ""
        self.rtplus_group = None
        self.tags = {}
        self._last = None

    # ---- signal chain ----
    def process(self, mpx):
        if mpx is None or len(mpx) == 0:
            return None
        n = np.arange(self.n, self.n + len(mpx))
        self.n = (self.n + len(mpx)) % MPX_RATE        # 57 kHz * 1 s = whole cycles
        x = mpx.astype(np.float32) * np.exp(-2j * np.pi * SUB_HZ / MPX_RATE * n).astype(np.complex64)
        y = np.concatenate([self.h1, x])
        self.h1 = y[-80:]
        y = np.convolve(y, self.f1, "valid")
        y = y[self.dec::10]
        self.dec = (self.dec - len(x)) % 10
        z = np.concatenate([self.h2, y])
        self.h2 = z[-128:]
        z = np.convolve(z, self.f2, "valid").astype(np.complex64)
        self._resample(z)
        self._slice()
        return self._groups()

    def _resample(self, z):
        """24 kHz -> 19 kHz (exactly 16 samples per RDS bit) by linear interpolation."""
        buf = np.concatenate([self.r_buf, z])
        step = 24.0 / 19.0
        k = int(np.floor((len(buf) - 2 - self.r_t) / step)) + 1 if len(buf) - 2 >= self.r_t else 0
        if k <= 0:
            self.r_buf = buf
            return
        t = self.r_t + step * np.arange(k)
        i = t.astype(np.int64)
        f = (t - i).astype(np.float32)
        s = buf[i] * (1 - f) + buf[i + 1] * f
        nt = self.r_t + step * k
        drop = int(nt)
        self.r_buf = buf[drop:]
        self.r_t = nt - drop
        # BPSK carrier phase: angle of the squared signal / 2, kept continuous (mod pi)
        p = s * s
        th = 0.5 * float(np.angle(p.sum()))
        if self.theta is not None:
            d = (th - self.theta + np.pi / 2) % np.pi - np.pi / 2
            th = self.theta + 0.7 * d
        self.theta = th
        r = (s * np.exp(-1j * th)).real.astype(np.float32)
        self.s_buf = np.concatenate([self.s_buf, r])

    def _slice(self):
        """Biphase matched filter, bit timing, differential decode -> self.bits."""
        buf = self.s_buf
        if len(buf) < SPB * 40:
            return
        tmpl = np.concatenate([np.ones(SPB // 2), -np.ones(SPB // 2)]).astype(np.float32)
        mf = np.convolve(buf, tmpl[::-1], "valid")     # mf[i] = window buf[i:i+16]
        nb = (len(mf) - SPB) // SPB
        e = [np.abs(mf[p:p + nb * SPB:SPB]).sum() for p in range(SPB)]
        p = int(np.argmax(e))
        v = mf[p:p + nb * SPB:SPB]
        raw = (v > 0).astype(np.int8)
        prev = np.concatenate([[self.last_bit], raw[:-1]])
        self.bits.extend((raw ^ prev).tolist())
        self.last_bit = int(raw[-1])
        cut = p + nb * SPB - SPB // 2                  # keep half a bit: next phase lands ~8
        self.s_buf = buf[cut:]
        # with the cut, the next block's p should be ~8; jitter across the wrap is harmless

    # ---- blocks and groups ----
    def _word(self, i):
        w = 0
        for b in self.bits[i:i + 26]:
            w = (w << 1) | b
        return w

    @staticmethod
    def _kind(w):
        return OFFSETS.get(int(_crc_table()[w >> 10]) ^ (w & 0x3FF))

    def _groups(self):
        out = None
        i = 0
        bits = self.bits
        while len(bits) - i >= 26:
            if not self.synced:
                k = self._kind(self._word(i))
                if k and len(bits) - i >= 52:
                    k2 = self._kind(self._word(i + 26))
                    if k2 == NEXT[k] or (k == "B" and k2 == "C'"):
                        self.synced, self.expect, self.bad, self.blocks = True, k, 0, {}
                        continue
                    i += 1
                    continue
                if k and len(bits) - i < 52:
                    break
                i += 1
                continue
            w = self._word(i)
            k = self._kind(w)
            slot = self.expect
            ok = k == slot or (slot == "C" and k == "C'")
            if ok:
                self.blocks[slot] = (w >> 10, k)
                self.bad = max(0, self.bad - 1)
            else:
                self.bad += 1
                if self.bad > 12:
                    self.synced = False
                    self.blocks = {}
                    i += 1
                    continue
            i += 26
            if slot == "D":
                r = self._group(self.blocks)
                if r:
                    out = r
                self.blocks = {}
            self.expect = NEXT[slot]
        self.bits = bits[i:]
        return out

    def _group(self, bl):
        if "A" in bl:
            pi = bl["A"][0]
        elif "C" in bl and bl["C"][1] == "C'":
            pi = bl["C"][0]
        else:
            pi = None
        if pi is not None and pi != self.pi:
            if self.pi is not None:
                self.reset_text()                      # another station
            self.pi = pi
        if "B" not in bl:
            return self._report()
        b = bl["B"][0]
        gt, ver = b >> 12, (b >> 11) & 1
        self.pty = (b >> 5) & 31
        c = bl.get("C", (None, None))[0]
        d = bl.get("D", (None, None))[0]
        self.ngroup += 1
        if gt == 0 and d is not None:
            seg = b & 3
            if seg == 0:
                self.ps_mask = 0
            self.ps[seg * 2], self.ps[seg * 2 + 1] = d >> 8, d & 0xFF
            self.ps_mask |= 1 << seg
            if self.ps_mask == 15:                   # all 4 segments of one PS, in order
                self.ps_mask = 0
                txt = "".join(_ch(x) for x in self.ps).strip()
                if txt and txt != self.ps_shown:
                    self.ps_shown = txt
                    self.ps_changes = [g for g in self.ps_changes if self.ngroup - g < 700]
                    self.ps_changes.append(self.ngroup)
                    if not self.ps_words or self.ps_words[-1] != txt:
                        self.ps_words = (self.ps_words + [txt])[-12:]
        elif gt == 2:
            ab = (b >> 4) & 1
            if self.rt_ab is not None and ab != self.rt_ab:
                self.rt = [None] * 64
                self.tags = {}
            self.rt_ab = ab
            a = b & 15
            if ver == 0 and c is not None and d is not None:
                self.rt[a * 4:a * 4 + 4] = [c >> 8, c & 0xFF, d >> 8, d & 0xFF]
            elif ver == 1 and d is not None:
                self.rt[a * 2:a * 2 + 2] = [d >> 8, d & 0xFF]
            self._rt_update(32 if ver else 64)
        elif gt == 3 and ver == 0 and d == RTPLUS_AID:
            self.rtplus_group = b & 0x1F
        elif self.rtplus_group is not None and ((gt << 1) | ver) == self.rtplus_group \
                and c is not None and d is not None:
            t1 = ((b & 7) << 3) | (c >> 13)
            s1, l1 = (c >> 7) & 0x3F, (c >> 1) & 0x3F
            t2 = ((c & 1) << 5) | (d >> 11)
            s2, l2 = (d >> 5) & 0x3F, d & 0x1F
            self.tags = {t: (s, ln) for t, s, ln in ((t1, s1, l1), (t2, s2, l2)) if t}
        return self._report()

    def _rt_update(self, size):
        rt = self.rt[:size]
        end = next((j for j, x in enumerate(rt) if x == 0x0D), size)
        if all(x is not None for x in rt[:end]) and end:
            self.rt_shown = "".join(_ch(x) for x in rt[:end]).strip()

    def _tag(self, kind):
        """RT+ content type 1 = item.title, 4 = item.artist."""
        if kind not in self.tags or not self.rt_shown:
            return None
        s, ln = self.tags[kind]
        raw = "".join(_ch(x) if x is not None else "" for x in self.rt[s:s + ln + 1])
        return raw.strip() or None

    def _report(self):
        # US stations often scroll words through the 8-char PS ("Your" "favorite" "hits"...):
        # >= 3 changes in the last ~60 s (700 groups) -> treat PS as a ticker, not a name
        scroll = len([g for g in self.ps_changes if self.ngroup - g < 700]) >= 3
        info = {"pi": self.pi, "call": pi_to_call(self.pi) if self.pi is not None else None,
                "ps": "" if scroll else self.ps_shown,
                "ps_scroll": " ".join(self.ps_words[-8:]) if scroll else "",
                "rt": self.rt_shown,
                "pty": PTY_RBDS[self.pty] if self.pty is not None else "",
                "title": self._tag(1), "artist": self._tag(4)}
        key = tuple(info.values())
        if key == self._last:
            return None
        self._last = key
        return info


# ---- encoder (tests) ----
def encode_groups(groups):
    """[(A, B, C, D, 'C' or "C'")] -> differential bit list."""
    bits = []
    for a, b, c, d, cn in groups:
        for v, name in ((a, "A"), (b, "B"), (c, cn), (d, "D")):
            w = block_word(v, name)
            bits += [(w >> (25 - j)) & 1 for j in range(26)]
    out, prev = [], 0
    for x in bits:
        prev ^= x
        out.append(prev)
    return out


def mpx_signal(bits, rate=MPX_RATE, level=0.05, phase=0.3):
    """Differential bits -> 57 kHz biphase BPSK at `rate` (shaped, plus a 19 kHz pilot)."""
    spb = rate / BIT_RATE
    n = int(len(bits) * spb)
    t = np.arange(n)
    k = np.minimum((t / spb).astype(int), len(bits) - 1)
    frac = t / spb - k
    sym = (2 * np.array(bits)[k] - 1) * np.where(frac < 0.5, 1.0, -1.0)
    sym = np.convolve(sym, np.hanning(int(spb / 4)) / (np.hanning(int(spb / 4)).sum()), "same")
    car = np.cos(2 * np.pi * SUB_HZ * t / rate + phase)
    pilot = 0.1 * np.cos(2 * np.pi * 19_000 * t / rate)
    return (level * sym * car + pilot).astype(np.float32)
