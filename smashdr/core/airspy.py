"""
airspy.py - Airspy R2 / Mini through libairspy (ctypes), shaped like pyrtlsdr's RtlSdr so the
receiver can use either.

    dev = Airspy()                       # first Airspy found (Airspy(serial=0x...) for a given one)
    dev.sample_rate = 2.4e6              # exposed rate: the R2 runs at 2.5 MS/s, resampled 24/25
    dev.center_freq = 145.0e6
    dev.gain = 12                        # linearity gain step 0..21, or "auto" (LNA + mixer AGC)
    dev.read_iq_async(callback)          # callback(complex64 ndarray), ~110 ms per block
    dev.cancel_read_async(); dev.close()

Why resample: everything downstream (channelizers to 48 kHz, 9.6/96/480 kHz stages) wants a
rate that is a multiple of 48 kHz; 2.5 MS/s is not, 2.4 MS/s is. 10 MS/s -> 9.6 MS/s the same way.
The resampler is FFT based (overlap-save, smooth band edge), so it costs little and keeps the
Airspy's 12-bit dynamic range (samples stay float, never squeezed into 8 bits).

DLL: airspy.dll / libairspy.dll (+ libusb-1.0.dll) next to main.py or in lib/. The smashDR
GitHub release "libairspy for Windows" has them (built by .github/workflows/build-libairspy.yml).
"""

import ctypes
import os
import collections
import threading
import time

import numpy as np

from smashdr.paths import LIB_DIRS

LIB_NAMES = ("airspy.dll", "libairspy.dll", "libairspy-0.dll", "libairspy.so.0", "libairspy.so",
             "libairspy.dylib")
SAMPLE_FLOAT32_IQ = 0
GAIN_STEPS = list(range(22))            # linearity gain 0..21

_lib = None


class AirspyError(OSError):
    pass


def load_lib():
    global _lib
    if _lib is not None:
        return _lib
    errs = []
    for d in LIB_DIRS:
        if os.name == "nt" and d.exists():
            try:
                os.add_dll_directory(str(d))
            except (OSError, AttributeError):
                pass
    for d in list(LIB_DIRS) + [None]:
        for n in LIB_NAMES:
            p = str(d / n) if d is not None else n
            if d is not None and not (d / n).exists():
                continue
            try:
                lib = ctypes.CDLL(p)
                break
            except OSError as e:
                errs.append(f"{p}: {e}")
        else:
            continue
        break
    else:
        raise AirspyError("libairspy not found: put airspy.dll (+ libusb-1.0.dll) next to main.py "
                          "or in lib/ (GitHub release 'libairspy for Windows')"
                          + (f" [{'; '.join(errs[-2:])}]" if errs else ""))
    _bind(lib)
    if lib.airspy_init() != 0:
        raise AirspyError("airspy_init failed")
    _lib = lib
    return lib


class _Transfer(ctypes.Structure):
    _fields_ = [("device", ctypes.c_void_p), ("ctx", ctypes.c_void_p), ("samples", ctypes.c_void_p),
                ("sample_count", ctypes.c_int), ("dropped_samples", ctypes.c_uint64),
                ("sample_type", ctypes.c_int)]


_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_Transfer))


