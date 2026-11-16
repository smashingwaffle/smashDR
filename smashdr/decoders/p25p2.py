"""
p25p2.py - P25 Phase 2 (TDMA) voice channel receiver: who is talking on which slot, and whether
the call is encrypted. Voice audio is not decoded yet (needs a clear Phase 2 recording to verify).

    rx = P25P2Live(rate, offset_hz, wacn=0xBEE00, sysid=0x69F, nac=0x690)
    _pcm, events = rx.process(iq)      # events: {"type": start/update/end, "proto": "P25P2",
                                       #   "slot": 0/1, "tgid", "src", "algid", "encrypted", ...}

Verified on Stefaan's 773.76875 MHz recording (BEE00-69F, 2026-11-15): 271/271 FACCH/SACCH CRCs
good, TG 4223 (slot 1) and TG 2512 (slot 0), both AES-256.

The channel (outbound, base station -> radios):
  * H-DQPSK, 6000 symbols/s: phase steps +45/+135/-135/-45 deg = dibits 00/01/11/10.
  * Every 180 dibits (30 ms) a timeslot: 20-dibit ISCH, then the 160-dibit burst.
    12 slots = 360 ms superframe. The 40-bit S-ISCH 0x575D57F7FF sits in slots 2,3,6,7,10,11.
    Slots alternate between the two voice channels (slot 0/1), except 10 -> 1 and 11 -> 0.
  * DUID: 4 dibits spread over the burst (positions 10, 47, 132, 169 counted from 10 dibits before
    the burst) -> 4V / 2V voice, FACCH / SACCH (scrambled or not), LCCH.
  * Scrambling: the burst is XORed with a 4320-bit sequence per superframe from a 44-bit Galois
    LFSR (taps 40, 35, 29, 24, 10, 0), seeded from WACN(20) | SysID(12) | NAC(12) after a fixed
    linear pre-mix. The system values come from the control channel.
  * FACCH (156 bits) / SACCH (180 bits) carry a MAC PDU + CRC-12; Reed-Solomon parity is not used
    here (the CRC rejects damaged ones).
"""

import numpy as np

from smashdr.core.dsp import Channelizer

SYM_RATE = 6000
FS = 48_000
SPS = FS / SYM_RATE
S_ISCH = 0x575D57F7FF
_S_BITS = np.array([(S_ISCH >> (39 - i)) & 1 for i in range(40)], np.uint8)
S_SLOTS = (2, 3, 6, 7, 10, 11)
WHICH = (0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 0)        # timeslot -> voice channel (TDMA slot 0/1)
K2DIBIT = np.array([0b00, 0b01, 0b11, 0b10], np.uint8)
ALGS = {0x80: "clear", 0x81: "DES-OFB", 0x83: "3DES", 0x84: "AES-256", 0x85: "AES-128", 0xAA: "ADP/RC4"}

# DUID: 4 bits + 4 parity bits (extended Hamming (8,4), distance 4) spread as 4 dibits.
#   0 4V, 6 2V, 3 SACCH scrambled, 9 FACCH scrambled, 12 SACCH clear, 15 FACCH clear, 13 LCCH
_DUID_CODES = {0: 0x00, 1: 0x17, 2: 0x2E, 3: 0x39, 4: 0x4B, 5: 0x5C, 6: 0x65, 7: 0x72,
               8: 0x8D, 9: 0x9A, 10: 0xA3, 11: 0xB4, 12: 0xC6, 13: 0xD1, 14: 0xE8, 15: 0xFF}


def _duid_table():
    """8-bit received codeword -> DUID (one bit error corrected), -1 if undecidable."""
    tab = []
    for v in range(256):
        d, t = min((bin(v ^ c).count("1"), t) for t, c in _DUID_CODES.items())
        tab.append(t if d <= 1 else -1)
    return tab


DUID = _duid_table()


# ---- scrambler --------------------------------------------------------------------------------
_MASK_CACHE = {}


