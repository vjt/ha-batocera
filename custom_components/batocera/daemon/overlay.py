#!/usr/bin/env python3
"""overlay.py: a warning triangle, or a frozen game's countdown, over everything on the screen, fullscreen games
included, taking no input.

    overlay.py    reads stdin, a command a line:
                  "warn <seconds>"    the triangle for that long (the first one from the moment it is on the screen,
                                      a later one from its own line);
                  "freeze <seconds>"  a dark veil, the triangle and the time left, counted down each second to the
                                      line's own end (at most FREEZE_MAX), in place of a triangle; a warn during it
                                      is ignored;
                  "clear"             the end, at once.
                  The compositor is reached at the first one, and has that one's seconds to let it show the picture.
                  Ends with status 0 when the time is over, at "clear", at EOF on stdin or when the compositor closes
                  the surface; with status 1 and one line "overlay: <why>" on stderr when it cannot draw, the
                  compositor's silence included (at once when its queue of connections is full). Any other line is
                  said in one line on stderr. Nothing waits on the compositor but the select on stdin and its socket:
                  the socket never blocks, not to connect, not to send.

A wlr-layer-shell surface on the overlay layer, its input region empty, drawn by hand into shm buffers and spoken
over the Wayland wire with the standard library alone. Environment: WAYLAND_DISPLAY, XDG_RUNTIME_DIR.
"""

import math
import mmap
import os
import select
import socket
import struct
import sys
import time

BLACK = b"\x00\x00\x00\xff"  # ARGB8888 is B, G, R, A in memory on every architecture
YELLOW = b"\x00\xcc\xff\xff"
WHITE = b"\xff\xff\xff\xff"
VEIL = b"\x00\x00\x00\xb0"  # black, the game dimly behind it
FREEZE_MAX = 3600  # the most seconds a game is frozen for: the countdown has two digits of minutes
# Seven-segment digits, in units of their height: a digit's width, the thickness of a segment (and of the colon, two
# squares), the gap after either.
DIGIT, THICK, GAP = 0.5, 0.14, 0.17
SEGMENTS = {  # name -> x, y, width, height from the digit's top left corner
    "a": (0, 0, DIGIT, THICK), "g": (0, 0.5 - THICK / 2, DIGIT, THICK), "d": (0, 1 - THICK, DIGIT, THICK),
    "f": (0, 0, THICK, 0.5), "b": (DIGIT - THICK, 0, THICK, 0.5),
    "e": (0, 0.5, THICK, 0.5), "c": (DIGIT - THICK, 0.5, THICK, 0.5),
    "upper": (0, 0.25, THICK, THICK), "lower": (0, 0.75 - THICK, THICK, THICK),
}
LIT = {"0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg", "5": "acdfg", "6": "acdefg", "7": "abc",
       "8": "abcdefg", "9": "abcdfg", ":": ("upper", "lower")}
DISPLAY = 1  # wl_display's object id; the client names the others from 2 up
BIND = {"wl_compositor": 4, "wl_shm": 1, "zwlr_layer_shell_v1": 1}  # the version bound; damage_buffer needs 4
OVERLAY_LAYER = 3
ALL_EDGES = 15  # top | bottom | left | right: the whole output
ARGB8888 = 0
NAMESPACE = "ha-batocera"


class Failure(Exception):
    """Why nothing can be drawn."""


def socket_path(env):
    display = env.get("WAYLAND_DISPLAY") or "wayland-0"
    if os.path.isabs(display):
        return display
    if not env.get("XDG_RUNTIME_DIR"):
        raise Failure("XDG_RUNTIME_DIR is not set")
    return os.path.join(env["XDG_RUNTIME_DIR"], display)


def string(text):
    data = text.encode() + b"\0"
    return struct.pack("=I", len(data)) + data + bytes(-len(data) % 4)


def message(obj, opcode, payload=b""):
    return struct.pack("=II", obj, (8 + len(payload)) << 16 | opcode) + payload


def uints(*values):
    return struct.pack(f"={len(values)}I", *values)


def ints(*values):
    return struct.pack(f"={len(values)}i", *values)