def _bind(lib):
    P = ctypes.c_void_p
    u8, u32 = ctypes.c_uint8, ctypes.c_uint32
    sig = {
        "airspy_init": ([], ctypes.c_int),
        "airspy_list_devices": ([ctypes.POINTER(ctypes.c_uint64), ctypes.c_int], ctypes.c_int),
        "airspy_open_sn": ([ctypes.POINTER(P), ctypes.c_uint64], ctypes.c_int),
        "airspy_open": ([ctypes.POINTER(P)], ctypes.c_int),
        "airspy_close": ([P], ctypes.c_int),
        "airspy_get_samplerates": ([P, ctypes.POINTER(u32), u32], ctypes.c_int),
        "airspy_set_samplerate": ([P, u32], ctypes.c_int),
        "airspy_set_sample_type": ([P, ctypes.c_int], ctypes.c_int),
        "airspy_set_freq": ([P, u32], ctypes.c_int),
        "airspy_set_linearity_gain": ([P, u8], ctypes.c_int),
        "airspy_set_sensitivity_gain": ([P, u8], ctypes.c_int),
        "airspy_set_lna_gain": ([P, u8], ctypes.c_int),
        "airspy_set_mixer_gain": ([P, u8], ctypes.c_int),
        "airspy_set_packing": ([P, u8], ctypes.c_int),
        "airspy_set_lna_agc": ([P, u8], ctypes.c_int),
        "airspy_set_mixer_agc": ([P, u8], ctypes.c_int),
        "airspy_set_vga_gain": ([P, u8], ctypes.c_int),
        "airspy_set_rf_bias": ([P, u8], ctypes.c_int),
        "airspy_start_rx": ([P, _CB, P], ctypes.c_int),
        "airspy_stop_rx": ([P], ctypes.c_int),
        "airspy_is_streaming": ([P], ctypes.c_int),
    }
    for name, (args, res) in sig.items():
        f = getattr(lib, name)
        f.argtypes, f.restype = args, res


def list_serials():
    """Serial numbers of attached Airspys ([] if none or no libairspy)."""
    try:
        lib = load_lib()
    except OSError:
        return []
    buf = (ctypes.c_uint64 * 8)()
    n = lib.airspy_list_devices(buf, 8)
    return [int(buf[i]) for i in range(max(0, n))]


class _Resampler:
    """Exact-ratio (up/down) resampling by FFT overlap-save; a smooth taper at the new band edge."""

    def __init__(self, up, down, seg=10_000, guard=400):
        self.up, self.down = up, down
        self.nin = down * seg                  # FFT length in
        self.nout = up * seg
        self.gin = down * guard                # samples kept from the previous block on each side
        self.gout = up * guard
        self.buf = np.zeros(2 * self.gin, np.complex64)   # starts with silence
        k = self.nout // 2
        taper = np.ones(self.nout, np.float32)
        edge = max(8, int(k * 0.04))
        ramp = 0.5 * (1 + np.cos(np.linspace(0, np.pi, edge)))
        taper[k - edge:k] = ramp
        taper[k:k + edge] = ramp[::-1]
        self.win = taper * (self.nout / self.nin)
        self.k = k

    def process(self, x):
        self.buf = np.concatenate([self.buf, x.astype(np.complex64, copy=False)])
        out = []
        step = self.nin - 2 * self.gin
        while len(self.buf) >= self.nin:
            X = np.fft.fft(self.buf[:self.nin])
            Y = np.zeros(self.nout, np.complex64)
            k = self.k
            Y[:k] = X[:k]
            Y[-k:] = X[-k:]
            y = np.fft.ifft(Y * self.win)
            out.append(y[self.gout:self.nout - self.gout].astype(np.complex64))
            self.buf = self.buf[step:]
        return np.concatenate(out) if out else np.zeros(0, np.complex64)