def xor_mask(wacn, sysid, nac):
    """4320-bit superframe scrambling sequence as 2160 dibits."""
    key = (wacn, sysid, nac)
    if key in _MASK_CACHE:
        return _MASK_CACHE[key]
    seed = ((wacn & 0xFFFFF) << 24) | ((sysid & 0xFFF) << 12) | (nac & 0xFFF)
    init = [0] * 44
    for i in range(44):
        if (seed >> (43 - i)) & 1:
            for d in (0, 4, 9, 15, 20, 34):
                if i + d < 44:
                    init[i + d] ^= 1
    reg = 0
    for b in init:
        reg = (reg << 1) | b
    taps = (1 << 40) | (1 << 35) | (1 << 29) | (1 << 24) | (1 << 10) | 1
    full = (1 << 44) - 1
    out = np.empty(4320, np.uint8)
    for i in range(4320):
        o = (reg >> 43) & 1
        out[i] = o
        reg = (reg << 1) & full
        if o:
            reg ^= taps
    m = (out[0::2] << 1) | out[1::2]
    _MASK_CACHE[key] = m
    return m


# ---- MAC PDUs ---------------------------------------------------------------------------------
_CRC12_POLY = (1, 1, 0, 0, 0, 1, 0, 0, 1, 0, 1, 1, 1)


def crc12_ok(bits):
    n = len(bits) - 12
    buf = list(int(b) for b in bits[:n]) + [0] * 12
    for i in range(n):
        if buf[i]:
            for j in range(13):
                buf[i + j] ^= _CRC12_POLY[j]
    crc = 0
    for i in range(12):
        crc = (crc << 1) | buf[n + i]
    rx = 0
    for b in bits[n:]:
        rx = (rx << 1) | int(b)
    return (crc ^ 0xFFF) == rx


def acch_pdu(burst, fast):
    """170-dibit burst (10 dibits before the burst + 160) -> MAC PDU bytes, or None (CRC)."""
    segs = ((11, 36), (48, 31), (100, 32), (133, 36)) if fast else ((11, 36), (48, 84), (133, 36))
    d = np.concatenate([burst[a:a + n] for a, n in segs])
    bits = np.stack([(d >> 1) & 1, d & 1], 1).ravel()[:156 if fast else 180]
    if not crc12_ok(bits):
        return None
    n = 144 if fast else 168
    return np.packbits(bits[:n]).tobytes()


def parse_mac(pdu):
    """MAC PDU -> dict(op=..., tgid, src, algid, keyid, encrypted) (what we need for calls)."""
    op = pdu[0] >> 5
    m = {"op": {0: "signal", 1: "ptt", 2: "end_ptt", 3: "idle", 4: "active", 6: "hangtime"}.get(op, f"op{op}")}
    if op in (1, 2) and len(pdu) >= 18:
        m["src"] = int.from_bytes(pdu[13:16], "big")
        m["tgid"] = int.from_bytes(pdu[16:18], "big")
        if op == 1:
            m["algid"] = pdu[10]
            m["keyid"] = int.from_bytes(pdu[11:13], "big")
            m["encrypted"] = pdu[10] not in (0x80, 0x00)
    elif op in (4, 6) and len(pdu) >= 8 and pdu[1] == 0x01:
        # Group Voice Channel User (abbreviated): service options, group, source
        m["svc"] = pdu[2]
        m["encrypted"] = bool(pdu[2] & 0x40)
        m["tgid"] = int.from_bytes(pdu[3:5], "big")
        src = int.from_bytes(pdu[5:8], "big")
        if src:
            m["src"] = src
    return m


