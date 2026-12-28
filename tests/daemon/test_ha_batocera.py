"""Tests for the Batocera-side daemon and hook. Standard library only:

    python3 -m unittest discover -s tests/daemon -v
"""

import base64
import gzip
import io
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

DAEMON = Path(__file__).resolve().parents[2] / "custom_components/batocera/daemon"
sys.path.insert(0, str(DAEMON))

import ha_batocera as hb  # noqa: E402

GAMELIST = """<?xml version="1.0"?>
<gameList>
  <game><path>./Sonic.zip</path><name>Sonic &amp; Knuckles</name>
    <image>./images/sonic-image.png</image>
    <thumbnail>./images/sonic-thumb.png</thumbnail></game>
  <game><path>./Multi/Disc.m3u</path><name>Multi Disc</name>
    <image>./images/multi.png</image></game>
  <game><path>./Bare.zip</path><name>Bare</name></game>
</gameList>
"""

# Folders as EmulationStation keeps them in a system's gamelist.xml.
FOLDERS = """<?xml version="1.0"?>
<gameList>
  <game><path>./Racing/Kart.zip</path><name>Kart</name></game>
  <folder><path>./Racing</path><name>Racing</name>
    <image>./images/racing-image.png</image>
    <thumbnail>./images/_folder-Racing.png</thumbnail></folder>
  <folder><path>./Fighting</path><image>./images/_folder-Fighting.png</image></folder>
  <folder><path>./Extra</path><image>{top}/images/_folder-Extra.png</image></folder>
  <folder><path>{top}/Extra/Demos</path><thumbnail>./images/_folder-Demos.png</thumbnail></folder>
  <folder><path>./Bare</path><name>Bare</name></folder>
  <folder><path>../snes/Racing</path><image>./images/elsewhere.png</image></folder>
  <folder><path>.</path><image>./images/top.png</image></folder>
  <folder><image>./images/nowhere.png</image></folder>
</gameList>
"""


def folder_tree(tmp, system="megadrive"):
    """A system's ROM folder under tmp/roms with FOLDERS as its gamelist and
    a picture for Racing, Extra and Extra/Demos (none for Fighting), and
    the games EmulationStation lists in it: one in Racing, one in
    Extra/Demos, one in Bare, one at the top."""
    top = tmp / "roms" / system
    (top / "images").mkdir(parents=True)
    (top / "gamelist.xml").write_text(FOLDERS.format(top=top))
    for name in ("Racing", "Extra", "Demos"):
        (top / "images" / f"_folder-{name}.png").write_bytes(b"\x89PNG " + name.encode())
    return top, [{"id": f"f{i}", "path": str(top / rom), "name": Path(rom).stem}
                 for i, rom in enumerate(["Racing/Kart.zip", "Extra/Demos/Demo.zip",
                                          "Bare/Alone.zip", "Top.zip"])]


# EmulationStation's answers, made up from its source: see the file's _note.
SYNTHETIC = json.loads(Path(__file__).with_name("es_synthetic.json").read_text())


class FakeEs:
    """EmulationStation's web API on a loopback port, answering from
    es_synthetic.json."""

    def __init__(self):
        self.running = None   # the running game's JSON, or None
        self.launched = []    # bodies of POST /launch
        self.quits = 0        # GET /quit
        self.quit_status = 200
        self.media = {}       # path -> bytes
        self.requests = []    # (method, path)
        self.raw = []         # paths as sent, quoted
        self.systems = SYNTHETIC["systems"]
        self.games = SYNTHETIC["games"]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.handle(self, None)

            def do_POST(self):
                fake.handle(self, self.rfile.read(int(self.headers.get("Content-Length", 0))))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def handle(self, handler, body):
        path = urllib.parse.unquote(handler.path)
        self.requests.append((handler.command, path))
        self.raw.append(handler.path)
        status, out = self.answer(handler.command, path, body)
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(out)))
        handler.end_headers()
        handler.wfile.write(out)

    def answer(self, method, path, body):
        if method == "POST":
            if path == "/launch":
                self.launched.append(body.decode())
                return 200, b""
            return 404, b""
        if path == "/quit":
            self.quits += 1
            return self.quit_status, b""
        if path == "/systems":
            return 200, json.dumps(self.systems).encode()
        if path == "/runningGame":
            if self.running:
                return 200, json.dumps(self.running).encode()
            return 201, b'{"msg":"NO GAME RUNNING"}'
        match = re.fullmatch(r"/systems/(.+)/games", path)
        if match and match[1] in self.games:
            return 200, json.dumps(self.games[match[1]]).encode()
        match = re.fullmatch(r"/systems/([^/]+)/games/([^/]+)", path)
        if match:
            for game in self.games.get(match[1], []):
                if game["id"] == match[2]:
                    return 200, json.dumps(game).encode()
        if path in self.media:
            return 200, self.media[path]
        return 404, b""


class Recorder:
    """Stands in for subprocess.run and records every command."""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, input=None, **kwargs):
        self.calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def published(self):
        out = []
        for cmd, data in self.calls:
            if cmd[0] == "mosquitto_pub":
                topic = cmd[cmd.index("-t") + 1]
                binary = any(t in topic for t in ("/cover", "/screen", "/live", "/catalog/system/",
                                                  "/catalog/logo/"))
                out.append((topic, data.decode() if data and not binary else data))
        return out


class FfmpegRecorder(Recorder):
    """Records like Recorder, but ffmpeg (nice or not) writes a fake JPEG."""

    def __call__(self, cmd, input=None, **kwargs):
        out = super().__call__(cmd, input, **kwargs)
        if "ffmpeg" in cmd[:4]:
            return subprocess.CompletedProcess(cmd, 0, b"\xff\xd8fake", b"")
        return out


class RealFfmpeg(Recorder):
    """Runs ffmpeg for real, records everything else."""

    def __call__(self, cmd, input=None, **kwargs):
        if "ffmpeg" in cmd[:4]:
            return subprocess.run(cmd, input=input, **kwargs)
        return super().__call__(cmd, input, **kwargs)


class ScreenRecorder(Recorder):
    """Records like Recorder, plus each command's environment. grim writes a
    fake PNG of self.frame, ffmpeg a fake JPEG of the PNG it reads; fail names
    the one that fails."""

    def __init__(self, frame=b"menu", fail=None):
        super().__init__()
        self.frame = frame
        self.fail = fail
        self.envs = []

    def __call__(self, cmd, input=None, **kwargs):
        out = super().__call__(cmd, input, **kwargs)
        self.envs.append(kwargs.get("env"))
        if self.fail in cmd[:4]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"failed to create display")
        if "grim" in cmd[:4]:
            return subprocess.CompletedProcess(cmd, 0, b"\x89PNG" + self.frame, b"")
        if "ffmpeg" in cmd[:4]:
            return subprocess.CompletedProcess(cmd, 0, b"\xff\xd8" + input[4:], b"")
        return out


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class ClockTest(unittest.TestCase):
    """The time of day can be set while the daemon runs, as by NTP on a box
    with a wrong clock: no delay moves with it. The other tests that wait
    move the uptime only, too, where nothing is told by the time of day."""

    def test_timers_run_on_the_uptime(self):
        day, up, ran = Clock(), Clock(100.0), []
        d = hb.Daemon("batocera/test", {}, run=Recorder(), now=day, uptime=up)
        d.at("x", 10, lambda: ran.append(up.t))
        for step in (3600, -7200):
            day.t += step
            d.run_timers()
            self.assertEqual((ran, d.timeout()), ([], 10), step)
        up.t += 10
        d.run_timers()
        self.assertEqual(ran, [110.0])

    def test_the_uptime(self):
        self.assertAlmostEqual(hb.uptime(), float(Path("/proc/uptime").read_text().split()[0]), delta=1)
        self.assertIs(hb.Daemon("batocera/test", {}).uptime, hb.uptime)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class VersionTest(unittest.TestCase):
    def test_daemon_knows_its_version(self):
        self.assertEqual(hb.VERSION, (DAEMON / "VERSION").read_text().strip())

    def test_matches_the_integration(self):
        # Home Assistant reinstalls the daemon when the box has another one.
        manifest = json.loads((DAEMON.parent / "manifest.json").read_text())
        self.assertEqual((DAEMON / "VERSION").read_text().strip(), manifest["version"])

    def test_get_script_fetches_this_version(self):
        tag = "v" + (DAEMON / "VERSION").read_text().strip()
        repo = DAEMON.parents[2]
        self.assertIn(f"\nTAG={tag}\n", (repo / "get.sh").read_text())
        self.assertIn(f"/ha-batocera/{tag}/get.sh", (repo / "README.md").read_text())


class InstallTest(unittest.TestCase):
    def test_what_the_daemon_imports_is_installed_before_it(self):
        script = (DAEMON / "install.sh").read_text()
        at = {name: script.index(f'install -m 755 "$SRC/{name}"') for name in ("mic.py", "overlay.py",
                                                                               "ha_batocera.py")}
        self.assertLess(max(at["mic.py"], at["overlay.py"]), at["ha_batocera.py"])


class StartTimeTest(TempDirTest):
    def test_a_command_name_of_any_bytes(self):
        (self.tmp / "77").mkdir()  # a process named "a) b" and two bytes that are not UTF-8
        (self.tmp / "77" / "stat").write_bytes(
            b"77 (a) b\xff\xfe) S 1 77 77 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 12345 1000 50\n")
        self.assertEqual(hb.starttime(77, self.tmp), "12345")
        self.assertIsNone(hb.starttime(78, self.tmp))  # gone


class DescendantsTest(TempDirTest):
    def test_a_name_cut_inside_a_character(self):
        script = self.tmp / ("a" * 14 + "\u00e9")  # the kernel keeps 15 bytes of a name: half of the last letter
        script.write_text("#!/bin/sh\nsleep 300 &\nwait\n")
        script.chmod(0o755)
        launcher = subprocess.Popen(["sh", "-c", '"$1"; :', "sh", str(script)], start_new_session=True)
        self.addCleanup(launcher.wait)
        self.addCleanup(os.killpg, launcher.pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while len(found := hb.descendants(launcher.pid)) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(found), 2)  # the script and its child
        self.assertEqual(Path(f"/proc/{found[0]}/comm").read_bytes(), b"a" * 14 + b"\xc3\n")


class GameIdTest(unittest.TestCase):
    def test_md5_of_the_path(self):
        # The same id names the game in the catalog and while it runs.
        self.assertEqual(hb.game_id("/userdata/roms/snes/Mario World.sfc"),
                         "636f37e368fb")
        self.assertEqual(hb.game_id("/userdata/roms/snes/./Mario World.sfc"),
                         hb.game_id("/userdata/roms/snes/Mario World.sfc"))


class ConfTest(TempDirTest):
    def test_read_conf(self):
        path = self.tmp / "conf"
        path.write_text("# comment\n\ndevice = arcade\ntopic_prefix=games\nnoise\n")
        self.assertEqual(hb.read_conf(path), {"device": "arcade", "topic_prefix": "games"})

    def test_missing_conf(self):
        self.assertEqual(hb.read_conf(self.tmp / "nope"), {})

    def test_conf_that_is_not_utf_8(self):
        path = self.tmp / "conf"
        path.write_bytes(b"HID_NAME=Pad \xff\xfe\nHID_UNIQ=x\n")
        self.assertEqual(hb.read_conf(path), {"HID_NAME": "Pad ��", "HID_UNIQ": "x"})

    def test_on_or_off(self):
        self.assertTrue(hb.conf_on({"wake_on_lan": "on"}, "wake_on_lan"))
        self.assertTrue(hb.conf_on({"wake_on_lan": "ON"}, "wake_on_lan"))
        self.assertFalse(hb.conf_on({"wake_on_lan": "off"}, "wake_on_lan"))
        self.assertFalse(hb.conf_on({}, "wake_on_lan"))  # off unless asked
        with self.assertLogs(hb.log, "WARNING"):
            self.assertFalse(hb.conf_on({"wake_on_lan": "yes please"}, "wake_on_lan"))


class GameInfoTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.system = self.tmp / "roms" / "megadrive"
        (self.system / "Multi").mkdir(parents=True)
        (self.system / "gamelist.xml").write_text(GAMELIST)

    def info(self, rom):
        return hb.game_info(str(self.system / rom), roms=self.tmp / "roms")

    def test_thumbnail_preferred(self):
        self.assertEqual(self.info("Sonic.zip"),
                         ("Sonic & Knuckles", str(self.system / "images/sonic-thumb.png")))

    def test_image_fallback_and_subfolder(self):
        self.assertEqual(self.info("Multi/Disc.m3u"),
                         ("Multi Disc", str(self.system / "images/multi.png")))

    def test_no_image(self):
        self.assertEqual(self.info("Bare.zip"), ("Bare", None))

    def test_unknown_rom_uses_file_name(self):
        self.assertEqual(self.info("Streets of Rage.zip"), ("Streets of Rage", None))

    def test_broken_gamelist(self):
        (self.system / "gamelist.xml").write_text("<gameList><game>")
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.info("Sonic.zip"), ("Sonic", None))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class CoverTest(TempDirTest):
    def test_downscales_to_jpeg(self):
        src = self.tmp / "big.png"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=1200x900", "-frames:v", "1", str(src)], check=True)
        jpeg = hb.make_cover(str(src))
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertLessEqual(len(jpeg), hb.COVER_MAX)
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", "-"], input=jpeg, capture_output=True, check=True)
        self.assertEqual(size.stdout.decode().strip(), "512,384")

    def test_small_image_not_upscaled(self):
        src = self.tmp / "small.png"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=200x100", "-frames:v", "1", str(src)], check=True)
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", "-"], input=hb.make_cover(str(src)),
                              capture_output=True, check=True)
        self.assertEqual(size.stdout.decode().strip(), "200,100")

    def test_missing_image(self):
        with self.assertLogs(hb.log, "WARNING"):
            self.assertIsNone(hb.make_cover(str(self.tmp / "nope.png")))


class ScreenTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def daemon(self, run):
        return hb.Daemon("batocera/test", {"XDG_CONFIG_HOME": "/x"}, run=run, now=self.clock,
                         uptime=self.clock)

    def screens(self, run):
        return [p for t, p in run.published() if t == "batocera/test/screen"]

    def test_grim_into_ffmpeg(self):
        run = ScreenRecorder()
        self.assertEqual(hb.grab_screen(run, {"XDG_CONFIG_HOME": "/x"}), b"\xff\xd8menu")
        (grim, _), (ffmpeg, png) = run.calls
        self.assertEqual(grim[:3], ["nice", "-n", "19"])
        self.assertEqual(grim[3], "grim")
        self.assertEqual(ffmpeg[3], "ffmpeg")
        self.assertEqual(png, b"\x89PNGmenu")
        # The compositor's defaults, and the rest of the environment.
        self.assertEqual(run.envs[0], {"WAYLAND_DISPLAY": "wayland-0",
                                       "XDG_RUNTIME_DIR": "/var/run", "XDG_CONFIG_HOME": "/x"})
        hb.grab_screen(run, {"WAYLAND_DISPLAY": "wayland-1"})
        self.assertEqual(run.envs[-1]["WAYLAND_DISPLAY"], "wayland-1")

    def test_grab_errors(self):
        for fail in ("grim", "ffmpeg"):
            with self.assertRaisesRegex(hb.ScreenError, f"^{fail}: rc 1 failed to create display"):
                hb.grab_screen(ScreenRecorder(fail=fail), {})

        def missing(cmd, **kwargs):
            raise FileNotFoundError(cmd[0])
        with self.assertRaisesRegex(hb.ScreenError, "^grim: "):
            hb.grab_screen(missing, {})
        with self.assertRaisesRegex(hb.ScreenError, "bytes"):
            hb.grab_screen(ScreenRecorder(frame=b"x" * hb.COVER_MAX), {})

    def test_publishes_only_changes(self):
        run = ScreenRecorder()
        d = self.daemon(run)
        d.screen()
        self.assertEqual(self.screens(run), [b"\xff\xd8menu"])
        self.assertEqual(d.timers["screen"][0], self.clock.t + hb.SCREEN_EVERY)
        d.screen()  # the same menu: nothing to send
        self.assertEqual(len(self.screens(run)), 1)
        run.frame = b"game"
        d.screen()
        self.assertEqual(self.screens(run), [b"\xff\xd8menu", b"\xff\xd8game"])
        self.assertIn("-r", run.calls[-1][0])  # retained

    def test_failure_clears_and_warns_once(self):
        run = ScreenRecorder()
        d = self.daemon(run)
        d.screen()
        run.fail = "grim"
        with self.assertLogs(hb.log, "INFO") as logs:
            d.screen()
            d.screen()
            run.fail = None
            d.screen()
        self.assertEqual(self.screens(run), [b"\xff\xd8menu", None, b"\xff\xd8menu"])
        self.assertEqual(logs.output, [
            "WARNING:ha-batocera:screenshot: grim: rc 1 failed to create display",
            "INFO:ha-batocera:screenshots work again",
        ])
        self.assertIn("screen", d.timers)  # it keeps trying

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_real_ffmpeg(self):
        tv = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                             "testsrc=size=1920x1080", "-frames:v", "1", "-f", "image2pipe",
                             "-c:v", "png", "-"], capture_output=True, check=True).stdout

        def grim_then_ffmpeg(cmd, input=None, **kwargs):
            if "grim" in cmd:
                return subprocess.CompletedProcess(cmd, 0, tv, b"")
            return subprocess.run(cmd, input=input, **kwargs)
        jpeg = hb.grab_screen(grim_then_ffmpeg)
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", "-"], input=jpeg, capture_output=True, check=True)
        self.assertEqual(size.stdout.decode().strip(), "640,360")


class LiveTest(unittest.TestCase):
    """The live screen: big and often, only while Home Assistant says someone
    watches, never retained."""

    def setUp(self):
        self.clock = Clock()
        self.run = ScreenRecorder()
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=self.clock)

    def lives(self):
        return [p for t, p in self.run.published() if t == "batocera/test/live"]

    def watch(self, payload):
        self.d.on_mqtt(f"batocera/test/watch {payload}".rstrip())

    def step(self, seconds):
        self.clock.t += seconds
        self.d.run_timers()

    def test_nothing_until_watched(self):
        self.d.live()
        self.assertEqual(self.run.calls, [])
        self.assertNotIn("live", self.d.timers)

    def test_watched_big_often_not_retained(self):
        self.watch("live")
        self.assertEqual(self.d.timers["live"][0], self.clock.t)  # the first frame at once
        self.d.run_timers()
        self.assertEqual(self.lives(), [b"\xff\xd8menu"])
        pub = self.run.calls[-1][0]
        self.assertNotIn("-r", pub)  # gone with the viewer, not left on the broker
        ffmpeg = next(cmd for cmd, _ in self.run.calls if "ffmpeg" in cmd[:4])
        self.assertIn(f"scale='min({hb.LIVE_WIDTH},iw)':-2", ffmpeg)
        self.assertEqual(self.d.timers["live"][0], self.clock.t + hb.LIVE_EVERY)
        self.assertNotIn("screen", self.d.timers)  # the preview is not touched

    def test_only_changes(self):
        self.watch("live")
        self.step(0)
        self.step(hb.LIVE_EVERY)  # the same menu: nothing to send
        self.assertEqual(len(self.lives()), 1)
        self.run.frame = b"game"
        self.step(hb.LIVE_EVERY)
        self.assertEqual(self.lives(), [b"\xff\xd8menu", b"\xff\xd8game"])

    def test_lease_runs_out(self):
        self.watch("live")
        self.step(0)
        self.step(hb.LIVE_LEASE - 1)
        self.assertIn("live", self.d.timers)
        grabs = len(self.run.calls)
        self.step(hb.LIVE_LEASE)  # nobody said it again: stop
        self.assertNotIn("live", self.d.timers)
        self.assertEqual(len(self.run.calls), grabs)

    def test_renewed_lease_goes_on(self):
        self.watch("live")
        self.step(0)
        self.clock.t += hb.LIVE_LEASE - 10
        self.watch("live")  # still watched
        self.assertNotEqual(self.d.timers["live"][0], self.clock.t)  # no extra frame
        self.step(hb.LIVE_EVERY)
        self.step(20)
        self.assertIn("live", self.d.timers)

    def test_off_stops_and_next_watch_sends_again(self):
        self.watch("live")
        self.step(0)
        self.watch("off")
        self.assertNotIn("live", self.d.timers)
        self.watch("live")
        self.step(0)  # the same menu, but a new viewer has not seen it
        self.assertEqual(self.lives(), [b"\xff\xd8menu", b"\xff\xd8menu"])

    def test_screenshots_off_means_no_live(self):
        d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=self.clock,
                      screen_every=0)
        d.on_mqtt("batocera/test/watch live")
        self.assertNotIn("live", d.timers)

    def test_failure_is_screen_s_to_tell(self):
        self.run.fail = "grim"
        self.watch("live")
        with self.assertNoLogs(hb.log, "WARNING"):
            self.step(0)
        self.assertEqual(self.lives(), [])
        self.assertIn("live", self.d.timers)  # it keeps trying while watched

    def test_subscribes_to_watch(self):
        with mock.patch.object(hb.subprocess, "Popen") as popen:
            self.d.spawn_sub()
        args = popen.call_args.args[0]
        topics = [args[i + 1] for i, a in enumerate(args) if a == "-t"]
        self.assertIn("batocera/test/watch", topics)


class Players:
    """Stands in for subprocess.Popen: each ffmpeg it starts has read its
    stdin, and plays on until its poll() says how it ended."""

    def __init__(self):
        self.started = []

    def __call__(self, cmd, stdin=None, stderr=None, env=None, **kwargs):
        player = mock.Mock(cmd=cmd, audio=stdin.read(), errors=stderr, env=env)
        player.poll.return_value = None
        self.started.append(player)
        return player


