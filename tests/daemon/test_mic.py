"""Tests for the DualSense microphone reader. Standard library only:

    python3 -m unittest discover -s tests/daemon -p 'test_mic.py' -v
"""

import ctypes
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

DAEMON = Path(__file__).resolve().parents[2] / "custom_components/batocera/daemon"
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mic  # noqa: E402
from test_ha_batocera import Clock  # noqa: E402


def report(kind, counter=0, packet=b"\xd4" + bytes(70), muted=False, rid=0x31):
    """A 78-byte input report, signed as PROTOCOL.md lays it out."""
    r = bytearray(74)
    r[0], r[1] = rid, kind
    if kind == 2:
        r[2], r[3:74] = counter, packet
    elif muted:
        r[55] = 0x04
    return bytes(r) + mic.crc(b"\xa1", bytes(r))


def libopus():
    try:
        return ctypes.CDLL("libopus.so.0")
    except OSError:
        return None


class ReportTest(unittest.TestCase):
    def test_on_and_off_reports(self):  # PROTOCOL.md's bytes
        on, off = mic.mic_report(0, 0x03), mic.mic_report(0, 0x02)
        self.assertEqual((len(on), on[:5].hex(), on[-4:].hex()), (142, "3200910103", "c8f0b5b3"))
        self.assertEqual(off[-4:].hex(), "de07a749")
        self.assertEqual(mic.mic_report(17, 0x03)[1], 0x10)  # 4 bits of sequence, high nibble

    def test_parse(self):
        self.assertEqual(mic.parse(report(2, counter=7)), ("audio", 7, b"\xd4" + bytes(70)))
        self.assertEqual(mic.parse(report(1, muted=True)), ("state", True))
        self.assertEqual(mic.parse(report(1)), ("state", False))
        good = report(2)
        for bad in (good[:-1], report(2, rid=0x01), report(3), good[:-1] + bytes([good[-1] ^ 1])):
            self.assertIsNone(mic.parse(bad))  # short, another id (signed), another type, a bad CRC


class MeterTest(unittest.TestCase):
    def test_levels(self):
        no_sumprod = types.SimpleNamespace(sqrt=math.sqrt, log10=math.log10, inf=math.inf)
        for name, patch in (("sumprod", mock.patch.object(mic, "math", math)),
                            ("generator", mock.patch.object(mic, "math", no_sumprod))):
            with self.subTest(name), patch:
                meter = mic.Meter()
                meter.audio(0, [16384] * 480)
                self.assertEqual(meter.line(), "-6.0 -6.0 1 0 ? 0")
                meter.state(True)
                self.assertEqual(meter.line(), "-inf -inf 0 0 1 0")

    def test_loud_is_loud_for_most_of_the_second(self):
        for loud, level in ((20, "-40.0"), (60, "-6.0")):  # frames of a hundred: a knock on the pad, a voice
            with self.subTest(loud):
                meter = mic.Meter()
                for i in range(100):
                    meter.audio(i, [16384 if i < loud else 327] * 480)
                self.assertEqual(meter.line(), f"{level} -6.0 100 0 ? 0")

    def test_reports_that_do_not_decode(self):
        meter = mic.Meter()
        meter.audio(7, [])  # heard, but libopus made nothing of it
        self.assertEqual(meter.line(), "-inf -inf 0 0 ? 1")
        meter.audio(8, [16384] * 480)  # the next counter: nothing was lost
        self.assertEqual(meter.line(), "-6.0 -6.0 1 0 ? 0")

    def test_lost_frames(self):
        for counters, lost in (((7, 8, 10), 1), ((254, 255, 0), 0)):
            meter = mic.Meter()
            for c in counters:
                meter.audio(c, [1])
            self.assertEqual(meter.line().split()[2:4], [str(len(counters)), str(lost)])
        meter = mic.Meter()
        meter.audio(7, [1])
        meter.line()
        meter.audio(9, [1])  # the count starts over with each line, the last counter does not
        self.assertEqual(meter.line().split()[3], "1")