def text(payload, at):
    """The string at `at` of an event's payload, and where what follows it starts."""
    n = struct.unpack_from("=I", payload, at)[0]
    return payload[at + 4:at + 3 + n].decode(errors="replace"), at + 4 + n + -n % 4


def draw_warning(buf, width, height, tall=0.55, middle=0.5):
    """The warning triangle, `tall` of the height tall, its middle at `middle` of the height, into `buf`: width *
    height ARGB8888 pixels, those around it left as they are. A pixel is a shape's when its centre is; every shape is
    symmetric about the vertical through the middle, so a shape's row is one slice."""
    H = tall * height
    cx, top = width / 2, middle * height - H / 2
    gy = top + 2 * H / 3  # the centroid
    scale = (H / 3 - 0.07 * H) / (H / 3)  # the inner triangle: the outer one scaled about the centroid
    inner_top, inner_bottom = gy + (top - gy) * scale, gy + (top + H - gy) * scale
    bar_top, bar_bottom, bar_half = gy - 0.36 * H, gy + 0.04 * H, 0.09 * H / 2
    dot_y, dot_r = gy + 0.17 * H, 0.065 * H

    def row(y, half, colour):
        x0 = max(0, math.ceil(cx - half - 0.5))
        x1 = min(width, math.floor(cx + half - 0.5) + 1)
        if x0 < x1:
            at = (y * width + x0) * 4
            buf[at:at + (x1 - x0) * 4] = colour * (x1 - x0)

    for y in range(max(0, math.ceil(top - 0.5)), min(height, math.floor(top + H - 0.5) + 1)):
        fy = y + 0.5
        row(y, (fy - top) / math.sqrt(3), BLACK)
        if inner_top <= fy <= inner_bottom:
            row(y, (fy - inner_top) / math.sqrt(3), YELLOW)
        if bar_top < fy < bar_bottom:
            row(y, bar_half, BLACK)
        if abs(fy - dot_y) < dot_r:
            row(y, math.sqrt(dot_r ** 2 - (fy - dot_y) ** 2), BLACK)


def draw_freeze(buf, width, height):
    """What a freeze shows but for its countdown, into the whole of `buf`: the veil, and the triangle above the
    middle."""
    buf[:] = VEIL * (width * height)
    draw_warning(buf, width, height, tall=0.35, middle=0.36)


def countdown(seconds):
    """The time left as MM:SS, a second begun counted whole: 00:00 only when it is over."""
    return "{:02d}:{:02d}".format(*divmod(math.ceil(seconds), 60))


def draw_countdown(buf, width, height, left):
    """The time left, in white digits 0.18 of the height tall, their middle at 0.72 of the height, into `buf`. Their
    rectangle, the veil between them included, is drawn whole, whatever it held, and nothing outside it: returned as
    (x, y, width, height), the same for any time of five characters."""
    unit = 0.18 * height
    wide = unit * (4 * (DIGIT + GAP) + THICK)
    x0, y0 = width / 2 - wide / 2, 0.72 * height - unit / 2
    left_edge, top = max(0, math.floor(x0)), max(0, math.floor(y0))
    right, bottom = min(width, math.ceil(x0 + wide)), min(height, math.ceil(y0 + unit))

    def fill(x, y, x1, y1, colour):  # up to x1 and y1, not included
        x, y, x1, y1 = max(left_edge, x), max(top, y), min(right, x1), min(bottom, y1)
        if x < x1:
            for at in range((y * width + x) * 4, (y1 * width + x) * 4, width * 4):
                buf[at:at + (x1 - x) * 4] = colour * (x1 - x)

    fill(left_edge, top, right, bottom, VEIL)
    for char in countdown(left):
        for x, y, w, h in (SEGMENTS[name] for name in LIT[char]):
            fill(round(x0 + x * unit), round(y0 + y * unit),
                 round(x0 + (x + w) * unit), round(y0 + (y + h) * unit), WHITE)
        x0 += unit * ((THICK if char == ":" else DIGIT) + GAP)
    return left_edge, top, right - left_edge, bottom - top