class SayTest(unittest.TestCase):
    """A sentence from Home Assistant, played by ffmpeg on the box's audio
    output while the daemon goes on."""

    def setUp(self):
        self.run = Recorder()
        self.d = hb.Daemon("batocera/test", {"XDG_CONFIG_HOME": "/x"}, run=self.run, now=Clock(),
                           uptime=Clock())
        self.players = Players()
        self.addCleanup(self.hush)

    def hush(self):
        if self.d.saying:  # a fake player, left playing: nothing else closes its stderr
            self.d.saying[1].close()

    def line(self, audio):
        return "batocera/test/say " + json.dumps({"audio": base64.b64encode(audio).decode()})

    def say(self, audio):
        with mock.patch.object(hb.subprocess, "Popen", self.players):
            self.d.on_mqtt(self.line(audio))

    def test_subscribes_to_say(self):
        with mock.patch.object(hb.subprocess, "Popen") as popen:
            self.d.spawn_sub()
        args = popen.call_args.args[0]
        topics = [args[i + 1] for i, a in enumerate(args) if a == "-t"]
        self.assertIn("batocera/test/say", topics)

    def test_plays_what_it_gets(self):
        with self.assertLogs(hb.log, "INFO"):
            self.say(b"ID3 an mp3")
        [player] = self.players.started
        self.assertEqual(player.cmd, ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "mp3",
                                      "-i", "-", "-f", "alsa", "default"])
        self.assertEqual(player.audio, b"ID3 an mp3")
        # Batocera's audio server, and the rest of the environment.
        self.assertEqual(player.env["XDG_RUNTIME_DIR"], "/var/run")
        self.assertEqual(player.env["XDG_CONFIG_HOME"], "/x")
        player.wait.assert_not_called()  # the daemon goes on meanwhile
        self.assertEqual(self.run.calls, [])

    def test_drops_what_is_no_sentence(self):
        with self.assertLogs(hb.log, "WARNING") as logs, \
                mock.patch.object(hb.subprocess, "Popen", self.players):
            for payload in ("not json", "[1]", '{"sound": "QQ=="}', '{"audio": 5}',
                            '{"audio": "not base64!"}', '{"audio": ""}'):
                self.d.on_mqtt("batocera/test/say " + payload)
            self.d.on_mqtt(self.line(b"x" * (hb.SAY_MAX + 1)))
        self.assertEqual(len(logs.output), 7)
        self.assertEqual(self.players.started, [])
        with self.assertLogs(hb.log, "INFO"):
            self.say(b"x" * hb.SAY_MAX)
        self.assertEqual(len(self.players.started[0].audio), hb.SAY_MAX)

    def test_a_new_one_ends_the_one_playing(self):
        with self.assertLogs(hb.log, "INFO"):
            self.say(b"first")
            self.say(b"second")
        first, second = self.players.started
        first.kill.assert_called_once()
        first.wait.assert_called_once()
        second.kill.assert_not_called()
        self.assertIs(self.d.saying[0], second)

    def test_a_failed_player_is_logged(self):
        with self.assertLogs(hb.log, "INFO"):
            self.say(b"words")
        [player] = self.players.started
        with self.assertNoLogs(hb.log, "WARNING"):
            self.d.tick()  # still playing
        self.assertIsNotNone(self.d.saying)
        player.errors.write(b"Connection refused\n")
        player.poll.return_value = 1
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.tick()
        self.assertEqual(logs.output, ["WARNING:ha-batocera:say: ffmpeg: rc 1 Connection refused"])
        self.assertIsNone(self.d.saying)

        with self.assertLogs(hb.log, "INFO"):
            self.say(b"more words")
        self.players.started[-1].poll.return_value = 0
        with self.assertNoLogs(hb.log, "WARNING"):
            self.d.tick()
        self.assertIsNone(self.d.saying)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_real_ffmpeg_reads_the_mp3(self):
        mp3 = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                              "sine=duration=0.2", "-f", "mp3", "-"],
                             capture_output=True, check=True).stdout
        # Decoded as on the box, but to nowhere: there is no audio server here.
        with mock.patch.object(hb, "SAY", hb.SAY[:-3] + ["-f", "null", "-"]):
            with self.assertLogs(hb.log, "INFO"):
                self.d.on_mqtt(self.line(mp3))
            self.assertEqual(self.d.saying[0].wait(timeout=20), 0)
            with self.assertNoLogs(hb.log, "WARNING"):
                self.d.tick()
            with self.assertLogs(hb.log, "INFO"):
                self.d.on_mqtt(self.line(b"not an mp3"))
            self.assertNotEqual(self.d.saying[0].wait(timeout=20), 0)
            with self.assertLogs(hb.log, "WARNING") as logs:
                self.d.tick()
        self.assertRegex(logs.output[0], "^WARNING:ha-batocera:say: ffmpeg: rc [0-9]+ ")
        self.assertIn("Invalid data", logs.output[0])


GREY, OTHER = "0c:27:56:26:bd:cb", "d4:2f:4b:a5:47:d6"
BLUETOOTH = "0005:0000054C:00000CE6"  # a DualSense's HID_ID, as joker's uevent has it
MIC = '{"pads":["0c:27:56:26:bd:cb"],"threshold":-25,"need":8,"window":12}'  # «Shared protocol»
OFF = b"".join(hb.mic.mic_report(seq, 0x02) for seq in range(3))  # the microphone off, three times


def pad_tree(hidraw, n, mac, battery=95, hid_id=BLUETOOTH):
    """hidraw<n> under hidraw as the kernel shows a pad: its uevent as
    joker's, and its battery unless None."""
    device = hidraw / f"hidraw{n}" / "device"
    device.mkdir(parents=True)
    (device / "uevent").write_text(
        f"DRIVER=playstation\nHID_ID={hid_id}\nHID_NAME=DualSense Wireless Controller\n"
        f"HID_PHYS=18:69:45:f3:48:28\nHID_UNIQ={mac}\nMODALIAS=hid:b0005g0000v0000054Cp00000CE6\n")
    if battery is not None:
        supply = device / "power_supply" / f"ps-controller-battery-{mac}"
        supply.mkdir(parents=True)
        (supply / "capacity").write_text(f"{battery}\n")


def fd_entry(proc, pid, fd, link, device, inode):
    """<proc>/<pid>/fd/<fd> as the kernel shows a descriptor: a link to link,
    its fdinfo (mnt_id, and ino unless inode is None) and, in the pid's
    mountinfo, a mount of the filesystem whose st_dev is device."""
    base = proc / str(pid)
    (base / "fd").mkdir(parents=True, exist_ok=True)
    (base / "fdinfo").mkdir(exist_ok=True)
    (base / "fd" / str(fd)).symlink_to(link)
    mountinfo = base / "mountinfo"
    lines = mountinfo.read_text().splitlines() if mountinfo.exists() else []
    mounts = {line.split()[2]: line.split()[0] for line in lines}  # major:minor -> mount id
    number = f"{os.major(device)}:{os.minor(device)}"
    if number not in mounts:
        mounts[number] = str(20 + len(lines))
        lines.append(f"{mounts[number]} 1 {number} / /mnt/{len(lines)} rw,relatime shared:1 - tmpfs tmpfs rw")
        mountinfo.write_text("\n".join(lines) + "\n")
    (base / "fdinfo" / str(fd)).write_text(f"pos:\t0\nflags:\t0100002\nmnt_id:\t{mounts[number]}\n"
                                           + ("" if inode is None else f"ino:\t{inode}\n"))


def holder_link(proc, pid, node, fd=3, via=None):
    """<proc>/<pid>/fd/<fd>: a process holding node open, by its path or
    by via (the same node seen through a chroot's /dev)."""
    st = os.stat(node)
    fd_entry(proc, pid, fd, via or node, st.st_dev, st.st_ino)


class Readers:
    """Stands in for Daemon.spawn_reader and records the nodes. Each reader
    runs (pid 4242, poll None) until ended and says nothing: its stdout is a
    pipe nobody writes to. Hung up, or at the test's end, its read_mic
    thread reads the end, says goodbye and closes it. Set fail to what
    starting one raises."""

    def __init__(self):
        self.nodes = []
        self.started = []  # (reader, its stderr file)
        self.feeds = {}    # reader -> the write end of its stdout
        self.fail = None   # what starting one raises

    def __call__(self, node):
        if self.fail:
            raise self.fail
        out, feed = os.pipe()
        reader = mock.Mock(pid=4242, args=[sys.executable, str(hb.MIC), node],
                           stdout=os.fdopen(out, "rb", buffering=0))
        reader.poll.return_value = None
        reader.wait.return_value = 0
        errors = io.BytesIO()
        self.nodes.append(node)
        self.started.append((reader, errors))
        self.feeds[reader] = feed
        return reader, errors

    def hang_up(self, reader):
        os.close(self.feeds.pop(reader))

    def close(self):
        for reader in list(self.feeds):
            self.hang_up(reader)


class Overlays:
    """Stands in for Daemon.spawn_overlay. Each overlay runs (poll None)
    until the test says how it ended; what is written to any stdin is in
    written, in order. Set fail to what starting one raises."""

    def __init__(self):
        self.started = []  # (overlay, its stderr file)
        self.written = []
        self.fail = None

    def __call__(self):
        if self.fail:
            raise self.fail
        overlay = mock.Mock()
        overlay.poll.return_value = None
        overlay.stdin.write.side_effect = lambda data: self.written.append(data) or len(data)
        errors = io.BytesIO()
        self.started.append((overlay, errors))
        return overlay, errors


class MicCase(TempDirTest):
    """A daemon over fake pads (hidraw, and their nodes under dev),
    processes (proc) and the mute button's parameter, its readers faked. A
    node is a plain file. No tests of its own: those that need it derive
    from it."""

    def setUp(self):
        super().setUp()
        self.hidraw, self.dev, self.proc = self.tmp / "hidraw", self.tmp / "dev", self.tmp / "proc"
        for tree in (self.hidraw, self.dev, self.proc):
            tree.mkdir()
        self.param, self.kept = self.tmp / "param", self.tmp / "mute"
        self.param.write_text("N\n")
        self.run = Recorder()
        self.clock = Clock()
        self.d = self.daemon()
        self.readers = self.d.spawn_reader = Readers()
        self.addCleanup(self.readers.close)

    def daemon(self):
        return hb.Daemon("batocera/test", {}, run=self.run, now=self.clock, uptime=self.clock, hidraw=self.hidraw,
                         mute_param=self.param, mute_kept=self.kept, proc=self.proc, dev=self.dev)

    def node(self, n):
        return str(self.dev / f"hidraw{n}")

    def pad(self, n, mac, battery=95, hid_id=BLUETOOTH):
        pad_tree(self.hidraw, n, mac, battery, hid_id)
        Path(self.node(n)).touch()

    def holder(self, pid, node, fd=3, via=None):
        holder_link(self.proc, pid, node, fd, via)

    def mic(self, **over):
        self.d.on_mqtt("batocera/test/mic " + json.dumps({**json.loads(MIC), **over}))

    def mic_states(self):
        return [json.loads(p) for t, p in self.run.published() if t == "batocera/test/mic_state"]

    def state(self):
        return self.mic_states()[-1]

    def state_of(self, pad=GREY):
        return next(p["state"] for p in self.state()["pads"] if p["id"] == pad)

    def step(self, seconds):
        self.clock.t += seconds
        self.d.run_timers()

    def listen(self):
        """GREY on hidraw2, named: its reader, listening."""
        self.pad(2, GREY)
        with self.assertLogs(hb.log, "INFO"):
            self.mic()
        self.assertEqual(self.state_of(), "listening")
        return self.readers.started[-1][0]

    def hear(self, db, pad=GREY, times=1):
        """A second of the pad's reader at db dBFS RMS, times over."""
        for _ in range(times):
            self.clock.t += 1
            self.d.on_mic((pad, self.d.readers[pad][0], f"{db:.1f} -3.0 99 0 0 0"))

    def yells(self):
        return [p for t, p in self.run.published() if t == "batocera/test/yell"]


class MicTest(MicCase):
    """The pads Home Assistant names listen, one mic.py each, while the
    driver is proven to ignore their microphone and nobody else reads them."""

    def setUp(self):
        super().setUp()
        self.d.now = Clock()  # the time of day stands still: nothing here goes by it

    def test_subscribes_to_mic(self):
        with mock.patch.object(hb.subprocess, "Popen") as popen:
            self.d.spawn_sub()
        args = popen.call_args.args[0]
        topics = [args[i + 1] for i, a in enumerate(args) if a == "-t"]
        self.assertIn("batocera/test/mic", topics)

    def test_pads(self):
        self.pad(2, GREY.upper())  # the id is lower case
        self.pad(3, OTHER, hid_id="0003:0000054C:00000CE6")  # on USB
        keyboard = self.hidraw / "hidraw4" / "device"
        keyboard.mkdir(parents=True)
        (keyboard / "uevent").write_text("DRIVER=hid-generic\nHID_ID=0003:0000046D:0000C31C\n"
                                         "HID_NAME=Logitech USB Keyboard\nHID_UNIQ=\n")
        (self.hidraw / "hidraw5" / "device").mkdir(parents=True)  # no uevent
        self.assertEqual(hb.pads(self.hidraw),
                         {GREY: hb.Pad("/dev/hidraw2", "DualSense Wireless Controller", 95)})
        shutil.rmtree(self.hidraw / "hidraw2" / "device" / "power_supply")
        self.assertIsNone(hb.pads(self.hidraw)[GREY].battery)
        self.assertEqual(hb.pads(self.tmp / "nowhere"), {})

    def test_a_device_name_that_is_not_utf_8(self):
        self.pad(2, GREY)
        keyboard = self.hidraw / "hidraw4" / "device"
        keyboard.mkdir(parents=True)
        (keyboard / "uevent").write_bytes(b"HID_ID=0003:0000046D:0000C31C\nHID_NAME=Cl\xe9 USB\nHID_UNIQ=\n")
        self.d.mic_scan()  # on every box, every PADS_EVERY s, the microphone on or off
        self.assertEqual(self.state_of(), "off")
        self.assertEqual(self.d.timers["mic"][0], self.clock.t + hb.PADS_EVERY)

    def test_hidraw_holders(self):
        self.pad(2, GREY)
        self.pad(3, OTHER)
        (self.dev / "null").touch()
        self.holder(101, self.node(2))
        self.holder(102, self.dev / "null", fd=0)
        self.holder(102, self.node(3), fd=4)
        self.holder("self", self.node(2))
        (self.proc / "103").mkdir()  # no fd: gone meanwhile
        nodes = [self.node(2), self.node(3)]
        self.assertEqual(hb.hidraw_holders(nodes, self.proc), {self.node(2): {101}, self.node(3): {102}})
        self.assertEqual(hb.hidraw_holders([self.node(2)], self.proc), {self.node(2): {101}})
        self.assertEqual(hb.hidraw_holders([self.dev / "hidraw9"], self.proc), {})  # its pad gone

    def test_a_pad_held_through_another_path_is_busy(self):
        self.pad(2, GREY)
        # An emulator in a chroot, the box's /dev bound in it: the same
        # inode, by another path.
        self.holder(900, self.node(2), via=self.tmp / "chroot" / "dev" / "hidraw2")
        self.mic()
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.state_of(), "busy")

    def test_the_same_inode_number_on_another_filesystem_holds_nothing(self):
        self.pad(2, GREY)
        node = os.stat(self.node(2))
        other = os.makedev(os.major(node.st_dev), os.minor(node.st_dev) + 1)
        fd_entry(self.proc, 900, 3, self.tmp / "elsewhere" / "file", other, node.st_ino)
        self.assertEqual(hb.hidraw_holders([self.node(2)], self.proc), {})

    def test_a_pad_held_in_a_container_by_its_name_is_busy(self):
        self.pad(2, GREY)
        node = os.stat(self.node(2))
        # Docker's --device: a node of its own, made with mknod on the
        # container's /dev (another mount, another inode), by the same name.
        other = os.makedev(os.major(node.st_dev), os.minor(node.st_dev) + 1)
        fd_entry(self.proc, 900, 3, self.node(2), other, node.st_ino + 1)
        self.mic()
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.state_of(), "busy")

    def test_a_kernel_without_ino_in_fdinfo_compares_the_links(self):
        self.pad(2, GREY)
        node = os.stat(self.node(2))
        fd_entry(self.proc, 900, 3, self.node(2), node.st_dev, None)
        fd_entry(self.proc, 901, 3, self.tmp / "chroot" / "dev" / "hidraw2", node.st_dev, None)
        self.assertEqual(hb.hidraw_holders([self.node(2)], self.proc), {self.node(2): {900}})

    def test_what_goes_away_meanwhile_holds_nothing(self):
        self.pad(2, GREY)
        bound = self.tmp / "chroot" / "dev" / "hidraw2"  # by another path: told by the inode alone
        self.holder(900, self.node(2), via=bound)
        (self.proc / "900" / "fdinfo" / "3").unlink()  # the descriptor closed after its link was read
        self.holder(901, self.node(2), via=bound)
        (self.proc / "901" / "mountinfo").unlink()  # the process gone after its descriptors were read
        self.holder(902, self.node(2), via=bound)
        self.assertEqual(hb.hidraw_holders([self.node(2)], self.proc), {self.node(2): {902}})

    def test_no_descriptor_is_followed_to_its_file(self):
        self.pad(2, GREY)
        (self.dev / "null").touch()
        self.holder(900, self.node(2))
        self.holder(900, self.dev / "null", fd=4)
        stat = os.stat

        def own_nodes_only(path, *args, **kwargs):  # what a descriptor has open may be on a hung mount
            self.assertNotIn(str(self.proc), str(path))
            return stat(path, *args, **kwargs)
        with mock.patch.object(hb.os, "stat", own_nodes_only):
            self.assertEqual(hb.hidraw_holders([self.node(2)], self.proc), {self.node(2): {900}})

    def unseen(self, pid):
        """os.listdir, but the descriptors of pid cannot be seen (EACCES)."""
        listdir = os.listdir

        def unseen(path):
            if Path(path) == self.proc / str(pid) / "fd":
                raise PermissionError(13, "Permission denied", str(path))
            return listdir(path)
        return mock.patch.object(hb.os, "listdir", unseen)

    def test_holders_that_cannot_be_seen(self):
        self.pad(2, GREY)
        self.pad(3, OTHER)
        self.holder(101, self.node(2))
        self.holder(102, self.node(2))
        nodes = [self.node(2), self.node(3)]
        with self.unseen(102):
            with mock.patch.object(hb.os, "geteuid", return_value=0), \
                    self.assertLogs(hb.log, "DEBUG") as logs:  # root sees all but what an LSM hides
                self.assertEqual(hb.hidraw_holders(nodes, self.proc), {self.node(2): {101}})
            self.assertEqual(logs.output, [
                "DEBUG:ha-batocera:the descriptors of 102 cannot be seen: taken for no holder"])
            with mock.patch.object(hb.os, "geteuid", return_value=1000):  # not root: unknown is held
                self.assertEqual(hb.hidraw_holders(nodes, self.proc),
                                 {self.node(2): {101, 102}, self.node(3): {102}})

    def test_the_driver_s_proof_is_mic_py_s(self):
        self.assertEqual(hb.MUTE_PARAM, Path(hb.mic.MUTE_PARAM))
        self.assertEqual(hb.Daemon("batocera/test", {}).mute_param, hb.MUTE_PARAM)

    def test_mic_config(self):
        self.assertEqual(hb.mic_config(MIC), json.loads(MIC))
        with self.assertNoLogs(hb.log):
            self.assertIsNone(hb.mic_config(""))
            self.assertIsNone(hb.mic_config("(null)"))  # mosquitto_sub's empty payload
        bad = ["not json", "[]"] + [json.dumps({**json.loads(MIC), **over}) for over in (
            {"pads": GREY}, {"pads": [GREY, "x"]}, {"need": 13}, {"window": 0}, {"window": 61},
            {"threshold": True}, {"threshold": 5})]
        with self.assertLogs(hb.log, "WARNING") as logs:
            for payload in bad:
                self.assertIsNone(hb.mic_config(payload), payload)
        self.assertEqual(len(logs.output), len(bad))

    def test_a_reader_is_mic_py_on_the_node(self):
        self.assertTrue(hb.MIC.is_file())
        with mock.patch.object(hb.subprocess, "Popen") as popen:
            reader, errors = hb.Daemon.spawn_reader(self.d, "/dev/hidraw2")
        errors.close()
        self.assertIs(reader, popen.return_value)
        self.assertEqual(popen.call_args.args[0], [sys.executable, str(hb.MIC), "/dev/hidraw2"])
        self.assertEqual(popen.call_args.kwargs, {"stdin": subprocess.DEVNULL,
                                                  "stdout": subprocess.PIPE, "stderr": errors,
                                                  "env": self.d.env})

    def test_a_reader_that_cannot_be_spawned_leaves_no_file_open(self):
        errors = mock.Mock()
        with mock.patch.object(hb.tempfile, "TemporaryFile", return_value=errors), \
                mock.patch.object(hb.subprocess, "Popen", side_effect=OSError(12, "Cannot allocate memory")):
            with self.assertRaises(OSError):
                hb.Daemon.spawn_reader(self.d, "/dev/hidraw2")
        errors.close.assert_called_once()

    def test_a_reader_that_cannot_start_is_failed_then_tried_again(self):
        self.pad(2, GREY)
        self.readers.fail = OSError(24, "Too many open files")
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.mic()
        self.assertEqual(logs.output, [f"WARNING:ha-batocera:reader of {GREY} could not start: "
                                       "[Errno 24] Too many open files"])
        self.assertEqual(self.d.readers, {})
        self.assertEqual(self.state_of(), "failed")
        self.assertEqual(self.param.read_text(), "Y")  # the switch is on: no reader, but no button either
        with self.assertNoLogs(hb.log):
            self.step(hb.MIC_SCAN)  # not again before MIC_RETRY
        self.assertEqual(self.state_of(), "failed")
        self.readers.fail = None
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_RETRY)
        self.assertEqual(self.readers.nodes, [self.node(2)])
        self.assertEqual(self.state_of(), "listening")

    def test_reports_the_pads_while_off(self):
        self.pad(2, GREY)
        self.d.mic_scan()
        self.assertEqual(self.state(), {"driver": "ok", "opus": True, "pads": [
            {"id": GREY, "name": "DualSense Wireless Controller", "battery": 95, "state": "off"}]})
        [pub] = [cmd for cmd, _ in self.run.calls if "batocera/test/mic_state" in cmd]
        self.assertIn("-r", pub)
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.d.timers["mic"][0], self.clock.t + hb.PADS_EVERY)
        self.d.mic_scan()
        self.assertEqual(len(self.mic_states()), 1)

    def test_listens_to_the_pads_named(self):
        self.pad(2, GREY)
        with self.assertLogs(hb.log, "INFO") as logs:
            self.mic()
        self.assertEqual(logs.output,
                         [f"INFO:ha-batocera:reader of {GREY} started on {self.node(2)}"])
        self.assertEqual(self.readers.nodes, [self.node(2)])
        self.assertEqual(self.state_of(), "listening")
        self.assertEqual(self.param.read_text(), "Y")  # the mute button does nothing
        self.assertEqual(self.kept.read_text(), "N\n")  # what it was, beyond this daemon's life
        self.assertEqual(self.d.timers["mic"][0], self.clock.t + hb.MIC_SCAN)
        with self.assertNoLogs(hb.log):
            self.mic()
        self.assertEqual(self.readers.nodes, [self.node(2)])

    def test_off_ends_the_readers_and_restores_the_button(self):
        reader = self.listen()
        node = Path(self.node(2))
        node.touch()
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.on_mqtt("batocera/test/mic (null)")
        self.assertEqual(logs.output, [f"INFO:ha-batocera:reader of {GREY} ended (off): rc 0"])
        reader.terminate.assert_called_once()
        self.assertEqual(node.read_bytes(), b"")  # status 0: it turned the microphone off itself
        self.assertEqual(self.state_of(), "off")
        self.assertEqual(self.param.read_text(), "N\n")
        self.assertFalse(self.kept.exists())

    def test_the_button_does_nothing_while_the_pads_are_away(self):
        # A press between a pad's return and its reader's start would mute it
        # with a button that then does nothing: muted for good.
        self.mic()
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.param.read_text(), "Y")
        self.d.on_mqtt("batocera/test/mic (null)")
        self.assertEqual(self.param.read_text(), "N\n")
        self.assertFalse(self.kept.exists())

    def test_the_button_works_where_no_microphone_can_listen(self):
        self.d.opus = False
        self.pad(2, GREY)
        self.mic()
        self.assertEqual(self.state_of(), "failed")
        self.assertEqual(self.param.read_text(), "N\n")

    def test_a_crash_leaves_the_button_s_value_to_the_next_daemon(self):
        self.listen()
        # Killed or crashed: no mic_end, the parameter stays Y. The next one
        # puts back what was there before, not the Y it finds.
        with mock.patch.object(hb, "running_launcher", return_value=None):
            self.daemon().boot()
        self.assertEqual(self.param.read_text(), "N\n")
        self.assertFalse(self.kept.exists())

    def test_a_reader_that_does_not_end_is_killed(self):
        reader = self.listen()
        node = Path(self.node(2))
        node.touch()
        reader.wait.side_effect = [subprocess.TimeoutExpired("mic.py", hb.READER_GRACE), -9]
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/mic (null)")
        self.assertEqual(reader.wait.call_args_list[0], mock.call(timeout=hb.READER_GRACE))
        reader.kill.assert_called_once()
        self.assertEqual(self.d.readers, {})
        self.assertEqual(node.read_bytes(), OFF)  # killed, it could not: the daemon did

    def test_a_reader_dead_before_it_is_ended_gets_the_off_report(self):
        reader = self.listen()
        node = Path(self.node(2))
        node.touch()
        reader.wait.return_value = -11  # dead by itself, its goodbye not yet heard
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/mic (null)")
        reader.kill.assert_not_called()
        self.assertEqual(node.read_bytes(), OFF)
        with self.assertNoLogs(hb.log):
            self.d.mic_gone((GREY, reader))  # the goodbye, of a reader no longer the pad's: dropped
        self.assertEqual(node.read_bytes(), OFF)

    def test_a_stock_driver_gets_no_off_report(self):
        reader = self.listen()
        node = Path(self.node(2))
        node.touch()
        self.param.unlink()  # the patched driver gone
        reader.wait.side_effect = [subprocess.TimeoutExpired("mic.py", hb.READER_GRACE), -9]
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        reader.kill.assert_called_once()
        self.assertEqual(self.state_of(), "off")
        self.assertEqual(node.read_bytes(), b"")

    def test_stock_driver_sends_nothing(self):
        self.param.unlink()
        self.pad(2, GREY)
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.mic()
            self.step(hb.MIC_SCAN)
            self.step(hb.MIC_SCAN)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.state()["driver"], "stock")
        self.assertEqual(self.state_of(), "off")
        self.assertFalse(self.param.exists())

    def test_a_pad_that_goes_and_comes_back_on_another_node(self):
        reader = self.listen()
        Path(self.node(2)).touch()  # a node that is no longer the pad's: nothing goes to it
        shutil.rmtree(self.hidraw / "hidraw2")
        reader.wait.return_value = 1
        self.readers.started[0][1].write(b"mic: the pad is gone\n")
        self.readers.hang_up(reader)
        goodbye = self.d.inbox.get(timeout=10)
        self.assertEqual(goodbye, (self.d.mic_gone, (GREY, reader)))
        with self.assertLogs(hb.log, "WARNING"):
            goodbye[0](goodbye[1])
        self.assertEqual(self.state()["pads"], [
            {"id": GREY, "name": "", "battery": None, "state": "absent"}])
        self.assertEqual(Path(self.node(2)).read_bytes(), b"")
        for _ in range(3):
            self.step(hb.MIC_SCAN)
        self.assertEqual(self.param.read_text(), "Y")  # no press can mute it as it comes back
        self.assertEqual(self.readers.nodes, [self.node(2)])
        self.pad(5, GREY)
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        self.assertEqual(self.readers.nodes, [self.node(2), self.node(5)])
        self.assertEqual(self.state_of(), "listening")

    def test_off_ends_the_reader_of_a_pad_already_gone(self):
        reader = self.listen()
        shutil.rmtree(self.hidraw / "hidraw2")  # gone, and its reader has not said so yet
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.on_mqtt("batocera/test/mic (null)")
        self.assertEqual(logs.output, [f"INFO:ha-batocera:reader of {GREY} ended (absent): rc 0"])
        reader.terminate.assert_called_once()
        self.assertEqual(self.d.readers, {})
        self.assertEqual(self.param.read_text(), "N\n")
        with self.assertNoLogs(hb.log):
            self.d.on_mic((GREY, reader, "-15.0 -3.0 99 0 0 0"))  # its last line, queued meanwhile

    def test_another_reader_of_the_hidraw_ends_ours(self):
        first = self.listen()
        self.holder(4242, self.node(2))  # its own reader
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "listening")
        self.holder(900, self.node(2))
        with self.assertLogs(hb.log, "INFO") as logs:
            self.step(hb.MIC_SCAN)
        self.assertEqual(logs.output, [f"INFO:ha-batocera:reader of {GREY} ended (busy): rc 0"])
        first.terminate.assert_called_once()
        self.assertEqual(self.state_of(), "busy")
        self.step(hb.MIC_SCAN)  # still held: no reader starts
        self.assertEqual(len(self.readers.nodes), 1)
        self.assertEqual(self.state_of(), "busy")
        shutil.rmtree(self.proc / "900")
        shutil.rmtree(self.proc / "4242")  # gone with the reader that was ended
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        self.assertEqual(len(self.readers.nodes), 2)
        self.assertEqual(self.state_of(), "listening")

    def test_a_pad_held_open_starts_no_reader(self):
        self.pad(2, GREY)
        self.holder(900, self.node(2))
        self.mic()
        self.assertEqual(self.readers.nodes, [])
        self.assertEqual(self.state_of(), "busy")

    def test_a_game_start_looks_at_once(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.start(os.getpid(), "megadrive", "libretro", "", "/x/Bare.zip")
        self.assertEqual(self.mic_states(), [])  # the microphone off: nothing looked at
        self.listen()
        self.holder(900, self.node(2))
        with self.assertLogs(hb.log, "INFO"):
            self.d.start(os.getpid(), "megadrive", "libretro", "", "/x/Bare.zip")
        self.assertEqual(self.state_of(), "busy")

    def test_a_reader_that_dies_is_failed_then_tried_again(self):
        self.listen()
        node = Path(self.node(2))
        node.touch()
        reader, errors = self.readers.started[0]
        reader.wait.return_value = 1
        errors.write(b"mic: [Errno 19] No such device\n")
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.mic_gone((GREY, reader))
        self.assertIn("rc 1 mic: [Errno 19] No such device", logs.output[0])
        self.assertEqual(node.read_bytes(), OFF)  # what it may not have sent, sent again
        self.assertEqual(self.state_of(), "failed")
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.readers.nodes, [self.node(2)])
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_RETRY)
        self.assertEqual(len(self.readers.nodes), 2)
        self.assertEqual(self.state_of(), "listening")

    def test_an_ended_reader_s_goodbye_does_not_end_its_successor(self):
        first = self.listen()
        self.holder(900, self.node(2))
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        shutil.rmtree(self.proc / "900")
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        second = self.readers.started[1][0]
        with self.assertNoLogs(hb.log):
            self.d.mic_gone((GREY, first))
        self.assertEqual(self.state_of(), "listening")
        self.assertIs(self.d.readers[GREY][0], second)
        second.terminate.assert_not_called()
        second.wait.assert_not_called()

    def test_no_opus_no_reader(self):
        class NoOpus(Recorder):
            def __call__(self, cmd, input=None, **kwargs):
                out = super().__call__(cmd, input, **kwargs)
                if "--check" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, b"", b"mic: libopus.so.0: not found")
                return out

        self.d.run = self.run = NoOpus()
        self.pad(2, GREY)
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.mic()
            self.step(hb.MIC_SCAN)
            self.step(hb.MIC_SCAN)
        self.assertEqual(len(logs.output), 1)  # one warning, no retry storm
        self.assertIn("libopus.so.0", logs.output[0])
        self.assertIs(self.state()["opus"], False)
        self.assertEqual(self.state_of(), "failed")
        self.assertEqual(self.readers.nodes, [])
        checks = [cmd for cmd, _ in self.run.calls if "--check" in cmd]
        self.assertEqual(checks, [[sys.executable, str(hb.MIC), "--check"]])

    def test_muted_is_said(self):
        reader = self.listen()
        self.d.on_mic((GREY, reader, "-inf -inf 0 0 ? 0"))  # no state report yet
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "listening")
        self.d.on_mic((GREY, reader, "-inf -inf 0 0 1 0"))
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "muted")
        self.d.on_mic((GREY, reader, "-50.0 -40.0 99 0 0 0"))
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "listening")
        self.d.on_mic((GREY, reader, "-inf -inf 0 0 1 0"))
        with self.assertLogs(hb.log, "INFO"):  # off, then on again: a reader of its own
            self.d.on_mqtt("batocera/test/mic (null)")
            self.mic()
        self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "listening")  # until its own line says otherwise

    def test_a_reader_that_hears_nothing_is_warned_of_once(self):
        reader = self.listen()
        with self.assertNoLogs(hb.log):
            self.d.on_mic((GREY, reader, "-inf -inf 0 0 1 0"))  # muted: no audio is right
            self.d.on_mic((GREY, reader, "-50.0 -40.0 99 0 0 0"))
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.on_mic((GREY, reader, "-inf -inf 0 0 0 0"))  # nothing streamed
            self.d.on_mic((GREY, reader, "-inf -inf 0 0 ? 0"))
            self.d.on_mic((GREY, reader, "-inf -inf 0 0 0 87"))  # every report failed
        self.assertEqual(logs.output, [f"WARNING:ha-batocera:reader of {GREY}: no audio decoded in a "
                                       "second, 0 reports would not decode"])
        with self.assertLogs(hb.log, "INFO"):  # off, then on again: a reader of its own
            self.d.on_mqtt("batocera/test/mic (null)")
            self.mic()
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.on_mic((GREY, self.readers.started[-1][0], "-inf -inf 0 0 0 99"))
        self.assertEqual(logs.output, [f"WARNING:ha-batocera:reader of {GREY}: no audio decoded in a "
                                       "second, 99 reports would not decode"])

    def test_leaving_ends_the_readers(self):
        reader = self.listen()
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.mic_end()
        self.assertEqual(logs.output, [f"INFO:ha-batocera:reader of {GREY} ended (leaving): rc 0"])
        reader.terminate.assert_called_once()
        self.assertEqual(self.param.read_text(), "N\n")
        self.assertFalse(self.kept.exists())
        self.assertEqual(self.state_of(), "off")