class ListenTest(unittest.TestCase):
    def setUp(self):
        self.pad, self.far = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.rd, self.wr = os.pipe()
        self.clock = Clock(0.0)
        self.looks = 0
        for fd in (self.pad, self.far):
            self.addCleanup(fd.close)
        for fd in (self.rd, self.wr):
            self.addCleanup(self._close, fd)

    @staticmethod
    def _close(fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def stopped(self, looks, step=0.5):
        def stop():
            self.looks += 1
            self.clock.t += step
            return self.looks > looks
        return stop

    def run_listen(self, looks, step=0.5):
        mic.listen(self.pad.fileno(), lambda packet: [16384] * 480, out=self.wr, now=self.clock,
                   stopped=self.stopped(looks, step))

    def sent(self):
        self.far.setblocking(False)
        got = []
        while True:
            try:
                got.append(self.far.recv(256))
            except BlockingIOError:
                return got

    def lines(self):
        os.close(self.wr)
        with os.fdopen(self.rd) as f:
            return f.read().splitlines()

    def test_turns_the_microphone_on_then_off_three_times(self):
        self.run_listen(2)
        sent = self.sent()
        self.assertEqual(sent[0], mic.mic_report(0, 0x03))
        self.assertEqual([r[4] for r in sent[-3:]], [0x02] * 3)

    def test_a_line_a_second(self):
        for r in (report(1), report(2, 7), report(2, 8), report(2, 10)):
            self.far.send(r)
        self.run_listen(7)
        lines = self.lines()
        pattern = re.compile(r"^(-?\d+\.\d|-inf) (-?\d+\.\d|-inf) \d+ \d+ [01?] \d+$")
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, pattern)
        self.assertEqual(sum(int(line.split()[2]) for line in lines), 3)
        self.assertEqual(sum(int(line.split()[3]) for line in lines), 1)

    def test_reports_that_do_not_decode_are_counted(self):
        for r in (report(2, 7), report(2, 8)):
            self.far.send(r)
        mic.listen(self.pad.fileno(), lambda packet: [], out=self.wr, now=self.clock, stopped=self.stopped(7))
        counts = [[int(n) for n in line.split()[2:4] + line.split()[5:]] for line in self.lines()]
        self.assertEqual([sum(column) for column in zip(*counts)], [0, 0, 2])  # frames, lost, would not decode

    def test_the_enable_is_sent_again_every_2_seconds(self):
        self.run_listen(10)  # 5 s of clock
        on = [r for r in self.sent() if r[4] == 0x03]
        self.assertEqual([(r[1] >> 4, r[4]) for r in on], [(0, 3), (1, 3), (2, 3)])

    def test_the_daemon_gone_ends_it_with_the_microphone_off(self):
        os.close(self.rd)
        self.run_listen(10)
        self.assertLess(self.looks, 10)  # it ended by itself
        self.assertEqual([r[4] for r in self.sent()[-3:]], [0x02] * 3)

    def test_the_pad_gone_is_an_error(self):
        self.far.close()
        with self.assertRaises(OSError):
            self.run_listen(1000)
        self.assertLess(self.looks, 5)  # and it did not spin


@unittest.skipUnless(libopus(), "libopus is not here")
class OpusTest(unittest.TestCase):
    def test_decodes_what_libopus_encodes(self):
        opus = libopus()
        opus.opus_encoder_create.restype = ctypes.c_void_p
        opus.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        opus.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                     ctypes.c_char_p, ctypes.c_int32]
        err = ctypes.c_int()
        enc = opus.opus_encoder_create(48000, 1, 2049, ctypes.byref(err))
        self.assertEqual(err.value, 0)
        decoder = mic.Decoder()
        levels = []
        for n in range(20):
            pcm = (ctypes.c_int16 * 480)(*(int(16384 * math.sin(2 * math.pi * 1000 * (n * 480 + i) / 48000))
                                           for i in range(480)))
            buf = ctypes.create_string_buffer(400)
            size = opus.opus_encode(enc, pcm, 480, buf, 400)
            self.assertGreater(size, 0)
            samples = decoder.decode(buf.raw[:size])
            self.assertEqual(len(samples), 480)
            levels.append(mic.dbfs(math.sqrt(sum(v * v for v in samples) / 480) / 32768))
        for level in levels[4:]:
            self.assertAlmostEqual(level, -9.0, delta=1.5)


class DriverTest(unittest.TestCase):
    def test_driver(self):
        with tempfile.TemporaryDirectory() as tmp:
            param = Path(tmp) / "ignore_mic_mute_button"
            self.assertEqual(mic.driver(param), "stock")
            param.write_text("N\n")
            self.assertEqual(mic.driver(param), "ok")
            param.unlink()
            with mock.patch.object(mic, "RELEASES", {os.uname().release}):
                self.assertEqual(mic.driver(param), "ok")


class MainTest(unittest.TestCase):
    """mic.py run on a node, its proof of the driver a file of the test's
    and its decoder a stub: the node is a plain file, read empty at once."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.param, self.node = Path(tmp.name) / "ignore_mic_mute_button", Path(tmp.name) / "hidraw2"
        self.node.touch()

    def main(self):
        script = ("import sys, types; sys.path.insert(0, sys.argv[1]); import mic; "
                  "mic.MUTE_PARAM, mic.RELEASES = sys.argv[2], frozenset(); "
                  "mic.Decoder = lambda: types.SimpleNamespace(decode=lambda packet: []); "
                  "sys.exit(mic.main(['mic.py', sys.argv[3]]))")
        return subprocess.run([sys.executable, "-c", script, str(DAEMON), str(self.param), str(self.node)],
                              capture_output=True, text=True, timeout=10)

    def test_a_stock_driver_gets_nothing(self):
        done = self.main()
        self.assertEqual((done.returncode, done.stderr), (
            1, f"mic: no {self.param}: the pads' driver may take the microphone's reports for input\n"))
        self.assertEqual(self.node.read_bytes(), b"")

    def test_a_proven_driver_gets_the_microphone_on(self):
        self.param.write_text("N\n")
        done = self.main()
        self.assertEqual((done.returncode, done.stderr), (1, "mic: the pad is gone\n"))
        self.assertEqual(self.node.read_bytes(), mic.mic_report(0, 0x03) + b"".join(
            mic.mic_report(seq, 0x02) for seq in (1, 2, 3)))


class CheckTest(unittest.TestCase):
    def test_check_says_whether_libopus_is_there(self):
        done = subprocess.run([sys.executable, str(DAEMON / "mic.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0 if libopus() else 1)
        self.assertEqual(bool(done.stderr), not libopus())


if __name__ == "__main__":
    unittest.main()
