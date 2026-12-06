"""python -m tests.test_rds - RDS round trip: groups -> 57 kHz MPX (+noise, FM IQ) -> RdsRx."""

import numpy as np

from smashdr.decoders import rds


def call_to_pi(call):
    a, b, c = (ord(x) - 65 for x in call[1:])
    return (4096 if call[0] == "K" else 21672) + a * 676 + b * 26 + c


def make_groups(pi, ps, rt, pty=7, title=None, artist=None, ab=0):
    g = []
    ps = ps.ljust(8)
    for seg in range(4):
        b = (0 << 12) | (pty << 5) | seg
        g.append((pi, b, 0xE0CD, (ord(ps[2 * seg]) << 8) | ord(ps[2 * seg + 1]), "C"))
    txt = (rt + "\r").ljust(64)[:64]
    nseg = (len(rt) + 1 + 3) // 4
    for a in range(nseg):
        b = (2 << 12) | (pty << 5) | (ab << 4) | a
        ch = [ord(x) for x in txt[a * 4:a * 4 + 4]]
        g.append((pi, b, (ch[0] << 8) | ch[1], (ch[2] << 8) | ch[3], "C"))
    if title:
        g.append((pi, (3 << 12) | (pty << 5) | (11 << 1), 0, rds.RTPLUS_AID, "C"))   # RT+ in 11A
        s1, l1 = rt.index(title), len(title) - 1
        s2, l2 = rt.index(artist), len(artist) - 1
        b = (11 << 12) | (pty << 5) | (0 << 3) | (1 >> 3)
        c = ((1 & 7) << 13) | (s1 << 7) | (l1 << 1) | (4 >> 5)
        d = ((4 & 31) << 11) | (s2 << 5) | l2
        g.append((pi, b, c, d, "C"))
    return g


def test_mpx():
    pi = call_to_pi("KCBS")
    assert rds.pi_to_call(pi) == "KCBS"
    rt = "Africa by Toto"
    groups = make_groups(pi, "JACK FM", rt, title="Africa", artist="Toto") * 6
    bits = rds.encode_groups(groups)
    mpx = rds.mpx_signal(bits)
    rng = np.random.default_rng(3)
    mpx = mpx + 0.3 * np.sin(2 * np.pi * 1000 * np.arange(len(mpx)) / 240000) \
        + rng.normal(size=len(mpx)).astype(np.float32) * 0.02
    rx = rds.RdsRx()
    last = None
    for i in range(0, len(mpx), 26400):
        r = rx.process(mpx[i:i + 26400])
        if r:
            last = r
    print(last)
    assert last["call"] == "KCBS" and last["ps"] == "JACK FM" and last["rt"] == rt, last
    assert last["pty"] == "Adult Hits" and last["title"] == "Africa" and last["artist"] == "Toto", last


def test_iq():
    """Full chain: FM-modulated MPX in IQ at 2.4 MS/s -> Demod (WFM) -> mpx -> RdsRx."""
    from smashdr.core.dsp import Demod
    pi = call_to_pi("KROQ")
    bits = rds.encode_groups(make_groups(pi, "KROQ", "Now playing: song") * 5)
    mpx = rds.mpx_signal(bits, rate=2_400_000)
    mpx = mpx + 0.3 * np.sin(2 * np.pi * 800 * np.arange(len(mpx)) / 2_400_000)
    ph = 2 * np.pi * 75_000 / 2_400_000 * np.cumsum(mpx / 0.45)
    off = 300_000
    iq = np.exp(1j * (ph + 2 * np.pi * off * np.arange(len(mpx)) / 2_400_000)).astype(np.complex64)
    rng = np.random.default_rng(1)
    iq += (rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq))).astype(np.complex64) * 0.05
    d = Demod()
    d.configure(2_400_000, off, "WFM")
    rx = rds.RdsRx()
    last = None
    for i in range(0, len(iq), 262144):
        d.process(iq[i:i + 262144])
        r = rx.process(d.mpx)
        if r:
            last = r
    print(last)
    assert last["call"] == "KROQ" and last["ps"] == "KROQ" and last["rt"] == "Now playing: song", last


if __name__ == "__main__":
    test_mpx()
    test_iq()
    print("all RDS tests passed")