class YellTest(MicCase):
    """A room loud for long is a yell: need of the last window seconds
    above the threshold, published, the triangle drawn, then deaf."""

    def setUp(self):
        super().setUp()
        self.listen()
        self.d.spawn_overlay = Overlays()

    def test_sustained_yelling_is_a_yell(self):
        self.hear(-15, times=7)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15)
        self.assertEqual([json.loads(p) for p in self.yells()], [
            {"at": hb.iso(self.clock.t), "pad": GREY, "levels": [-15.0] * 8, "threshold": -25}])
        self.assertNotIn("-r", self.run.calls[-1][0])
        self.assertEqual(self.d.spawn_overlay.written, [b"warn 6\n"])

    def test_the_triangle_is_drawn_before_the_broker_is_told(self):
        drawn = []  # what the overlay had been told when the yell went out
        pub = self.d.pub

        def told(leaf, payload, retain=True):
            if leaf == "yell":
                drawn.append(list(self.d.spawn_overlay.written))
            pub(leaf, payload, retain)
        self.d.pub = told
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
        self.assertEqual(drawn, [[b"warn 6\n"]])  # a broker slow to answer delays no triangle

    def test_need_of_window(self):                 # 8 of the last 12, not 8 in a row
        for db, times in ((-15, 4), (-50, 4), (-15, 3)):
            self.hear(db, times=times)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15)
        self.assertEqual(json.loads(self.yells()[0])["levels"], [-15.0] * 4 + [-50.0] * 4 + [-15.0] * 4)

    def test_deaf_after_a_yell(self):
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)                # the yell, at t0
            self.hear(-15, times=29)               # t0 + 1 … t0 + 29: deaf
            self.assertEqual(len(self.yells()), 1)
            self.hear(-15, times=7)                # t0 + 30 … t0 + 36: a new window fills
            self.assertEqual(len(self.yells()), 1)
            self.hear(-15)                         # its eighth second
        self.assertEqual(len(self.yells()), 2)

    def test_the_time_of_day_is_only_told(self):
        day = self.d.now = Clock(self.clock.t - 3600)
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
            self.assertEqual(json.loads(self.yells()[0])["at"], hb.iso(day.t))
            day.t += 7200                          # set meanwhile
            self.hear(-15, times=29 + 7)           # deaf, then a window that fills
            self.assertEqual(len(self.yells()), 1)
            day.t -= 7200
            self.hear(-15)
        self.assertEqual(len(self.yells()), 2)

    def test_a_single_shout_is_not(self):
        for _ in range(5):
            self.hear(-15, times=3)
            self.hear(-50, times=12)
        self.assertEqual(self.yells(), [])

    def test_at_the_threshold_is_not_above(self):
        self.hear(-25.0, times=12)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-24.9, times=8)
        self.assertEqual(len(self.yells()), 1)

    def test_deaf_while_a_sentence_plays(self):
        player = mock.Mock()
        player.poll.return_value = None
        self.d.saying = (player, io.BytesIO())
        self.hear(-15, times=12)
        self.assertEqual(self.yells(), [])
        self.assertEqual(self.d.windows, {})       # every window empty
        player.poll.return_value = 0
        self.d.tick()
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
        self.assertEqual(len(self.yells()), 1)

    def test_the_windows_restart_empty_after_a_sentence(self):
        self.hear(-15, times=7)
        player = mock.Mock()
        player.poll.return_value = None
        self.d.saying = (player, io.BytesIO())
        self.hear(-15)                             # the box's own voice, heard by the pad
        player.poll.return_value = 0
        self.d.tick()
        self.hear(-15)
        self.assertEqual(self.yells(), [])

    def test_the_windows_restart_empty_after_a_yell(self):
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
        self.clock.t += hb.MIC_DEAF                # deaf, and no line came meanwhile
        self.hear(-15)
        self.assertEqual(len(self.yells()), 1)

    def test_every_pad_has_its_window_and_a_yell_empties_all(self):
        self.pad(3, OTHER)
        with self.assertLogs(hb.log, "INFO"):
            self.mic(pads=[GREY, OTHER])
        for _ in range(7):
            self.hear(-15, GREY)
            self.hear(-15, OTHER)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, GREY)
        self.assertEqual([json.loads(p)["pad"] for p in self.yells()], [GREY])
        self.hear(-15, OTHER)
        self.assertEqual(len(self.yells()), 1)

    def test_levels_are_logged(self):
        with self.assertLogs(hb.mic_log, "INFO") as logs:
            self.hear(-53.3)
        self.assertEqual(logs.output, [f"INFO:ha-batocera.mic:{GREY} -53.3 -3.0 99 0"])
        self.d.deaf_until = self.clock.t + hb.MIC_DEAF
        with self.assertLogs(hb.mic_log, "INFO") as logs:
            self.hear(-53.3)
        self.assertEqual(logs.output, [f"INFO:ha-batocera.mic:{GREY} -53.3 -3.0 99 0"])

    def test_silence_is_null_in_the_levels(self):
        self.hear(-math.inf, times=4)
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
        [payload] = self.yells()
        self.assertNotIn("Infinity", payload)
        self.assertEqual(json.loads(payload)["levels"], [None] * 4 + [-15.0] * 8)

    def test_new_settings_restart_the_windows(self):
        self.hear(-15, times=7)
        self.mic(threshold=-30)
        self.hear(-15)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=7)
        self.assertEqual([json.loads(p)["threshold"] for p in self.yells()], [-30])

    def test_a_busy_pad_starts_over(self):
        self.hear(-15, times=7)
        self.holder(900, self.node(2))
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        shutil.rmtree(self.proc / "900")
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        self.hear(-15)
        self.assertEqual(self.yells(), [])
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=7)
        self.assertEqual(len(self.yells()), 1)

    def test_a_line_after_off_is_dropped(self):
        self.hear(-15, times=7)
        reader = self.d.readers[GREY][0]
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/mic (null)")
        self.assertEqual((self.d.windows, self.d.muted), ({}, {}))
        # Queued before its reader was ended: no settings to hear it by.
        with self.assertNoLogs(hb.log), self.assertNoLogs(hb.mic_log):
            self.d.on_mic((GREY, reader, "-15.0 -3.0 99 0 1 0"))
        self.assertEqual((self.d.windows, self.d.muted), ({}, {}))

    def test_a_line_after_busy_is_dropped(self):
        self.hear(-15, times=7)
        reader = self.d.readers[GREY][0]
        self.holder(900, self.node(2))
        with self.assertLogs(hb.log, "INFO"):
            self.step(hb.MIC_SCAN)
        self.assertEqual(self.state_of(), "busy")
        with self.assertNoLogs(hb.log), self.assertNoLogs(hb.mic_log):
            self.d.on_mic((GREY, reader, "-15.0 -3.0 99 0 1 0"))
        self.assertEqual((self.d.windows, self.d.muted), ({}, {}))

    def test_what_is_no_level_is_dropped(self):
        self.hear(-15, times=3)
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.on_mic((GREY, self.d.readers[GREY][0], "Traceback"))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(list(self.d.windows[GREY]), [-15.0] * 3)

    def test_mic_level(self):
        self.assertEqual(hb.mic_level("-53.3 -30.1 99 0 0 2"), hb.Level(-53.3, -30.1, 99, 0, False, 2))
        self.assertIs(hb.mic_level("-53.3 -30.1 99 0 1 0").muted, True)
        silent = hb.mic_level("-inf -inf 0 0 ? 0")
        self.assertEqual(silent.rms, -math.inf)
        self.assertIsNone(silent.muted)
        self.assertIsInstance(hb.mic_level(hb.mic.Meter().line()), hb.Level)
        for line in ("", "a b c d e f", "-53.3 -30.1 99 0 0", "-53.3 -30.1 99 0 2 0", "-53.3 -30.1 99 0 0 x"):
            self.assertIsNone(hb.mic_level(line), line)

    def test_a_box_that_cannot_draw_still_tells(self):
        overlays = self.d.spawn_overlay
        overlays.fail = OSError("no overlay.py")
        with self.assertLogs(hb.log, "INFO") as logs:
            self.hear(-15, times=8)
        self.assertEqual(len(self.yells()), 1)
        self.assertEqual([line for line in logs.output if line.startswith("WARNING")],
                         ["WARNING:ha-batocera:overlay: no overlay.py"])
        overlays.fail = None
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=29 + 8)           # deaf, then the next yell
        self.assertEqual(len(self.yells()), 2)
        [(overlay, errors)] = overlays.started
        errors.write(b"overlay: no compositor\n")
        overlay.poll.return_value = 1
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.tick()
        self.assertEqual(logs.output, ["WARNING:ha-batocera:overlay: rc 1 overlay: no compositor"])
        overlay.stdin.close.assert_called_once()
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=29 + 8)
        self.assertEqual(len(self.yells()), 3)
        self.assertEqual(len(overlays.started), 2)

    def test_an_overlay_that_reads_nothing_never_blocks_the_loop(self):
        out, into = os.pipe()  # nobody reads it: a compositor that never answers
        self.addCleanup(os.close, out)
        stdin = os.fdopen(into, "wb", buffering=0)
        self.addCleanup(stdin.close)
        os.set_blocking(into, False)
        while stdin.write(bytes(4096)):  # None once the pipe is full
            pass
        overlay = mock.Mock(stdin=stdin)
        overlay.poll.return_value = None
        self.d.spawn_overlay = lambda: (overlay, io.BytesIO())
        with self.assertLogs(hb.log, "INFO") as logs:
            self.hear(-15, times=8)
        self.assertEqual(len(self.yells()), 1)
        self.assertIn("WARNING:ha-batocera:overlay: it reads no more", logs.output)

    def test_the_overlay_is_overlay_py_on_the_compositor(self):
        self.assertTrue(hb.OVERLAY.is_file())
        out, into = os.pipe()
        self.addCleanup(os.close, out)
        with mock.patch.object(hb.subprocess, "Popen") as popen:
            popen.return_value.stdin = os.fdopen(into, "wb", buffering=0)
            overlay, errors = hb.Daemon.spawn_overlay(self.d)
        self.addCleanup(overlay.stdin.close)
        errors.close()
        self.assertEqual(popen.call_args.args[0], [sys.executable, str(hb.OVERLAY)])
        self.assertEqual(popen.call_args.kwargs, {
            "stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": errors, "bufsize": 0,
            "env": {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": "/var/run"}})
        self.assertFalse(os.get_blocking(into))  # a write never waits for it

    def test_a_real_overlay_without_a_compositor_tells_why(self):
        del self.d.spawn_overlay  # the real one, on a socket that is not there: never the TV's
        nowhere = {"WAYLAND_DISPLAY": str(self.tmp / "no-compositor"), "XDG_RUNTIME_DIR": str(self.tmp)}
        with mock.patch.object(hb, "WAYLAND", nowhere), self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
        self.assertEqual(self.d.overlay[0].wait(timeout=20), 1)
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.tick()
        self.assertRegex(logs.output[0],
                         r"^WARNING:ha-batocera:overlay: rc 1 overlay: .*No such file or directory")
        self.assertIsNone(self.d.overlay)

    def test_leaving_ends_the_overlay(self):
        with self.assertLogs(hb.log, "INFO"):
            self.hear(-15, times=8)
            self.d.mic_end()
        [(overlay, _)] = self.d.spawn_overlay.started
        overlay.stdin.close.assert_called_once()  # at EOF it leaves by itself
        overlay.wait.assert_not_called()

    def test_mic_log_handler(self):
        path = self.tmp / "ha-batocera-mic.log"
        handler = hb.mic_log_handler(self.tmp / "ha-batocera.log")
        self.addCleanup(handler.close)
        self.assertEqual((handler.baseFilename, handler.maxBytes, handler.backupCount),
                         (str(path), 5 * 1024 * 1024, 1))
        self.assertFalse(path.exists())  # a box that never listens has no such file
        handler.emit(hb.mic_log.makeRecord("ha-batocera.mic", 20, "", 0, "a level", (), None))
        self.assertTrue(path.read_text().endswith(" a level\n"))


class FreezeTest(MicCase):
    """Home Assistant asks for a freeze: the launcher of the running game
    and every process under it stopped, the countdown drawn, no launch; then
    all of it undone, however the freeze ends. The game is a real tree."""

    ROM = "/userdata/roms/megadrive/Sonic.zip"
    OK = {"id": "0123abcd", "ok": True}

    def setUp(self):
        super().setUp()
        self.es = FakeEs()
        self.addCleanup(self.es.close)
        self.d.es, self.d.settings = hb.EsApi(self.es.url), dict
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog()
        self.run.calls.clear()
        self.overlay = self.d.spawn_overlay = Overlays()
        self.addCleanup(lambda: self.d.release())  # a freeze the test left: its guard ends
        self.t0 = self.clock.t

    def launcher(self, script="sh -c 'sleep 300 & wait' & sleep 300 & wait", tree=3):
        """A launcher and its game, that many processes under it, in a
        session of their own: killed whole at the test's end, stopped or not."""
        launcher = subprocess.Popen(["sh", "-c", script], stdin=subprocess.PIPE,
                                    start_new_session=True)

        def end():
            self.kill(launcher)
            launcher.stdin.close()
        self.addCleanup(end)
        self.until(lambda: len(hb.descendants(launcher.pid)) == tree)
        return launcher

    @staticmethod
    def kill(launcher):
        try:
            os.killpg(launcher.pid, signal.SIGKILL)
        except ProcessLookupError:  # already
            pass
        launcher.wait()

    def play(self, launcher):
        """The hook says the launcher started a game: tree() of it."""
        self.d.on_line(f"gameStart\t{launcher.pid}\tmegadrive\tlibretro\tgenesisplusgx\t{self.ROM}")
        return self.tree(launcher)

    @staticmethod
    def tree(launcher):
        """The launcher and every process under it."""
        return [launcher.pid, *hb.descendants(launcher.pid)]

    def quit(self, launcher):
        self.d.on_line(f"gameStop\t{launcher.pid}\tmegadrive\tlibretro\tgenesisplusgx\t{self.ROM}")

    def until(self, what, timeout=5):
        deadline = time.monotonic() + timeout
        while not what():
            if time.monotonic() > deadline:
                self.fail("timed out")
            time.sleep(0.01)

    @staticmethod
    def stopped(pids):
        """Those of the processes that are stopped."""
        found = []
        for pid in pids:
            try:
                stat = Path(f"/proc/{pid}/stat").read_bytes()
            except OSError:  # gone
                continue
            if stat.rsplit(b")", 1)[1].split()[0] == b"T":
                found.append(pid)
        return found

    def all_stop(self, tree):
        self.assertTrue(tree)
        self.until(lambda: self.stopped(tree) == tree)  # a signal takes a moment

    def answers(self):
        return [json.loads(p) for t, p in self.run.published() if t == "batocera/test/resp/0123abcd"]

    def request(self, op, **fields):
        self.d.on_mqtt("batocera/test/req " + json.dumps({"id": "0123abcd", "op": op, **fields}))
        return self.answers()[-1]

    def launch(self):
        return self.request("launch", game=hb.game_id(self.ROM))

    def frozen(self):
        """What `frozen` said, in order; None: cleared."""
        return [p and json.loads(p) for t, p in self.run.published() if t == "batocera/test/frozen"]

    def session(self):
        """The last last_session."""
        return [json.loads(p) for t, p in self.run.published() if t == "batocera/test/last_session"][-1]

    def after(self, seconds):
        """So long after the test's start, as the topics say it."""
        return hb.iso(self.t0 + seconds)

    def test_a_freeze_stops_the_tree_and_the_launcher(self):
        launcher = self.launcher()
        tree = self.play(launcher)
        self.assertEqual(self.request("freeze", seconds=60),
                         {**self.OK, "until": self.after(60), "game": True})
        self.assertEqual((len(tree), tree[0]), (4, launcher.pid))
        self.all_stop(tree)
        self.assertEqual(self.frozen(), [
            None, {"until": self.after(60), "session": [[self.after(0), self.after(60)]]}])
        self.assertIn("-r", [cmd for cmd, _ in self.run.calls if "batocera/test/frozen" in cmd][-1])
        self.assertEqual(self.overlay.written, [b"freeze 60\n"])

    def test_a_freeze_while_a_game_starts(self):
        launcher = self.launcher("read -r _; sleep 300 & wait", tree=0)  # no emulator yet
        self.play(launcher)
        self.assertIs(self.request("freeze", seconds=60)["game"], True)
        self.all_stop([launcher.pid])
        self.assertEqual(self.frozen()[-1]["session"], [[self.after(0), self.after(60)]])
        launcher.stdin.write(b"\n")  # it would start it now
        launcher.stdin.flush()
        time.sleep(0.5)
        self.assertEqual(hb.descendants(launcher.pid), [])
        self.step(60)
        self.until(lambda: len(hb.descendants(launcher.pid)) == 1)
        self.assertEqual(self.stopped(self.tree(launcher)), [])

    def test_a_child_born_meanwhile_is_stopped(self):
        launcher = self.launcher("sh -c 'read -r _; sleep 300 & wait'; :", tree=1)
        self.play(launcher)
        look, looks = hb.descendants, []

        def late(pid):
            looks.append(look(pid))
            if len(looks) == 1:  # the game, seen but not stopped yet, starts another process
                launcher.stdin.write(b"\n")
                launcher.stdin.flush()
                self.until(lambda: len(look(pid)) == 2)
            return looks[-1]
        with mock.patch.object(hb, "descendants", late):
            self.request("freeze", seconds=60)
        tree = self.tree(launcher)
        self.assertEqual(len(tree), 3)
        self.all_stop(tree)
        self.request("thaw")
        self.assertEqual(self.stopped(tree), [])

    def test_the_box_thaws_by_itself(self):
        tree = self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.step(59)
        self.all_stop(tree)
        self.step(1)
        self.assertEqual(self.stopped(tree), [])
        self.assertEqual(self.frozen()[-1], {"until": None, "session": [[self.after(0), self.after(60)]]})
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"clear\n"])
        self.assertFalse(self.d.is_locked())

    def test_the_time_of_day_set_during_a_freeze(self):
        """The game waits as long as it was asked to, and the box thaws it."""
        for step in (-3600, 3600):
            launcher = self.launcher()
            tree = self.play(launcher)
            day = self.d.now = Clock(self.t0)
            self.assertEqual(self.request("freeze", seconds=60)["until"], self.after(60))
            self.all_stop(tree)
            day.t += step
            self.step(59)
            self.all_stop(tree)
            self.assertTrue(self.d.is_locked(), step)
            self.step(1)
            self.assertEqual(self.stopped(tree), [], step)
            self.assertIsNone(self.frozen()[-1]["until"])
            self.quit(launcher)

    def test_thaw_on_request(self):
        tree = self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.all_stop(tree)
        self.step(20)
        self.assertEqual(self.request("thaw"), self.OK)
        self.assertEqual(self.stopped(tree), [])
        self.assertEqual(self.frozen()[-1], {"until": None, "session": [[self.after(0), self.after(20)]]})
        self.run.calls.clear()
        self.assertEqual(self.request("thaw"), self.OK)  # nothing is frozen
        self.step(60)                                    # nor does the timer thaw again
        self.assertEqual(self.frozen(), [])
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"clear\n"])

    def test_a_freeze_while_frozen_is_refused(self):
        tree = self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.step(10)
        self.assertEqual(self.request("freeze", seconds=300), {**self.OK, "ok": False, "error": "frozen"})
        self.assertEqual(self.frozen()[-1]["until"], self.after(60))
        self.assertEqual(self.overlay.written, [b"freeze 60\n"])
        self.all_stop(tree)
        self.step(50)
        self.assertEqual(self.stopped(tree), [])
        self.assertIsNone(self.frozen()[-1]["until"])

    def test_a_freeze_while_shutting_down_is_refused(self):
        self.d.shutting_down = {"rid": None, "until": self.t0 + 60}
        self.assertEqual(self.request("freeze", seconds=60)["error"], "shutting_down")
        self.assertIsNone(self.d.frozen_until)

    def test_seconds_are_checked(self):
        tree = self.play(self.launcher())
        for fields in ({"seconds": 0}, {"seconds": 3601}, {"seconds": "60"}, {"seconds": True},
                       {"seconds": 1.5}, {"seconds": None}, {}):
            self.assertEqual(self.request("freeze", **fields)["error"], "bad_request", fields)
        self.assertEqual((self.stopped(tree), self.frozen(), self.overlay.written), ([], [None], []))
        for seconds in (1, 3600):
            self.assertEqual(self.request("freeze", seconds=seconds)["until"], self.after(seconds))
            self.request("thaw")

    def test_no_game(self):
        self.assertEqual(self.request("freeze", seconds=60),
                         {**self.OK, "until": self.after(60), "game": False})
        self.assertEqual(self.overlay.written, [b"freeze 60\n"])
        self.assertEqual(self.frozen(), [{"until": self.after(60), "session": []}])
        self.assertEqual(self.launch()["error"], "locked")
        launcher = self.launcher()  # a game started from EmulationStation meanwhile
        with mock.patch.object(hb.Daemon, "stop") as stop:
            self.play(launcher)
        stop.assert_called_once()
        self.quit(launcher)
        self.assertEqual(self.session()["frozen"], [])
        self.assertEqual(self.frozen()[-1], {"until": self.after(60), "session": []})
        self.step(60)
        self.assertIsNone(self.frozen()[-1])
        self.assertEqual(self.launch(), self.OK)
        self.assertEqual(self.es.launched, [self.ROM])

    def test_a_freeze_refuses_a_launch_that_waits(self):
        self.es.running = SYNTHETIC["games"]["megadrive"][3]
        self.d.on_mqtt("batocera/test/req " + json.dumps(
            {"id": "0123abcd", "op": "launch", "game": hb.game_id(self.ROM)}))
        self.assertEqual(self.answers(), [])
        self.d.freeze(60)
        self.es.running = None
        self.step(hb.LAUNCH_POLL)
        self.assertEqual([answer["error"] for answer in self.answers()], ["locked"])
        self.assertEqual(self.es.launched, [])

    def holder_of(self, launcher, hold):
        """A daemon in a process of its own, which holds the game with the
        statements of hold; killed at the test's end."""
        script = ("import sys, time\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "import ha_batocera as hb\n"
                  "pid = int(sys.argv[2])\n"
                  "d = hb.Daemon('batocera/test', {})\n"
                  "d.game = {'pid': pid, 'starttime': hb.starttime(pid), 'frozen': []}\n" + hold)
        daemon = subprocess.Popen([sys.executable, "-c", script, str(DAEMON), str(launcher.pid)],
                                  stdout=subprocess.PIPE)
        self.addCleanup(daemon.stdout.close)
        self.addCleanup(daemon.wait)
        self.addCleanup(daemon.kill)
        return daemon

    def test_the_daemon_killed_continues_the_game(self):
        launcher = self.launcher()
        tree = self.tree(launcher)
        daemon = self.holder_of(launcher, "print(d.hold(), flush=True)\ntime.sleep(300)\n")
        self.assertEqual(daemon.stdout.readline(), b"True\n")
        self.all_stop(tree)
        daemon.kill()
        self.until(lambda: not self.stopped(tree))

    def test_the_daemon_killed_while_it_stops_the_game(self):
        launcher = self.launcher()
        tree = self.tree(launcher)
        daemon = self.holder_of(launcher, (
            "send, sent = hb.send_signal, []\n"
            "def slow(pids, sig):\n"
            "    send(pids, sig)\n"
            "    sent.append(pids)\n"
            "    if len(sent) == 2:\n"  # the launcher, then all of the game: hold() does no more after this
            "        print('sent', flush=True)\n"
            "        time.sleep(300)\n"
            "hb.send_signal = slow\n"
            "d.hold()\n"))
        self.assertEqual(daemon.stdout.readline(), b"sent\n")
        self.all_stop(tree)
        daemon.kill()
        self.until(lambda: not self.stopped(tree))

    def test_no_guard_no_freeze(self):
        launcher = self.launcher()
        tree = self.play(launcher)
        broken = mock.Mock()  # a guard that ends once it was told of the launcher
        broken.stdin.write.side_effect = [None, BrokenPipeError(32, "Broken pipe")]
        for popen in ({"side_effect": OSError("no sh")}, {"return_value": broken}):
            with (mock.patch.object(hb.subprocess, "Popen", **popen), self.assertLogs(hb.log, "WARNING"),
                  mock.patch.object(hb, "descendants", return_value=tree[1:])):
                self.assertEqual(self.request("freeze", seconds=60)["error"], "failed", popen)
            time.sleep(0.1)  # a signal on its way would be there
            self.assertEqual(self.stopped(tree), [])
            self.assertEqual((self.d.frozen_until, self.d.held), (None, None))
            self.assertEqual((self.frozen(), self.overlay.written), ([None], []))
        self.assertTrue(self.request("freeze", seconds=60)["ok"])

    def test_stop_continues_the_game_first(self):
        launcher = self.launcher()
        tree = self.play(launcher)
        self.request("freeze", seconds=60)
        self.all_stop(tree)
        self.step(10)
        found, run = [], self.run

        def emukill(cmd, input=None, **kwargs):
            if cmd[0] == "batocera-es-swissknife":
                found.append(self.stopped(tree))
                self.kill(launcher)
            return run(cmd, input, **kwargs)
        self.d.run = emukill
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/cmd stop")
        self.assertEqual(found, [[]])
        self.quit(launcher)
        self.assertEqual(self.session()["frozen"], [[self.after(0), self.after(10)]])
        self.assertEqual(self.frozen()[-1], {"until": self.after(60), "session": []})
        self.assertEqual(self.launch()["error"], "locked")
        self.assertEqual(self.overlay.written, [b"freeze 60\n"])
        self.step(50)
        self.assertIsNone(self.frozen()[-1])
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"clear\n"])
        self.assertEqual(self.launch(), self.OK)

    def test_a_game_that_dies_frozen(self):
        launcher = self.launcher()
        tree = self.play(launcher)
        self.request("freeze", seconds=60)
        self.all_stop(tree)
        self.step(10)
        launcher.kill()  # its game is left behind, stopped
        launcher.wait()
        self.d.tick()
        self.assertEqual(self.stopped(tree), [])
        self.assertEqual((self.session()["ended_at"], self.session()["frozen"]),
                         (self.after(10), [[self.after(0), self.after(10)]]))
        self.assertEqual(self.frozen()[-1], {"until": self.after(60), "session": []})
        self.assertEqual(self.launch()["error"], "locked")
        self.step(50)
        self.assertIsNone(self.frozen()[-1])

    def test_last_session_has_the_intervals(self):
        launcher = self.launcher()
        self.play(launcher)
        self.request("freeze", seconds=60)
        self.step(60)
        self.step(40)
        self.request("freeze", seconds=30)
        first, second = [self.after(0), self.after(60)], [self.after(100), self.after(130)]
        self.assertEqual(self.frozen()[-1], {"until": self.after(130), "session": [first, second]})
        self.step(10)
        self.request("thaw")
        self.step(5)
        self.quit(launcher)
        self.assertEqual(self.session()["frozen"], [first, [self.after(100), self.after(110)]])
        self.assertEqual(self.session()["seconds"], 115)  # the whole session, as ever
        self.assertIsNone(self.frozen()[-1])
        self.play(launcher)  # another session, never frozen
        self.assertIsNone(self.frozen()[-1])
        self.quit(launcher)
        self.assertEqual(self.session()["frozen"], [])

    def test_pause_is_refused_while_frozen(self):
        self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.assertEqual(self.request("pause", paused=True)["error"], "frozen")
        self.assertNotIn("hotkeygen", [cmd[0] for cmd, _ in self.run.calls])
        self.request("thaw")
        self.assertEqual(self.request("pause", paused=True), {**self.OK, "paused": True})

    def test_nothing_is_heard_while_frozen(self):
        self.listen()
        self.hear(-15, times=7)
        self.request("freeze", seconds=60)
        self.hear(-15, times=12)
        self.assertEqual((self.yells(), self.d.windows), ([], {}))
        self.request("thaw")
        self.hear(-15, times=7)
        self.assertEqual(self.yells(), [])  # the windows restart empty
        self.hear(-15)
        self.assertEqual(len(self.yells()), 1)

    def test_a_box_that_cannot_draw_freezes_anyway(self):
        self.overlay.fail = OSError("no overlay.py")
        tree = self.play(self.launcher())
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.assertTrue(self.request("freeze", seconds=60)["game"])
        self.assertEqual(logs.output, ["WARNING:ha-batocera:overlay: no overlay.py"])
        self.all_stop(tree)
        self.overlay.fail = None
        self.step(60)
        self.assertEqual(self.stopped(tree), [])
        self.assertEqual(self.overlay.started, [])  # nothing to clear: none is started for it

    def test_an_overlay_the_compositor_closed_starts_again(self):
        """As when the TV goes off and on: it ends with status 0."""
        self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.step(10)
        self.overlay.started[0][0].poll.return_value = 0
        self.d.tick()
        self.d.tick()  # the second one runs
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"freeze 50\n"])
        self.step(50)
        self.overlay.started[1][0].poll.return_value = 0
        self.d.tick()
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"freeze 50\n", b"clear\n"])
        self.assertEqual(len(self.overlay.started), 2)

    def test_an_overlay_that_failed_does_not(self):
        tree = self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.step(10)
        overlay, errors = self.overlay.started[0]
        errors.write(b"overlay: no compositor\n")
        overlay.poll.return_value = 1
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.tick()
            self.d.tick()
        self.assertEqual(logs.output, ["WARNING:ha-batocera:overlay: rc 1 overlay: no compositor"])
        self.assertEqual(self.overlay.written, [b"freeze 60\n"])
        self.all_stop(tree)

    def leave(self):
        """serve(), which ends at once."""
        sub = FakeSub()
        self.d.spawn_sub = lambda: sub
        self.d.inbox.put((None, Stop()))
        try:
            with mock.patch.object(hb, "running_launcher", return_value=None):
                self.d.serve(self.tmp / "events.fifo")
        finally:
            while self.d.inbox.get(timeout=5)[1] is not None:  # None: its reader is done with the pipe
                pass
            sub.stdout.close()

    def test_leaving_thaws(self):
        tree = self.play(self.launcher())
        self.request("freeze", seconds=60)
        self.all_stop(tree)
        self.step(10)
        self.assertRaises(Stop, self.leave)
        self.assertEqual(self.stopped(tree), [])
        self.assertEqual(self.frozen()[-1], {"until": None, "session": [[self.after(0), self.after(10)]]})
        self.assertEqual(self.overlay.written, [b"freeze 60\n", b"clear\n"])
        self.assertEqual(self.run.published()[-1], ("batocera/test/availability", "offline"))

    def test_leaving_goes_on_when_the_thaw_fails(self):
        self.listen()
        self.d.thaw = mock.Mock(side_effect=RuntimeError("a bug"))
        with self.assertRaisesRegex(RuntimeError, "a bug"):
            self.leave()
        self.assertEqual(self.d.readers, {})
        self.assertEqual(self.run.published()[-1], ("batocera/test/availability", "offline"))


