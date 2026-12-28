"""Tests for the overlay: the warning triangle and a freeze's countdown. Standard library only:

    python3 -m unittest discover -s tests/daemon -p 'test_overlay.py' -v
"""

import math
import mmap
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

DAEMON = Path(__file__).resolve().parents[2] / "custom_components/batocera/daemon"
sys.path.insert(0, str(DAEMON))

import overlay  # noqa: E402

CLEAR = bytes(4)


def px(buf, width, x, y):
    return bytes(buf[(y * width + x) * 4:(y * width + x) * 4 + 4])


def spike_pixel(width, height, x, y):
    """One pixel as `draw()` of the spike (yg-overlay.c) colours it, point by point: the rule the rows must give."""
    H = 0.55 * height
    cx, top = width / 2, height / 2 - H / 2
    gy = top + 2 * H / 3
    corners = ((cx, top), (cx - H / math.sqrt(3), top + H), (cx + H / math.sqrt(3), top + H))
    fx, fy = x + 0.5, y + 0.5

    def inside(scale):
        q = [(cx + (a - cx) * scale, gy + (b - gy) * scale) for a, b in corners]
        d = [(v[0] - u[0]) * (fy - u[1]) - (v[1] - u[1]) * (fx - u[0]) for u, v in zip(q, q[1:] + q[:1])]
        return not (min(d) < 0 < max(d))

    if not inside(1.0):
        return CLEAR
    if not inside((H / 3 - 0.07 * H) / (H / 3)):
        return overlay.BLACK
    bar = abs(fx - cx) < 0.09 * H / 2 and gy - 0.36 * H < fy < gy + 0.04 * H
    dot = (fx - cx) ** 2 + (fy - gy - 0.17 * H) ** 2 < (0.065 * H) ** 2
    return overlay.BLACK if bar or dot else overlay.YELLOW


PIXELS_640_BY_360 = {(10, 10): CLEAR, (320, 300): CLEAR, (320, 90): overlay.BLACK,
                     (300, 235): overlay.YELLOW, (340, 235): overlay.YELLOW,
                     (320, 230): overlay.YELLOW, (320, 180): overlay.BLACK,
                     (320, 247): overlay.BLACK}


class DrawTest(unittest.TestCase):
    def test_triangle_640_by_360(self):
        buf = bytearray(640 * 360 * 4)
        overlay.draw_warning(buf, 640, 360)
        for (x, y), colour in PIXELS_640_BY_360.items():
            self.assertEqual(px(buf, 640, x, y), colour, (x, y))

    def test_any_size_stays_inside_the_buffer(self):
        for width, height in ((1, 1), (7, 3), (1920, 1080), (3840, 2160), (360, 640)):
            buf = bytearray(width * height * 4)
            overlay.draw_warning(memoryview(buf), width, height)  # a slice of another length raises
            self.assertEqual(len(buf), width * height * 4)
            for x, y in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
                # clear, but on (1, 1): its one pixel is the middle of the bar
                self.assertEqual(px(buf, width, x, y), spike_pixel(width, height, x, y), (width, height, x, y))

    def test_rows_are_the_spike_s_pixels(self):
        for width, height in ((64, 36), (36, 64), (101, 57), (7, 3), (1, 1)):  # narrower than the triangle too
            buf = bytearray(width * height * 4)
            overlay.draw_warning(buf, width, height)
            wrong = [(x, y) for y in range(height) for x in range(width)
                     if px(buf, width, x, y) != spike_pixel(width, height, x, y)]
            self.assertEqual(wrong, [], (width, height))


def freeze_picture(width, height, left):
    """A freeze's whole picture with `left` seconds to go, and the rectangle of its digits."""
    buf = bytearray(width * height * 4)
    overlay.draw_freeze(buf, width, height)
    return buf, overlay.draw_countdown(buf, width, height, left)