# ---- receiver ---------------------------------------------------------------------------------
class P25P2Live:
    """Streaming Phase 2 voice-channel receiver (metadata only)."""

    def __init__(self, rate, offset_hz, wacn=None, sysid=None, nac=None):
        self.ch = Channelizer(rate, FS, 7_000, offset_hz)
        n = np.arange(-24, 25)
        h = np.sinc(2 * 4_500 / FS * n) * np.hamming(len(n))
        self.h = (h / h.sum()).astype(np.complex64)
        self.tail = np.zeros(len(self.h) - 1, np.complex64)
        self.buf = np.zeros(0, np.complex64)
        self.t_next = 30.0                         # next symbol instant (samples into buf)
        self.prev = None
        self.dibits = np.zeros(0, np.uint8)
        self.frame_at = None                       # dibit index of the next timeslot start
        self.slot = None                           # its timeslot number 0..11 (None: unknown)
        self.align_votes = {2: 0, 6: 0, 10: 0}
        self.sync_miss = 0
        self.mask = xor_mask(wacn, sysid, nac) if wacn is not None else None
        self.t_now = 0.0
        self.calls = [None, None]
        self.stats = {"slots": 0, "pdus": 0, "crc_fail": 0}

    # -- demodulator --
    def _symbols(self, y):
        x = np.concatenate([self.tail, y])
        self.tail = x[-(len(self.h) - 1):]
        z = np.convolve(x, self.h, "valid").astype(np.complex64)
        self.buf = np.concatenate([self.buf, z])
        n_avail = int((len(self.buf) - 2 - self.t_next) / SPS)
        if n_avail < 600:
            return np.zeros(0, np.uint8)
        best = None
        for dlt in np.linspace(-SPS / 2, SPS / 2, 17)[:-1]:
            t0 = self.t_next + dlt
            if t0 < 0:
                continue
            t = t0 + np.arange(n_avail - 1) * SPS
            i = t.astype(int)
            f = (t - i).astype(np.float32)
            s = self.buf[i] * (1 - f) + self.buf[i + 1] * f
            d = s[1:] * np.conj(s[:-1])
            q = abs(np.mean((d / (np.abs(d) + 1e-9)) ** 4))
            if best is None or q > best[0]:
                best = (q, t, s)
        q, t, s = best
        if self.prev is not None:
            s = np.concatenate([[self.prev], s])
        self.prev = s[-1]
        d = s[1:] * np.conj(s[:-1])
        dn = d / (np.abs(d) + 1e-9)
        off = np.angle(np.mean((dn * np.exp(-1j * np.pi / 4)) ** 4)) / 4
        a = np.angle(d * np.exp(-1j * off))
        k = np.round((a - np.pi / 4) / (np.pi / 2)).astype(int) % 4
        t_last = t[-1]
        cut = max(0, int(t_last) - 8)
        self.buf = self.buf[cut:]
        self.t_next = t_last + SPS - cut
        return K2DIBIT[k]

    # -- framing --
    def _find_sync(self):
        d = self.dibits
        if len(d) < 200:
            return None
        bits = np.stack([(d >> 1) & 1, d & 1], 1).ravel()
        w = np.lib.stride_tricks.sliding_window_view(bits, 40)[0::2]     # dibit-aligned only
        e = (w != _S_BITS).sum(1)
        hits = np.flatnonzero(e <= 4)
        return int(hits[0]) if len(hits) else None

    def process(self, iq):
        events = []
        y = self.ch.process(iq)
        if not len(y):
            return np.zeros(0, np.int16), events
        self.t_now += len(y) / FS
        new = self._symbols(y)
        if len(new):
            self.dibits = np.concatenate([self.dibits, new])
        if self.frame_at is None:
            at = self._find_sync()
            if at is None:
                self.dibits = self.dibits[-400:]
                return np.zeros(0, np.int16), events
            self.frame_at, self.slot, self.sync_miss = at, None, 0
            self.align_votes = {2: 0, 6: 0, 10: 0}
        while self.frame_at is not None and self.frame_at + 180 <= len(self.dibits):
            fr = self.dibits[self.frame_at:self.frame_at + 180]
            self.frame_at += 180
            self._timeslot(fr, events)            # may drop the lock (frame_at = None)
        if self.frame_at is not None and self.frame_at > 2000:
            self.dibits = self.dibits[self.frame_at:]
            self.frame_at = 0
        self._timeouts(events)
        return np.zeros(0, np.int16), events

    def _timeslot(self, fr, events):
        self.stats["slots"] += 1
        isch = np.stack([(fr[:20] >> 1) & 1, fr[:20] & 1], 1).ravel()
        is_sync = int((isch != _S_BITS).sum()) <= 6
        # keep timeslot numbering: the first S-ISCH seen is slot 2, 6 or 10 (decided by CRC votes)
        if self.slot is None:
            if not is_sync:
                return
            self.slot = 2                         # provisional, fixed below by alignment votes
        else:
            self.slot = (self.slot + 1) % 12
        expect = self.slot in S_SLOTS
        if expect and not is_sync:
            self.sync_miss += 1
            if self.sync_miss > 6:
                self.frame_at, self.slot = None, None
                return
        elif expect:
            self.sync_miss = 0
        burst = fr[10:180]
        t = DUID[(int(burst[10]) << 6) | (int(burst[47]) << 4) | (int(burst[132]) << 2) | int(burst[169])]
        if t not in (3, 9, 12, 15):
            return
        fast = t in (9, 15)
        if t in (3, 9):
            if self.mask is None:
                return
            slot = self._aligned_slot()
            if slot is None:
                # try the three superframe alignments; vote for the one whose CRC passes
                for base in (2, 6, 10):
                    s = (self.slot - 2 + base) % 12
                    if acch_pdu(burst ^ self.mask[s * 180:s * 180 + 170], fast) is not None:
                        self.align_votes[base] += 1
                slot = self._aligned_slot()
                if slot is None:
                    return
            pdu = acch_pdu(burst ^ self.mask[slot * 180:slot * 180 + 170], fast)
        else:
            slot = self._aligned_slot()
            pdu = acch_pdu(burst, fast)
            if slot is None:
                slot = self.slot
        if pdu is None:
            self.stats["crc_fail"] += 1
            return
        self.stats["pdus"] += 1
        self._mac(WHICH[slot], parse_mac(pdu), events)

    def _aligned_slot(self):
        base, votes = max(self.align_votes.items(), key=lambda kv: kv[1])
        if votes < 2:
            return None
        return (self.slot - 2 + base) % 12

    # -- calls --
    def _mac(self, ch, m, events):
        c = self.calls[ch]
        op = m["op"]
        if op in ("end_ptt", "idle"):
            if c is not None:
                events.append(dict(c, type="end"))
                self.calls[ch] = None
            return
        if op not in ("ptt", "active", "hangtime") or m.get("tgid") is None:
            return
        if op == "hangtime":
            if c is not None:
                events.append(dict(c, type="end"))
                self.calls[ch] = None
            return
        if c is None or c["tgid"] != m["tgid"]:
            c = self.calls[ch] = {"proto": "P25P2", "slot": ch, "tgid": m["tgid"], "src": None,
                                  "algid": None, "alg": None, "encrypted": None, "t0": self.t_now}
            new = True
        else:
            new = False
        if m.get("src"):
            c["src"] = m["src"]
        if m.get("algid") is not None:
            c["algid"] = m["algid"]
            c["alg"] = ALGS.get(m["algid"], f"alg {m['algid']:02X}")
        if m.get("encrypted") is not None:
            c["encrypted"] = m["encrypted"] or bool(c.get("encrypted"))
        c["t"] = self.t_now
        events.append(dict(c, type="start" if new else "update"))

    def _timeouts(self, events):
        for ch, c in enumerate(self.calls):
            if c is not None and self.t_now - c["t"] > 2.0:
                events.append(dict(c, type="end"))
                self.calls[ch] = None


def decode_recording(path, freq_hz, wacn, sysid, nac, block=262144):
    """Offline helper: run P25P2Live over a .cu8 recording; returns (events, stats)."""
    import json
    meta = json.load(open(str(path)[:-4] + ".json"))
    rx = P25P2Live(meta["sample_rate"], freq_hz - meta["center_hz"], wacn, sysid, nac)
    raw = np.memmap(path, np.uint8, mode="r")
    evs = []
    for i in range(0, len(raw) - 2 * block, 2 * block):
        u = np.asarray(raw[i:i + 2 * block]).astype(np.float32) - 127.5
        _pcm, e = rx.process(((u[0::2] + 1j * u[1::2]) / 128).astype(np.complex64))
        for ev in e:
            ev["at"] = i / 2 / meta["sample_rate"]
        evs += e
    return evs, rx.stats