class CatalogTest(TempDirTest):
    def build(self, kid=False, games=None, settings=None):
        settings = dict(settings or {}, **({"UIMode": "Kid"} if kid else {}))
        return hb.build_catalog(SYNTHETIC["systems"], games or SYNTHETIC["games"], settings)

    def test_only_visible_game_systems(self):
        # Not collections, not the screenshot viewer, not hidden systems, and
        # never a name that would not make a plain MQTT topic.
        self.assertEqual(list(self.build()), ["megadrive", "snes"])

    def test_index_entry(self):
        entry = self.build()["megadrive"].entry
        self.assertEqual({k: v for k, v in entry.items() if k != "hash"}, {
            "name": "megadrive", "fullname": "Sega Mega Drive", "manufacturer": "Sega",
            "year": 1988, "count": 4})
        self.assertRegex(entry["hash"], r"^[0-9a-f]{12}$")

    def test_rows(self):
        rows = json.loads(self.build()["megadrive"].data)
        sonic = hb.game_id("/userdata/roms/megadrive/Sonic.zip")
        sor = hb.game_id("/userdata/roms/megadrive/Streets of Rage.zip")
        self.assertEqual(rows, [  # by name; the hidden game is left out
            [hb.game_id("/userdata/roms/megadrive/Bare.zip"), "Bare", None, "", "", 0, 0, "", "", None,
             0],
            [hb.game_id("/userdata/roms/megadrive/Comix Zone.zip"), "Comix Zone", None, "", "", 0, 0, "", "",
             None, 0],  # its rating is garbage
            [sonic, "Sonic the Hedgehog", 1991, "Platform", "1", 3, 12, "20261102T183000", "", 0.75,
             4321],  # seconds played in all
            [sor, "Streets of Rage", 1991, "Beat'em up", "1-2", 2, 0, "", "", None, 0],  # unrated
        ])

    def test_es_rating(self):
        # EmulationStation's rating, 0 to 1 as text; "0.000000" is unrated.
        for value, rating in [("0.75", 0.75), ("0.7", 0.7), ("1", 1.0), ("0.000000", None),
                              (None, None), ("", None), ("garbage", None), ("nan", None),
                              ("inf", None), ("1.5", None), ("-0.5", None)]:
            self.assertEqual(hb.es_rating(value), rating, value)

    def test_rom_folder(self):
        # Only the folder under the system's ROM folder ever leaves the box.
        self.assertEqual(hb.rom_folder("/userdata/roms/mame/Fighter/kinst.zip"), "Fighter")
        self.assertEqual(hb.rom_folder("/userdata/roms/amiga1200/Extra/Demos/x.lha"), "Extra/Demos")
        self.assertEqual(hb.rom_folder("/userdata/roms/snes/a.sfc"), "")
        self.assertEqual(hb.rom_folder("/userdata/roms/a.sfc"), "")
        self.assertEqual(hb.rom_folder("/media/usb/x.zip"), "")
        self.assertEqual(hb.rom_folder("/userdata/roms/mame/../../etc/x.zip"), "")
        self.assertEqual(hb.rom_folder("/userdata/roms/mame/Shooter - Vertical/1942.zip"),
                         "Shooter - Vertical")

    def test_catalog_rows_carry_the_folder(self):
        games = json.loads(json.dumps(SYNTHETIC["games"]))
        games["megadrive"].append({"path": "/userdata/roms/megadrive/Platform/Sonic 2.zip",
                                   "name": "Sonic 2", "id": "a9"})
        built = self.build(games=games, settings={"FolderViewMode": "always"})
        rows = {r[1]: r for r in json.loads(built["megadrive"].data)}
        self.assertEqual(rows["Sonic 2"][8], "Platform")
        self.assertEqual(rows["Bare"][8], "")

    def folders(self, settings, games):
        """{system: {game name: folder}} of the synthetic catalog plus games."""
        more = json.loads(json.dumps(SYNTHETIC["games"]))
        for system, path, name, extra in games:
            more[system].append({"path": f"/userdata/roms/{system}/{path}", "name": name,
                                 "id": name, **extra})
        return {system: {r[1]: r[8] for r in json.loads(entry.data)}
                for system, entry in self.build(games=more, settings=settings).items()}

    def test_es_folder_view(self):
        # The system's own FolderViewMode, unless unset or "auto", else the
        # global one, which EmulationStation defaults to "never".
        settings = {"FolderViewMode": "always", "ps4.FolderViewMode": "having multiple games",
                    "snes.FolderViewMode": "auto"}
        self.assertEqual(hb.es_folder_view(settings, "ps4"), "having multiple games")
        self.assertEqual(hb.es_folder_view(settings, "snes"), "always")
        self.assertEqual(hb.es_folder_view(settings, "mame"), "always")
        self.assertEqual(hb.es_folder_view({"ps4.FolderViewMode": "never"}, "ps4"), "never")
        self.assertEqual(hb.es_folder_view({}, "mame"), "never")
        # EmulationStation always shows the folders of this one, whatever is set.
        self.assertEqual(hb.es_folder_view({"FolderViewMode": "never",
                                            "windows_installers.FolderViewMode": "never"},
                                           "windows_installers"), "always")

    def test_shown_folders(self):
        folders = ["", "Fighter", "Fighter", "Shooter", "Extra/Demos", "Extra/Demos",
                   "Extra/Tools", "Solo/Deep"]
        self.assertEqual(hb.shown_folders(folders, "always"), folders)
        self.assertEqual(hb.shown_folders(folders, "never"), [""] * len(folders))
        # A folder holding a single game, sub-folders included, shows that
        # game in its place: Shooter's at the top, Extra/Tools' in Extra,
        # Solo/Deep's at the top.
        self.assertEqual(hb.shown_folders(folders, "having multiple games"),
                         ["", "Fighter", "Fighter", "", "Extra/Demos", "Extra/Demos",
                          "Extra", ""])
        # What EmulationStation does not know, it shows as "always".
        self.assertEqual(hb.shown_folders(folders, "garbage"), folders)

    def test_folders_as_es_shows_them(self):
        # As on a box showing folders always, but not the PS4's, where each
        # game sits alone in a folder named by its id: the global setting
        # for one system, the system's own for the other.
        settings = {"FolderViewMode": "always", "snes.FolderViewMode": "having multiple games"}
        folders = self.folders(settings, [
            ("megadrive", "Platform/Sonic 2.zip", "Sonic 2", {}),
            ("snes", "CUSA00579/Zelda.sfc", "Zelda", {}),
        ])
        self.assertEqual(folders["megadrive"]["Sonic 2"], "Platform")
        self.assertEqual(folders["snes"]["Zelda"], "")

    def test_folders_never_shown_by_default(self):
        folders = self.folders({}, [("megadrive", "Platform/Sonic 2.zip", "Sonic 2", {})])
        self.assertEqual(folders["megadrive"]["Sonic 2"], "")

    def test_hidden_games_do_not_count_in_a_folder(self):
        folders = self.folders({"FolderViewMode": "having multiple games"}, [
            ("megadrive", "Sonic/Sonic 2.zip", "Sonic 2", {}),
            ("megadrive", "Sonic/Sonic CD.zip", "Sonic CD", {"hidden": "true"}),
        ])
        self.assertEqual(folders["megadrive"]["Sonic 2"], "")

    def test_kid_mode_counts_every_game_in_a_folder(self):
        # EmulationStation counts a folder's games before Kid mode leaves
        # some out: a kid game and another make a folder of the kid game.
        folders = self.folders({"UIMode": "Kid", "FolderViewMode": "having multiple games"}, [
            ("megadrive", "Sonic/Sonic 2.zip", "Sonic 2", {"kidgame": "true"}),
            ("megadrive", "Sonic/Sonic 3.zip", "Sonic 3", {}),
        ])
        self.assertEqual(folders["megadrive"], {"Comix Zone": "", "Sonic 2": "Sonic",
                                                "Sonic the Hedgehog": ""})

    def test_roms_stay_on_the_box(self):
        roms = self.build()["megadrive"].roms
        sonic = roms[hb.game_id("/userdata/roms/megadrive/Sonic.zip")]
        self.assertEqual(sonic, hb.Rom("megadrive", "/userdata/roms/megadrive/Sonic.zip", "a0", "thumbnail"))
        sor = roms[hb.game_id("/userdata/roms/megadrive/Streets of Rage.zip")]
        self.assertEqual(sor.media, "image")  # no thumbnail: the image
        self.assertIsNone(roms[hb.game_id("/userdata/roms/megadrive/Bare.zip")].media)

    def test_kid_mode(self):
        catalog = self.build(kid=True)
        self.assertEqual(list(catalog), ["megadrive"])  # snes has no kid game
        names = [r[1] for r in json.loads(catalog["megadrive"].data)]
        self.assertEqual(names, ["Comix Zone", "Sonic the Hedgehog"])

    def test_hash_follows_the_games(self):
        games = json.loads(json.dumps(SYNTHETIC["games"]))
        before = self.build(games=games)["snes"].entry["hash"]
        self.assertEqual(self.build(games=games)["snes"].entry["hash"], before)
        games["snes"][0]["playcount"] = "1"
        self.assertNotEqual(self.build(games=games)["snes"].entry["hash"], before)

    def test_missing_games_are_skipped(self):
        games = {"megadrive": SYNTHETIC["games"]["megadrive"]}  # snes not fetched
        self.assertEqual(list(self.build(games=games)), ["megadrive"])

    def test_game_details(self):
        sonic = SYNTHETIC["games"]["megadrive"][0]
        self.assertEqual(hb.game_details(sonic), {
            "desc": "Sonic runs fast.\nDr. Robotnik waits.", "developer": "Sonic Team",
            "publisher": "Sega", "gametime": 4321})
        # Unscraped, never played, or garbage: nothing to say.
        self.assertEqual(hb.game_details({"desc": "  ", "developer": "", "gametime": "0"}), {})
        self.assertEqual(hb.game_details({"gametime": "x"}), {})

    def test_long_texts_are_cut(self):
        self.assertEqual(hb.cut("short", 10), "short")
        details = hb.game_details({"desc": "é" * 2000, "developer": "d" * 300})
        self.assertLessEqual(len(details["desc"].encode()), 2048)  # never half a character
        self.assertEqual(details["desc"], "é" * 1022 + "…")
        self.assertEqual(details["developer"], "d" * 253 + "…")
        self.assertEqual(hb.cut("abcdef", 5), "ab…")

    def described(self, kid=False):
        """The synthetic catalog, with more descriptions to search."""
        games = json.loads(json.dumps(SYNTHETIC["games"]))
        games["megadrive"][2]["desc"] = "A hidden snowboard game."
        games["megadrive"][4]["desc"] = "Sketch Turner is drawn\ninto his comic. Faster than Sonic."
        games["snes"][0]["desc"] = "Mario rides Yoshi. By Nintendo."
        games["snes"].append({"id": "b1", "path": "/userdata/roms/snes/Avalanche.sfc",
                              "name": "1080° Avalanche", "kidgame": "true",
                              "desc": "Race down the mountain on a snowboard.\nBy Nintendo."})
        return self.build(kid=kid, games=games)

    def test_fold(self):
        # As Home Assistant's name search folds (browse.fold).
        self.assertEqual(hb.fold("Pokémon CRYSTAL"), "pokemon crystal")
        self.assertEqual(hb.fold("Straße ﬁre"), "strasse fire")
        self.assertEqual(hb.fold_words("  Down the\nmountain,\t\tfast "), "down the mountain, fast")

    def test_descriptions_stay_on_the_box(self):
        catalog = self.described()
        texts = catalog["megadrive"].texts
        # Folded as a search compares them, with the name, kept with the catalog.
        self.assertEqual(texts[hb.game_id("/userdata/roms/megadrive/Sonic.zip")],
                         ("sonic the hedgehog", "sonic runs fast. dr. robotnik waits."))
        self.assertNotIn(hb.game_id("/userdata/roms/megadrive/Bare.zip"), texts)  # none
        self.assertNotIn(hb.game_id("/userdata/roms/megadrive/Hidden.zip"), texts)
        # Never published.
        self.assertNotIn(b"obotnik", catalog["megadrive"].data)
        self.assertNotIn(b"nowboard", catalog["snes"].data)

    def test_search_descriptions(self):
        catalog = self.described()
        comix = hb.game_id("/userdata/roms/megadrive/Comix Zone.zip")
        mario = hb.game_id("/userdata/roms/snes/Mario World.sfc")
        avalanche = hb.game_id("/userdata/roms/snes/Avalanche.sfc")
        search = hb.search_descriptions
        self.assertEqual(search(catalog, "snowboard"), [avalanche])  # not the hidden game
        self.assertEqual(search(catalog, " SNÖWBOARD "), [avalanche])  # case and accents aside
        self.assertEqual(search(catalog, "drawn  into"), [comix])  # across a line break
        # By name, of every system or of one.
        self.assertEqual(search(catalog, "nintendo"), [avalanche, mario])
        self.assertEqual(search(catalog, "nintendo", "snes"), [avalanche, mario])
        self.assertEqual(search(catalog, "nintendo", "megadrive"), [])
        self.assertEqual(search(catalog, "nintendo", "nes"), [])
        # What the name search finds is not found again: Sonic's own description.
        self.assertEqual(search(catalog, "sonic"), [comix])
        # Fewer than three characters are in nearly every description.
        for short in ("by", "  b  ", "", "é"):
            self.assertEqual(search(catalog, short), [], short)
        # In Kid mode, kid games only.
        self.assertEqual(search(self.described(kid=True), "nintendo"), [avalanche])

    def test_search_descriptions_finds_at_most_200(self):
        games = {"snes": [{"path": f"/userdata/roms/snes/{n:03}.sfc", "name": f"Game {n:03}",
                           "desc": "The same old story."} for n in range(250)]}
        found = hb.search_descriptions(self.build(games=games), "old story")
        self.assertEqual(len(found), hb.SEARCH_MAX)
        self.assertEqual(found[0], hb.game_id("/userdata/roms/snes/000.sfc"))
        self.assertEqual(found[-1], hb.game_id("/userdata/roms/snes/199.sfc"))

    def test_folder_art(self):
        top, _ = folder_tree(self.tmp)
        # The thumbnail, else the image; by the folder's place under the
        # system's ROM folder, however the gamelist writes it. Nothing for a
        # folder without a picture, outside the ROM folder, or the top.
        self.assertEqual(hb.folder_art(str(top)), {
            "Racing": str(top / "images/_folder-Racing.png"),
            "Fighting": str(top / "images/_folder-Fighting.png"),
            "Extra": str(top / "images/_folder-Extra.png"),
            "Extra/Demos": str(top / "images/_folder-Demos.png"),
        })
        self.assertEqual(hb.folder_art(str(self.tmp / "roms" / "snes")), {})  # no gamelist
        (top / "gamelist.xml").write_text("<gameList><folder>")
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(hb.folder_art(str(top)), {})

    def test_picture_id(self):
        picture = self.tmp / "racing.png"
        picture.write_bytes(b"\x89PNG one")
        first = hb.picture_id(str(picture))
        self.assertRegex(first, r"^[0-9a-f]{12}$")
        self.assertEqual(hb.picture_id(str(picture)), first)
        # Written again, another picture: by its time, by its size.
        stat = picture.stat()
        os.utime(picture, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
        second = hb.picture_id(str(picture))
        self.assertNotEqual(second, first)
        picture.write_bytes(b"\x89PNG three")
        os.utime(picture, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
        self.assertNotEqual(hb.picture_id(str(picture)), second)
        # The same bytes elsewhere are another file. No file, no id.
        other = self.tmp / "fighting.png"
        shutil.copy2(picture, other)
        self.assertNotEqual(hb.picture_id(str(other)), hb.picture_id(str(picture)))
        self.assertIsNone(hb.picture_id(str(self.tmp / "gone.png")))
        self.assertIsNone(hb.picture_id(str(self.tmp)))
        self.assertIsNone(hb.picture_id("bad\0name.png"))

    def folder_catalog(self, view="always"):
        if not hasattr(self, "tree"):
            self.tree = folder_tree(self.tmp)
        top, games = self.tree
        built = hb.build_catalog(SYNTHETIC["systems"], {"megadrive": games},
                                 {"FolderViewMode": view}, self.tmp / "roms")
        return top, built["megadrive"]

    def test_folders_shown_say_their_picture(self):
        top, system = self.folder_catalog()
        # The folders the page shows, Extra for Extra/Demos too, that have a
        # picture on the box: Fighting has no game, Bare no picture.
        self.assertEqual(system.entry["folders"], {
            name: hb.picture_id(str(top / f"images/_folder-{name.split('/')[-1]}.png"))
            for name in ("Extra", "Extra/Demos", "Racing")})
        # The files stay on the box: Home Assistant names a folder.
        self.assertEqual(system.art, {
            "Racing": str(top / "images/_folder-Racing.png"),
            "Extra": str(top / "images/_folder-Extra.png"),
            "Extra/Demos": str(top / "images/_folder-Demos.png")})
        self.assertNotIn(str(self.tmp), json.dumps(system.entry) + system.data.decode())

    def test_a_new_picture_is_a_new_index_entry_not_new_games(self):
        top, before = self.folder_catalog()
        (top / "images/_folder-Racing.png").write_bytes(b"\x89PNG another mosaic")
        (top / "images/_folder-Demos.png").unlink()
        _, after = self.folder_catalog()
        self.assertEqual(after.entry["hash"], before.entry["hash"])
        self.assertNotEqual(after.entry["folders"]["Racing"], before.entry["folders"]["Racing"])
        self.assertEqual(after.entry["folders"]["Extra"], before.entry["folders"]["Extra"])
        self.assertEqual(list(after.entry["folders"]), ["Extra", "Racing"])  # Demos' is gone

    def test_folders_not_shown_have_no_picture(self):
        # Every game at the top: no folder, so no picture, and no gamelist read.
        _, system = self.folder_catalog("never")
        self.assertNotIn("folders", system.entry)
        self.assertEqual(system.art, {})
        # A single game in its folder shows in its place: Racing, Extra/Demos
        # and Bare are not shown.
        _, system = self.folder_catalog("having multiple games")
        self.assertNotIn("folders", system.entry)

    def test_es_settings(self):
        path = self.tmp / "es_settings.cfg"
        path.write_text('<?xml version="1.0"?>\n<config>\n'
                        '\t<bool name="PublicWebAccess" value="true" />\n'
                        '\t<string name="UIMode" value="Kid" />\n</config>\n')
        self.assertEqual(hb.es_settings(path), {"PublicWebAccess": "true", "UIMode": "Kid"})
        self.assertEqual(hb.es_settings(self.tmp / "nope"), {})


class GameSizeTest(TempDirTest):
    """The space a game takes, as an info answer says it."""

    def file(self, name, size):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def size(self, name, **kwargs):
        return hb.game_size(str(self.tmp / name), **kwargs)

    def test_a_file(self):
        self.file("megadrive/Sonic.zip", 1234)
        self.assertEqual(self.size("megadrive/Sonic.zip"), 1234)

    def test_m3u_counts_each_disc_once(self):
        self.file("saturn/Shooter/Corpse Killer Disc 1 of 2.chd", 1000)
        self.file("saturn/Shooter/discs/Corpse Killer Disc 2 of 2.chd", 2000)
        elsewhere = self.file("elsewhere/Bonus.chd", 400)
        playlist = (b"#EXTM3U\r\n\r\nCorpse Killer Disc 1 of 2.chd\r\n"
                    b"discs/Corpse Killer Disc 2 of 2.chd\r\n"
                    b"./Corpse Killer Disc 1 of 2.chd\r\n"  # the same disc again
                    b"Corpse Killer Disc 3 of 2.chd\r\n"  # missing
                    + str(elsewhere).encode() + b"\r\n")  # absolute
        (self.tmp / "saturn/Shooter/Corpse Killer.m3u").write_bytes(playlist)
        self.assertEqual(self.size("saturn/Shooter/Corpse Killer.m3u"), len(playlist) + 3400)

    def test_m3u_of_cue_sheets_counts_their_tracks(self):
        self.file("psx/FF7/FF7 (Disc 1).bin", 5000)
        self.file("psx/FF7/FF7 (Disc 2).bin", 6000)
        cues = [f'FILE "FF7 (Disc {n}).bin" BINARY\n  TRACK 01 MODE2/2352\n'.encode() for n in (1, 2)]
        for n, cue in enumerate(cues, 1):
            (self.tmp / f"psx/FF7/FF7 (Disc {n}).cue").write_bytes(cue)
        playlist = b"FF7/FF7 (Disc 1).cue\nFF7/FF7 (Disc 2).cue\n"
        (self.tmp / "psx/FF7.m3u").write_bytes(playlist)
        self.assertEqual(self.size("psx/FF7.m3u"), len(playlist) + sum(map(len, cues)) + 11000)

    def test_cue_counts_its_tracks(self):
        folder = "saturn/Nights Into Dreams... (PAL)[!]"
        self.file(f"{folder}/Nights (Track 01 of 3)[!].iso", 4000)
        self.file(f"{folder}/Nights (Track 02 of 3)[!].wav", 500)
        self.file(f"{folder}/track3.wav", 300)
        cue = (b"CATALOG 4974365810207\r\n"
               b'FILE "Nights (Track 01 of 3)[!].iso" BINARY\r\n  TRACK 01 MODE1/2048\r\n'
               b'FILE "Nights (Track 02 of 3)[!].wav" WAVE\r\n  TRACK 02 AUDIO\r\n'
               b"file track3.wav WAVE\r\n  TRACK 03 AUDIO\r\n"  # unquoted, any case
               b'FILE "Nights (Track 01 of 3)[!].iso" BINARY\r\n'  # again
               b'FILE "gone.wav" WAVE\r\n')  # missing
        (self.tmp / folder / "Nights.cue").write_bytes(cue)
        self.assertEqual(self.size(f"{folder}/Nights.cue"), len(cue) + 4800)

    def test_names_in_any_encoding(self):
        # A list in Latin-1 names its file in Latin-1 bytes: found all the same.
        disc = os.fsencode(self.tmp) + b"/Pok\xe9mon.chd"
        with open(disc, "wb") as f:
            f.write(b"x" * 700)
        playlist = b"\xef\xbb\xbfPok\xe9mon.chd\n"  # behind a BOM, too
        (self.tmp / "Pokemon.m3u").write_bytes(playlist)
        self.assertEqual(self.size("Pokemon.m3u"), len(playlist) + 700)

    def test_folder_counts_every_file_under_it(self):
        self.file("ps3/Game.ps3/PS3_GAME/USRDIR/EBOOT.BIN", 7000)
        self.file("ps3/Game.ps3/PS3_DISC.SFB", 100)
        self.file("outside/big.bin", 1_000_000)
        game = self.tmp / "ps3/Game.ps3"
        (game / "link.bin").symlink_to(self.tmp / "outside/big.bin")  # not followed
        (game / "linkdir").symlink_to(self.tmp / "outside", target_is_directory=True)
        os.link(game / "PS3_DISC.SFB", game / "PS3_DISC.again")  # the same file
        (game / "empty").mkdir()
        self.assertEqual(self.size("ps3/Game.ps3"), 7100)
        # 8 files and folders: as many as allowed, measured; more, not at all.
        self.assertEqual(self.size("ps3/Game.ps3", entries=8), 7100)
        with self.assertLogs(hb.log, "INFO"):
            self.assertIsNone(self.size("ps3/Game.ps3", entries=7))

    def test_nothing_readable_no_size(self):
        self.assertIsNone(self.size("gone.zip"))
        self.assertIsNone(hb.game_size(str(self.tmp / "bad\0name.zip")))
        self.file("empty.zip", 0)
        self.assertIsNone(self.size("empty.zip"))
        (self.tmp / "nothing").mkdir()
        self.assertIsNone(self.size("nothing"))
        os.mkfifo(self.tmp / "fifo.m3u")  # not a file: never opened, it would wait
        self.assertIsNone(self.size("fifo.m3u"))
        # Garbage in a playlist: left out, nothing raises.
        playlist = b"disc\x00.chd\n\xff\xfe.chd\n" + b"a" * 5000 + b"\n../fifo.m3u\n"
        (self.tmp / "odd/odd.m3u").parent.mkdir()
        (self.tmp / "odd/odd.m3u").write_bytes(playlist)
        self.assertEqual(self.size("odd/odd.m3u"), len(playlist))

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_unreadable_parts_are_left_out(self):
        self.file("game/a.bin", 100)
        self.file("game/locked/b.bin", 200)
        locked = self.tmp / "game/locked"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        self.assertEqual(self.size("game"), 100)
        self.file("disc.chd", 300)
        playlist = self.tmp / "Locked.m3u"
        playlist.write_bytes(b"disc.chd\n")
        playlist.chmod(0)  # its size is known, what it lists is not
        self.assertEqual(self.size("Locked.m3u"), 9)


class EsApiTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeEs()
        self.addCleanup(self.fake.close)
        self.es = hb.EsApi(self.fake.url)

    def test_default_is_loopback_by_address(self):
        # "localhost" may resolve to ::1, which EmulationStation refuses.
        self.assertEqual(hb.EsApi().base, "http://127.0.0.1:1234")

    def test_systems_and_games(self):
        self.assertEqual([s["name"] for s in self.es.systems()][:2], ["megadrive", "snes"])
        self.assertEqual(self.es.games("snes")[0]["name"], "Super Mario World")
        with self.assertRaises(hb.EsError):
            self.es.games("nope")  # 404

    def test_running(self):
        self.assertIs(self.es.running(), False)  # 201, NO GAME RUNNING
        self.fake.running = SYNTHETIC["games"]["snes"][0]
        self.assertIs(self.es.running(), True)

    def test_launch_posts_the_path(self):
        self.es.launch("/userdata/roms/snes/Mario World.sfc")
        self.assertEqual(self.fake.launched, ["/userdata/roms/snes/Mario World.sfc"])

    def test_media(self):
        self.fake.media["/systems/snes/games/b0/media/thumbnail"] = b"PNG"
        self.assertEqual(self.es.media("snes", "b0", "thumbnail"), b"PNG")
        self.assertIsNone(self.es.media("snes", "b0", "image"))
        self.assertEqual(self.fake.requests[-1], ("GET", "/systems/snes/games/b0/media/image"))

    def test_game(self):
        self.assertEqual(self.es.game("megadrive", "a0")["developer"], "Sonic Team")
        self.assertEqual(self.fake.requests[-1], ("GET", "/systems/megadrive/games/a0"))
        self.assertIsNone(self.es.game("megadrive", "zz"))  # 404: not known
        self.assertIsNone(self.es.game("nope", "a0"))

    def test_path_parts_are_quoted(self):
        self.assertIsNone(self.es.media("a b", "x/../y", "image"))
        self.assertEqual(self.fake.raw[-1], "/systems/a%20b/games/x%2F..%2Fy/media/image")

    def test_proxies_are_ignored(self):
        with mock.patch.dict(os.environ, {"http_proxy": "http://proxy.invalid:9", "no_proxy": ""}):
            self.assertEqual(len(hb.EsApi(self.fake.url).systems()), len(SYNTHETIC["systems"]))

    def test_down(self):
        self.fake.close()
        with self.assertRaises(hb.EsError):
            self.es.systems()
        with self.assertRaises(hb.EsError):
            self.es.running()


class CatalogDaemonTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.fake = FakeEs()
        self.addCleanup(self.fake.close)
        self.fake.games = json.loads(json.dumps(SYNTHETIC["games"]))
        self.run = Recorder()
        self.clock = Clock()
        self.settings = {}
        # boot() looks for a mute button value a crash left: never the box's own.
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=self.clock,
                           es=hb.EsApi(self.fake.url), settings=lambda: self.settings,
                           mute_kept=self.tmp / "mute")

    def published(self):
        out = [(t, p) for t, p in self.run.published() if not t.endswith("/public_web_access")]
        self.run.calls.clear()
        return out

    def refresh(self, **kwargs):
        with self.assertLogs(hb.log, "INFO"):
            return self.d.refresh_catalog(**kwargs)

    def test_systems_then_index(self):
        self.assertTrue(self.refresh())
        published = self.published()
        self.assertEqual([t for t, _ in published], [
            "batocera/test/catalog/system/megadrive", "batocera/test/catalog/system/snes",
            "batocera/test/catalog/index"])
        rows = json.loads(gzip.decompress(published[1][1]))
        self.assertEqual(rows[0][1], "Super Mario World")
        index = json.loads(published[2][1])
        self.assertEqual([(e["name"], e["count"]) for e in index], [("megadrive", 4), ("snes", 1)])
        self.assertEqual(self.d.roms[rows[0][0]].path, "/userdata/roms/snes/Mario World.sfc")
        # Nothing changed, nothing published.
        self.refresh()
        self.assertEqual(self.published(), [])

    def test_only_what_changed(self):
        self.refresh()
        self.published()
        self.fake.games["snes"][0]["playcount"] = "1"
        self.refresh()
        self.assertEqual([t for t, _ in self.published()], [
            "batocera/test/catalog/system/snes", "batocera/test/catalog/index"])

    def test_gone_systems_are_cleared_after_the_index(self):
        self.refresh()
        self.published()
        self.fake.systems = [s for s in SYNTHETIC["systems"] if s["name"] != "snes"]
        self.refresh()
        self.assertEqual(self.published(), [
            ("batocera/test/catalog/index", json.dumps(
                [self.d.catalog["megadrive"].entry], separators=(",", ":"))),
            ("batocera/test/catalog/system/snes", None),
        ])
        self.assertNotIn(hb.game_id("/userdata/roms/snes/Mario World.sfc"), self.d.roms)

    def test_starts_from_the_retained_index(self):
        catalog = hb.build_catalog(SYNTHETIC["systems"], SYNTHETIC["games"])
        index = [catalog["megadrive"].entry, dict(catalog["snes"].entry, hash="0" * 12),
                 {"name": "gone", "hash": "1" * 12}]
        self.d.on_mqtt("batocera/test/catalog/index " + json.dumps(index))
        self.refresh()
        self.assertEqual([(t, p is None) for t, p in self.published()], [
            ("batocera/test/catalog/system/snes", False),
            ("batocera/test/catalog/index", False),
            ("batocera/test/catalog/system/gone", True),
            # No logos now: whatever the earlier run left is cleared.
            ("batocera/test/catalog/logo/megadrive", True),
            ("batocera/test/catalog/logo/snes", True),
            ("batocera/test/catalog/logo/gone", True),
        ])
        # Our own index, seen again, changes nothing.
        self.d.on_mqtt("batocera/test/catalog/index " + json.dumps(index))
        self.refresh()
        self.assertEqual(self.published(), [])

    def test_kid_mode(self):
        self.settings = {"UIMode": "Kid"}
        self.refresh()
        self.assertEqual(list(self.d.catalog), ["megadrive"])

    def test_folder_view_changed_publishes_the_system_again(self):
        self.fake.games["snes"].append({"id": "b1", "path": "/userdata/roms/snes/Zelda/Zelda.sfc",
                                        "name": "Zelda"})
        self.settings = {"FolderViewMode": "always"}
        self.refresh()
        self.published()
        self.settings = {"FolderViewMode": "always", "snes.FolderViewMode": "having multiple games"}
        self.refresh()
        published = self.published()
        self.assertEqual([t for t, _ in published], [
            "batocera/test/catalog/system/snes", "batocera/test/catalog/index"])
        rows = json.loads(gzip.decompress(published[0][1]))
        self.assertEqual({r[1]: r[8] for r in rows}, {"Super Mario World": "", "Zelda": ""})

    def test_public_web_access(self):
        def flags():
            out = [p for t, p in self.run.published() if t.endswith("/public_web_access")]
            self.run.calls.clear()
            return out

        self.settings = {"PublicWebAccess": "true", "UIMode": "Full"}
        self.refresh()
        self.assertEqual(flags(), ["ON"])
        self.refresh()
        self.assertEqual(flags(), [])  # only when it changes
        self.settings = {"UIMode": "Full"}  # ES's default: off
        self.refresh()
        self.assertEqual(flags(), ["OFF"])
        self.settings = {}  # unreadable: not known
        self.fake.close()  # and told even when EmulationStation is down
        with self.assertLogs(hb.log, "WARNING"):
            self.d.refresh_catalog()
        self.assertEqual(flags(), [None])

    def test_es_down_retries(self):
        self.fake.close()
        with self.assertLogs(hb.log, "WARNING"):
            self.assertFalse(self.d.refresh_catalog())
        self.assertEqual(self.published(), [])
        self.assertEqual(self.d.timers["catalog"][0], self.clock.t + hb.CATALOG_RETRY)

    def test_a_system_that_fails_keeps_what_it_had(self):
        self.refresh()
        self.published()
        del self.fake.games["snes"]  # 404
        with self.assertLogs(hb.log, "WARNING"):
            self.d.refresh_catalog()
        self.assertEqual(list(self.d.catalog), ["megadrive", "snes"])
        self.assertEqual(self.published(), [])

    def test_schedule(self):
        self.d.at("catalog", 0, self.d.scheduled_catalog)
        self.assertEqual(self.d.timeout(), 0)
        with self.assertLogs(hb.log, "INFO"):
            self.d.run_timers()
        self.assertEqual(self.d.timers["catalog"][0], self.clock.t + hb.CATALOG_EVERY)
        self.assertEqual(self.d.timeout(), hb.CHECK_EVERY)
        self.clock.t += hb.CATALOG_EVERY
        self.d.game = {"system": "snes"}  # during a game: later
        self.fake.requests.clear()
        self.d.run_timers()
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.d.timers["catalog"][0], self.clock.t + hb.CATALOG_EVERY)

    def test_first_catalog_is_read_during_a_game(self):
        # Started during a game (adopted): without a catalog every cover
        # and launch request is an unknown game until the game ends.
        self.d.game = {"system": "snes"}
        self.d.at("catalog", 0, self.d.scheduled_catalog)
        with self.assertLogs(hb.log, "INFO"):
            self.d.run_timers()
        self.assertEqual(list(self.d.catalog), ["megadrive", "snes"])
        self.assertTrue(self.d.roms)

    def test_cleared_retained_index_is_no_news(self):
        self.d.on_mqtt("batocera/test/catalog/index ")  # no warning
        self.assertIsNone(self.d.index_sent)

    def test_one_system_before_the_whole_catalog_reads_it_all(self):
        # EmulationStation was not up at start, a game ends: everything.
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog(only="snes")
        self.assertEqual(list(self.d.catalog), ["megadrive", "snes"])
        self.assertIn("catalog", self.d.timers)

    SVG = b'\xef\xbb\xbf <?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"/>'
    PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32

    def retained(self, leaf):
        """Payloads published, retained, on <base>/<leaf>."""
        topic = f"batocera/test/{leaf}"
        return [data for cmd, data in self.run.calls
                if cmd[0] == "mosquitto_pub" and cmd[cmd.index("-t") + 1] == topic and "-r" in cmd]

    def test_logos_published_once_and_cleared(self):
        self.fake.media["/systems/megadrive/logo"] = self.SVG
        self.fake.media["/systems/snes/logo"] = self.PNG
        self.refresh()
        self.assertEqual(self.retained("catalog/logo/megadrive"), [self.SVG])
        self.assertEqual(self.retained("catalog/logo/snes"), [self.PNG])
        self.assertEqual([t for t, _ in self.published()], [  # after the catalog
            "batocera/test/catalog/system/megadrive", "batocera/test/catalog/system/snes",
            "batocera/test/catalog/index",
            "batocera/test/catalog/logo/megadrive", "batocera/test/catalog/logo/snes"])
        self.refresh()  # the same logos: nothing
        self.assertEqual(self.published(), [])
        self.fake.media["/systems/snes/logo"] = self.PNG + b"x"  # a new theme
        self.refresh()
        self.assertEqual(self.published(), [("batocera/test/catalog/logo/snes", self.PNG + b"x")])
        del self.fake.media["/systems/snes/logo"]  # a theme without it
        self.refresh()
        self.assertEqual(self.published(), [("batocera/test/catalog/logo/snes", None)])
        self.fake.systems = [s for s in SYNTHETIC["systems"] if s["name"] != "megadrive"]
        self.refresh()  # a system that leaves the catalog loses its logo
        self.assertEqual(self.retained("catalog/logo/megadrive"), [None])
        self.assertEqual(self.published()[-1], ("batocera/test/catalog/logo/megadrive", None))

    def test_logos_only_on_a_full_read(self):
        self.refresh()
        self.fake.requests.clear()
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog(only="snes")
        self.assertNotIn(("GET", "/systems/snes/logo"), self.fake.requests)

    def test_bad_logo_is_skipped(self):
        # snes: 404, no logo and no warning. megadrive: an error page, then
        # an SVG too big: never published, one warning.
        self.fake.media["/systems/megadrive/logo"] = b"<html><body>oops</body></html>"
        with self.assertLogs(hb.log, "INFO") as logs:
            self.assertTrue(self.d.refresh_catalog())
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("megadrive", warnings[0])
        self.fake.media["/systems/megadrive/logo"] = b"<svg>" + b" " * hb.LOGO_MAX
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.refresh_catalog()
        self.assertEqual([r for r in logs.records if r.levelname == "WARNING"], [])
        topics = [t for t, _ in self.published()]
        self.assertIn("batocera/test/catalog/index", topics)
        self.assertFalse([t for t in topics if "/catalog/logo/" in t])

    def test_es_down_while_reading_logos(self):
        with mock.patch.object(self.d.es, "logo", side_effect=hb.EsError("down")) as logo:
            with self.assertLogs(hb.log, "INFO") as logs:
                self.assertTrue(self.d.refresh_catalog())
        self.assertEqual(logo.call_count, 1)  # not once per system
        self.assertTrue([r for r in logs.records if r.levelname == "WARNING"])
        topics = [t for t, _ in self.published()]
        self.assertIn("batocera/test/catalog/index", topics)
        self.assertFalse([t for t in topics if "/catalog/logo/" in t])

    def test_logos_after_a_restart(self):
        # An earlier run left its index, and maybe logos, on the broker: the
        # first read publishes every logo again and clears the others, so
        # none of the old ones stays behind.
        catalog = hb.build_catalog(SYNTHETIC["systems"], SYNTHETIC["games"])
        index = [catalog["megadrive"].entry, catalog["snes"].entry,
                 {"name": "gone", "hash": "1" * 12}]
        self.d.on_mqtt("batocera/test/catalog/index " + json.dumps(index))
        self.fake.media["/systems/snes/logo"] = self.PNG
        self.refresh()
        self.assertEqual(self.retained("catalog/logo/snes"), [self.PNG])
        self.assertEqual(self.retained("catalog/logo/megadrive"), [None])  # lost its logo
        self.assertEqual(self.retained("catalog/logo/gone"), [None])  # left the catalog
        self.published()
        self.refresh()  # then only changes
        self.assertEqual(self.published(), [])

    def test_svg_after_a_comment_or_doctype(self):
        for head in (b"<!-- Generator: Adobe Illustrator 24 -->\n",
                     b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
                     b'"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n',
                     b'<?xml version="1.0"?>\n<!-- a -->\n<!DOCTYPE svg>\n'):
            self.assertEqual(hb.image_type(head + b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
                             "image/svg+xml")
        self.assertIsNone(hb.image_type(b"<?xml version='1.0'?><html><svg/></html>"))
        self.assertIsNone(hb.image_type(b"<!-- <svg/> -->"))
        # A DOCTYPE with its own entities, as Illustrator writes it.
        self.assertEqual(hb.image_type(b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x.dtd" [\n'
                                       b'  <!ENTITY ns_svg "http://www.w3.org/2000/svg">\n]>\n<svg/>'),
                         "image/svg+xml")

    def test_image_type_is_quick_on_anything(self):
        for junk in (b"<!---->" + b" " * 28 + b"x", b"<!DOCTYPE html>" + b"\n" * 28 + b"<html>",
                     b"<!---->" + b" " * 4000 + b"x"):
            start = time.monotonic()
            self.assertIsNone(hb.image_type(junk))
            self.assertLess(time.monotonic() - start, 0.1)

    def test_first_read_waits_for_the_index_left_on_the_broker(self):
        # mosquitto_sub hands back an earlier run's index a moment after the
        # start: the first read waits for it, so no logo is left behind.
        catalog = hb.build_catalog(SYNTHETIC["systems"], SYNTHETIC["games"])
        index = [catalog["megadrive"].entry, {"name": "gone", "hash": "1" * 12}]
        self.d.screen_every = 0
        with mock.patch.object(hb, "running_launcher", return_value=None):
            self.d.boot()
        self.d.run_timers()
        self.assertFalse(self.retained("catalog/index"), "not read before the index came")
        self.d.on_mqtt("batocera/test/catalog/index " + json.dumps(index))
        with self.assertLogs(hb.log, "INFO"):
            self.d.run_timers()
        self.assertEqual(self.retained("catalog/logo/gone"), [None])  # left the catalog
        self.assertEqual(self.retained("catalog/logo/megadrive"), [None])  # has no logo

    def test_first_read_without_an_index_left(self):
        self.d.screen_every = 0
        with mock.patch.object(hb, "running_launcher", return_value=None):
            self.d.boot()
        self.d.run_timers()
        self.assertFalse(self.retained("catalog/index"))
        self.clock.t += hb.INDEX_WAIT
        with self.assertLogs(hb.log, "INFO"):
            self.d.run_timers()
        self.assertTrue(self.retained("catalog/index"))

    def test_after_a_game_its_system_is_read_again(self):
        self.refresh()
        self.d.game = {"name": "Super Mario World", "system": "snes", "emulator": "libretro",
                       "started": self.clock.t - 60, "id": "x", "frozen": []}
        with self.assertLogs(hb.log, "INFO"):
            self.d.end()
        self.clock.t += hb.CATALOG_AFTER_GAME
        self.fake.requests.clear()
        with self.assertLogs(hb.log, "INFO"):
            self.d.run_timers()
        self.assertEqual(self.fake.requests, [("GET", "/systems"), ("GET", "/systems/snes/games")])
        self.assertEqual(list(self.d.catalog), ["megadrive", "snes"])


class RequestTest(unittest.TestCase):
    SONIC = hb.game_id("/userdata/roms/megadrive/Sonic.zip")
    BARE = hb.game_id("/userdata/roms/megadrive/Bare.zip")

    def setUp(self):
        self.fake = FakeEs()
        self.addCleanup(self.fake.close)
        self.run = FfmpegRecorder()
        self.clock = Clock()
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=self.clock,
                           es=hb.EsApi(self.fake.url), settings=dict)
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog()
        self.run.calls.clear()
        self.fake.media["/systems/megadrive/games/a0/media/thumbnail"] = b"PNG"

    def request(self, **req):
        req.setdefault("id", "0123abcd")
        self.d.on_mqtt("batocera/test/req " + json.dumps(req))
        answers = [(t, json.loads(p)) for t, p in self.run.published() if "/resp/" in t]
        self.calls = list(self.run.calls)
        self.run.calls.clear()
        return answers

    def answer(self, **req):
        [(topic, answer)] = self.request(**req)
        self.assertEqual(topic, "batocera/test/resp/" + req.get("id", "0123abcd"))
        return answer

    def test_dropped(self):
        with self.assertLogs(hb.log, "WARNING"):
            for line in ('{"op": "refresh", "id": "0123ABCD"}', '{"op": "refresh", "id": "0123"}',
                         '{"op": "refresh"}', "not json", "[1, 2]",
                         json.dumps({"op": "cover", "id": "0123abcd", "pad": "x" * 4096})):
                self.d.on_mqtt("batocera/test/req " + line)
        self.assertEqual(self.run.calls, [])

    def test_unknown_op(self):
        with self.assertLogs(hb.log, "WARNING"):
            for op in ("reboot", [], {}, None):
                self.assertEqual(self.answer(op=op),
                                 {"id": "0123abcd", "ok": False, "error": "bad_request"}, op)

    def test_answers_are_not_retained(self):
        self.request(op="cover", game="nope")
        [(cmd, _)] = self.calls
        self.assertEqual(cmd, ["mosquitto_pub", "-q", "1", "-t", "batocera/test/resp/0123abcd", "-s"])

    def test_cover(self):
        answer = self.answer(op="cover", system="megadrive", game=self.SONIC)
        self.assertEqual(base64.b64decode(answer.pop("jpeg")), b"\xff\xd8fake")
        self.assertEqual(answer, {"id": "0123abcd", "ok": True})
        ffmpeg = next(c for c, _ in self.calls if "ffmpeg" in c)
        self.assertEqual(ffmpeg[:4], ["nice", "-n", "19", "ffmpeg"])
        self.assertIn("scale='min(256,iw)':'min(256,ih)':force_original_aspect_ratio=decrease", ffmpeg)

    def test_cover_errors(self):
        self.assertEqual(self.answer(op="cover", game="0" * 12)["error"], "unknown_game")
        self.assertEqual(self.answer(op="cover", system="snes", game=self.SONIC)["error"],
                         "unknown_game")
        self.assertEqual(self.answer(op="cover", game=self.BARE)["error"], "no_cover")
        sor = hb.game_id("/userdata/roms/megadrive/Streets of Rage.zip")
        self.assertEqual(self.answer(op="cover", game=sor)["error"], "no_cover")  # 404
        self.run = Recorder()  # ffmpeg writes nothing
        self.d.run = self.run
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(op="cover", game=self.SONIC)["error"], "failed")
        self.fake.close()
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(op="cover", game=self.SONIC)["error"], "es_unreachable")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_cover_for_real(self):
        png = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                              "testsrc=size=1200x900", "-frames:v", "1", "-f", "image2pipe",
                              "-c:v", "png", "-"], capture_output=True, check=True).stdout
        self.fake.media["/systems/megadrive/games/a0/media/thumbnail"] = png
        self.d.run = self.run = RealFfmpeg()
        jpeg = base64.b64decode(self.answer(op="cover", game=self.SONIC)["jpeg"])
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", "-"], input=jpeg, capture_output=True, check=True)
        self.assertEqual(size.stdout.decode().strip(), "256,192")

    def test_info(self):
        self.assertEqual(self.answer(op="info", system="megadrive", game=self.SONIC), {
            "id": "0123abcd", "ok": True, "desc": "Sonic runs fast.\nDr. Robotnik waits.",
            "developer": "Sonic Team", "publisher": "Sega", "gametime": 4321})
        # One game asked of EmulationStation, by its own id, not the system's list.
        self.assertEqual(self.fake.requests[-1], ("GET", "/systems/megadrive/games/a0"))
        # Unscraped and never played: nothing more to say, and that is no error.
        # (Neither ROM is on this machine: no size either.)
        self.assertEqual(self.answer(op="info", game=self.BARE), {"id": "0123abcd", "ok": True})

    def test_info_says_the_size(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rom = Path(tmp.name) / "Sonic.zip"
        rom.write_bytes(b"x" * 2048)
        self.d.roms[self.SONIC] = self.d.roms[self.SONIC]._replace(path=str(rom))
        self.assertEqual(self.answer(op="info", game=self.SONIC), {
            "id": "0123abcd", "ok": True, "desc": "Sonic runs fast.\nDr. Robotnik waits.",
            "developer": "Sonic Team", "publisher": "Sega", "gametime": 4321, "size": 2048})
        # Gone, or a path nothing can stat: no size, the rest still said.
        for path in (rom.with_name("gone.zip"), "bad\0name.zip"):
            self.d.roms[self.SONIC] = self.d.roms[self.SONIC]._replace(path=str(path))
            answer = self.answer(op="info", game=self.SONIC)
            self.assertNotIn("size", answer)
            self.assertEqual((answer["ok"], answer["gametime"]), (True, 4321))

    def test_info_errors(self):
        self.assertEqual(self.answer(op="info", game="0" * 12)["error"], "unknown_game")
        self.assertEqual(self.answer(op="info", game=["a0"])["error"], "unknown_game")
        self.assertEqual(self.answer(op="info", system="snes", game=self.SONIC)["error"],
                         "unknown_game")
        self.fake.games = {"megadrive": []}  # gone since the catalog was read
        self.assertEqual(self.answer(op="info", game=self.SONIC)["error"], "unknown_game")
        self.fake.close()
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(op="info", game=self.SONIC)["error"], "es_unreachable")

    def test_search(self):
        asked = len(self.fake.requests)
        self.assertEqual(self.answer(op="search", query="Robotnik"),
                         {"id": "0123abcd", "ok": True, "games": [self.SONIC]})
        self.assertEqual(self.answer(op="search", query="robotnik", system="megadrive")["games"],
                         [self.SONIC])
        self.assertEqual(self.answer(op="search", query="robotnik", system="snes")["games"], [])
        self.assertEqual(self.answer(op="search", query="sonic")["games"], [])  # in its name
        self.assertEqual(self.answer(op="search", query="ro")["games"], [])  # too short
        # From what the catalog kept: EmulationStation is not asked.
        self.assertEqual(len(self.fake.requests), asked)

    def test_search_errors(self):
        for req in ({}, {"query": 3}, {"query": None}, {"query": "sonic", "system": ["snes"]}):
            self.assertEqual(self.answer(op="search", **req)["error"], "bad_request", req)

    def start_line(self, rom="/userdata/roms/megadrive/Sonic.zip"):
        return "\t".join(["gameStart", str(os.getpid()), "megadrive", "libretro",
                          "genesisplusgx", rom])

    def test_launch_when_idle(self):
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="launch", system="megadrive", game=self.SONIC),
                             {"id": "0123abcd", "ok": True})
        self.assertEqual(self.fake.launched, ["/userdata/roms/megadrive/Sonic.zip"])
        self.assertIn("launch", self.d.timers)
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line())  # the hook sees a normal launch
        self.assertIsNone(self.d.launching)
        self.assertNotIn("launch", self.d.timers)

    def test_launch_refused(self):
        self.assertEqual(self.answer(op="launch", game="/userdata/roms/x.zip")["error"],
                         "unknown_game")
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/lock ON")
            self.assertEqual(self.answer(op="launch", game=self.SONIC)["error"], "locked")
        self.assertEqual(self.fake.launched, [])

    def test_launch_quits_the_running_game_first(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line(rom="/userdata/roms/megadrive/Bare.zip"))
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]
        with mock.patch.object(hb.Daemon, "stop") as stop, self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.request(op="launch", game=self.SONIC), [])
            stop.assert_called_once()
        # Not yet: EmulationStation still says a game runs.
        self.assertEqual(self.fake.launched, [])
        self.assertEqual(self.request(op="launch", game=self.BARE)[0][1]["error"], "busy")
        self.clock.t += hb.LAUNCH_POLL
        self.d.run_timers()
        self.assertEqual(self.fake.launched, [])
        self.fake.running = None
        self.clock.t += hb.LAUNCH_POLL
        self.d.run_timers()
        self.assertEqual(self.fake.launched, ["/userdata/roms/megadrive/Sonic.zip"])
        self.assertEqual(self.run.published()[-1][0], "batocera/test/resp/0123abcd")

    def test_launch_gives_up_when_es_stays_busy(self):
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]
        self.request(op="launch", game=self.SONIC)
        with self.assertLogs(hb.log, "WARNING"):
            for _ in range(hb.LAUNCH_IDLE_WAIT):
                self.clock.t += hb.LAUNCH_POLL
                self.d.run_timers()
        self.assertEqual([json.loads(p)["error"] for t, p in self.run.published()], ["busy"])
        self.assertEqual(self.fake.launched, [])
        self.assertIsNone(self.d.launching)

    def test_lock_while_waiting(self):
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]
        self.request(op="launch", game=self.SONIC)
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/lock ON")
        self.fake.running = None
        self.clock.t += hb.LAUNCH_POLL
        self.d.run_timers()
        self.assertEqual([json.loads(p)["error"] for t, p in self.run.published()], ["locked"])
        self.assertEqual(self.fake.launched, [])

    def test_launched_game_that_never_starts(self):
        with self.assertLogs(hb.log, "INFO"):
            self.request(op="launch", game=self.SONIC)
        self.clock.t += hb.LAUNCH_START_WAIT
        with self.assertLogs(hb.log, "WARNING") as logs:
            self.d.run_timers()
        self.assertIn("did not start", "\n".join(logs.output))
        self.assertIsNone(self.d.launching)

    def test_launch_with_es_down(self):
        self.fake.close()
        with self.assertLogs(hb.log, "WARNING"):
            self.request(op="launch", game=self.SONIC)
            self.clock.t += hb.LAUNCH_IDLE_WAIT
            self.d.run_timers()
        self.assertEqual([json.loads(p)["error"] for t, p in self.run.published()],
                         ["es_unreachable"])

    def play(self, hotkeys):
        context = Path(self.tmp.name) / "hotkeygen.context"
        self.d.hotkeys = [context]
        if hotkeys is not None:
            context.write_text(hotkeys)
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line())
        self.clock.t += hb.PAUSABLE_AFTER
        self.run.calls.clear()
        self.d.run_timers()
        return self.run.published()

    def test_pausable(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for hotkeys, flag in [
            ('{"name": "retroarch", "keys": {"exit": ["KEY_LEFTCTRL", "KEY_C"], "pause": "KEY_P"}}', "ON"),
            ('{"name": "dolphin", "keys": {"exit": ["KEY_LEFTALT", "KEY_F4"]}}', "OFF"),
            ('{"exit": "KEY_ESC", "pause": "KEY_P"}', "ON"),
            ('{"context": {"name": "mame", "keys": {"pause": "KEY_P"}}, "include_common": true}', "ON"),
            ('{"context": {"name": "citron", "keys": {"exit": "KEY_F4"}}, "include_common": false}', "OFF"),
            ('{"context": null, "include_common": true}', None),
            ("not json", None),
            (None, None),  # no context file
        ]:
            with self.subTest(hotkeys=hotkeys):
                self.assertEqual(self.play(hotkeys), [("batocera/test/pausable", flag)])

    def test_pause_and_resume(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.play('{"name": "mame", "keys": {"pause": "KEY_P"}}')
        self.run.calls.clear()
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="pause", paused=True),
                             {"id": "0123abcd", "ok": True, "paused": True})
        self.assertIn((["hotkeygen", "--send", "pause"], None), self.calls)
        self.assertIn(("batocera/test/paused", "ON"), [
            (c[c.index("-t") + 1], i.decode()) for c, i in self.calls if c[0] == "mosquitto_pub"])
        # Already paused: no hotkey, it would resume.
        self.assertEqual(self.answer(op="pause", paused=True)["paused"], True)
        self.assertNotIn((["hotkeygen", "--send", "pause"], None), self.calls)
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="pause", paused=False)["paused"], False)
        self.assertIn((["hotkeygen", "--send", "pause"], None), self.calls)

    def test_pause_refused(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assertEqual(self.answer(op="pause", paused=True)["error"], "not_playing")
        self.play('{"name": "dolphin", "keys": {"exit": "KEY_ESC"}}')
        self.assertEqual(self.answer(op="pause", paused="yes")["error"], "bad_request")
        self.assertEqual(self.answer(op="pause", paused=True)["error"], "not_pausable")
        self.assertNotIn("hotkeygen", [c[0] for c, _ in self.calls])

    def test_pause_when_not_known_is_tried(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.play(None)

        class NoHotkeygen(Recorder):
            def __call__(self, cmd, input=None, **kwargs):
                super().__call__(cmd, input, **kwargs)
                if cmd[0] == "hotkeygen":
                    raise FileNotFoundError("hotkeygen")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

        self.d.run = self.run = NoHotkeygen()
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(op="pause", paused=True)["error"], "failed")
        self.assertIn((["hotkeygen", "--send", "pause"], None), self.calls)
        self.assertFalse(self.d.game["paused"])

    def test_refresh(self):
        self.fake.games = dict(SYNTHETIC["games"], snes=[])
        with self.assertLogs(hb.log, "INFO"):
            answers = self.request(op="refresh")
        self.assertEqual(answers, [("batocera/test/resp/0123abcd", {"id": "0123abcd", "ok": True})])
        self.assertEqual(list(self.d.catalog), ["megadrive"])
        self.fake.close()
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="refresh")["error"], "es_unreachable")

    POWEROFF = (["shutdown", "-P", "-h", "now"], None)

    def can_shut_down(self):
        """EmulationStation runs (es_up); its flag goes to a temporary folder.
        The power off is only recorded, never run."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d.shutdown_flag = Path(tmp.name) / "shutdown.please"
        self.es_up = True
        self.d.es_alive = lambda: self.es_up

    def step(self):
        """One look later: the commands run then."""
        self.run.calls.clear()
        self.clock.t += hb.SHUTDOWN_POLL
        self.d.run_timers()
        return list(self.run.calls)

    def errors(self):
        return [json.loads(p).get("error") for t, p in self.run.published() if "/resp/" in t]

    def test_shutdown_when_idle(self):
        self.can_shut_down()
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="shutdown"), {"id": "0123abcd", "ok": True})
        # As EmulationStation's SHUTDOWN SYSTEM: the flag that keeps it from
        # being started again, then it quits, saving the gamelists...
        self.assertTrue(self.d.shutdown_flag.exists())
        self.assertEqual(self.fake.quits, 1)
        self.assertNotIn(self.POWEROFF, self.calls)
        # ...and the power off once it has left, not before.
        self.assertNotIn(self.POWEROFF, self.step())
        self.es_up = False
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.step(), [self.POWEROFF])

    def test_shutdown_quits_the_game_first(self):
        self.can_shut_down()
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line())
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]
        with mock.patch.object(hb.Daemon, "stop") as stop, self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.request(op="shutdown"), [])
            stop.assert_called_once()
            # A game started meanwhile is quit too.
            self.d.on_line(self.start_line(rom="/userdata/roms/megadrive/Bare.zip"))
            self.assertEqual(stop.call_count, 2)
        # Asked again, or a launch: it is going off.
        self.assertEqual(self.answer(op="shutdown", id="0123abce")["error"], "shutting_down")
        self.assertEqual(self.answer(op="launch", game=self.SONIC, id="0123abcf")["error"],
                         "shutting_down")
        self.step()
        self.assertEqual(self.fake.quits, 0)  # not while EmulationStation runs the game
        self.fake.running = None
        self.step()
        self.assertEqual(self.fake.quits, 1)
        self.assertEqual(self.errors(), [None])  # the first request's answer: ok

    def test_shutdown_ends_a_launch_in_progress(self):
        self.can_shut_down()
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]
        self.request(op="launch", game=self.SONIC)  # waiting for EmulationStation
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.request(op="shutdown", id="0123abce"), [
                ("batocera/test/resp/0123abcd",
                 {"id": "0123abcd", "ok": False, "error": "shutting_down"})])
        self.assertIsNone(self.d.launching)
        self.assertNotIn("launch", self.d.timers)

    def test_shutdown_without_emulationstation(self):
        # Not started at boot, or gone: nothing to save, off at once.
        self.can_shut_down()
        self.es_up = False
        with self.assertLogs(hb.log, "INFO"):
            self.assertEqual(self.answer(op="shutdown"), {"id": "0123abcd", "ok": True})
        self.assertEqual(self.calls[-1], self.POWEROFF)  # after the answer went out
        self.assertEqual(self.fake.quits, 0)

    def test_shutdown_when_emulationstation_does_not_leave(self):
        self.can_shut_down()
        with self.assertLogs(hb.log, "INFO"):
            self.answer(op="shutdown")
        for _ in range(hb.ES_QUIT_WAIT // hb.SHUTDOWN_POLL - 1):
            self.assertNotIn(self.POWEROFF, self.step())
        with self.assertLogs(hb.log, "WARNING"):
            self.assertIn(self.POWEROFF, self.step())

    def test_shutdown_refused(self):
        self.can_shut_down()
        self.fake.running = SYNTHETIC["games"]["megadrive"][3]  # it never ends
        with self.assertLogs(hb.log, "INFO"):
            self.request(op="shutdown")
            for _ in range(hb.SHUTDOWN_IDLE_WAIT // hb.SHUTDOWN_POLL):
                self.clock.t += hb.SHUTDOWN_POLL
                self.d.run_timers()
        self.assertEqual(self.errors(), ["busy"])
        self.run.calls.clear()
        self.fake.running = None
        self.fake.quit_status = 500
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(op="shutdown")["error"], "es_unreachable")
        self.fake.close()
        with self.assertLogs(hb.log, "WARNING"):
            self.request(op="shutdown")
            for _ in range(hb.SHUTDOWN_IDLE_WAIT // hb.SHUTDOWN_POLL):
                self.clock.t += hb.SHUTDOWN_POLL
                self.d.run_timers()
        self.assertEqual(self.errors(), ["es_unreachable"])
        # Still on, and EmulationStation is started again if it leaves.
        self.assertFalse(self.d.shutdown_flag.exists())
        self.assertIsNone(self.d.shutting_down)
        self.assertNotIn(self.POWEROFF, self.run.calls)

    def test_failed_power_off_can_be_asked_again(self):
        self.can_shut_down()
        self.es_up = False

        class NoShutdown(Recorder):
            def __call__(self, cmd, input=None, **kwargs):
                super().__call__(cmd, input, **kwargs)
                if cmd[0] == "shutdown":
                    raise FileNotFoundError("shutdown")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

        self.d.run = self.run = NoShutdown()
        with self.assertLogs(hb.log, "WARNING"):
            self.answer(op="shutdown")
        self.assertIsNone(self.d.shutting_down)


# ip and ethtool, as Batocera 43 answers them (iproute2 6.11, an Intel NIC).
NET_ROUTES = [{"dst": "default", "gateway": "192.0.2.254", "dev": "eth0", "flags": []}]
NET_ADDRS = [{
    "ifindex": 2, "ifname": "eth0", "link_type": "ether", "address": "38:05:25:0a:0b:0c",
    "broadcast": "ff:ff:ff:ff:ff:ff",
    "addr_info": [
        {"family": "inet", "local": "192.0.2.10", "prefixlen": 24, "broadcast": "192.0.2.255"},
        {"family": "inet6", "local": "fe80::1", "prefixlen": 64, "scope": "link"},
    ],
}]
ETHTOOL = "Settings for eth0:\n\tSupports Wake-on: {}\n\tWake-on: {}\n\tLink detected: yes\n"


class FolderPictureTest(TempDirTest):
    """The pictures of the folders, from the gamelist to the cover request."""

    def setUp(self):
        super().setUp()
        self.top, games = folder_tree(self.tmp)
        self.fake = FakeEs()
        self.addCleanup(self.fake.close)
        self.fake.systems = SYNTHETIC["systems"][:1]
        self.fake.games = {"megadrive": games}
        self.run = FfmpegRecorder()
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=Clock(),
                           es=hb.EsApi(self.fake.url), rom_root=self.tmp / "roms",
                           settings=lambda: {"FolderViewMode": "always"})
        self.refresh()

    def refresh(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog()
        published = [t.removeprefix("batocera/test/") for t, _ in self.run.published()
                     if "/catalog/" in t]
        self.run.calls.clear()
        return published

    def answer(self, **req):
        self.d.on_mqtt("batocera/test/req " + json.dumps({"id": "0123abcd", "op": "cover", **req}))
        [answer] = [json.loads(p) for t, p in self.run.published() if "/resp/" in t]
        self.calls = [cmd for cmd, _ in self.run.calls]
        self.run.calls.clear()
        return answer

    def test_a_new_picture_publishes_the_index_alone(self):
        self.assertEqual(self.refresh(), [])  # nothing changed
        index = json.loads(self.d.index_sent)
        self.assertEqual(list(index[0]["folders"]), ["Extra", "Extra/Demos", "Racing"])
        (self.top / "images/_folder-Racing.png").write_bytes(b"\x89PNG another mosaic")
        self.assertEqual(self.refresh(), ["catalog/index"])
        self.assertNotEqual(json.loads(self.d.index_sent)[0]["folders"]["Racing"],
                            index[0]["folders"]["Racing"])

    def test_cover_of_a_folder(self):
        asked = len(self.fake.requests)
        answer = self.answer(system="megadrive", folder="Extra/Demos")
        self.assertEqual(base64.b64decode(answer.pop("jpeg")), b"\xff\xd8fake")
        self.assertEqual(answer, {"id": "0123abcd", "ok": True})
        # Its file, read by ffmpeg as a game's cover is: EmulationStation is not asked.
        [ffmpeg] = [cmd for cmd in self.calls if "ffmpeg" in cmd]
        self.assertEqual(ffmpeg[:4], ["nice", "-n", "19", "ffmpeg"])
        self.assertEqual(ffmpeg[ffmpeg.index("-i") + 1], str(self.top / "images/_folder-Demos.png"))
        self.assertIn("scale='min(256,iw)':'min(256,ih)':force_original_aspect_ratio=decrease", ffmpeg)
        self.assertEqual(len(self.fake.requests), asked)

    def test_only_a_folder_the_catalog_read(self):
        # Never a path from the broker: a folder is named, and only one the
        # catalog shows with a picture has a file to read.
        picture = str(self.top / "images/_folder-Racing.png")
        for req in ({"system": "megadrive", "folder": "Fighting"},  # no game in it
                    {"system": "megadrive", "folder": "Bare"},  # no picture
                    {"system": "megadrive", "folder": "Nope"},
                    {"system": "megadrive", "folder": ""},
                    {"system": "megadrive", "folder": "Racing/../Racing"},
                    {"system": "megadrive", "folder": picture},
                    {"system": "megadrive", "folder": "images/_folder-Racing.png"},
                    {"system": "megadrive", "folder": ["Racing"]},
                    {"system": "snes", "folder": "Racing"},
                    {"system": ["megadrive"], "folder": "Racing"},
                    {"folder": "Racing"}):
            self.assertEqual(self.answer(**req), {"id": "0123abcd", "ok": False, "error": "no_cover"},
                             req)
            self.assertFalse([cmd for cmd in self.calls if "ffmpeg" in cmd], req)

    def test_a_picture_ffmpeg_cannot_read(self):
        self.d.run = self.run = Recorder()  # ffmpeg writes nothing
        with self.assertLogs(hb.log, "WARNING"):
            self.assertEqual(self.answer(system="megadrive", folder="Racing")["error"], "failed")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_cover_of_a_folder_for_real(self):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc=size=1200x900", "-frames:v", "1",
                        str(self.top / "images/_folder-Racing.png")], check=True)
        self.d.run = self.run = RealFfmpeg()
        jpeg = base64.b64decode(self.answer(system="megadrive", folder="Racing")["jpeg"])
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", "-"], input=jpeg, capture_output=True, check=True)
        self.assertEqual(size.stdout.decode().strip(), "256,192")


class NetRecorder(Recorder):
    """Records like Recorder; ip and ethtool answer as on a box, and
    ethtool -s sets Wake-on."""

    def __init__(self, wol="g", supported="pumbg", routes=NET_ROUTES, addrs=NET_ADDRS):
        super().__init__()
        self.wol, self.supported, self.routes, self.addrs = wol, supported, routes, addrs

    def __call__(self, cmd, input=None, **kwargs):
        super().__call__(cmd, input, **kwargs)
        out = b""
        if cmd[:2] == ["ip", "-j"]:
            out = json.dumps(self.routes if "route" in cmd else self.addrs).encode()
        elif cmd[:2] == ["ethtool", "-s"]:
            self.wol = cmd[-1]
        elif cmd[0] == "ethtool":
            out = ETHTOOL.format(self.supported, self.wol).encode()
        return subprocess.CompletedProcess(cmd, 0, out, b"")


class NetworkTest(unittest.TestCase):
    def check(self, wake_on_lan=False, **net):
        self.run = NetRecorder(**net)
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=Clock(),
                           wake_on_lan=wake_on_lan)
        with self.assertLogs(hb.log, "INFO"):
            self.d.check_network()
        return self.reports()

    def reports(self):
        return [json.loads(p) for t, p in self.run.published() if t == "batocera/test/network"]

    def test_how_to_wake_the_box(self):
        self.assertEqual(self.check(), [{
            "interface": "eth0", "mac": "38:05:25:0a:0b:0c", "broadcast": "192.0.2.255",
            "wake_on": "g", "supports_wake_on": "pumbg"}])
        self.assertNotIn(["ethtool", "-s", "eth0", "wol", "g"], [c for c, _ in self.run.calls])
        self.assertEqual(self.d.timers["network"][0], self.d.uptime() + hb.NETWORK_EVERY)
        self.run.calls.clear()
        self.d.check_network()
        self.assertEqual(self.reports(), [])  # retained: only when it changes

    def test_wake_on_lan_left_as_it_is(self):
        # Off on purpose, maybe: the report says so and nothing changes.
        self.assertEqual(self.check(wol="d"), [{
            "interface": "eth0", "mac": "38:05:25:0a:0b:0c", "broadcast": "192.0.2.255",
            "wake_on": "d", "supports_wake_on": "pumbg"}])
        self.assertNotIn("-s", [c[1] for c, _ in self.run.calls if c[0] == "ethtool"])

    def test_wake_on_lan_turned_on_once_when_asked(self):
        [report] = self.check(wake_on_lan=True, wol="d")
        self.assertIn(["ethtool", "-s", "eth0", "wol", "g"], [c for c, _ in self.run.calls])
        self.assertEqual(report["wake_on"], "g")
        self.run.wol = "d"  # turned off again: that is someone's choice
        self.run.calls.clear()
        with self.assertLogs(hb.log, "INFO"):
            self.d.check_network()
        self.assertEqual(self.reports()[0]["wake_on"], "d")
        self.assertNotIn(["ethtool", "-s", "eth0", "wol", "g"], [c for c, _ in self.run.calls])

    def test_a_card_that_cannot_wake(self):
        [report] = self.check(wake_on_lan=True, wol="d", supported="d")
        self.assertEqual((report["wake_on"], report["supports_wake_on"]), ("d", "d"))
        self.assertNotIn("-s", [c[1] for c, _ in self.run.calls if c[0] == "ethtool"])

    def test_the_route_the_kernel_uses(self):
        routes = [{"dst": "default", "dev": "wlan0", "metric": 600},
                  {"dst": "default", "dev": "eth0", "metric": 100}]
        self.assertEqual(self.check(routes=routes)[0]["interface"], "eth0")
        self.assertIn(["ip", "-j", "addr", "show", "dev", "eth0"], [c for c, _ in self.run.calls])

    def test_no_network_yet(self):
        self.run = NetRecorder(routes=[])
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=Clock())
        self.d.check_network()
        self.assertEqual(self.reports(), [])
        self.assertEqual(self.d.timers["network"][0], self.d.uptime() + hb.NETWORK_RETRY)

    def test_what_cannot_be_told_is_empty(self):
        class Missing(Recorder):  # no ethtool, and ip says odd things
            def __call__(self, cmd, input=None, **kwargs):
                super().__call__(cmd, input, **kwargs)
                if cmd[0] == "ethtool":
                    raise FileNotFoundError("ethtool")
                out = (json.dumps(NET_ROUTES) if "route" in cmd
                       else '[{"address": "not a mac", "addr_info": "nope"}]')
                return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")

        self.run = Missing()
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=Clock())
        with self.assertLogs(hb.log, "INFO"):
            self.d.check_network()
        self.assertEqual(self.reports(), [{"interface": "eth0", "mac": "", "broadcast": "",
                                           "wake_on": "", "supports_wake_on": ""}])
        self.assertEqual(hb.default_interface(Recorder()), None)  # ip answers nothing


class DaemonTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.run = Recorder()
        self.clock = Clock()
        self.d = hb.Daemon("batocera/test", {"XDG_CONFIG_HOME": "/x"}, run=self.run, now=self.clock,
                           uptime=self.clock)
        system = self.tmp / "roms" / "megadrive"
        system.mkdir(parents=True)
        (system / "gamelist.xml").write_text(GAMELIST)
        self.rom = str(system / "Bare.zip")
        self.pid = os.getpid()  # a launcher that is certainly alive

    def start_line(self, rom=None):
        return "\t".join(["gameStart", str(self.pid), "megadrive", "libretro",
                          "genesisplusgx", rom or self.rom])

    def test_publish_uses_stdin_and_config_env(self):
        self.d.pub("game", "Sonic")
        cmd, data = self.run.calls[0]
        self.assertEqual(cmd, ["mosquitto_pub", "-q", "1", "-t", "batocera/test/game", "-r", "-s"])
        self.assertEqual(data, b"Sonic")
        self.d.pub("game", "")
        self.assertEqual(self.run.calls[1][0][-1], "-n")  # clears the retained topic

    def test_start_and_stop_events(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line())
            self.assertEqual(self.run.published(), [
                ("batocera/test/game", "Bare"),
                ("batocera/test/game_id", hb.game_id(self.rom)),
                ("batocera/test/system", "megadrive"),
                ("batocera/test/emulator", "libretro/genesisplusgx"),
                ("batocera/test/started_at", "2023-11-14T22:13:20+00:00"),
                ("batocera/test/cover", None),
                ("batocera/test/pausable", None),  # not known yet
                ("batocera/test/paused", "OFF"),
                ("batocera/test/frozen", None),  # not so far
                ("batocera/test/state", "playing"),
            ])
            self.run.calls.clear()
            self.clock.t += 125.4
            self.d.on_line(f"gameStop\t{self.pid}\tmegadrive\tlibretro\tgenesisplusgx\t{self.rom}")
        published = self.run.published()
        self.assertEqual(published[0][0], "batocera/test/last_session")
        self.assertEqual(published[1], ("batocera/test/state", "idle"))
        self.assertEqual([t for t, p in published[2:] if p is None],
                         ["batocera/test/game", "batocera/test/game_id", "batocera/test/system",
                          "batocera/test/emulator", "batocera/test/started_at",
                          "batocera/test/cover", "batocera/test/pausable",
                          "batocera/test/paused", "batocera/test/frozen"])
        self.assertEqual(json.loads(published[0][1]), {
            "game": "Bare", "game_id": hb.game_id(self.rom), "system": "megadrive",
            "emulator": "libretro/genesisplusgx",
            "started_at": "2023-11-14T22:13:20+00:00", "ended_at": "2023-11-14T22:15:25+00:00",
            "seconds": 125, "frozen": []})
        self.assertIsNone(self.d.game)

    def test_emulator_without_core(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line().replace("genesisplusgx", ""))
        self.assertIn(("batocera/test/emulator", "libretro"), self.run.published())

    def test_stray_stop_and_garbage(self):
        self.d.on_line(f"gameStop\t{self.pid}\tx\ty\tz\t/r")
        self.assertEqual(self.run.calls, [])
        with self.assertLogs(hb.log, "WARNING"):
            self.d.on_line("gameStart\tnot-a-pid")
            self.d.on_line("gameStart\t12")
        self.assertEqual(self.run.calls, [])

    def test_missed_stop_closes_previous_session(self):
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.on_line(self.start_line())
            self.d.on_line(self.start_line())
        self.assertIn("Bare never ended", "\n".join(logs.output))
        self.assertEqual(sum(t.endswith("/last_session") for t, _ in self.run.published()), 1)

    def fake_launcher(self, *args, name="emulatorlauncher"):
        """A process with the launcher's command line, as Batocera runs
        it. Popen returns once the exec has closed the child's close-on-exec
        descriptors, before the kernel has set the new program's command
        line, which reads empty meanwhile: it is waited for."""
        script = self.tmp / name
        script.write_text("import time\ntime.sleep(60)\n")
        launcher = subprocess.Popen([sys.executable, str(script), *args])
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.kill)
        cmdline = Path(f"/proc/{launcher.pid}/cmdline")
        deadline = time.monotonic() + 10
        while str(script).encode() not in cmdline.read_bytes().split(b"\0"):
            if time.monotonic() > deadline:
                self.fail(f"no command line for the fake launcher: {cmdline.read_bytes()!r}")
            time.sleep(0.01)
        return launcher

    def test_adopts_a_game_already_running(self):
        launcher = self.fake_launcher("-p1name", "DualSense Wireless Controller",
                                      "-system", "megadrive", "-rom", self.rom,
                                      "-gameinfoxml", "/tmp/game.xml")
        self.d.hotkeys = [self.tmp / "hotkeygen.context"]
        self.d.hotkeys[0].write_text('{"name": "retroarch", "keys": {"exit": "KEY_F4"}}')
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.adopt()
        self.assertIn(f"launcher {launcher.pid} was already running", "\n".join(logs.output))
        published = self.run.published()
        self.assertIn(("batocera/test/game", "Bare"), published)
        self.assertIn(("batocera/test/system", "megadrive"), published)
        self.assertIn(("batocera/test/emulator", "retroarch"), published)
        self.assertEqual(published[-1], ("batocera/test/state", "playing"))
        self.assertEqual(self.d.game["pid"], launcher.pid)
        # From the launcher's start, in real time: not from the fake clock.
        self.assertLess(abs(self.d.game["started"] - time.time()), 5)
        self.d.tick()  # the launcher is alive: the session stays
        self.assertIsNotNone(self.d.game)

    def test_squashfs_game_named_by_the_launchers_rom(self):
        # The launcher mounts a .squashfs game and hands the hook the mount;
        # its -rom is the path ES and the catalog know.
        Path(self.rom).with_name("gamelist.xml").write_text(
            GAMELIST.replace("./Sonic.zip", "./Sonic.squashfs"))
        rom = str(Path(self.rom).with_name("Sonic.squashfs"))
        launcher = self.fake_launcher("-system", "megadrive", "-rom", rom)
        line = "\t".join(["gameStart", str(launcher.pid), "megadrive", "libretro",
                          "genesisplusgx", "/var/run/squashfs/Sonic/Sonic.md"])
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(line)
        published = self.run.published()
        self.assertIn(("batocera/test/game", "Sonic & Knuckles"), published)
        self.assertIn(("batocera/test/game_id", hb.game_id(rom)), published)

    def test_the_launcher_of_batocera_44(self):
        Path(self.rom).with_name("gamelist.xml").write_text(
            GAMELIST.replace("./Sonic.zip", "./Sonic.squashfs"))
        rom = str(Path(self.rom).with_name("Sonic.squashfs"))
        launcher = self.fake_launcher("-system", "megadrive", "-rom", rom, name="batocera-launch")
        with self.assertLogs(hb.log, "INFO"):
            self.d.adopt()
            self.assertEqual(self.d.game and (self.d.game["pid"], self.d.game["id"]),
                             (launcher.pid, hb.game_id(rom)))
            self.d.end()
            self.d.on_line("\t".join(["gameStart", str(launcher.pid), "megadrive", "libretro",
                                      "genesisplusgx", "/var/run/squashfs/Sonic/Sonic.md"]))
        self.assertEqual(self.d.game["id"], hb.game_id(rom))

    def test_adopt_without_hotkeys_context(self):
        self.fake_launcher("-system", "megadrive", "-rom", self.rom)
        self.d.hotkeys = [self.tmp / "missing"]
        with self.assertLogs(hb.log, "INFO"):
            self.d.adopt()
        self.assertIn(("batocera/test/emulator", None), self.run.published())

    def test_nothing_to_adopt(self):
        self.fake_launcher("-system", "megadrive")  # no ROM: not a game
        self.d.adopt()
        self.assertEqual(self.run.calls, [])
        self.assertIsNone(self.d.game)

    def test_the_hotkeys_of_any_release(self):
        self.assertEqual([str(path) for path in hb.HOTKEYS],
                         ["/var/run/hotkeygen.state", "/var/run/hotkeygen.context"])
        self.d.hotkeys = state, context = self.tmp / "hotkeygen.state", self.tmp / "hotkeygen.context"
        self.assertEqual(hb.emulator_from(self.d.hotkeys_text()), "")  # no game, or no hotkeygen
        context.write_text('{"name": "cemu", "keys": {"exit": "KEY_F4"}}')
        self.assertEqual(hb.emulator_from(self.d.hotkeys_text()), "cemu")
        context.unlink()
        state.write_text('{"context": {"name": "citron", "keys": {}}, "include_common": true}')
        self.assertEqual(hb.emulator_from(self.d.hotkeys_text()), "citron")

    def test_emulator_from(self):
        self.assertEqual(hb.emulator_from('{"name": "cemu", "keys": {}}'), "cemu")
        for text in ("", "not json", "[1]", '{"keys": {}}', '{"name": 3}', '{"context": null}',
                     '{"context": {"keys": {}}, "include_common": true}'):
            self.assertEqual(hb.emulator_from(text), "", text)

    def test_lost_launcher_ends_session(self):
        child = subprocess.Popen(["true"])
        child.wait()  # reaped: its pid is gone
        self.pid = child.pid
        with self.assertLogs(hb.log, "INFO") as logs:
            self.d.on_line(self.start_line())
            self.d.tick()
        self.assertIn(f"launcher {child.pid} is gone", "\n".join(logs.output))
        self.assertIsNone(self.d.game)

    def test_live_launcher_keeps_session(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_line(self.start_line())
        self.d.tick()
        self.assertIsNotNone(self.d.game)

    def test_stop_command(self):
        init = self.tmp / "init.d"
        init.mkdir()
        (init / "S30hotkeygen").touch()  # Batocera 44's name
        with self.assertLogs(hb.log, "INFO"), mock.patch.object(hb, "INIT_D", init):
            self.d.on_mqtt("batocera/test/cmd stop")  # nothing running: no-op
            self.assertEqual(self.run.calls, [])
            self.d.on_line(self.start_line())
            self.run.calls.clear()
            with mock.patch.object(hb, "STOP_GRACE", 0):
                self.d.game["starttime"] = None  # pretend the launcher exited
                self.d.on_mqtt("batocera/test/cmd stop")
        # emukill's exit can leave the exit keys held: hotkeygen is restarted
        # once the game is gone, so the next one is not closed at its start.
        self.assertEqual(self.run.calls, [(["batocera-es-swissknife", "--emukill"], None),
                                          ([str(init / "S30hotkeygen"), "restart"], None)])

    def test_unknown_command(self):
        with self.assertLogs(hb.log, "WARNING"):
            self.d.on_mqtt("batocera/test/cmd reboot")
        self.assertEqual(self.run.calls, [])

    def test_launch_while_locked_is_stopped(self):
        with self.assertLogs(hb.log, "INFO") as logs, mock.patch.object(hb.Daemon, "stop") as stop:
            self.d.on_mqtt("batocera/test/lock OFF")
            self.d.on_line(self.start_line())
            stop.assert_not_called()
            self.d.on_mqtt("batocera/test/lock ON")
            stop.assert_not_called()  # a running game is Home Assistant's call
            self.d.on_line(self.start_line())
            stop.assert_called_once()
        self.assertIn("locked: stopping Bare", "\n".join(logs.output))

    def test_stop_kills_the_tree_when_emukill_fails(self):
        launcher = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60; wait"])
        self.addCleanup(launcher.kill)
        time.sleep(0.2)
        child = hb.descendants(launcher.pid)
        self.assertEqual(len(child), 2)
        self.pid = launcher.pid
        self.d.uptime = hb.uptime  # stop() waits in real time
        with self.assertLogs(hb.log, "INFO") as logs, mock.patch.object(hb, "STOP_GRACE", 0.5):
            self.d.on_line(self.start_line())
            self.d.stop()
        self.assertIn(f"launcher {launcher.pid} still alive", "\n".join(logs.output))
        self.assertEqual(launcher.wait(timeout=5), -signal.SIGKILL)
        time.sleep(0.2)  # let init reap the orphans
        for pid in child:
            stat = Path(f"/proc/{pid}/stat")
            self.assertTrue(not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z")

    def test_availability_self_heal(self):
        with self.assertLogs(hb.log, "INFO"):
            self.d.on_mqtt("batocera/test/availability offline")
        published = self.run.published()
        topics = [t for t, _ in published]
        self.assertEqual(topics[0], "batocera/test/availability")
        self.assertIn(("batocera/test/version", hb.VERSION), published)
        self.assertIn("batocera/test/state", topics)
        self.run.calls.clear()
        self.d.on_mqtt("batocera/test/availability online")
        self.d.stopping = True
        self.d.on_mqtt("batocera/test/availability offline")
        self.assertEqual(self.run.calls, [])


class Together(FfmpegRecorder):
    """ffmpeg, but none is done before n of them run at once."""

    def __init__(self, n):
        super().__init__()
        self.all = threading.Barrier(n, timeout=5)

    def __call__(self, cmd, input=None, **kwargs):
        if "ffmpeg" in cmd[:4]:
            self.all.wait()
        return super().__call__(cmd, input, **kwargs)


class FakeSub:
    """mosquitto_sub as serve() sees it: it prints what the test says."""

    def __init__(self):
        out, self.fd = os.pipe()
        self.stdout = os.fdopen(out, "rb", buffering=0)
        self.gone = False

    def say(self, leaf, payload):
        os.write(self.fd, f"batocera/test/{leaf} {payload}\n".encode())

    def terminate(self):
        if not self.gone:
            self.gone = True
            os.close(self.fd)

    def wait(self):
        return 0


class Stop(Exception):
    """Ends serve() in a test."""


class ServeTest(TempDirTest):
    """The loop and the threads around it: serve() for real, mosquitto_sub
    and the commands faked."""

    SONIC = hb.game_id("/userdata/roms/megadrive/Sonic.zip")

    def setUp(self):
        super().setUp()
        self.fake = FakeEs()
        self.addCleanup(self.fake.close)
        self.fake.media["/systems/megadrive/games/a0/media/thumbnail"] = b"PNG"
        self.run = FfmpegRecorder()
        self.clock = Clock()
        # The pads, the processes and the driver's parameter faked as in
        # MicCase, the parameter not there until a test writes it; no game
        # running: serve() never looks at the host's.
        self.hidraw, self.proc, self.dev = self.tmp / "hidraw", self.tmp / "proc", self.tmp / "dev"
        for tree in (self.hidraw, self.proc, self.dev):
            tree.mkdir()
        self.param = self.tmp / "param"
        launcher = mock.patch.object(hb, "running_launcher", return_value=None)
        launcher.start()
        self.addCleanup(launcher.stop)
        self.d = hb.Daemon("batocera/test", {}, run=self.run, now=Clock(), uptime=self.clock,
                           es=hb.EsApi(self.fake.url), settings=dict, screen_every=0,
                           hidraw=self.hidraw, mute_param=self.param, mute_kept=self.tmp / "mute",
                           proc=self.proc, dev=self.dev)
        with self.assertLogs(hb.log, "INFO"):
            self.d.refresh_catalog()
        self.subs = []
        self.d.spawn_sub = self.spawn_sub
        self.error = None
        self.thread = None

    def spawn_sub(self):
        self.subs.append(FakeSub())
        return self.subs[-1]

    def serve(self):
        def target():
            try:
                self.d.serve(self.tmp / "events.fifo")
            except BaseException as err:  # what ended it
                self.error = err
        self.thread = threading.Thread(target=target)
        self.thread.start()
        self.addCleanup(self.stop)
        self.until(lambda: self.subs)
        return self.subs[0]

    def stop(self):
        self.d.inbox.put((None, Stop()))
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())

    def until(self, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not what():
            if time.monotonic() > deadline or self.error:
                self.fail(f"timed out, or ended: {self.error!r}; ran {self.run.calls}")
            time.sleep(0.01)

    def cover(self, sub, n):
        sub.say("req", json.dumps({"id": f"{n:08x}", "op": "cover", "game": self.SONIC}))

    def answers(self):
        return {t.rsplit("/", 1)[1]: json.loads(p) for t, p in self.run.published() if "/resp/" in t}

    def test_covers_do_not_wait_for_each_other(self):
        self.d.run = self.run = Together(4)
        sub = self.serve()
        for n in range(4):
            self.cover(sub, n)
        # Each ffmpeg waits for the three others: one after the other, none would end.
        self.until(lambda: len(self.answers()) == 4)
        self.assertEqual({a["ok"] for a in self.answers().values()}, {True})

    def test_what_only_reads_does_not_wait_for_the_loop(self):
        busy, free = threading.Event(), threading.Event()
        self.d.stop = lambda: (busy.set(), free.wait(10))  # a game that takes long to quit
        sub = self.serve()
        with self.assertLogs(hb.log, "INFO"):
            sub.say("cmd", "stop")
            self.assertTrue(busy.wait(10))
            sub.say("lock", "ON")
            self.cover(sub, 1)
            sub.say("req", json.dumps({"id": "00000002", "op": "info", "game": self.SONIC}))
            sub.say("req", json.dumps({"id": "00000003", "op": "search", "query": "robotnik"}))
            sub.say("req", json.dumps({"id": "00000004", "op": "refresh"}))
            self.until(lambda: len(self.answers()) == 3)
            answers = self.answers()
            self.assertEqual(base64.b64decode(answers["00000001"]["jpeg"]), b"\xff\xd8fake")
            self.assertEqual(answers["00000002"]["developer"], "Sonic Team")
            self.assertEqual(answers["00000003"]["games"], [self.SONIC])
            # The loop is still at the stop: what changes the box waits for it.
            self.assertFalse(self.d.locked)
            free.set()
            self.until(lambda: "00000004" in self.answers())
        self.assertTrue(self.d.locked)

    def test_the_rest_goes_to_the_loop_in_order(self):
        out, feed = os.pipe()
        said = ["batocera/test/lock ON",
                "batocera/test/req " + json.dumps({"id": "00000001", "op": "launch", "game": "x"}),
                "batocera/test/req " + json.dumps({"id": "00000002", "op": "cover",
                                                   "game": self.SONIC}),
                "batocera/test/req not json",
                "batocera/test/req " + json.dumps({"id": "00000003", "op": "cover",
                                                   "pad": "x" * hb.REQ_MAX}),
                "batocera/test/req [\"cover\"]",
                "batocera/other/req " + json.dumps({"id": "00000004", "op": "cover"}),
                "batocera/test/cmd stop"]
        os.write(feed, ("\n".join(said) + "\nbatocera/test/lock O").encode())
        os.close(feed)  # mosquitto_sub gone, in the middle of a line
        with ThreadPoolExecutor() as pool, os.fdopen(out, "rb", buffering=0) as pipe:
            self.d.read_sub(pipe, pool)
        told = []
        while True:
            try:
                told.append(self.d.inbox.get_nowait())
            except queue.Empty:
                break
        # All but the cover; what cannot be told is the loop's to drop; half
        # a line is nothing; then the end.
        self.assertEqual(told, [(self.d.on_mqtt, line) for line in said[:2] + said[3:]]
                         + [(self.d.on_mqtt, None)])
        self.assertEqual(list(self.answers()), ["00000002"])

    def test_lines(self):
        out, feed = os.pipe()
        os.write(feed, b"one\n\ntw\xffo\r\nthr")
        os.close(feed)
        with os.fdopen(out, "rb", buffering=0) as pipe:
            self.assertEqual(list(hb.lines(pipe)), ["one", "", "tw\ufffdo\r"])

    def test_a_failure_on_a_thread_ends_the_daemon(self):
        self.d.es.media = mock.Mock(side_effect=RuntimeError("a bug"))
        sub = self.serve()
        self.cover(sub, 1)
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(repr(self.error), "RuntimeError('a bug')")
        # As when the loop fails: the box is said to be off.
        self.assertEqual(self.run.published()[-1], ("batocera/test/availability", "offline"))
        self.thread = threading.Thread(target=lambda: None)  # nothing left to stop
        self.thread.start()

    def test_leaving_says_offline_even_when_the_microphones_fail_to_end(self):
        self.d.mic_end = mock.Mock(side_effect=RuntimeError("a bug"))
        sub = self.serve()
        self.d.inbox.put((None, Stop()))
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(repr(self.error), "RuntimeError('a bug')")
        self.d.mic_end.assert_called_once()
        self.assertTrue(sub.gone)
        self.assertEqual(self.run.published()[-2:], [("batocera/test/state", "off"),
                                                    ("batocera/test/availability", "offline")])
        self.assertFalse((self.tmp / "events.fifo").exists())
        self.thread = threading.Thread(target=lambda: None)  # nothing left to stop
        self.thread.start()

    def test_mosquitto_sub_gone_is_started_again(self):
        first = self.serve()
        # The clock moves: the catalog is due meanwhile, and says so too.
        with self.assertLogs(hb.log, "INFO") as logs:
            first.terminate()
            self.until(lambda: logs.records)
            self.assertIn("mosquitto_sub exited", logs.output[0])
            self.clock.t += hb.SUB_RETRY - 1
            self.d.inbox.put((self.d.on_mqtt, "batocera/test/watch off"))  # the loop goes round
            self.until(lambda: self.d.inbox.empty())
            self.assertEqual(len(self.subs), 1)
            self.clock.t += 1
            self.d.inbox.put((self.d.on_mqtt, "batocera/test/watch off"))
            self.until(lambda: len(self.subs) == 2)
            self.cover(self.subs[1], 1)
            self.until(lambda: "00000001" in self.answers())

    def test_hook_lines_reach_the_loop(self):
        self.serve()
        with self.assertLogs(hb.log, "WARNING") as logs:
            with open(self.tmp / "events.fifo", "wb", buffering=0) as fifo:
                fifo.write(b"garbage\n")
            self.until(lambda: logs.records)
        self.assertIn("bad hook line: 'garbage'", logs.output[0])

    def test_reader_lines_reach_the_loop(self):
        pad_tree(self.hidraw, 2, GREY)
        self.param.write_text("N\n")
        readers = self.d.spawn_reader = Readers()
        self.addCleanup(readers.close)
        self.d.spawn_overlay = Overlays()  # never the real one, on the TV
        sub = self.serve()

        def state():
            states = [json.loads(p) for t, p in self.run.published()
                      if t == "batocera/test/mic_state"]
            return states[-1]["pads"][0]["state"] if states else None

        with self.assertLogs(hb.log, "INFO"):
            sub.say("mic", json.dumps({**json.loads(MIC), "need": 1, "window": 1}))
            self.until(lambda: readers.feeds)
            [(reader, feed)] = list(readers.feeds.items())
            os.write(feed, b"-15.0 -3.0 99 0 0 0\n")
            self.until(lambda: any(t == "batocera/test/yell" for t, _ in self.run.published()))
            readers.hang_up(reader)
            self.until(lambda: state() == "failed")
        self.assertEqual(self.d.spawn_overlay.written, [b"warn 6\n"])


FAKE_PUB = """#!{python}
import json, os, sys
data = sys.stdin.buffer.read() if "-s" in sys.argv else b""
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({{"args": sys.argv[1:], "data": data.decode(errors="replace"),
                        "xdg": os.environ.get("XDG_CONFIG_HOME")}}) + "\\n")