class Overlay:
    """The picture on one compositor, the triangle or a freeze (`freeze()`): `start()` asks for it, `pump()` takes
    what the compositor says, which puts it on the screen (`shown`: when), gives it another size, for which it is
    drawn again, or takes it away (`closed`: its screen is gone), `count()` keeps a freeze's countdown; `leave()`
    hangs up. Its socket never blocks: a request waits in `outbox` until the socket takes it (`flush()`, again when
    the select says it is writable), and the picture is shown once the commit that draws it has gone out."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.setblocking(False)
        try:
            self.sock.connect(path)  # a Unix socket's: done at once, or EAGAIN when the queue is full
        except BlockingIOError:
            self.sock.close()
            raise Failure(f"the compositor at {path} accepts no connection") from None
        except OSError as e:
            self.sock.close()
            raise Failure(f"no compositor at {path}: {e.strerror}") from None
        self.last_id = DISPLAY
        self.inbox = b""
        self.outbox = []  # [bytes, its descriptors] the socket has not taken yet, oldest first
        self.hung_up = False
        self.drawn = False  # the commit that shows it is made, maybe not yet sent
        self.registry = self.listed = self.shm = self.surface = self.layer = None
        self.globals = {}  # interface -> (name, version)
        self.size = None  # (width, height), once the compositor has given it
        self.shown = None  # time.monotonic() once the commit that shows it has gone out
        self.closed = False
        self.until = None  # a freeze's end on time.monotonic(); None: the triangle alone
        self.counted = None  # the last countdown there was to show
        self.buffers = {}  # a freeze's buffers: id -> its pixels
        self.held = set()  # those of them the compositor has not released

    def new(self):
        self.last_id += 1
        return self.last_id

    def send(self, obj, opcode, payload=b"", fds=()):
        """A request, with copies of the descriptors it passes, after those queued: the socket gets what it takes
        now."""
        if self.hung_up:
            return
        self.outbox.append([message(obj, opcode, payload), [os.dup(fd) for fd in fds]])
        self.flush()

    def flush(self):
        """As much of the outbox as the socket takes, never waiting; a request's descriptors go with its first
        byte. The outbox sent to the last byte after the drawing's commit: the picture is shown. Emptied by a
        hang-up, it is not."""
        while self.outbox and not self.hung_up:
            data, fds = self.outbox[0]
            try:
                sent = socket.send_fds(self.sock, [data], fds) if fds else self.sock.send(data)
            except BlockingIOError:
                break
            except (BrokenPipeError, ConnectionResetError):
                self.hung_up = True  # as libwayland: what the compositor said before it hung up is still to be read
                self.drop()
                break
            for fd in fds:
                os.close(fd)
            if sent < len(data):
                self.outbox[0] = [data[sent:], []]
            else:
                self.outbox.pop(0)
        if self.drawn and not self.outbox and self.shown is None and not self.hung_up:
            self.shown = time.monotonic()

    def drop(self):
        """The outbox emptied unsent, its descriptors closed."""
        for _, fds in self.outbox:
            for fd in fds:
                os.close(fd)
        self.outbox = []

    def pump(self):
        """Read what the socket holds, at least one byte, and handle each whole event in it."""
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:  # nothing after all
            return
        except ConnectionResetError:
            data = b""
        if not data:
            raise Failure("the compositor closed the connection")
        self.inbox += data
        while len(self.inbox) >= 8:
            obj, word = struct.unpack_from("=II", self.inbox)
            size = word >> 16
            if size < 8:
                raise Failure(f"the compositor sent a message of {size} bytes")
            if len(self.inbox) < size:
                break
            payload, self.inbox = self.inbox[8:size], self.inbox[size:]
            self.handle(obj, word & 0xFFFF, payload)

    def handle(self, obj, opcode, payload):
        if obj == DISPLAY and opcode == 0:  # error(object, code, message)
            culprit, code = struct.unpack_from("=II", payload)
            raise Failure(f"the compositor says: {text(payload, 8)[0]} (object {culprit}, code {code})")
        if obj == self.registry and opcode == 0:  # global(name, interface, version)
            name = struct.unpack_from("=I", payload)[0]
            interface, at = text(payload, 4)
            self.globals[interface] = (name, struct.unpack_from("=I", payload, at)[0])
        elif obj == self.listed and opcode == 0:  # done: every global is said
            self.ask_surface()
        elif obj == self.layer and opcode == 0:  # configure(serial, width, height)
            serial, width, height = struct.unpack_from("=III", payload)
            self.send(self.layer, 6, uints(serial))  # ack_configure
            size = (width, height) if width and height else self.size  # 0: the client's own choice, what it has
            if size is None:
                raise Failure(f"the compositor gave the surface {width}x{height}")
            if size != self.size:
                self.size = size
                self.draw()
        elif obj == self.layer and opcode == 1:  # closed
            if self.shown is None:
                raise Failure("the compositor closed the surface before showing it")
            self.closed = True
        elif obj in self.buffers and opcode == 0:  # release
            self.held.discard(obj)

    def bind(self, interface):
        if interface not in self.globals:
            raise Failure(f"the compositor has no {interface}")
        name, version = self.globals[interface]
        if version < BIND[interface]:
            raise Failure(f"the compositor has {interface} version {version}, {BIND[interface]} needed")
        obj = self.new()
        self.send(self.registry, 0, uints(name) + string(interface) + uints(BIND[interface], obj))
        return obj

    def start(self):
        self.registry = self.new()
        self.send(DISPLAY, 1, uints(self.registry))  # get_registry
        self.listed = self.new()
        self.send(DISPLAY, 0, uints(self.listed))  # sync: done comes after the globals

    def ask_surface(self):
        compositor, self.shm, shell = (self.bind(interface) for interface in BIND)
        self.surface, region = self.new(), self.new()
        self.send(compositor, 0, uints(self.surface))  # create_surface
        self.send(compositor, 1, uints(region))  # create_region
        self.send(self.surface, 5, uints(region))  # set_input_region: empty, pads and keys go on to the game
        self.send(region, 0)  # destroy
        self.layer = self.new()
        self.send(shell, 0, uints(self.layer, self.surface, 0, OVERLAY_LAYER) + string(NAMESPACE))
        self.send(self.layer, 1, uints(ALL_EDGES))  # set_anchor
        self.send(self.layer, 0, uints(0, 0))  # set_size: the compositor's
        self.send(self.layer, 2, ints(-1))  # set_exclusive_zone: over panels too
        self.send(self.layer, 4, uints(0))  # set_keyboard_interactivity: none
        self.send(self.surface, 6)  # commit: the compositor configures the surface

    def new_buffers(self, count):
        """`count` buffers of the surface's size in one shm pool, all transparent: id -> its pixels."""
        width, height = self.size
        size = width * height * 4
        fd = os.memfd_create("ha-batocera-overlay", os.MFD_CLOEXEC)
        try:
            os.ftruncate(fd, size * count)
            pixels = memoryview(mmap.mmap(fd, size * count))
            pool = self.new()
            self.send(self.shm, 0, uints(pool) + ints(size * count), fds=[fd])  # create_pool
        finally:
            os.close(fd)
        buffers = {}
        for at in range(0, size * count, size):
            buffer = self.new()
            self.send(pool, 0, uints(buffer) + ints(at, width, height, width * 4) + uints(ARGB8888))
            buffers[buffer] = pixels[at:at + size]
        self.send(pool, 1)  # destroy: the buffers keep the memory
        return buffers

    def show(self, buffer, *damage):
        """The buffer on the surface, what it changes there given as x, y, width and height."""
        self.send(self.surface, 1, uints(buffer) + ints(0, 0))  # attach
        self.send(self.surface, 9, ints(*damage))  # damage_buffer
        self.drawn = True
        self.send(self.surface, 6)  # commit

    def draw(self):
        """The whole picture: the triangle, or a freeze, in two buffers for its countdown to go on in."""
        if self.until is None:
            [(buffer, pixels)] = self.new_buffers(1).items()
            draw_warning(pixels, *self.size)
        else:
            self.buffers = self.new_buffers(2)
            (buffer, pixels), (_, other) = self.buffers.items()
            draw_freeze(pixels, *self.size)
            other[:] = pixels
            left = self.until - time.monotonic()
            self.counted = countdown(left)
            draw_countdown(pixels, *self.size, left)
            self.held = {buffer}
        self.show(buffer, 0, 0, *self.size)

    def freeze(self, until):
        """A freeze up to `until` in place of what is shown, or of what was going to be."""
        self.until = until
        if self.size:
            self.draw()

    def count(self):
        """The countdown of the freeze shown, when it has changed: drawn on a buffer the compositor has released, and
        only the digits of the screen said changed. With both in use this second is not shown, and nothing waits."""
        left = self.until - time.monotonic()
        if not self.drawn or countdown(left) == self.counted:
            return
        self.counted = countdown(left)
        buffer = next((buffer for buffer in self.buffers if buffer not in self.held), None)
        if buffer:
            self.held.add(buffer)
            self.show(buffer, *draw_countdown(self.buffers[buffer], *self.size, left))

    def leave(self):
        """Hang up: the compositor destroys what was ours, the picture with it. Nothing to wait for; what was not
        sent goes."""
        self.drop()
        self.sock.close()