class CountdownTest(unittest.TestCase):
    def test_countdown_text(self):
        for left, text in ((300, "05:00"), (59.2, "01:00"), (0.4, "00:01"), (3600, "60:00"), (0, "00:00")):
            self.assertEqual(overlay.countdown(left), text, left)

    def test_the_veil(self):
        buf = bytearray(640 * 360 * 4)
        overlay.draw_freeze(buf, 640, 360)
        for x, y in ((0, 0), (639, 0), (0, 359), (639, 359)):
            self.assertEqual(px(buf, 640, x, y), b"\x00\x00\x00\xb0", (x, y))
        self.assertEqual(px(buf, 640, 320, 130), overlay.BLACK)  # the triangle's middle: its bar
        self.assertEqual(px(buf, 640, 300, 170), overlay.YELLOW)

    def test_the_digits_change_only_their_rectangle(self):
        for width, height in ((640, 360), (360, 640), (1920, 1080), (64, 36), (7, 3), (1, 1)):
            before, (x, y, w, h) = freeze_picture(width, height, 300)
            after = bytearray(before)
            self.assertEqual(overlay.draw_countdown(memoryview(after), width, height, 299), (x, y, w, h))
            self.assertTrue(0 <= x < x + w <= width and 0 <= y < y + h <= height, (x, y, w, h))
            self.assertEqual(len(after), len(before))
            for row in range(height):
                start, end = row * width * 4, (row + 1) * width * 4
                if y <= row < y + h:
                    self.assertEqual(before[start:start + x * 4], after[start:start + x * 4])
                    self.assertEqual(before[start + (x + w) * 4:end], after[start + (x + w) * 4:end])
                else:
                    self.assertEqual(before[start:end], after[start:end])
            # Whatever was in it before, the rectangle is redrawn whole.
            self.assertTrue(after == freeze_picture(width, height, 299)[0], (width, height))

    def test_ten_digits(self):
        """Each digit's lit pixels, in the seconds' place: ten figures, all of them parts of the 8."""
        lit = []
        for digit in range(10):
            buf, (x, y, w, h) = freeze_picture(640, 360, digit)
            lit.append({(i, j) for j in range(y, y + h) for i in range(x + w * 4 // 5, x + w)
                        if px(buf, 640, i, j) == overlay.WHITE})
        self.assertEqual(len({frozenset(pixels) for pixels in lit}), 10)
        for digit, pixels in enumerate(lit):
            self.assertTrue(pixels and pixels <= lit[8], digit)


class WireTest(unittest.TestCase):
    def test_message_and_string(self):
        self.assertEqual(overlay.string("yell"), struct.pack("=I", 5) + b"yell\0\0\0\0")
        self.assertEqual(overlay.message(3, 6), struct.pack("=II", 3, 8 << 16 | 6))
        self.assertEqual(overlay.message(1, 1, struct.pack("=I", 2)), struct.pack("=III", 1, 12 << 16 | 1, 2))

    def test_socket_path(self):
        self.assertEqual(overlay.socket_path({"XDG_RUNTIME_DIR": "/var/run", "WAYLAND_DISPLAY": "wayland-0"}),
                         "/var/run/wayland-0")
        self.assertEqual(overlay.socket_path({"XDG_RUNTIME_DIR": "/var/run"}), "/var/run/wayland-0")
        self.assertEqual(overlay.socket_path({"XDG_RUNTIME_DIR": "/x", "WAYLAND_DISPLAY": "/tmp/w"}), "/tmp/w")


# The requests the fake understands: interface -> opcode -> (request, argument types, interface of the new_id).
# Written from wayland.xml and wlr-layer-shell-unstable-v1.xml, not from overlay.py. Types: u uint, i int, o object,
# n new_id, s string, h file descriptor (beside the message, not in it).
REQUESTS = {
    "wl_display": {0: ("sync", "n", "wl_callback"), 1: ("get_registry", "n", "wl_registry")},
    "wl_registry": {0: ("bind", "usun", None)},  # a new_id of no fixed interface: its name and version precede it
    "wl_compositor": {0: ("create_surface", "n", "wl_surface"), 1: ("create_region", "n", "wl_region")},
    "wl_surface": {0: ("destroy", "", None), 1: ("attach", "oii", None), 5: ("set_input_region", "o", None),
                   6: ("commit", "", None), 9: ("damage_buffer", "iiii", None)},
    "wl_region": {0: ("destroy", "", None)},
    "zwlr_layer_shell_v1": {0: ("get_layer_surface", "noous", "zwlr_layer_surface_v1")},
    "zwlr_layer_surface_v1": {0: ("set_size", "uu", None), 1: ("set_anchor", "u", None),
                              2: ("set_exclusive_zone", "i", None), 4: ("set_keyboard_interactivity", "u", None),
                              6: ("ack_configure", "u", None), 7: ("destroy", "", None)},
    "wl_shm": {0: ("create_pool", "nhi", "wl_shm_pool")},
    "wl_shm_pool": {0: ("create_buffer", "niiiiu", "wl_buffer"), 1: ("destroy", "", None)},
    "wl_buffer": {0: ("destroy", "", None)},
}
GLOBALS = (("wl_compositor", 6), ("wl_shm", 1), ("zwlr_layer_shell_v1", 4), ("wl_output", 4))


def event(obj, opcode, *args):
    payload = b""
    for a in args:
        if isinstance(a, str):
            data = a.encode() + b"\0"
            payload += struct.pack("=I", len(data)) + data + bytes(-len(data) % 4)
        else:
            payload += struct.pack("=I", a)
    return struct.pack("=II", obj, (8 + len(payload)) << 16 | opcode) + payload


class FakeCompositor(threading.Thread):
    """One client on a Unix socket: its requests parsed with REQUESTS and kept as
    (interface, request, arguments, time.monotonic()), ("client", "hung up", ()) when it closes the connection, the
    descriptors it passes in `fds`; `configured`, the time.monotonic() before it sent the surface's configure. A
    buffer is released once a commit has put another in its place, never with `release` False. From the request named
    `mute` on, it answers nothing: connected but silent. At the request named `hang_up`, it closes the layer surface
    and hangs up. `configure()` and `close()`: what it says later, when the test wants."""

    def __init__(self, path, without=None, error=None, mute=None, hang_up=None, release=True):
        super().__init__(daemon=True)
        self.globals = [g for g in GLOBALS if g[0] != without]
        self.error = error
        self.hang_up = hang_up
        self.mute, self.muted = mute, False
        self.objects = {1: "wl_display"}
        self.requests, self.fds, self.passed = [], [], []
        self.changed = threading.Condition()
        self.conn = self.layer = None
        self.configured = None
        self.release = release
        self.attached = self.shown = None  # the buffer of the last attach, and that of the last commit
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        self.listener.listen(1)
        self.start()

    def stop(self):
        self.listener.shutdown(socket.SHUT_RDWR)  # wakes accept() when no client came
        self.listener.close()
        self.join(5)
        for fd in self.fds + self.passed:
            os.close(fd)

    def configure(self, serial, width, height):
        self.conn.sendall(event(self.layer, 0, serial, width, height))

    def close(self):
        self.conn.sendall(event(self.layer, 1))

    def wait(self, predicate, timeout=5):
        with self.changed:
            return self.changed.wait_for(lambda: predicate(self.requests), timeout)

    def run(self):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return
        self.conn = conn
        with conn:
            inbox = b""
            while True:
                data, fds, _, _ = socket.recv_fds(conn, 65536, 8)
                if not data:
                    self.record("client", "hung up", ())
                    return
                self.passed += fds
                inbox += data
                while len(inbox) >= 8:
                    obj, word = struct.unpack_from("=II", inbox)
                    size = word >> 16
                    if size < 8:
                        self.record("?", f"a message of {size} bytes", (inbox,))
                        return
                    if len(inbox) < size:
                        break
                    if not self.answer(conn, *self.parse(obj, word & 0xFFFF, inbox[8:size])):
                        return
                    inbox = inbox[size:]

    def parse(self, obj, opcode, payload):
        interface = self.objects.get(obj, "?")
        known = REQUESTS.get(interface, {}).get(opcode)
        if known is None:
            return self.record(interface, f"opcode {opcode}", (payload,))
        name, types, new = known
        args, at = [], 0
        try:
            for t in types:
                if t == "s":
                    n = struct.unpack_from("=I", payload, at)[0]
                    args.append(payload[at + 4:at + 3 + n].decode())
                    at += 4 + n + -n % 4
                elif t == "h":
                    args.append("fd")
                    self.fds.append(self.passed.pop(0))
                else:
                    args.append(struct.unpack_from("=i" if t == "i" else "=I", payload, at)[0])
                    at += 4
                if t == "n":
                    self.objects[args[-1]] = new or args[1]  # bind: the interface named before the id
        except (struct.error, IndexError):
            at = -1
        if at != len(payload):
            return self.record(interface, f"{name} with a payload not its own", (payload,))
        return self.record(interface, name, tuple(args))

    def record(self, interface, request, args):
        with self.changed:
            self.requests.append((interface, request, args, time.monotonic()))
            self.changed.notify_all()
        return interface, request, args

    def answer(self, conn, interface, request, args):
        """What the compositor says back; False when it hangs up."""
        self.muted = self.muted or request == self.mute
        if self.muted:
            return True
        if request == self.hang_up:
            conn.sendall(event(self.layer, 1))  # closed
            return False
        if (interface, request) == ("wl_display", "get_registry"):
            conn.sendall(b"".join(event(args[0], 0, name, iface, version)
                                  for name, (iface, version) in enumerate(self.globals, 1)))
        elif (interface, request) == ("wl_display", "sync"):
            conn.sendall(event(args[0], 0, 0) + event(1, 1, args[0]))  # done, then delete_id
        elif (interface, request) == ("zwlr_layer_shell_v1", "get_layer_surface"):
            if self.error:
                conn.sendall(event(1, 0, args[0], 0, self.error))
                return False
            self.layer = args[0]
        elif (interface, request) == ("wl_surface", "commit") and self.layer and self.configured is None:
            self.configured = time.monotonic()  # the first commit of the surface given the layer's role
            conn.sendall(event(self.layer, 0, 7, 640, 360))
        elif (interface, request) == ("wl_surface", "attach"):
            self.attached = args[0]
        elif (interface, request) == ("wl_surface", "commit"):
            replaced, self.shown = self.shown, self.attached
            if self.release and replaced not in (None, self.shown):
                try:
                    conn.sendall(event(replaced, 0))  # release
                except OSError:  # the client has left meanwhile: its hang-up is still to be read
                    pass
        return True


def requests(fake):
    return [(interface, request, args) for interface, request, args, _ in fake.requests]


def drawn(reqs):
    return [r[:2] for r in reqs].count(("wl_surface", "commit")) == 2


def pictures(reqs):
    """The commits that put a picture on the surface: (its buffer, the rectangle damaged) of each."""
    out, buffer, damage = [], None, None
    for _, request, args in reqs:
        if request == "attach":
            buffer = args[0]
        elif request == "damage_buffer":
            damage = args
        elif request == "commit" and buffer:
            out.append((buffer, damage))
            buffer = None
    return out


def pixels_of(fake, wanted):
    """What the client's buffer of that id holds now: its pixels, somewhere in its pool."""
    pool = -1  # the pools in the order of their descriptors: a buffer is the last one's
    for _, request, args in requests(fake):
        if request == "create_pool":
            pool += 1
        elif request == "create_buffer" and args[0] == wanted:
            _, at, _, height, stride, _ = args
            return os.pread(fake.fds[pool], stride * height, at)
    raise AssertionError(f"no buffer {wanted}")


def hung_up(reqs):
    return bool(reqs) and reqs[-1][:2] == ("client", "hung up")


class OverlayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def compositor(self, **options):
        fake = FakeCompositor(os.path.join(self.dir, "wayland-0"), **options)
        self.addCleanup(fake.stop)
        return fake

    def start(self):
        env = {**os.environ, "XDG_RUNTIME_DIR": self.dir, "WAYLAND_DISPLAY": "wayland-0"}
        p = subprocess.Popen([sys.executable, str(DAEMON / "overlay.py")], env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        def end():
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdin.close()
            p.stderr.close()
        self.addCleanup(end)
        return p

    @staticmethod
    def say(p, line):
        p.stdin.write(line.encode() + b"\n")
        p.stdin.flush()

    def ended(self, p, timeout):
        """Its status and its stderr, once it has ended by itself within `timeout`."""
        status = p.wait(timeout)
        return status, p.stderr.read().decode()

    def test_warn_draws_the_triangle_over_everything(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "warn 1")
        self.assertEqual(self.ended(p, 5), (0, ""))
        self.assertTrue(fake.wait(hung_up))
        self.assertEqual(requests(fake), [
            ("wl_display", "get_registry", (2,)),
            ("wl_display", "sync", (3,)),
            ("wl_registry", "bind", (1, "wl_compositor", 4, 4)),
            ("wl_registry", "bind", (2, "wl_shm", 1, 5)),
            ("wl_registry", "bind", (3, "zwlr_layer_shell_v1", 1, 6)),
            ("wl_compositor", "create_surface", (7,)),
            ("wl_compositor", "create_region", (8,)),
            ("wl_surface", "set_input_region", (8,)),
            ("wl_region", "destroy", ()),
            ("zwlr_layer_shell_v1", "get_layer_surface", (9, 7, 0, 3, "ha-batocera")),
            ("zwlr_layer_surface_v1", "set_anchor", (15,)),
            ("zwlr_layer_surface_v1", "set_size", (0, 0)),
            ("zwlr_layer_surface_v1", "set_exclusive_zone", (-1,)),
            ("zwlr_layer_surface_v1", "set_keyboard_interactivity", (0,)),
            ("wl_surface", "commit", ()),
            ("zwlr_layer_surface_v1", "ack_configure", (7,)),
            ("wl_shm", "create_pool", (10, "fd", 921600)),
            ("wl_shm_pool", "create_buffer", (11, 0, 640, 360, 640 * 4, 0)),
            ("wl_shm_pool", "destroy", ()),
            ("wl_surface", "attach", (11, 0, 0)),
            ("wl_surface", "damage_buffer", (0, 0, 640, 360)),
            ("wl_surface", "commit", ()),
            ("client", "hung up", ()),  # what was its own goes with it
        ])
        with mmap.mmap(fake.fds[0], 921600, prot=mmap.PROT_READ) as pixels:
            for (x, y), colour in PIXELS_640_BY_360.items():
                self.assertEqual(px(pixels, 640, x, y), colour, (x, y))
        # The triangle is shown after the configure left the fake, and stays 1 s: the hang-up, however late the
        # fake heard it, comes at least 1 s after the configure, both on the fake's own clock.
        times = {r[:2]: r[3] for r in fake.requests}  # the last of each: the second commit
        self.assertGreaterEqual(times[("client", "hung up")] - fake.configured, 1)
        self.assertLessEqual(times[("client", "hung up")] - times[("wl_surface", "commit")], 3)

    def test_stdin_closed_clears_at_once(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "warn 60")
        self.assertTrue(fake.wait(drawn))
        p.stdin.close()
        self.assertEqual(self.ended(p, 2), (0, ""))
        self.assertTrue(fake.wait(hung_up))

    def test_a_new_warn_starts_the_time_over(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "warn 60")
        self.assertTrue(fake.wait(drawn))
        self.say(p, "warn 1")
        self.assertEqual(self.ended(p, 3), (0, ""))

    def shows(self, fake, buffer, left, width=640, height=360):
        """The buffer holds a freeze's picture with `left` seconds to go."""
        self.assertTrue(pixels_of(fake, buffer) == freeze_picture(width, height, left)[0],
                        f"not {overlay.countdown(left)}")

    def test_a_freeze_counts_down(self):
        fake = self.compositor()
        p = self.start()
        t = time.monotonic()
        self.say(p, "freeze 3")
        self.assertEqual(self.ended(p, 6), (0, ""))
        self.assertTrue(3 <= time.monotonic() - t < 5)
        self.assertTrue(fake.wait(hung_up))
        digits = freeze_picture(640, 360, 3)[1]
        [(first, whole), (second, one), (third, other)] = pictures(requests(fake))
        self.assertEqual((whole, one, other), ((0, 0, 640, 360), digits, digits))
        self.assertEqual(third, first)  # two buffers, each drawn on again once the compositor has let it go
        self.assertNotEqual(second, first)
        self.shows(fake, second, 2)
        self.shows(fake, third, 1)
        commits = [at for _, request, _, at in fake.requests if request == "commit"][1:]
        for before, after in zip(commits, commits[1:]):
            self.assertTrue(0.5 < after - before < 1.5, commits)

    def test_a_buffer_in_use_is_not_drawn_on(self):
        fake = self.compositor(release=False)
        p = self.start()
        t = time.monotonic()
        self.say(p, "freeze 4")
        self.assertEqual(self.ended(p, 7), (0, ""))
        self.assertTrue(4 <= time.monotonic() - t < 6)
        self.assertTrue(fake.wait(hung_up))
        [(first, _), (second, _)] = pictures(requests(fake))
        self.assertNotEqual(first, second)
        self.shows(fake, first, 4)  # as it was when it was attached
        self.shows(fake, second, 3)

    def test_a_freeze_takes_the_warning_s_place(self):
        fake = self.compositor()
        p = self.start()
        t = time.monotonic()
        self.say(p, "warn 6\nfreeze 2")
        self.assertEqual(self.ended(p, 5), (0, ""))
        self.assertTrue(2 <= time.monotonic() - t < 4)
        self.assertTrue(fake.wait(hung_up))
        [(first, whole), (second, _)] = pictures(requests(fake))
        self.assertEqual(whole, (0, 0, 640, 360))
        self.shows(fake, first, 2)
        self.shows(fake, second, 1)

    def test_a_freeze_over_the_triangle_shown(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "warn 60")
        self.assertTrue(fake.wait(drawn))
        t = time.monotonic()
        self.say(p, "freeze 2")
        self.assertEqual(self.ended(p, 5), (0, ""))
        self.assertTrue(2 <= time.monotonic() - t < 4)
        self.assertTrue(fake.wait(hung_up))
        [_, (first, whole), (second, _)] = pictures(requests(fake))
        self.assertEqual(whole, (0, 0, 640, 360))
        self.shows(fake, first, 2)
        self.shows(fake, second, 1)

    def test_a_new_size_draws_it_again(self):
        """A TV back in another mode: the whole picture at that size, and the countdown goes on there."""
        fake = self.compositor()
        p = self.start()
        t = time.monotonic()
        self.say(p, "freeze 4")
        self.assertTrue(fake.wait(drawn))
        fake.configure(8, 640, 360)  # the same: nothing to draw
        fake.configure(9, 0, 0)  # the client's choice: the size it has
        fake.configure(10, 320, 180)
        self.assertEqual(self.ended(p, 7), (0, ""))
        self.assertTrue(4 <= time.monotonic() - t < 6)
        self.assertTrue(fake.wait(hung_up))
        self.assertEqual([args for _, request, args in requests(fake) if request == "ack_configure"],
                         [(7,), (8,), (9,), (10,)])
        shown = pictures(requests(fake))
        damaged = [damage for _, damage in shown]
        self.assertEqual(damaged.count((0, 0, 640, 360)), 1)
        self.assertEqual(damaged.count((0, 0, 320, 180)), 1)
        after = shown[damaged.index((0, 0, 320, 180)) + 1:]
        self.assertTrue(after)
        self.assertEqual({damage for _, damage in after}, {freeze_picture(320, 180, 4)[1]})
        self.shows(fake, after[-1][0], 1, 320, 180)

    def test_a_triangle_at_a_new_size(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "warn 60")
        self.assertTrue(fake.wait(drawn))
        fake.configure(8, 320, 180)
        self.assertTrue(fake.wait(lambda _: len(pictures(requests(fake))) == 2))
        buffer, damage = pictures(requests(fake))[-1]
        triangle = bytearray(320 * 180 * 4)
        overlay.draw_warning(triangle, 320, 180)
        self.assertEqual(damage, (0, 0, 320, 180))
        self.assertTrue(pixels_of(fake, buffer) == triangle)

    def test_a_surface_closed_ends_it(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "freeze 60")
        self.assertTrue(fake.wait(drawn))
        fake.close()
        self.assertEqual(self.ended(p, 2), (0, ""))  # the daemon's to start again
        self.assertTrue(fake.wait(hung_up))

    def test_clear_ends_it(self):
        fake = self.compositor()
        p = self.start()
        self.say(p, "freeze 60")
        self.assertTrue(fake.wait(drawn))
        self.say(p, "clear")
        self.assertEqual(self.ended(p, 2), (0, ""))
        self.assertTrue(fake.wait(hung_up))

    def test_a_warn_in_a_freeze_is_ignored(self):
        fake = self.compositor()
        p = self.start()
        t = time.monotonic()
        self.say(p, "freeze 3\nwarn 1")
        self.assertEqual(self.ended(p, 6), (0, ""))
        self.assertTrue(3 <= time.monotonic() - t < 5)
        self.assertTrue(fake.wait(hung_up))
        self.shows(fake, pictures(requests(fake))[-1][0], 1)

    def silent(self, mute):
        """A compositor silent from the request `mute` on gets the warn's own seconds, then it is an error."""
        fake = self.compositor(mute=mute)
        p = self.start()
        t = time.monotonic()
        self.say(p, "warn 1")
        status, err = self.ended(p, 3)
        self.assertTrue(1 <= time.monotonic() - t < 3)
        self.assertEqual((status, err), (1, "overlay: the compositor did not show the overlay in 1 s\n"))
        self.assertTrue(fake.wait(hung_up))

    def test_a_compositor_that_never_answers(self):
        self.silent("get_registry")

    def test_a_compositor_that_never_configures(self):
        self.silent("commit")

    def test_stdin_closed_while_the_compositor_is_silent(self):
        fake = self.compositor(mute="commit")
        p = self.start()
        self.say(p, "warn 60")
        self.assertTrue(fake.wait(lambda reqs: ("wl_surface", "commit") in [r[:2] for r in reqs]))
        p.stdin.close()
        self.assertEqual(self.ended(p, 2), (0, ""))
        self.assertTrue(fake.wait(hung_up))

    def test_no_compositor_is_an_error_not_a_traceback(self):
        p = self.start()
        self.say(p, "warn 1")
        status, err = self.ended(p, 5)
        self.assertEqual(status, 1)
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertTrue(err.startswith("overlay: "), err)
        self.assertNotIn("Traceback", err)

    def test_a_compositor_that_accepts_no_one(self):
        path = os.path.join(self.dir, "wayland-0")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen(0)
        waiting = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(waiting.close)
        waiting.connect(path)  # its one place in the queue, never accepted: the queue is full
        p = self.start()
        self.say(p, "warn 60")
        self.assertEqual(self.ended(p, 5), (1, f"overlay: the compositor at {path} accepts no connection\n"))

    def test_a_compositor_that_reads_nothing_holds_no_send(self):
        path = os.path.join(self.dir, "wayland-0")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen(1)
        client = overlay.Overlay(path)
        self.addCleanup(client.leave)
        conn, _ = listener.accept()
        self.addCleanup(conn.close)
        client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1)  # the least the kernel gives
        sent = threading.Event()
        request = overlay.message(1, 0, bytes(8))

        def requests():
            for _ in range(10000):
                client.send(1, 0, bytes(8))
            sent.set()
        threading.Thread(target=requests, daemon=True).start()
        self.assertTrue(sent.wait(5))  # none waited for the compositor
        self.assertTrue(client.outbox)  # what the socket would not take yet
        got = []
        reader = threading.Thread(target=lambda: got.append(b"".join(iter(lambda: conn.recv(65536), b""))))
        reader.start()
        while client.outbox:  # as run() does: on to the socket when the select says it takes more
            self.assertTrue(select.select([], [client.sock], [], 5)[1])
            client.flush()
        client.leave()
        reader.join(5)
        self.assertEqual(got, [request * 10000])

    def test_a_hang_up_before_the_commit_shows_nothing(self):
        self.compositor(hang_up="damage_buffer")  # the surface closed, then gone, before the commit
        env = {**os.environ, "XDG_RUNTIME_DIR": self.dir, "WAYLAND_DISPLAY": "wayland-0"}
        # overlay.py as it is, but the commit waits until the compositor has hung up: it is the send that fails.
        script = ("import select, sys; sys.path.insert(0, sys.argv[1]); import overlay; "
                  "send = overlay.Overlay.send\n"
                  "def late(self, obj, opcode, payload=b'', fds=()):\n"
                  "    if self.drawn and (obj, opcode) == (self.surface, 6):\n"
                  "        gone = select.poll(); gone.register(self.sock, select.POLLRDHUP); gone.poll(5000)\n"
                  "    send(self, obj, opcode, payload, fds)\n"
                  "overlay.Overlay.send = late\n"
                  "sys.exit(overlay.main())")
        p = subprocess.Popen([sys.executable, "-c", script, str(DAEMON)], env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(p.stderr.close)
        self.addCleanup(p.stdin.close)
        self.addCleanup(p.wait)
        self.say(p, "warn 60")
        self.assertEqual(self.ended(p, 5), (1, "overlay: the compositor closed the surface before showing it\n"))

    def test_no_layer_shell_is_an_error(self):
        self.compositor(without="zwlr_layer_shell_v1")
        p = self.start()
        self.say(p, "warn 1")
        status, err = self.ended(p, 5)
        self.assertEqual(status, 1)
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn("zwlr_layer_shell_v1", err)

    def test_the_compositor_s_error_ends_it(self):
        self.compositor(error="nope")
        p = self.start()
        self.say(p, "warn 1")
        status, err = self.ended(p, 5)
        self.assertEqual(status, 1)
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn("nope", err)

    def test_what_is_no_command_is_said_not_obeyed(self):
        fake = self.compositor()
        p = self.start()
        for line in ("melt 10", "warn", "warn soon", "freeze 0", "freeze 3601", "clear 1"):
            self.say(p, line)
            self.assertTrue(select.select([p.stderr], [], [], 5)[0], line)
            self.assertEqual(p.stderr.readline().decode(), f"overlay: not a command: {line!r}\n")
        self.assertIsNone(p.poll())
        p.stdin.close()
        self.assertEqual(self.ended(p, 2), (0, ""))
        self.assertEqual(fake.requests, [])  # it never reached the compositor


if __name__ == "__main__":
    unittest.main()