class Airspy:
    """pyrtlsdr-like wrapper. Exposed rates: 2.4 MS/s (from 2.5) and 9.6 MS/s (from 10)."""

    kind = "airspy"
    SPYVERTER_LO = 120e6                # SpyVerter: HF up-converted by 120 MHz (not inverted)
    gain_unit = "step"
    valid_gains_db = GAIN_STEPS

    def __init__(self, serial=None):
        self.lib = load_lib()
        self.dev = ctypes.c_void_p()
        r = (self.lib.airspy_open_sn(ctypes.byref(self.dev), ctypes.c_uint64(serial)) if serial
             else self.lib.airspy_open(ctypes.byref(self.dev)))
        if r != 0:
            raise AirspyError(f"airspy_open failed ({r}): is it plugged in, or open in another app (SDR#)?")
        self.serial = serial
        self._rate = 2.4e6
        self._native = 2_500_000
        self._freq = 100e6
        self._gain = "auto"
        # SDR#-style settings (configure()): gain mode linear / sensitive / free
        self.gain_mode = "linear"
        self.free = {"lna": 10, "mixer": 10, "vga": 8, "lna_agc": False, "mixer_agc": False}
        self.spyverter = False
        self.spyverter_ppm = 0.0
        self._cb_ref = None
        self._user_cb = None
        self._rs = None
        self._lock = threading.Lock()
        self._acc, self._acc_n = [], 0
        self.dropped = 0
        self._raw = collections.deque()
        self._n_in = 0
        self.block = 262_144
        self.lib.airspy_set_sample_type(self.dev, SAMPLE_FLOAT32_IQ)
        self.sample_rate = 2.4e6
        self.gain = "auto"

    # --- pyrtlsdr-style properties ---
    @property
    def sample_rate(self):
        return self._rate

    @property
    def flat_frac(self):
        """Half-width of the flat part of the span, as a fraction of the rate. At 2.5 MS/s the
        R820T IF filter rolls off ~0.75 MHz from the centre (the slopes on the spectrum)."""
        return 0.30 if self._rate < 5e6 else 0.42

    @sample_rate.setter
    def sample_rate(self, rate):
        rate = 9.6e6 if float(rate) > 5e6 else 2.4e6
        native = 10_000_000 if rate > 5e6 else 2_500_000
        streaming = self._cb_ref is not None and self.lib.airspy_is_streaming(self.dev)
        if streaming:                          # the rate can only change while stopped
            self.lib.airspy_stop_rx(self.dev)
        if self.lib.airspy_set_samplerate(self.dev, native) != 0:
            raise AirspyError(f"Airspy can't run at {native / 1e6} MS/s")
        self._rate, self._native = rate, native
        with self._lock:
            self._rs = _Resampler(24, 25)
            self.block = int(rate * 0.11) // 4096 * 4096
            self._acc, self._acc_n = [], 0
        if streaming:
            self.lib.airspy_start_rx(self.dev, self._cb_ref, None)

    @property
    def center_freq(self):
        return self._freq

    @center_freq.setter
    def center_freq(self, hz):
        hz = float(hz)
        hw = hz + self.SPYVERTER_LO * (1 + self.spyverter_ppm * 1e-6) if self.spyverter else hz
        if self.lib.airspy_set_freq(self.dev, int(round(hw))) != 0:
            raise AirspyError(f"Airspy can't tune {hw / 1e6:.3f} MHz (24-1800 MHz)")
        self._freq = hz

    @property
    def freq_range_hz(self):
        """R2 / Mini: 24-1800 MHz; with a SpyVerter in front: 10 kHz-60 MHz (HF)."""
        return (10e3, 60e6) if self.spyverter else (24e6, 1800e6)

    def configure(self, gain_mode=None, free=None, spyverter=None, spyverter_ppm=None,
                  packing=None):
        """The SDR# Airspy panel: gain mode (linear / sensitive / free with LNA, mixer, VGA and
        their AGCs), SpyVerter (+ its ppm), USB packing. Re-applies gain and frequency."""
        if gain_mode in ("linear", "sensitive", "free"):
            self.gain_mode = gain_mode
        if free:
            self.free.update(free)
        if spyverter is not None:
            self.spyverter = bool(spyverter)
        if spyverter_ppm is not None:
            self.spyverter_ppm = float(spyverter_ppm)
        if packing is not None and bool(packing) != getattr(self, "_packing", False):
            self._packing = bool(packing)
            streaming = self._cb_ref is not None and self.lib.airspy_is_streaming(self.dev)
            if streaming:                      # packing can only change while stopped
                self.lib.airspy_stop_rx(self.dev)
            self.lib.airspy_set_packing(self.dev, 1 if packing else 0)
            if streaming:
                self.lib.airspy_start_rx(self.dev, self._cb_ref, None)
        self.gain = self._gain
        try:
            self.center_freq = self._freq
        except AirspyError:
            pass                               # out of range after a SpyVerter switch: next tune fixes it

    @property
    def gain(self):
        return self._gain

    @gain.setter
    def gain(self, g):
        if self.gain_mode == "free":
            f = self.free
            self.lib.airspy_set_lna_agc(self.dev, 1 if f["lna_agc"] else 0)
            self.lib.airspy_set_mixer_agc(self.dev, 1 if f["mixer_agc"] else 0)
            if not f["lna_agc"]:
                self.lib.airspy_set_lna_gain(self.dev, int(max(0, min(14, f["lna"]))))
            if not f["mixer_agc"]:
                self.lib.airspy_set_mixer_gain(self.dev, int(max(0, min(15, f["mixer"]))))
            self.lib.airspy_set_vga_gain(self.dev, int(max(0, min(15, f["vga"]))))
            self._gain = g if g is not None else self._gain
            return
        if g == "auto" or g is None:
            self.lib.airspy_set_lna_agc(self.dev, 1)
            self.lib.airspy_set_mixer_agc(self.dev, 1)
            self.lib.airspy_set_vga_gain(self.dev, 10)
            self._gain = "auto"
        else:
            v = int(max(0, min(21, round(float(g)))))
            self.lib.airspy_set_lna_agc(self.dev, 0)
            self.lib.airspy_set_mixer_agc(self.dev, 0)
            if self.gain_mode == "sensitive":
                self.lib.airspy_set_sensitivity_gain(self.dev, v)
            else:
                self.lib.airspy_set_linearity_gain(self.dev, v)
            self._gain = float(v)

    @property
    def freq_correction(self):
        return 0

    @freq_correction.setter
    def freq_correction(self, _ppm):
        pass                                  # TCXO, ~0.5 ppm: nothing to correct

    def set_bias_tee(self, on):
        self.lib.airspy_set_rf_bias(self.dev, 1 if on else 0)

    # --- streaming ---
    def _on_transfer(self, tp):
        """libairspy's thread: copy and return at once (slow callbacks make it drop USB data).
        Resampling runs in read_iq_async's thread."""
        t = tp.contents
        n = t.sample_count
        if t.dropped_samples:
            self.dropped += int(t.dropped_samples)
        if n <= 0 or not t.samples:
            return 0
        x = np.ctypeslib.as_array(ctypes.cast(t.samples, ctypes.POINTER(ctypes.c_float)), (2 * n,))
        self._raw.append(x.view(np.complex64).copy())
        self._raw_ev.set()
        return 0

    def _drain(self):
        while self._raw:
            iq = self._raw.popleft()
            self._n_in += len(iq)
            with self._lock:
                y = self._rs.process(iq)
                if len(y):
                    self._acc.append(y)
                    self._acc_n += len(y)
                if self._acc_n >= self.block:
                    blk = np.concatenate(self._acc)
                    self._acc, self._acc_n = [], 0
                else:
                    blk = None
            if blk is not None and self._user_cb is not None:
                self._user_cb(blk)

    def read_iq_async(self, callback):
        """Start streaming; returns when cancelled (same shape as pyrtlsdr's read_bytes_async)."""
        self._user_cb = callback
        self._raw = collections.deque()
        self._raw_ev = threading.Event()
        self._cb_ref = _CB(self._on_transfer)
        r = self.lib.airspy_start_rx(self.dev, self._cb_ref, None)
        if r != 0:
            raise AirspyError(f"airspy_start_rx failed ({r})")
        self._stop = threading.Event()
        t0, self._n_in, last_drop, last_chk = time.time(), 0, 0, time.time()
        while not self._stop.is_set():
            self._raw_ev.wait(0.2)
            self._raw_ev.clear()
            self._drain()
            now = time.time()
            if now - last_chk > 1.0:
                last_chk = now
                if not self.lib.airspy_is_streaming(self.dev):
                    raise AirspyError("Airspy stopped streaming (unplugged?)")
            if now - t0 >= 10:                 # health line every 10 s
                rate = self._n_in / (now - t0)
                note = "" if self.dropped == last_drop else f", DROPPED {self.dropped - last_drop:,}"
                print(f"[airspy] {rate / 1e6:.3f} MS/s from the radio (expect "
                      f"{self._native / 1e6:.3f}){note}")
                t0, self._n_in, last_drop = now, 0, self.dropped

    def cancel_read_async(self):
        try:
            self.lib.airspy_stop_rx(self.dev)
        finally:
            ev = getattr(self, "_stop", None)
            if ev is not None:
                ev.set()

    def close(self):
        try:
            self.cancel_read_async()
        except Exception:
            pass
        if self.dev:
            self.lib.airspy_close(self.dev)
            self.dev = ctypes.c_void_p()