def command(line):
    """A line's command, (its name, its seconds): "warn <seconds>", "freeze <seconds>" or "clear" (None seconds).
    None for any other line."""
    words = line.split()
    if words == ["clear"]:
        return "clear", None
    if len(words) != 2 or words[0] not in ("warn", "freeze"):
        return None
    try:
        value = float(words[1])
    except ValueError:
        return None
    most = FREEZE_MAX if words[0] == "freeze" else sys.float_info.max
    return (words[0], value) if 0 < value <= most else None


def ends(asked, shown):
    """When the picture goes, for the last line obeyed, asked = (its command, its time.monotonic(), its seconds). A
    freeze that long after its line: the game goes on then, whenever the picture came. A warn that long after the
    commit that shows it, or after a later line. Not shown by then, the compositor had the line's whole time."""
    name, at, value = asked
    return (at if shown is None or name == "freeze" else max(at, shown)) + value


def pause(asked, shown):
    """The seconds until something is due: the picture's end, or before it a freeze's next whole second."""
    left = max(0.0, ends(asked, shown) - time.monotonic())
    return left - math.ceil(left) + 1 if asked[0] == "freeze" and left > 1 else left


def run():
    stdin = sys.stdin.fileno()
    overlay = asked = None
    pending = b""
    try:
        while True:
            timeout = None if asked is None else pause(asked, overlay.shown)
            writing = [overlay.sock] if overlay and overlay.outbox else []
            ready, writable, _ = select.select([stdin] + ([overlay.sock] if overlay else []), writing, [], timeout)
            if writable:
                overlay.flush()
            if overlay and overlay.sock in ready:
                overlay.pump()
                if overlay.closed:
                    return
            if stdin in ready:
                data = os.read(stdin, 4096)
                *lines, pending = (pending + data).split(b"\n")
                for line in lines:
                    line = line.decode(errors="replace")
                    name, value = command(line) or (None, None)
                    if name is None:
                        print(f"overlay: not a command: {line!r}", file=sys.stderr)
                        continue
                    if name == "clear":
                        return
                    if name == "warn" and asked and asked[0] == "freeze":
                        continue
                    if overlay is None:
                        overlay = Overlay(socket_path(os.environ))
                        overlay.start()
                    asked = (name, time.monotonic(), value)
                    if name == "freeze":
                        overlay.freeze(ends(asked, None))
                if not data:
                    return
            if asked is None:
                continue
            if time.monotonic() >= ends(asked, overlay.shown):
                if overlay.shown is None:
                    raise Failure(f"the compositor did not show the overlay in {asked[2]:g} s")
                return
            if asked[0] == "freeze":
                overlay.count()
    finally:
        if overlay:
            overlay.leave()


def main():
    try:
        run()
    except (Failure, OSError) as e:
        print(f"overlay: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
