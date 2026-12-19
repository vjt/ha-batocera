#!/usr/bin/env python3
"""overlay.py: a warning triangle over everything on the screen, fullscreen games included, taking no input.

    overlay.py    reads stdin. A line "warn <seconds>" shows the triangle for that long (the first one from the
                  moment it is on the screen, a later one from its own line); the compositor is reached at the first
                  one, and has that warn's seconds to let it show the triangle. Ends with status 0 when the time is
                  over, at EOF on stdin or when the compositor closes the surface; with status 1 and one line
                  "overlay: <why>" on stderr when it cannot draw, the compositor's silence included (at once when
                  its queue of connections is full). Any other line is said in one line on stderr. Nothing waits on
                  the compositor but the select on stdin and its socket: the socket never blocks, not to connect,
                  not to send.

A wlr-layer-shell surface on the overlay layer, its input region empty, drawn by hand into a shm buffer and spoken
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
DISPLAY = 1  # wl_display's object id; the client names the others from 2 up
BIND = {"wl_compositor": 4, "wl_shm": 1, "zwlr_layer_shell_v1": 1}  # the version bound; damage_buffer needs 4
OVERLAY_LAYER = 3
ALL_EDGES = 15  # top | bottom | left | right: the whole output
ARGB8888 = 0
NAMESPACE = "ha-batocera"


class Failure(Exception):
    """Why the triangle cannot be drawn."""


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


def draw_warning(buf, width, height):
    """The warning triangle, 0.55 of the height tall in the middle, into `buf`: width * height ARGB8888 pixels, all
    transparent. A pixel is a shape's when its centre is; every shape is symmetric about the vertical through the
    middle, so a shape's row is one slice."""
    H = 0.55 * height
    cx, top = width / 2, height / 2 - H / 2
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


class Overlay:
    """The triangle on one compositor: `start()` asks for it, `pump()` takes what the compositor says, which puts it
    on the screen (`shown`: when) or takes it away (`closed`); `leave()` hangs up. Its socket never blocks: a request
    waits in `outbox` until the socket takes it (`flush()`, again when the select says it is writable), and the
    triangle is shown once the commit that draws it has gone out."""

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
        self.shown = None  # time.monotonic() once the commit that shows it has gone out
        self.closed = False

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
        byte. The outbox sent to the last byte after the drawing's commit: the triangle is shown. Emptied by a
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
            if not self.drawn:
                self.draw(width, height)
        elif obj == self.layer and opcode == 1:  # closed
            if self.shown is None:
                raise Failure("the compositor closed the surface before showing it")
            self.closed = True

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

    def draw(self, width, height):
        if not (width and height):
            raise Failure(f"the compositor gave the surface {width}x{height}")
        size = width * height * 4
        fd = os.memfd_create("ha-batocera-overlay", os.MFD_CLOEXEC)
        try:
            os.ftruncate(fd, size)
            with mmap.mmap(fd, size) as pixels:
                draw_warning(pixels, width, height)
            pool = self.new()
            self.send(self.shm, 0, uints(pool) + ints(size), fds=[fd])  # create_pool
        finally:
            os.close(fd)
        buffer = self.new()
        self.send(pool, 0, uints(buffer) + ints(0, width, height, width * 4) + uints(ARGB8888))
        self.send(pool, 1)  # destroy: the buffer keeps the memory
        self.send(self.surface, 1, uints(buffer) + ints(0, 0))  # attach
        self.send(self.surface, 9, ints(0, 0, width, height))  # damage_buffer
        self.drawn = True
        self.send(self.surface, 6)  # commit

    def leave(self):
        """Hang up: the compositor destroys what was ours, the triangle with it. Nothing to wait for; what was not
        sent goes."""
        self.drop()
        self.sock.close()


def seconds(line):
    """The seconds of a "warn <seconds>" line, None for any other line."""
    words = line.split()
    if len(words) != 2 or words[0] != "warn":
        return None
    try:
        value = float(words[1])
    except ValueError:
        return None
    return value if 0 < value < math.inf else None


def ends(asked, shown):
    """When the triangle goes, for the last warn, asked = (its time.monotonic(), its seconds): that long after the
    commit that shows it, or after a later line. Not shown by then, the compositor had the warn's whole time."""
    at, warn = asked
    return (at if shown is None else max(at, shown)) + warn


def run():
    stdin = sys.stdin.fileno()
    overlay = asked = None
    pending = b""
    while True:
        timeout = None if asked is None else max(0.0, ends(asked, overlay.shown) - time.monotonic())
        writing = [overlay.sock] if overlay and overlay.outbox else []
        ready, writable, _ = select.select([stdin] + ([overlay.sock] if overlay else []), writing, [], timeout)
        if writable:
            overlay.flush()
        if overlay and overlay.sock in ready:
            overlay.pump()
            if overlay.closed:
                break
        if stdin in ready:
            data = os.read(stdin, 4096)
            *lines, pending = (pending + data).split(b"\n")
            for line in lines:
                line = line.decode(errors="replace")
                warn = seconds(line)
                if warn is None:
                    print(f"overlay: not a command: {line!r}", file=sys.stderr)
                    continue
                if overlay is None:
                    overlay = Overlay(socket_path(os.environ))
                    overlay.start()
                asked = (time.monotonic(), warn)
            if not data:
                break
        if asked and time.monotonic() >= ends(asked, overlay.shown):
            if overlay.shown is None:
                raise Failure(f"the compositor did not show the triangle in {asked[1]:g} s")
            break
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
