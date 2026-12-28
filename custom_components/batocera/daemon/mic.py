#!/usr/bin/env python3
"""mic.py: a DualSense's microphone as one loudness line a second. Nothing else of the audio leaves this process.

    mic.py /dev/hidrawN   turns the pad's microphone on (output report 0x32), decodes the Opus frames inside input
                          report 0x31 with libopus and prints, once a second,
                          "<level dBFS> <peak dBFS> <frames> <lost> <muted> <failed>": level: the median RMS of
                          its 10 ms frames; the audio reports decoded, missed, and heard that would not decode;
                          muted: 0, 1 or ? when not yet heard.
                          Ends with status 0 on SIGTERM, SIGINT or when stdout is gone, with status 1 and one line
                          on stderr when the pad is; the microphone is turned off again in every case. Under a
                          driver not proven to ignore the microphone's reports (driver()) it sends nothing: status
                          1, one line on stderr.
    mic.py --check        exits 0 when libopus.so.0 loads and makes a decoder, else 1 with the reason on stderr.

Standard library plus ctypes on libopus. Protocol: dualsense-mic's docs/PROTOCOL.md.
"""

import ctypes
import math
import os
import select
import signal
import struct
import sys
import time
import zlib

OUT_SEED, IN_SEED = b"\xa2", b"\xa1"
# Where hid_playstation has it, the pads' driver ignores the microphone's reports: the proof that turning a
# microphone on feeds no phantom input. Or a kernel release known to carry that patch: none yet.
MUTE_PARAM = "/sys/module/hid_playstation/parameters/ignore_mic_mute_button"
RELEASES = frozenset()
FRAME = 480  # samples of one 10 ms Opus frame at 48 kHz
LINE_EVERY = 1.0
ENABLE_EVERY = 2.0  # some pads stop the stream after 7-15 s without a resend


def driver(param=MUTE_PARAM, release=None):
    """"ok" when the pads' driver is known to ignore the microphone's reports: it has the parameter of that patch, or
    the kernel is a release that carries it; else "stock". Never a probe: under the stock driver the reports
    themselves are taken for input."""
    if os.path.exists(param) or (release or os.uname().release) in RELEASES:
        return "ok"
    return "stock"


def crc(seed, data):
    return struct.pack("<I", zlib.crc32(seed + data) & 0xFFFFFFFF)


def mic_report(seq, flags):
    """Output report 0x32 (142 bytes) holding one «audio control» packet 0x11: flags 0x03 = on, 0x02 = off.
    Bit 1 keeps the state reports coming: never send 0x00 or 0x01."""
    r = bytearray(138)
    r[0], r[1], r[2], r[3], r[4] = 0x32, (seq & 0xF) << 4, 0x91, 0x01, flags
    return bytes(r) + crc(OUT_SEED, bytes(r))


def turn_off(fd, seq):
    """The microphone off: report 0x32 with flags 0x02, three times 50 ms apart, sequence from seq. A write that fails
    (the pad gone) is skipped."""
    for i in range(3):
        try:
            os.write(fd, mic_report(seq + i, 0x02))
        except OSError:
            pass
        time.sleep(0.05)


def parse(report):
    """("state", muted), ("audio", counter, packet), or None: another length, id or type, or a bad CRC."""
    if len(report) != 78 or report[0] != 0x31 or report[74:78] != crc(IN_SEED, report[:74]):
        return None
    kind = report[1] & 0x0F
    if kind == 1:
        return ("state", bool(report[55] & 0x04))  # UNVERIFIED offset: awalol utils.h «53.2» + report id + seq byte
    if kind == 2:
        return ("audio", report[2], bytes(report[3:74]))
    return None


def dbfs(x):
    return 20 * math.log10(x) if x > 0 else -math.inf


class Meter:
    """One second of loudness: audio frames in, `line()` out. The level is the median frame's: a voice is loud for most
    of the second, a knock on the pad for a few frames, whose energy alone would make the mean loud."""

    def __init__(self):
        self.muted = None
        self.last = None
        self._start_over()

    def _start_over(self):
        self.power, self.peak, self.lost, self.failed = [], 0, 0, 0  # power: the mean square of each frame

    def audio(self, counter, samples):
        """An audio report: its counter, and its samples, none when it would not decode."""
        if self.last is not None:
            self.lost += (counter - self.last - 1) & 0xFF
        self.last = counter
        if not samples:
            self.failed += 1
            return
        sumprod = getattr(math, "sumprod", None)
        sumsq = sumprod(samples, samples) if sumprod else sum(v * v for v in samples)
        self.power.append(sumsq / len(samples))
        self.peak = max(self.peak, max(max(samples), -min(samples)))

    def state(self, muted):
        self.muted = muted

    def line(self):
        frames = len(self.power)
        rms = math.sqrt(sorted(self.power)[frames // 2]) / 32768 if frames else 0
        muted = "?" if self.muted is None else int(self.muted)
        line = f"{dbfs(rms):.1f} {dbfs(self.peak / 32768):.1f} {frames} {self.lost} {muted} {self.failed}"
        self._start_over()
        return line


class Decoder:
    def __init__(self):
        self.opus = opus = ctypes.CDLL("libopus.so.0")  # OSError when it is not there
        opus.opus_decoder_create.restype = ctypes.c_void_p
        opus.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        opus.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                     ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        err = ctypes.c_int()
        self.dec = opus.opus_decoder_create(48000, 1, ctypes.byref(err))
        if err.value:
            raise OSError(f"opus_decoder_create: {err.value}")
        self.pcm = (ctypes.c_int16 * (FRAME * 2))()

    def decode(self, packet):
        n = self.opus.opus_decode(self.dec, packet, len(packet), self.pcm, FRAME * 2, 0)
        return self.pcm[:n] if n > 0 else []


def listen(fd, decode, out=1, now=time.monotonic, stopped=lambda: False):
    """Read the pad at `fd` until `stopped()`, the daemon at the other end of `out` is gone (a normal end), or the
    pad is (OSError). The microphone goes off again in every case."""
    meter = Meter()
    seq = 0
    last_enable = last_line = now()
    try:
        os.write(fd, mic_report(seq, 0x03))
        while not stopped():
            t = now()
            if t - last_enable >= ENABLE_EVERY:
                seq += 1
                os.write(fd, mic_report(seq, 0x03))
                last_enable = t
            if t - last_line >= LINE_EVERY:
                try:
                    os.write(out, (meter.line() + "\n").encode())
                except BrokenPipeError:
                    return
                last_line = t
            if not select.select([fd], [], [], 0.1)[0]:
                continue
            report = os.read(fd, 128)
            if not report:
                raise OSError("the pad is gone")
            got = parse(report)
            if got is None:
                continue
            if got[0] == "state":
                meter.state(got[1])
            else:
                meter.audio(got[1], decode(got[2]))
    finally:
        turn_off(fd, seq + 1)


def main(argv):
    if argv[1:] == ["--check"]:
        try:
            Decoder()
        except OSError as e:
            print(f"mic: {e}", file=sys.stderr)
            return 1
        return 0
    if len(argv) != 2:
        print("usage: mic.py /dev/hidrawN | --check", file=sys.stderr)
        return 1
    if driver(MUTE_PARAM) != "ok":
        print(f"mic: no {MUTE_PARAM}: the pads' driver may take the microphone's reports for input", file=sys.stderr)
        return 1
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    try:
        decoder = Decoder()
        fd = os.open(argv[1], os.O_RDWR)
        try:
            listen(fd, decoder.decode, stopped=lambda: bool(stop))
        finally:
            os.close(fd)
    except OSError as e:
        print(f"mic: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
