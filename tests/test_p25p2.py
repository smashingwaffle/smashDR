"""python -m tests.test_p25p2 - P25 Phase 2: DUID code, CRC-12, and Stefaan's 773.76875 recording
(BEE00-69F, NAC 690) if it is present: MAC PDUs decode, TG 2512 / 4223 found, both AES-256."""

import os

import numpy as np

from smashdr.decoders import p25p2 as P


def test_duid():
    for t, c in P._DUID_CODES.items():
        assert P.DUID[c] == t
        for b in range(8):
            assert P.DUID[c ^ (1 << b)] == t
    print("duid ok")


def test_mask():
    m = P.xor_mask(0xBEE00, 0x69F, 0x690)
    assert len(m) == 2160 and m.max() <= 3 and 0.4 < (m & 1).mean() < 0.6
    print("mask ok")


def test_recording():
    f = "recordings/20261115_191523_773_76875MHz_2400000sps.cu8"
    if not os.path.exists(f):
        print("recording not here, skipped")
        return
    evs, st = P.decode_recording(f, 773.76875e6, 0xBEE00, 0x69F, 0x690)
    calls = {(e["slot"], e["tgid"]) for e in evs}
    assert st["pdus"] > 250 and st["crc_fail"] < 10, st
    assert (0, 2512) in calls and (1, 4223) in calls, calls
    assert all(e["encrypted"] for e in evs), "these calls are AES-256"
    print("recording ok:", st, sorted(calls))


if __name__ == "__main__":
    test_duid()
    test_mask()
    test_recording()
    print("all P25 Phase 2 tests passed")