"""

FAKE_SUB = """#!/bin/sh
echo "$@" > "$FAKE_LOG.sub"
echo "batocera/e2e/availability offline"
exec sleep 600
"""

# Never the host's own network: its ip and ethtool, Wake-on-LAN armed.
FAKE_IP = f"""#!/bin/sh
case "$*" in
    *route*) echo '{json.dumps(NET_ROUTES)}' ;;
    *) echo '{json.dumps(NET_ADDRS)}' ;;
esac
"""

FAKE_ETHTOOL = """#!/bin/sh
[ "$1" = -s ] && exit 1
printf 'Settings for %s:\\n\\tSupports Wake-on: pumbg\\n\\tWake-on: g\\n' "$1"
"""


class EndToEndTest(TempDirTest):
    """The real daemon process and hook script, with fake mosquitto clients."""

    def setUp(self):
        super().setUp()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name, body in (("mosquitto_pub", FAKE_PUB.format(python=sys.executable)),
                           ("mosquitto_sub", FAKE_SUB), ("ip", FAKE_IP),
                           ("ethtool", FAKE_ETHTOOL)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        # No screenshots: grim would capture the screen of whoever runs this.
        (self.tmp / "ha-batocera.conf").write_text("device=e2e\nscreen_every=0\n")
        self.log = self.tmp / "pub.log"
        self.fifo = self.tmp / "events.fifo"
        self.es = FakeEs()
        self.addCleanup(self.es.close)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                        HA_BATOCERA_HOME=str(self.tmp), HA_BATOCERA_FIFO=str(self.fifo),
                        HA_BATOCERA_LOG=str(self.tmp / "daemon.log"), FAKE_LOG=str(self.log),
                        HA_BATOCERA_ES_URL=self.es.url)

    def published(self):
        if not self.log.exists():
            return []
        out = []
        for line in self.log.read_text().splitlines():
            rec = json.loads(line)
            out.append((rec["args"][rec["args"].index("-t") + 1], rec["data"], rec["xdg"]))
        return out

    def wait_for(self, what, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if what(self.published()):
                return
            time.sleep(0.1)
        self.fail(f"timed out; published: {self.published()}")

    def hook(self, *args):
        return subprocess.run([str(DAEMON / "hook"), *args], env=self.env, timeout=5)

    def test_hook_without_daemon_returns_at_once(self):
        t = time.time()
        self.assertEqual(self.hook("gameStart", "snes", "libretro", "snes9x", "/r.sfc").returncode, 0)
        os.mkfifo(self.fifo)  # a FIFO nobody reads: the hook must give up
        self.assertEqual(self.hook("gameStart", "snes", "libretro", "snes9x", "/r.sfc").returncode, 0)
        self.assertLess(time.time() - t, 3)

    def test_daemon_lifecycle(self):
        daemon = subprocess.Popen([sys.executable, str(DAEMON / "ha_batocera.py")],
                                  env=self.env)
        self.addCleanup(daemon.kill)
        # Startup, then the stale retained "offline" makes it republish.
        self.wait_for(lambda p: [t for t, d, _ in p].count("batocera/e2e/availability") >= 2)
        self.assertTrue(self.fifo.is_fifo())
        self.assertEqual(self.published()[0], ("batocera/e2e/availability", "online", str(self.tmp)))
        sub_args = (self.tmp / "pub.log.sub").read_text().split()
        self.assertIn("--will-retain", sub_args)
        self.assertIn("batocera/e2e/cmd", sub_args)
        self.assertIn("batocera/e2e/catalog/index", sub_args)
        self.assertIn("batocera/e2e/mic", sub_args)
        self.wait_for(lambda p: any(t == "batocera/e2e/catalog/index" for t, _, _ in p))
        [network] = [json.loads(d) for t, d, _ in self.published() if t == "batocera/e2e/network"]
        self.assertEqual(network, {"interface": "eth0", "mac": "38:05:25:0a:0b:0c",
                                   "broadcast": "192.0.2.255", "wake_on": "g",
                                   "supports_wake_on": "pumbg"})

        self.hook("gameStart", "snes", "libretro", "snes9x", "/userdata/roms/snes/Mario World.sfc")
        self.wait_for(lambda p: ("batocera/e2e/state", "playing", str(self.tmp)) in p)
        self.assertIn(("batocera/e2e/game", "Mario World", str(self.tmp)), self.published())
        self.hook("gameStop", "snes", "libretro", "snes9x", "/userdata/roms/snes/Mario World.sfc")
        self.wait_for(lambda p: any(t == "batocera/e2e/last_session" for t, _, _ in p))

        daemon.send_signal(signal.SIGTERM)
        self.assertEqual(daemon.wait(timeout=10), 0)
        self.assertEqual([set(json.loads(d)) for t, d, _ in self.published()
                          if t == "batocera/e2e/mic_state"], [{"driver", "opus", "pads"}])
        self.assertEqual(self.published()[-3:], [
            ("batocera/e2e/screen", "", str(self.tmp)),
            ("batocera/e2e/state", "off", str(self.tmp)),
            ("batocera/e2e/availability", "offline", str(self.tmp)),
        ])
        self.assertFalse(self.fifo.exists())
        self.assertNotIn("screenshot", (self.tmp / "daemon.log").read_text())  # turned off
        self.assertFalse((self.tmp / "ha-batocera-mic.log").exists())  # no pad listened: no levels

    def test_daemon_started_during_a_game(self):
        script = self.tmp / "emulatorlauncher"
        script.write_text("import time\ntime.sleep(60)\n")
        launcher = subprocess.Popen([sys.executable, str(script), "-system", "snes",
                                     "-rom", "/userdata/roms/snes/Mario World.sfc"])
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.kill)
        daemon = subprocess.Popen([sys.executable, str(DAEMON / "ha_batocera.py")],
                                  env=self.env)
        self.addCleanup(daemon.kill)
        self.wait_for(lambda p: ("batocera/e2e/state", "playing", str(self.tmp)) in p)
        published = self.published()
        self.assertIn(("batocera/e2e/game", "Mario World", str(self.tmp)), published)
        # Never "idle" first: that would end a session that is still going.
        self.assertNotIn(("batocera/e2e/state", "idle", str(self.tmp)), published)


if __name__ == "__main__":
    unittest.main()
