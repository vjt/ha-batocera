#!/usr/bin/env python3
"""ha-batocera daemon: publish what Batocera is playing to MQTT, obey stop/lock,
shut the box down when asked, tell how to wake it, and say what Home
Assistant sends on the box's audio output.
It also listens to how loud the pads Home Assistant names are, through
mic.py: loudness only, never the audio. A room loud for long is a yell:
published, and a warning triangle drawn on the screen by overlay.py.
Asked to, it freezes the running game for a while, with a countdown over it.

Standard library only. The broker is reached through the mosquitto_pub and
mosquitto_sub binaries that Batocera ships; their options (host, port,
credentials) are read from $XDG_CONFIG_HOME/mosquitto_pub and
$XDG_CONFIG_HOME/mosquitto_sub, so nothing secret appears on a command line.

Game events come from the launch hook, one tab-separated line per event on a
FIFO: event, launcher pid, system, emulator, core, rom path.
"""

import base64
import gzip
import hashlib
import json
import logging
import math
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from stat import S_ISREG
from typing import NamedTuple
from urllib.parse import quote

import mic  # the pads' reader, beside this file: the daemon sends its off report too
from overlay import FREEZE_MAX

HOME = Path(os.environ.get("HA_BATOCERA_HOME", "/userdata/system/ha-batocera"))
FIFO = Path(os.environ.get("HA_BATOCERA_FIFO", "/var/run/ha-batocera.fifo"))
ROMS = Path("/userdata/roms")
ES_SETTINGS = Path("/userdata/system/configs/emulationstation/es_settings.cfg")
# Where Batocera's hotkeygen (41 and later) keeps the hotkeys of the running
# emulator: Batocera 44's file, there only while a game runs, then the one of
# the releases before it.
HOTKEYS = (Path("/var/run/hotkeygen.state"), Path("/var/run/hotkeygen.context"))
# The program that runs a game: up to Batocera 43, and from 44 on.
LAUNCHERS = ("emulatorlauncher", "batocera-launch")
# hotkeygen's init script: S90hotkeygen up to Batocera 43, S30hotkeygen in 44.
INIT_D = Path("/etc/init.d")

CHECK_EVERY = 15        # seconds between launcher pid checks
STOP_GRACE = 5          # seconds the launcher gets to exit after --emukill
SUB_RETRY = 30          # seconds before restarting a dead mosquitto_sub
COVER_SIZE = 512        # cover bounding box, pixels
COVER_MAX = 500 * 1024  # never publish a bigger cover
THUMB_SIZE = 256        # catalog covers, pixels
REQ_MAX = 4096          # bigger requests are dropped
REQ_ID = re.compile(r"^[0-9a-f]{8,32}$")
# The requests that only read what the daemon keeps: each is answered on a
# thread of its own, waiting neither for another nor for the loop. The
# others change what the box does: they stay in the loop, in order.
READS = ("cover", "info", "search")
# Bytes of UTF-8 an info answer keeps of each text; longer ones are cut.
INFO_TEXT = {"desc": 2048, "developer": 256, "publisher": 256}
# Measuring a game for an info answer: at most this much of an .m3u or .cue
# is read, and a game folder with more files and folders is not measured.
LIST_MAX = 64 * 1024
SIZE_ENTRIES = 50_000
# A search of the descriptions answers with at most as many games as Home
# Assistant's name search (SEARCH_MAX in browse.py), and only for a query of
# SEARCH_MIN characters or more: a shorter one is in nearly every description.
SEARCH_MAX = 200
SEARCH_MIN = 3
# EmulationStation's web API, by address: "localhost" may resolve to ::1,
# which it refuses. Only ever used on the box itself.
ES_URL = "http://127.0.0.1:1234"
ES_TIMEOUT = 10         # seconds for one call to EmulationStation
ES_MAX = 32 * 1024 * 1024  # never read a bigger answer
LOGO_MAX = 256 * 1024   # never publish a bigger system logo
LOGO_UNKNOWN = "?"  # a logo an earlier run may have left on the broker
CATALOG_EVERY = 30 * 60  # seconds between catalog reads while no game runs
CATALOG_RETRY = 30      # seconds before asking EmulationStation again
INDEX_WAIT = 3          # seconds the first catalog read waits for an earlier run's index
CATALOG_AFTER_GAME = 10  # seconds after a game, for its play count to be saved
LAUNCH_IDLE_WAIT = 10   # seconds for EmulationStation to be idle before a launch
LAUNCH_POLL = 1         # seconds between asks whether it is
LAUNCH_START_WAIT = 30  # seconds for a launched game to start
PAUSABLE_AFTER = 5      # seconds after a start: the launcher sets the hotkeys after the hook
SCREEN_EVERY = 15       # seconds between screenshots; 0 in the settings turns them off
SCREEN_WIDTH = 640      # screenshot width, pixels
LIVE_EVERY = 1          # seconds between frames while someone watches the live screen
LIVE_WIDTH = 1280       # live frame width, pixels
LIVE_LEASE = 60         # seconds of live screen a "watch live" buys; Home Assistant renews it
# Where Batocera's Wayland compositor listens, for grim, and its audio server,
# for a sentence. The service does not inherit the session's environment, so
# these are the defaults.
WAYLAND = {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": "/var/run"}
SAY_MAX = 512 * 1024    # never play a bigger sentence
# Plays the MP3 on its stdin on the default output. -f mp3: only that decoder
# reads what the broker brings. ALSA, not -f pulse: ffmpeg's pulse output does
# not wait for the server to play what it holds, and the end of a sentence was
# lost; its ALSA output drains, and ALSA's default is the audio server.
SAY = ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "mp3", "-i", "-",
       "-f", "alsa", "default"]
# A shutdown does what EmulationStation's SHUTDOWN SYSTEM does (see
# req_shutdown): it quits, saving the gamelists, then the system powers off.
SHUTDOWN_IDLE_WAIT = 10  # seconds for EmulationStation to be idle after the game
SHUTDOWN_POLL = 1       # seconds between looks
ES_QUIT_WAIT = 60       # seconds EmulationStation gets to save and leave
# What EmulationStation touches before powering off: with it there,
# emulationstation-standalone does not start it again once it has quit.
SHUTDOWN_FLAG = Path("/tmp/shutdown.please")
POWEROFF = ["shutdown", "-P", "-h", "now"]  # what EmulationStation runs then
NETWORK_EVERY = 30 * 60  # seconds between reports of how to wake the box
NETWORK_RETRY = 30      # seconds before looking again for a default route
MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# The pads' microphones: one mic.py per pad that listens, the overlay's
# triangle when one is too loud.
MIC = Path(__file__).with_name("mic.py")
OVERLAY = Path(__file__).with_name("overlay.py")
HIDRAW = Path("/sys/class/hidraw")
DEV = Path("/dev")
PROC = Path("/proc")
# The driver's parameter that proves it ignores the microphone's reports
# (mic.driver), and switches the mute button off.
MUTE_PARAM = Path(mic.MUTE_PARAM)
# Its value from before the first reader, while one runs. A file beside the
# FIFO, not memory: after a crash the next start puts it back.
MUTE_KEPT = FIFO.with_name("ha-batocera.mute")
DUALSENSE = "0005:0000054C:00000CE6"  # HID_ID of a DualSense on Bluetooth, measured on joker
MIC_SCAN = 5            # seconds between looks at the pads while some are named
PADS_EVERY = 60         # the same while none is: the pads and their batteries
MIC_RETRY = 30          # seconds before a reader that ended by itself is started again
READER_GRACE = 2        # seconds a reader gets to turn its microphone off and leave
WINDOW_MAX = 60         # the most seconds of levels a yell is told by
MIC_DEAF = 30           # seconds after a yell when no other is heard
WARN_SECONDS = 6        # seconds the warning triangle stays on the screen
MIC_LOG_MAX = 5 * 1024 * 1024  # bytes of levels in a file; two files, the older one .1
# A frozen game's guard: it reads the pids of the processes about to be
# stopped, one a line, and continues them once its stdin closes, as it does
# however the daemon ends.
GUARD = ["sh", "-c", 'while read -r pid; do set -- "$@" "$pid"; done; kill -CONT "$@" 2>/dev/null', "sh"]

log = logging.getLogger("ha-batocera")
# The levels, a line a second per pad that listens: for calibration, in a
# file of their own (main), never in the daemon's log.
mic_log = logging.getLogger("ha-batocera.mic")
mic_log.propagate = False


def read_version():
    try:
        return Path(__file__).with_name("VERSION").read_text().strip()
    except OSError:
        return ""


VERSION = read_version()


def read_conf(path):
    """Parse key=value lines, ignoring blanks and # comments. A byte that
    is not UTF-8 is read as U+FFFD: some of these files are written by a
    device (a pad's uevent and its HID_NAME)."""
    conf = {}
    try:
        lines = Path(path).read_bytes().decode(errors="replace").splitlines()
    except OSError:
        return conf
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            conf[key.strip()] = value.strip()
    return conf


def conf_on(conf, key):
    """Whether a setting of ha-batocera.conf that is "on" or "off" is on:
    off when it is not there."""
    value = conf.get(key, "off").lower()
    if value not in ("on", "off"):
        log.warning("%s=%r is neither on nor off, taking it as off", key, conf[key])
    return value == "on"


def game_id(path):
    """A game's id: the first 12 hex digits of the MD5 of its ROM path.

    The catalog names games by it, and game_id tells which one is running,
    so both must hash the path the same way.
    """
    path = os.path.normpath(path)
    return hashlib.md5(path.encode(), usedforsecurity=False).hexdigest()[:12]


def uptime():
    """Seconds since the box started, those asleep included. Nobody sets
    it, as they do the time of day (NTP, after a wrong hardware clock)."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def game_info(rom, roms=ROMS):
    """Return (name, cover image path or None) for a ROM, from its gamelist.xml."""
    rom = os.path.normpath(rom)
    for folder in Path(rom).parents:
        gamelist = folder / "gamelist.xml"
        if gamelist.is_file():
            try:
                games = ET.parse(gamelist).getroot().iter("game")
            except (ET.ParseError, OSError) as err:
                log.warning("cannot read %s: %s", gamelist, err)
                games = ()
            for game in games:
                path = game.findtext("path")
                if path and os.path.normpath(folder / path) == rom:
                    image = game.findtext("thumbnail") or game.findtext("image")
                    name = game.findtext("name") or Path(rom).stem
                    return name, os.path.normpath(folder / image) if image else None
        if folder == roms:
            break
    return Path(rom).stem, None


def make_cover(image, run=subprocess.run, size=COVER_SIZE, nice=False):
    """Downscale a cover to a JPEG of at most size px a side, or None.

    nice: at the lowest priority, not to slow down a game being played.
    """
    scale = (f"scale='min({size},iw)':'min({size},ih)'"
             ":force_original_aspect_ratio=decrease")
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", image,
           "-vf", scale, "-frames:v", "1", "-q:v", "5", "-f", "mjpeg", "-"]
    try:
        out = run(["nice", "-n", "19", *cmd] if nice else cmd, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as err:
        log.warning("cover %s: %s", image, err)
        return None
    if out.returncode or not out.stdout or len(out.stdout) > COVER_MAX:
        log.warning("cover %s: no usable output (rc %s, %d bytes)",
                    image, out.returncode, len(out.stdout or b""))
        return None
    return out.stdout


class ScreenError(Exception):
    """No screenshot: no compositor to ask, or grim or ffmpeg failed."""


def grab_screen(run=subprocess.run, env=None, width=SCREEN_WIDTH):
    """A JPEG of what the TV shows, width px wide.

    grim asks the Wayland compositor (Batocera 40 and later) for an
    uncompressed PNG, ffmpeg scales it down. Both at the lowest priority, not
    to slow down a game being played.
    """
    env = {**WAYLAND, **(os.environ if env is None else env)}
    scale = f"scale='min({width},iw)':-2"
    steps = [
        ["nice", "-n", "19", "grim", "-t", "png", "-l", "0", "-"],
        ["nice", "-n", "19", "ffmpeg", "-nostdin", "-loglevel", "error",
         "-f", "png_pipe", "-i", "-", "-vf", scale, "-frames:v", "1",
         "-q:v", "5", "-f", "mjpeg", "-"],
    ]
    data = None  # grim reads nothing, ffmpeg reads grim's PNG
    for cmd in steps:
        try:
            out = run(cmd, input=data, env=env, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as err:
            raise ScreenError(f"{cmd[3]}: {err}") from err
        if out.returncode or not out.stdout:
            err = (out.stderr or b"").decode(errors="replace").strip()
            raise ScreenError(f"{cmd[3]}: rc {out.returncode} {err}".strip())
        data = out.stdout
    if len(data) > COVER_MAX:
        raise ScreenError(f"{len(data)} bytes")
    return data


def hotkeys_context(text):
    """The context hotkeygen keeps, {"name": ..., "keys": {action: key...}}
    or a bare {action: key...}; None if unreadable. Batocera 44 puts it
    under "context", beside "include_common"."""
    try:
        context = json.loads(text)
    except ValueError:
        return None
    if isinstance(context, dict):
        context = context.get("context", context)
    return context if isinstance(context, dict) else None


def pausable_from(text):
    """Whether hotkeygen's context maps a pause hotkey; None if unreadable."""
    context = hotkeys_context(text)
    if context is None:
        return None
    keys = context.get("keys", context)
    return "pause" in keys if isinstance(keys, dict) else None


def emulator_from(text):
    """The emulator hotkeygen's context is named after, "" if unreadable.

    It is the emulator's own name: "retroarch" for every libretro core.
    """
    name = (hotkeys_context(text) or {}).get("name")
    return name if isinstance(name, str) else ""


def spans(intervals):
    """Intervals, [start, end] each, as the topics say them."""
    return [[iso(start), iso(end)] for start, end in intervals]


def on_off(value):
    """ON, OFF or empty (not known) for a retained flag."""
    return {True: "ON", False: "OFF"}.get(value, "")


# --- how to wake the box ------------------------------------------------------


def run_text(run, cmd):
    """A command's standard output, or None when it cannot run or fails."""
    try:
        out = run(cmd, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if out.returncode else (out.stdout or b"").decode(errors="replace")


def ip_json(run, *args):
    """What `ip -j` answers, a list; [] when it cannot tell."""
    text = run_text(run, ["ip", "-j", *args])
    try:
        found = json.loads(text) if text else []
    except ValueError:
        return []
    return [x for x in found if isinstance(x, dict)] if isinstance(found, list) else []


def default_interface(run):
    """The interface of the IPv4 default route the kernel uses (the lowest
    metric), or None when there is none yet."""
    routes = [r for r in ip_json(run, "-4", "route", "show", "default")
              if isinstance(r.get("dev"), str) and r["dev"]]
    if not routes:
        return None
    metric = lambda r: r["metric"] if isinstance(r.get("metric"), int) else 0  # noqa: E731
    return min(routes, key=metric)["dev"]


def interface_addresses(run, iface):
    """(MAC address, IPv4 broadcast address) of an interface, each "" when
    it has none."""
    links = ip_json(run, "addr", "show", "dev", iface)
    if not links:
        return "", ""
    mac = str(links[0].get("address", "")).lower()
    infos = links[0].get("addr_info")
    inet = [a for a in infos if isinstance(a, dict) and a.get("family") == "inet"
            and a.get("broadcast")] if isinstance(infos, list) else []
    return (mac if MAC.match(mac) else ""), (str(inet[0]["broadcast"]) if inet else "")


def wake_on(text):
    """(Wake-on, Supports Wake-on) from ethtool's output, each "" when it
    does not say: "g" is waking on the magic packet."""
    found = dict(re.findall(r"^\s*(Supports Wake-on|Wake-on):\s*(\w*)", text or "", re.M))
    return found.get("Wake-on", ""), found.get("Supports Wake-on", "")


def es_alive():
    """Whether EmulationStation runs: a process whose program is
    emulationstation (its comm is cut to 15 characters)."""
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                argv0 = entry.joinpath("cmdline").read_bytes().split(b"\0", 1)[0]
            except OSError:
                continue
            if Path(argv0.decode(errors="replace")).name == "emulationstation":
                return True
    return False


def es_settings(path=ES_SETTINGS):
    """EmulationStation's settings, name -> value; {} if unreadable.

    Lines look like <bool name="PublicWebAccess" value="true" />.
    """
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return {}
    return dict(re.findall(r'<\w+\s+name="([^"]*)"\s+value="([^"]*)"', text))


def es_folder_view(settings, system):
    """How EmulationStation shows a system's folders, as its
    SystemData::getFolderViewMode tells: the system's own FolderViewMode,
    unless unset or "auto", else the global one ("never" when unset);
    windows_installers always shows them."""
    if system == "windows_installers":
        return "always"
    view = settings.get(f"{system}.FolderViewMode", "")
    return settings.get("FolderViewMode", "never") if view in ("", "auto") else view


# --- the catalog ------------------------------------------------------------
#
# What EmulationStation's /systems and /systems/<name>/games answer is read
# here only. Booleans come as the strings "true" and "false".

FAVOURITE, HAS_COVER = 1, 2     # row flags
COVER_KEYS = ("thumbnail", "image")  # media for the cover, the first there is
SYSTEM_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")  # usable as a topic level


class Rom(NamedTuple):
    """What the daemon keeps to itself about a game: Home Assistant only
    ever names a game by its id."""
    system: str
    path: str
    es_id: str
    media: "str | None"  # the media key of its cover


class SystemCatalog(NamedTuple):
    entry: dict         # for catalog/index
    data: bytes         # the rows, as compact JSON
    roms: dict          # id -> Rom
    texts: dict         # id -> (name, description), folded, of the games with one
    art: dict           # folder -> the file of its picture, of the folders with one


def truthy(value):
    return value is True or str(value).lower() == "true"


def es_year(value):
    """1991 from EmulationStation's "19910623T000000" or "1991"."""
    match = re.match(r"(\d{4})", str(value or ""))
    return int(match[1]) if match and int(match[1]) else None


def es_rating(value):
    """0.75 from EmulationStation's "0.75"; None when unrated ("0.000000")
    or not a rating from 0 to 1."""
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    return rating if 0 < rating <= 1 else None


def es_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def cut(text, limit):
    """text in at most limit bytes of UTF-8, ending in "…" when cut."""
    data = text.encode()
    if len(data) <= limit:
        return text
    return data[:limit - 3].decode(errors="ignore").rstrip() + "…"


def game_details(game):
    """What an info request answers of a game, from EmulationStation: its
    description, developer and publisher (cut to INFO_TEXT), and the seconds
    it was played in all; each left out when empty."""
    details = {}
    for key, limit in INFO_TEXT.items():
        text = str(game.get(key) or "").strip()
        if text:
            details[key] = cut(text, limit)
    if (seconds := es_int(game.get("gametime"))) > 0:
        details["gametime"] = seconds
    return details


# A .cue's FILE line: FILE "Track 01.bin" BINARY, or FILE track.bin BINARY.
CUE_FILE = re.compile(r'^[ \t]*FILE[ \t]+(?:"([^"]*)"|(\S+))', re.I | re.M)


def listed(path):
    """The files an .m3u (its discs) or a .cue (its tracks) names, each in
    the list's folder unless absolute; none for another file or a list that
    cannot be read. Names stay the bytes the list has, whatever their
    encoding. Only for a regular file: opening a FIFO would wait forever."""
    kind = os.path.splitext(path)[1].lower()
    if kind not in (".m3u", ".cue"):
        return []
    try:
        with open(path, "rb") as f:
            data = f.read(LIST_MAX)
    except OSError:
        return []
    text = data.removeprefix(b"\xef\xbb\xbf").decode(errors="surrogateescape")
    if kind == ".m3u":
        names = [line.strip() for line in text.splitlines()]
        names = [name for name in names if name and not name.startswith("#")]
    else:
        names = [quoted or bare for quoted, bare in CUE_FILE.findall(text)]
    folder = os.path.dirname(path)
    return [os.path.join(folder, name) for name in names]


def folder_sizes(top, sizes, entries=SIZE_ENTRIES):
    """Every file under the folder top into sizes, symlinks not followed;
    what cannot be read is left out. False when it holds more than entries
    files and folders: not measured."""
    folders = [top]
    while folders:
        try:
            with os.scandir(folders.pop()) as found:
                for entry in found:
                    entries -= 1
                    if entries < 0:
                        return False
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            sizes[(st.st_dev, st.st_ino)] = st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return True


def game_size(path, entries=SIZE_ENTRIES):
    """The bytes a game takes on the box, or None when that cannot be told.
    A folder: every file under it, symlinks not followed. A file: itself,
    plus the discs an .m3u lists (and the tracks of a .cue among them), or
    the tracks a .cue names. Each file is counted once; one missing or
    unreadable is left out. Never raises: an info answer goes out without."""
    sizes = {}  # (device, inode) -> bytes: a file listed twice counts once

    def add(name):
        """Whether name is a regular file, counted."""
        try:
            st = os.stat(name)
        except (OSError, ValueError):  # missing, unreadable, a NUL in a list
            return False
        if not S_ISREG(st.st_mode):
            return False
        sizes[(st.st_dev, st.st_ino)] = st.st_size
        return True

    if os.path.isdir(path):
        if not folder_sizes(path, sizes, entries):
            log.info("size of %s: more than %d files and folders, not measured", path, entries)
            return None
    elif add(path):
        for part in listed(path):
            if add(part) and part.lower().endswith(".cue"):  # a disc of an .m3u
                for track in listed(part):
                    add(track)
    return sum(sizes.values()) or None


def fold(text):
    """Text as a search compares it, as Home Assistant's name search does
    (browse.fold): no accents, no case."""
    if text.isascii():  # most descriptions: the same, much faster
        return text.casefold()
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def fold_words(text):
    """fold, with every run of blanks (line breaks too) as one space: a
    description breaks its lines anywhere."""
    return " ".join(fold(text).split())


def search_descriptions(catalog, query, system=None):
    """The ids of the games whose description holds the query and whose name
    does not (those the name search finds), of one system or all, by name:
    at most SEARCH_MAX. No game for a query under SEARCH_MIN characters,
    blanks aside."""
    wanted = fold(query.strip())
    words = " ".join(wanted.split())
    if len(words) < SEARCH_MIN:
        return []
    found = sorted(
        (name, gid)
        for system_name, entry in catalog.items() if system in (None, system_name)
        for gid, (name, desc) in entry.texts.items()
        if words in desc and wanted not in name
    )
    return [gid for _, gid in found[:SEARCH_MAX]]


def rom_folder(path, roms=ROMS):
    """The folder of a ROM under its system's ROM folder: "Fighter" for
    /userdata/roms/mame/Fighter/kinst.zip, "" for a ROM at the top or
    outside the ROM folders. Never more of the path than that."""
    parts = Path(os.path.normpath(path)).parts
    top = roms.parts
    if parts[:len(top)] != top or len(parts) < len(top) + 3:
        return ""
    return "/".join(parts[len(top) + 1:-1])


def shown_folders(folders, view):
    """Where EmulationStation lists the games whose ROMs sit in folders (as
    rom_folder gives them, one per game), by the folder view es_folder_view
    gives: "never", every game at the top; "having multiple games", a
    folder holding a single game, sub-folders included, shows that game in
    its place; anything else, as "always", each game in its own folder."""
    if view == "never":
        return [""] * len(folders)
    if view != "having multiple games":
        return list(folders)
    paths = [folder.split("/") if folder else [] for folder in folders]
    games = {}  # folder -> how many games it holds, sub-folders included
    for parts in paths:
        for depth in range(1, len(parts) + 1):
            under = "/".join(parts[:depth])
            games[under] = games.get(under, 0) + 1
    shown = []
    for parts in paths:
        depth = 0
        while depth < len(parts) and games["/".join(parts[:depth + 1])] > 1:
            depth += 1
        shown.append("/".join(parts[:depth]))
    return shown


def rom_top(path, roms=ROMS):
    """The ROM folder of the system a ROM is under: /userdata/roms/mame for
    /userdata/roms/mame/Fighter/kinst.zip. Only for a ROM rom_folder finds
    a folder for."""
    return os.path.join(*Path(os.path.normpath(path)).parts[:len(roms.parts) + 1])


def folder_art(top):
    """folder -> the file of its picture, for the folders the gamelist.xml
    of a system's ROM folder gives one: the thumbnail, else the image, as
    for a game's cover. Folders are named as rom_folder names them."""
    gamelist = os.path.join(top, "gamelist.xml")
    try:
        folders = ET.parse(gamelist).getroot().iter("folder")
    except FileNotFoundError:
        return {}
    except (ET.ParseError, OSError) as err:
        log.warning("cannot read %s: %s", gamelist, err)
        return {}
    art = {}
    for node in folders:
        place = os.path.normpath(os.path.join(top, node.findtext("path") or ""))
        image = node.findtext("thumbnail") or node.findtext("image")
        if image and place.startswith(top + "/"):
            art[place[len(top) + 1:]] = os.path.normpath(os.path.join(top, image))
    return art


def picture_id(path):
    """An id for a picture's file as it is now, None when it is no file:
    12 hex digits of the MD5 of its path, size and time of change. A
    picture written again is another one, and its path stays on the box."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    if not S_ISREG(st.st_mode):
        return None
    name = f"{path}\0{st.st_size}\0{st.st_mtime_ns}"
    return hashlib.md5(name.encode(), usedforsecurity=False).hexdigest()[:12]


# What may come before <svg>: blanks, an XML declaration, comments, a DOCTYPE
# (with its own entities, as Illustrator writes it). Skipped one piece at a
# time: one pattern repeating them all backtracks for ages on what is no SVG.
SVG_PROLOGUE = re.compile(rb"\s+|<\?xml[^>]*>|<!--.*?-->|<!DOCTYPE[^>\[]*(?:\[[^\]]*\][^>]*)?>",
                          re.S | re.I)
SVG_TAG = re.compile(rb"<svg[\s/>]", re.I)


def image_type(data):
    """The media type of a logo's bytes: SVG, PNG or JPEG, else None."""
    head = data[:4096].removeprefix(b"\xef\xbb\xbf")
    pos = 0
    while found := SVG_PROLOGUE.match(head, pos):
        pos = found.end()
    if SVG_TAG.match(head, pos):
        return "image/svg+xml"
    head = head.lstrip()
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return None


def catalog_system(system, games, kid_mode, folder_view, rom_root=ROMS):
    """One system's catalog, or None when no game of it is shown. Each
    game's folder is the one EmulationStation lists it in, by folder_view:
    it counts a folder's games before Kid mode leaves some out. A folder
    shown, or one above it, has the picture its gamelist.xml gives it."""
    name = system["name"]
    rows, roms, texts = {}, {}, {}
    shown, tops = set(), set()  # the folders shown; the ROM folders they are under
    games = [game for game in games
             if isinstance(game.get("path"), str) and game["path"]
             and not truthy(game.get("hidden"))]
    folders = shown_folders([rom_folder(game["path"], rom_root) for game in games], folder_view)
    for game, folder in zip(games, folders):
        path = game["path"]
        if kid_mode and not truthy(game.get("kidgame")):
            continue
        if folder:
            parts = folder.split("/")
            shown.update("/".join(parts[:depth + 1]) for depth in range(len(parts)))
            tops.add(rom_top(path, rom_root))
        gid = game_id(path)
        media = next((key for key in COVER_KEYS if game.get(key)), None)
        flags = (FAVOURITE if truthy(game.get("favorite")) else 0) | (HAS_COVER if media else 0)
        title = str(game.get("name") or Path(path).stem)
        rows[gid] = [gid, title,
                     es_year(game.get("releasedate")), str(game.get("genre") or ""),
                     str(game.get("players") or ""), flags, es_int(game.get("playcount")),
                     str(game.get("lastplayed") or ""), folder,
                     es_rating(game.get("rating")), max(0, es_int(game.get("gametime")))]
        roms[gid] = Rom(name, os.path.normpath(path), str(game.get("id", "")), media)
        # Kept for search_descriptions, never published: too much for the catalog.
        if desc := fold_words(str(game.get("desc") or "")):
            texts[gid] = (fold(title), desc)
    if not rows:
        return None
    ordered = sorted(rows.values(), key=lambda row: (row[1].casefold(), row[0]))
    data = json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode()
    entry = {
        "name": name,
        "fullname": str(system.get("fullname") or name),
        "manufacturer": str(system.get("manufacturer") or ""),
        "year": es_year(system.get("releaseYear")),
        "count": len(ordered),
        "hash": hashlib.sha256(data).hexdigest()[:12],
    }
    art, ids = {}, {}
    for top in sorted(tops):
        for folder, image in sorted(folder_art(top).items()):
            if folder in shown and (pid := picture_id(image)):
                art[folder], ids[folder] = image, pid
    if ids:  # folder -> the id of its picture: a new picture, a new index
        entry["folders"] = ids
    return SystemCatalog(entry, data, roms, texts, art)


def catalog_systems(systems):
    """The systems shown: visible game systems, no collections, and not the
    screenshot viewer, which EmulationStation calls a game system too."""
    return [s for s in systems
            if isinstance(s, dict) and SYSTEM_NAME.match(str(s.get("name", "")))
            and s.get("name") != "imageviewer"
            and truthy(s.get("visible")) and truthy(s.get("gamesystem"))
            and not truthy(s.get("collection"))]


def build_catalog(systems, games, settings=None, rom_root=ROMS):
    """name -> SystemCatalog, from /systems and {name: /games} (systems
    whose games are missing are left out), as EmulationStation's settings
    have it: in Kid mode, kid games only; folders as each system shows them."""
    settings = settings or {}
    kid_mode = settings.get("UIMode") == "Kid"
    catalog = {}
    for system in catalog_systems(systems):
        if system["name"] in games:
            found = catalog_system(system, games[system["name"]], kid_mode,
                                   es_folder_view(settings, system["name"]), rom_root)
            if found:
                catalog[system["name"]] = found
    return catalog


class EsError(Exception):
    """EmulationStation did not answer, or not as expected."""


class EsApi:
    """EmulationStation's web API, on the box's loopback address only.

    What the answers look like comes from EmulationStation's source
    (HttpApi.cpp), not from a box: keep their reading in this class.
    """

    def __init__(self, base=ES_URL, opener=None):
        self.base = base
        # No proxy from the environment: this is the box talking to itself.
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.bad_logos = set()  # systems whose logo was warned about

    def request(self, path, data=None):
        """(HTTP status, body); EsError if nothing answers."""
        req = urllib.request.Request(self.base + path, data=data,
                                     method="GET" if data is None else "POST")
        try:
            with self.opener.open(req, timeout=ES_TIMEOUT) as resp:
                return resp.status, resp.read(ES_MAX)
        except urllib.error.HTTPError as err:
            err.close()
            return err.code, b""
        except (OSError, ValueError) as err:  # URLError and timeouts are OSErrors
            raise EsError(f"{path}: {err}") from err

    def json(self, path, missing=False):
        """The JSON answer; with missing, None when it is a 404."""
        status, body = self.request(path)
        if missing and status == 404:
            return None
        if status != 200:
            raise EsError(f"{path}: HTTP {status}")
        try:
            return json.loads(body)
        except ValueError as err:
            raise EsError(f"{path}: {err}") from err

    def systems(self):
        return self.json("/systems")

    def games(self, system):
        return self.json(f"/systems/{quote(system, safe='')}/games")

    def game(self, system, es_id):
        """One game, as games() lists it, or None when EmulationStation does
        not know it. Its media, the same way, came with the same release."""
        path = f"/systems/{quote(system, safe='')}/games/{quote(es_id, safe='')}"
        game = self.json(path, missing=True)
        if game is not None and not isinstance(game, dict):
            raise EsError(f"{path}: not a game")
        return game

    def media(self, system, es_id, key):
        """A game's media file (key: thumbnail, image...), or None."""
        path = f"/systems/{quote(system, safe='')}/games/{quote(es_id, safe='')}/media/{key}"
        status, body = self.request(path)
        return body if status == 200 and body else None

    def logo(self, system):
        """The system's logo from the theme (SVG, PNG or JPEG, at most
        LOGO_MAX bytes), or None. A body that is not one is warned about
        once per system: a theme or an EmulationStation that changed."""
        status, body = self.request(f"/systems/{quote(system, safe='')}/logo")
        if status != 200 or not body:
            return None
        if len(body) <= LOGO_MAX and image_type(body):
            return body
        if system not in self.bad_logos:
            self.bad_logos.add(system)
            log.warning("logo of %s: %d bytes, not an image or too big", system, len(body))
        return None

    def running(self):
        """Whether a game runs: 200 with the game, 201 when there is none."""
        status, _ = self.request("/runningGame")
        if status not in (200, 201):
            raise EsError(f"/runningGame: HTTP {status}")
        return status == 200

    def launch(self, path):
        """Ask EmulationStation to launch a ROM, as if picked in its menus."""
        status, _ = self.request("/launch", path.encode())
        if not 200 <= status < 300:
            raise EsError(f"/launch: HTTP {status}")

    def quit(self):
        """Ask EmulationStation to quit, as its QUIT menu does: it saves the
        gamelists, then leaves."""
        status, _ = self.request("/quit")
        if not 200 <= status < 300:
            raise EsError(f"/quit: HTTP {status}")


def starttime(pid, proc=PROC):
    """Kernel start time of a process, or None if it is gone.

    Comparing it guards against the pid being reused by another process.
    Read as bytes: the command name before it is the process's to choose,
    any bytes, ")" included; the fields start after the last ")".
    """
    try:
        stat = (proc / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    return stat.rsplit(b")", 1)[1].split()[19].decode()  # field 22


def started_at(pid):
    """When a process started, in seconds since the epoch; None if it is gone."""
    ticks = starttime(pid)
    if ticks is None:
        return None
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1]) + int(ticks) / os.sysconf("SC_CLK_TCK")
    return None


def launcher_args(pid):
    """(system, rom) from the command line of launcher pid, or None.

    Read from the launcher's command line, "python <one of LAUNCHERS> -system
    <system> -rom <rom> ...", not from a log that may be a launch old.
    The ROM is the path ES launched, even for a .squashfs game, which the
    launcher mounts and hands its scripts by the mount.
    """
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return None
    if not any(Path(arg).name in LAUNCHERS for arg in argv[:2]):
        return None
    opts = dict(zip(argv, argv[1:]))  # each argument -> the one after it
    if opts.get("-system") and opts.get("-rom"):
        return opts["-system"], opts["-rom"]
    return None


def running_launcher():
    """The launcher of a game that is running: (pid, system, rom), or None."""
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and (args := launcher_args(entry.name)):
            return int(entry.name), *args
    return None


def lines(pipe):
    """The complete lines a pipe brings, until its other end closes."""
    rest = b""
    while data := os.read(pipe.fileno(), 65536):
        *found, rest = (rest + data).split(b"\n")
        for line in found:
            yield line.decode(errors="replace")


def exit_text(rc, errors):
    """How a child ended, for the log: "rc <status> <what its stderr file
    holds>". The file is closed."""
    errors.seek(0)
    text = errors.read().decode(errors="replace").strip()
    errors.close()
    return f"rc {rc} {text}".rstrip()


def descendants(pid):
    """All descendants of pid, deepest last. Read as bytes, as in
    starttime(): the kernel cuts a name at 15 bytes, inside a character too."""
    children = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                ppid = int(entry.joinpath("stat").read_bytes().rsplit(b")", 1)[1].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            children.setdefault(ppid, []).append(int(entry.name))
    found, queue = [], [pid]
    while queue:
        kids = children.get(queue.pop(0), [])
        found += kids
        queue += kids
    return found


def send_signal(pids, signum):
    """Send a signal to those of the processes that are still there."""
    for pid in pids:
        try:
            os.kill(pid, signum)
        except OSError:
            pass


# --- the pads' microphones ---------------------------------------------------


class Pad(NamedTuple):
    """A DualSense the kernel shows."""
    node: str           # /dev/hidraw2
    name: str           # the kernel's HID_NAME
    battery: "int | None"  # percent


def pads(hidraw=HIDRAW, dev=DEV):
    """The DualSense pads on Bluetooth the kernel shows, by id: their
    Bluetooth address, lower case. Their nodes are under dev."""
    found = {}
    for entry in hidraw.glob("hidraw*"):
        device = entry / "device"
        uevent = read_conf(device / "uevent")
        pad = uevent.get("HID_UNIQ", "").lower()
        if uevent.get("HID_ID") != DUALSENSE or not MAC.fullmatch(pad):
            continue
        battery = None
        for capacity in device.glob("power_supply/*/capacity"):
            try:
                battery = int(capacity.read_text())
            except (OSError, ValueError):
                pass
        found[pad] = Pad(str(dev / entry.name), uevent.get("HID_NAME", ""), battery)
    return found


FDINFO_MOUNT = re.compile(rb"^mnt_id:\s*(\d+)$", re.M)
FDINFO_INODE = re.compile(rb"^ino:\s*(\d+)$", re.M)


def proc_bytes(path, size=None):
    """What a file under /proc holds (its first size bytes, when given);
    None when it is gone with its process or descriptor."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        if size:
            return os.read(fd, size)
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def mount_devices(mountinfo):
    """A process's mountinfo, as mount id -> the device number of the
    mounted filesystem (field 3, major:minor), as stat's st_dev gives it."""
    devices = {}
    for line in mountinfo.splitlines():
        fields = line.split(b" ", 3)
        try:
            major, minor = fields[2].split(b":")
            devices[int(fields[0])] = os.makedev(int(major), int(minor))
        except (IndexError, ValueError):
            continue
    return devices


def hidraw_holders(nodes, proc=PROC):
    """Each of the nodes given (a pad's hidraw node) -> the pids that hold
    it open, in one pass over every process's descriptors.

    A descriptor holds a node when its link reads the node's path, or when
    it has the node's own inode open: its fdinfo's ino is the node's inode
    number, its mnt_id a mount of the node's filesystem (that mount's
    major:minor in the process's mountinfo is the node's st_dev). All of it
    is the kernel's bookkeeping under /proc, with no stat of the file a
    descriptor has open. Reading fdinfo runs that file's show_fdinfo, where
    it has one (amdgpu's takes a mutex, epoll's its ep->mtx): NFS has none,
    so a hung NFS mount cannot stall the scan, but a GPU hang can hold the
    read until the GPU recovers. The inode finds the box's /dev bound into
    a chroot, by whatever path; the path finds a node a container made
    apart with mknod under the same name (as Docker's --device does), and
    serves where fdinfo has no ino (an older kernel). The path may count a
    node of the same name that is another device: the pad is then busy for
    nothing, the safe side.

    A process gone meanwhile, or a descriptor closed, holds nothing. One
    whose descriptors cannot be seen (EACCES) is unknown. The daemon runs
    as root, which sees every process's, so as root such a process is
    taken for no holder, said at debug; a daemon that is not root cannot
    see other users' processes, and takes each of them for a holder of
    every node."""
    wanted = {}  # (st_dev, st_ino) -> node
    for node in nodes:
        try:
            st = os.stat(node)  # the pad's own node, on the box's /dev
        except OSError:  # gone with its pad
            continue
        wanted[(st.st_dev, st.st_ino)] = node
    holders = {}
    if not wanted:
        return holders
    inodes = {ino for _, ino in wanted}
    paths = {str(node): node for node in wanted.values()}
    unseen = []
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            fds = os.listdir(f"{proc}/{name}/fd")
        except PermissionError:
            unseen.append(pid)
            continue
        except OSError:  # gone
            continue
        mounts = None  # its mountinfo, read once a descriptor may be a node
        for fd in fds:
            try:
                node = paths.get(os.readlink(f"{proc}/{name}/fd/{fd}"))
            except OSError:  # closed meanwhile
                continue
            if node is None:
                info = proc_bytes(f"{proc}/{name}/fdinfo/{fd}", 4096)  # its first lines are enough
                mount, inode = info and FDINFO_MOUNT.search(info), info and FDINFO_INODE.search(info)
                if not (mount and inode and int(inode[1]) in inodes):
                    continue
                if mounts is None:
                    mounts = mount_devices(proc_bytes(f"{proc}/{name}/mountinfo") or b"")
                node = wanted.get((mounts.get(int(mount[1])), int(inode[1])))
            if node is not None:
                holders.setdefault(node, set()).add(pid)
    if unseen and os.geteuid() == 0:
        log.debug("the descriptors of %s cannot be seen: taken for no holder",
                  " ".join(map(str, unseen)))
    elif unseen:
        for node in wanted.values():
            holders.setdefault(node, set()).update(unseen)
    return holders


def bounded(value, low, high, kinds=(int, float)):
    """Whether value is a number of those kinds from low to high; a
    boolean is none."""
    return isinstance(value, kinds) and not isinstance(value, bool) and low <= value <= high


def mic_config(payload):
    """What Home Assistant says on <base>/mic, checked: pads (ids),
    threshold (dBFS), window (seconds of levels) and need (how many of them
    over the threshold make a yell). None when it says off ("" or "(null)",
    mosquitto_sub's empty payload) and, with a warning, when it is not that."""
    if payload in ("", "(null)"):
        return None
    try:
        config = json.loads(payload)
    except ValueError:
        config = None
    if (isinstance(config, dict) and isinstance(config.get("pads"), list)
            and all(isinstance(pad, str) and MAC.fullmatch(pad) for pad in config["pads"])
            and bounded(config.get("threshold"), -100, 0)
            and bounded(config.get("window"), 1, WINDOW_MAX, int)
            and bounded(config.get("need"), 1, config["window"], int)):
        return config
    log.warning("mic: not a configuration: %.80r", payload)
    return None


class Level(NamedTuple):
    """One second of a pad's microphone, as its reader tells it."""
    rms: float          # dBFS; -inf: nothing heard
    peak: float         # dBFS
    frames: int         # audio reports decoded
    lost: int           # audio reports missed
    muted: "bool | None"  # None: no state report said yet
    failed: int         # audio reports heard that would not decode


def mic_level(line):
    """A reader's line, "<rms> <peak> <frames> <lost> <muted> <failed>"
    (mic.py's Meter.line), as a Level; None when it is not one."""
    words = line.split()
    if len(words) != 6 or words[4] not in ("0", "1", "?"):
        return None
    try:
        return Level(float(words[0]), float(words[1]), int(words[2]), int(words[3]),
                     None if words[4] == "?" else words[4] == "1", int(words[5]))
    except ValueError:
        return None


def mic_log_handler(daemon_log):
    """Where mic_log writes: ha-batocera-mic.log beside the daemon's log,
    made at the first level (a box whose pads never listen has none), and
    its .1 when it is full."""
    handler = RotatingFileHandler(Path(daemon_log).with_name("ha-batocera-mic.log"),
                                  maxBytes=MIC_LOG_MAX, backupCount=1, delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    return handler


class Daemon:
    def __init__(self, base, env, run=subprocess.run, now=time.time, uptime=uptime, es=None,
                 settings=es_settings, hotkeys=HOTKEYS, screen_every=SCREEN_EVERY,
                 es_alive=es_alive, shutdown_flag=SHUTDOWN_FLAG, wake_on_lan=False,
                 rom_root=ROMS, hidraw=HIDRAW, mute_param=MUTE_PARAM, mute_kept=MUTE_KEPT,
                 proc=PROC, dev=DEV):
        self.base = base
        self.env = env
        self.run = run
        self.now = now        # the time of day: for what is told, never to wait by
        self.uptime = uptime  # what every delay and deadline goes by
        self.es = es or EsApi()
        self.settings = settings
        self.hotkeys = hotkeys
        self.screen_every = screen_every
        self.es_alive = es_alive
        self.shutdown_flag = shutdown_flag
        self.wake_on_lan = wake_on_lan  # turn Wake-on-LAN on: wake_on_lan=on
        self.rom_root = rom_root  # where each system's ROM folder is
        self.hidraw = hidraw  # where the kernel shows the pads
        self.mute_param = mute_param  # the driver's switch for the mute button
        self.mute_kept = mute_kept  # its value before the microphone was turned on, while it is
        self.proc = proc      # where the processes holding a pad open are found
        self.dev = dev        # where the pads' nodes are
        self.shutting_down = None  # the shutdown in progress: {rid, until}
        self.network_sent = None  # the network report on the broker
        self.wol_tried = False  # Wake-on-LAN armed once per run, if it was off
        self.screen_sent = None  # hash of the screenshot on the broker
        self.screen_error = None  # the last screenshot failure, logged once
        self.live_until = 0.0  # live frames until then: someone watches
        self.live_sent = None  # hash of the last live frame sent
        self.saying = None    # the sentence being played: (ffmpeg, its stderr)
        self.game = None      # the session being played, or None
        self.locked = False   # retained by Home Assistant on <base>/lock
        self.stopping = False
        self.timers = {}      # name -> (when, function)
        # For the loop, from the threads: (handler, line).
        self.inbox = queue.SimpleQueue()
        # The catalog and its games are replaced whole when read again,
        # never changed: the requests' threads read them meanwhile.
        self.catalog = {}     # system name -> SystemCatalog, as last read
        self.catalog_read = False  # whether all of it was read once
        self.roms = {}        # game id -> Rom, from the catalog
        self.published = {}   # system name -> hash, as on the broker
        self.index_sent = None  # the catalog/index payload on the broker
        self.logos_sent = {}  # system name -> hash of its logo on the broker
        self.launching = None   # the launch in progress: {rid, rom, until}
        self.public_web = None  # what public_web_access says on the broker
        self.mic = None       # what Home Assistant says on <base>/mic (mic_config); None: off
        self.readers = {}     # pad id -> (its mic.py, its stderr file)
        self.windows = {}     # pad id -> the levels kept for a yell, oldest first
        self.muted = {}       # pad id -> whether its reader's last line said muted
        self.unheard = set()  # pads whose reader said a second without audio: warned once
        self.deaf_until = 0.0  # no yell is heard until then: one was
        self.overlay = None   # the triangle or the countdown: (overlay.py, its stderr file)
        self.failed = {}      # pad id -> when its reader ended by itself
        self.opus = None      # whether mic.py decodes on this box, once asked
        self.driver_warned = False  # a refusal of the driver is in the log
        self.mic_sent = None  # the mic_state payload on the broker
        self.frozen_until = None  # when the freeze ends; None: there is none
        self.held = None      # the game's processes stopped: (their guard, their pids)

    # --- timers -----------------------------------------------------------

    def at(self, name, delay, function):
        """Run function in delay seconds, replacing the timer of that name."""
        self.timers[name] = (self.uptime() + delay, function)

    def run_timers(self):
        for name, timer in sorted(self.timers.items(), key=lambda item: item[1][0]):
            # A timer that ran may have replaced or cancelled this one.
            if timer[0] <= self.uptime() and self.timers.get(name) == timer:
                del self.timers[name]
                timer[1]()

    def timeout(self):
        """How long the main loop may wait for input."""
        first = min((when for when, _ in self.timers.values()), default=None)
        if first is None:
            return CHECK_EVERY
        return max(0.0, min(CHECK_EVERY, first - self.uptime()))

    # --- MQTT out ---------------------------------------------------------

    def pub(self, leaf, payload, retain=True):
        """Publish one message; an empty payload clears a retained topic."""
        cmd = ["mosquitto_pub", "-q", "1", "-t", f"{self.base}/{leaf}"]
        if retain:
            cmd.append("-r")
        data = payload.encode() if isinstance(payload, str) else payload
        cmd.append("-s" if data else "-n")  # -s: payload from stdin, -n: null
        try:
            out = self.run(cmd, input=data or None, env=self.env,
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as err:
            log.warning("publish %s: %s", leaf, err)
            return
        if out.returncode:
            log.warning("publish %s: rc %d %s", leaf, out.returncode,
                        out.stderr.decode(errors="replace").strip())

    def publish_game(self):
        g = self.game or {}
        fields = [
            ("game", g.get("name", "")),
            ("game_id", g.get("id", "")),
            ("system", g.get("system", "")),
            ("emulator", g.get("emulator", "")),
            ("started_at", iso(g["started"]) if g else ""),
            ("cover", g.get("cover") or b""),
            ("pausable", on_off(g.get("pausable"))),
            ("paused", on_off(g.get("paused")) if g else ""),
            ("frozen", self.frozen_payload()),
        ]
        state = ("state", "playing" if g else "idle")
        # Details before "playing", "idle" before clearing them.
        for leaf, payload in [*fields, state] if g else [state, *fields]:
            self.pub(leaf, payload)

    def publish_catalog(self):
        """Publish the systems that changed, then the index, then clear the
        systems that are gone."""
        for name, system in self.catalog.items():
            if self.published.get(name) != system.entry["hash"]:
                self.pub(f"catalog/system/{name}", gzip.compress(system.data, mtime=0))
        index = json.dumps([s.entry for s in self.catalog.values()],
                           separators=(",", ":"), ensure_ascii=False)
        if index != self.index_sent:
            self.pub("catalog/index", index)
            self.index_sent = index
        for name in sorted(set(self.published) - set(self.catalog)):
            self.pub(f"catalog/system/{name}", "")
        self.published = {name: s.entry["hash"] for name, s in self.catalog.items()}

    def publish_logos(self):
        """Each system's logo, retained, when it changed; cleared for a
        system without one or gone from the catalog. What is on the broker
        stays when EmulationStation stops answering."""
        for name in self.catalog:
            try:
                data = self.es.logo(name)
            except EsError as err:
                log.warning("logos: %s", err)
                return
            digest = hashlib.sha256(data).hexdigest()[:12] if data else None
            if digest != self.logos_sent.get(name):
                self.pub(f"catalog/logo/{name}", data or "")
                if digest:
                    self.logos_sent[name] = digest
                else:
                    del self.logos_sent[name]
        for name in sorted(set(self.logos_sent) - set(self.catalog)):
            self.pub(f"catalog/logo/{name}", "")
            del self.logos_sent[name]

    def publish_all(self):
        self.pub("availability", "online")
        self.pub("version", VERSION)
        self.publish_game()

    def screen(self):
        """Publish a screenshot if the screen changed, every screen_every s.

        Menus and paused games stay still, so most of these publish nothing.
        A failure clears the screenshot, not to show a stale one."""
        self.at("screen", self.screen_every, self.screen)
        try:
            jpeg = grab_screen(self.run, self.env)
        except ScreenError as err:
            if str(err) != self.screen_error:
                log.warning("screenshot: %s", err)
                self.screen_error = str(err)
            if self.screen_sent is not None:
                self.pub("screen", "")
                self.screen_sent = None
            return
        if self.screen_error is not None:
            log.info("screenshots work again")
            self.screen_error = None
        digest = hashlib.sha256(jpeg).digest()
        if digest != self.screen_sent:
            self.pub("screen", jpeg)
            self.screen_sent = digest

    def watch(self, payload):
        """Home Assistant says someone watches the live screen ("live", again
        every so often) or nobody does any more ("off")."""
        if payload == "off":
            self.live_until = 0.0
            self.timers.pop("live", None)
            return
        if payload != "live":
            log.warning("unknown watch %r", payload)
            return
        if self.screen_every <= 0:  # screenshots are off in the settings
            return
        watched = self.uptime() < self.live_until
        self.live_until = self.uptime() + LIVE_LEASE
        if not watched:
            self.live_sent = None  # a new viewer gets the first frame
            self.at("live", 0, self.live)

    def live(self):
        """While watched, a big frame every LIVE_EVERY s when the screen
        changed. Not retained: it is for whoever watches now. Failures are
        screen()'s to report."""
        if self.uptime() >= self.live_until:
            return
        self.at("live", LIVE_EVERY, self.live)
        try:
            jpeg = grab_screen(self.run, self.env, LIVE_WIDTH)
        except ScreenError:
            return
        digest = hashlib.sha256(jpeg).digest()
        if digest != self.live_sent:
            self.pub("live", jpeg, retain=False)
            self.live_sent = digest

    # --- the voice ----------------------------------------------------------

    def say(self, payload):
        """Play the sentence Home Assistant made, {"audio": base64 of an MP3},
        on the box's audio output, in place of one still playing. ffmpeg
        plays it by itself: nothing here waits for it."""
        try:
            audio = base64.b64decode(json.loads(payload)["audio"], validate=True)
        except (ValueError, KeyError, TypeError):
            log.warning("say: not a sentence: %.80r", payload)
            return
        if not audio or len(audio) > SAY_MAX:
            log.warning("say: a sentence of %d bytes dropped", len(audio))
            return
        if self.saying:
            player, errors = self.saying
            player.kill()
            player.wait()
            errors.close()
            self.saying = None
        errors = tempfile.TemporaryFile()
        try:
            with tempfile.TemporaryFile() as mp3:  # unnamed: gone with ffmpeg
                mp3.write(audio)
                mp3.seek(0)
                player = subprocess.Popen(SAY, stdin=mp3, stdout=subprocess.DEVNULL,
                                          stderr=errors, env={**WAYLAND, **self.env})
        except OSError as err:
            errors.close()
            log.warning("say: %s", err)
            return
        log.info("saying %d bytes", len(audio))
        self.saying = (player, errors)

    def said(self):
        """Once the sentence's player is done: a failed one says why."""
        if not self.saying or (rc := self.saying[0].poll()) is None:
            return
        _, errors = self.saying
        self.saying = None
        ended = exit_text(rc, errors)
        if rc:
            log.warning("say: ffmpeg: %s", ended)

    # --- the pads' microphones ----------------------------------------------

    def mic_set(self, payload):
        """What Home Assistant says on <base>/mic: which pads listen, and
        how (mic_config). Another one empties the windows; the pads are
        looked at at once."""
        config = mic_config(payload)
        if config != self.mic:
            self.windows.clear()
        self.mic = config
        self.mic_scan()

    def mic_scan(self):
        """Match the readers to the pads: one per pad Home Assistant names
        that is connected, while the driver is proven to ignore the
        microphone's reports and no other process reads the pad. mic_state
        says how each pad connected, named or read is, when that changed. Again
        every MIC_SCAN s while pads are named (an emulator opens a pad late),
        else every PADS_EVERY s, for the pads and their batteries."""
        named = set(self.mic["pads"]) if self.mic else set()
        self.at("mic", MIC_SCAN if named else PADS_EVERY, self.mic_scan)
        if self.opus is None:
            self.opus = self.opus_works()
        driver = mic.driver(self.mute_param)
        if driver == "ok":
            self.driver_warned = False
        elif named and not self.driver_warned:
            log.warning("mic: no %s: the pads' driver may take their microphone for input, "
                        "none listens", self.mute_param)
            self.driver_warned = True
        # From here to the switch turned off, whatever becomes of the pads: a
        # press between a pad's return and its reader's start would mute it.
        listen = named and driver == "ok" and self.opus
        if listen:
            self.ignore_mute_button()
        found = pads(self.hidraw, self.dev)
        held = [found[pad].node for pad in named & found.keys()]
        holders = hidraw_holders(held, self.proc) if driver == "ok" and held else {}
        report = []
        # The readers' pads too: a pad gone from sysfs before its reader
        # said so is absent, and its reader ended, whatever mic says.
        for pad in sorted(named | found.keys() | self.readers.keys()):
            there, reader = found.get(pad), self.readers.get(pad)
            failed_at = self.failed.get(pad)
            if there is None:
                state = "absent"
                self.failed.pop(pad, None)  # the pad going away was it
            elif pad not in named or driver != "ok":
                state = "off"
            elif holders.get(there.node, set()) - {reader[0].pid if reader else None}:
                state = "busy"
            elif not self.opus or (failed_at is not None and self.uptime() - failed_at < MIC_RETRY):
                state = "failed"
            elif reader and self.muted.get(pad):
                state = "muted"
            else:
                state = "listening"
            if reader and state not in ("listening", "muted"):
                self.end_reader(pad, state)
            elif not reader and state == "listening" and not self.start_reader(pad, there.node):
                state = "failed"
            report.append({"id": pad, "name": there.name if there else "",
                           "battery": there.battery if there else None, "state": state})
        if not listen:
            self.restore_mute_button()
        self.publish_mic_state({"driver": driver, "opus": self.opus, "pads": report})

    def opus_works(self):
        """Whether mic.py decodes on this box: libopus loads (--check)."""
        try:
            out = self.run([sys.executable, str(MIC), "--check"],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as err:
            log.warning("mic.py --check: %s", err)
            return False
        if out.returncode:
            log.warning("mic.py --check: rc %d %s", out.returncode,
                        (out.stderr or b"").decode(errors="replace").strip())
        return out.returncode == 0

    def publish_mic_state(self, state):
        """mic_state, retained, when it is not what the broker has."""
        text = json.dumps(state)
        if text != self.mic_sent:
            self.pub("mic_state", text)
            self.mic_sent = text

    def ignore_mute_button(self):
        """Where the driver has the parameter: its value kept in mute_kept,
        then Y written, so the mute button does nothing while the microphone
        is on. Nothing is written unless the value is kept."""
        if self.mute_kept.exists() or not self.mute_param.exists():
            return
        try:
            self.mute_kept.write_text(self.mute_param.read_text())
            self.mute_param.write_text("Y")
        except OSError as err:
            log.warning("mute button: %s", err)

    def restore_mute_button(self):
        """The parameter's value from before the microphone was turned on, put
        back from mute_kept, which then goes: once it is off, and at the
        start, for what a crash left."""
        if not self.mute_kept.exists():
            return
        try:
            self.mute_param.write_text(self.mute_kept.read_text())
        except OSError as err:
            log.warning("mute button: %s", err)
        self.mute_kept.unlink(missing_ok=True)

    def start_reader(self, pad, node):
        """A reader for a pad, and a thread for its lines (read_mic). Whether
        it started: one that cannot (no file for its stderr, no process) is
        failed, as one that ended by itself, and tried again after MIC_RETRY
        s."""
        try:
            reader, errors = self.spawn_reader(node)
        except OSError as err:
            log.warning("reader of %s could not start: %s", pad, err)
            self.failed[pad] = self.uptime()
            return False
        self.readers[pad] = (reader, errors)
        self.failed.pop(pad, None)
        threading.Thread(target=self.guarded, args=(self.read_mic, pad, reader),
                         daemon=True).start()
        log.info("reader of %s started on %s", pad, node)
        return True

    def spawn_reader(self, node):
        """mic.py on a pad's node: its lines on a pipe, its stderr in an
        unnamed file, read once it has ended."""
        errors = tempfile.TemporaryFile()
        try:
            reader = subprocess.Popen([sys.executable, str(MIC), node], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=errors, env=self.env)
        except OSError:
            errors.close()
            raise
        return reader, errors

    def read_mic(self, pad, reader):
        """A thread's work, as read_sub: a reader's lines to the loop, each
        with the reader it came from, then its goodbye."""
        with reader.stdout:
            for line in lines(reader.stdout):
                self.inbox.put((self.on_mic, (pad, reader, line)))
        self.inbox.put((self.mic_gone, (pad, reader)))

    def on_mic(self, item):
        """A reader's line, (pad, reader, line). Only the pad's reader now
        is heard: a line queued before end_reader comes after it, and is
        dropped. The level goes to mic_log, its muted to self.muted. A
        second without audio decoded, the pad not muted, is warned of once
        per reader: its silence is no room's. While deaf, after a yell,
        while a sentence plays or during a freeze, every window is emptied;
        else the RMS joins the pad's window of the last `window` seconds,
        and `need` of them above the threshold are a yell."""
        pad, reader, line = item
        if self.readers.get(pad, (None,))[0] is not reader:
            return
        level = mic_level(line)
        if level is None:
            log.warning("reader of %s: not a level: %.80r", pad, line)
            return
        mic_log.info("%s %.1f %.1f %d %d", pad, level.rms, level.peak, level.frames, level.lost)
        self.muted[pad] = level.muted
        if level.frames == 0 and level.muted is not True and pad not in self.unheard:
            self.unheard.add(pad)
            log.warning("reader of %s: no audio decoded in a second, %d reports would not decode",
                        pad, level.failed)
        if self.uptime() < self.deaf_until or self.saying or self.frozen_until is not None:
            self.windows.clear()
            return
        window = self.windows.setdefault(pad, deque(maxlen=self.mic["window"]))
        window.append(level.rms)
        if sum(rms > self.mic["threshold"] for rms in window) >= self.mic["need"]:
            self.yell(pad)

    def drop_reader(self, pad):
        """A pad's reader taken out, with what it said: (reader, its stderr file)."""
        self.windows.pop(pad, None)
        self.muted.pop(pad, None)  # the next reader's own line says
        self.unheard.discard(pad)
        return self.readers.pop(pad)

    def mic_gone(self, item):
        """A reader's goodbye, (pad, reader): its stdout has ended. Only the
        pad's reader now is looked at; one end_reader ended was reaped
        there. This one ended by itself: reaped and logged, and the pad may
        not start another for MIC_RETRY s."""
        pad, reader = item
        if self.readers.get(pad, (None,))[0] is not reader:
            return
        _, errors = self.drop_reader(pad)
        log.warning("reader of %s ended: %s", pad, exit_text(reader.wait(), errors))
        self.turn_off_mic(pad, reader.args[-1])
        self.failed[pad] = self.uptime()
        self.mic_scan()

    def end_reader(self, pad, why):
        """End a pad's reader, which turns the microphone off on its way
        out: SIGTERM, READER_GRACE s, then SIGKILL. Any end but status 0
        (killed here, or dead by itself before it was asked, its goodbye
        then dropped by mic_gone) may have left the microphone on: the
        daemon sends the off report too."""
        reader, errors = self.drop_reader(pad)
        reader.terminate()
        try:
            rc = reader.wait(timeout=READER_GRACE)
        except subprocess.TimeoutExpired:
            reader.kill()
            rc = reader.wait()
        if rc:
            self.turn_off_mic(pad, reader.args[-1])
        log.info("reader of %s ended (%s): %s", pad, why, exit_text(rc, errors))

    def turn_off_mic(self, pad, node):
        """For a reader that ended without turning its microphone off
        (killed, or dead): the off report from here, as mic.py sends it.
        Some pads stream for seconds after the last enable, and a process
        holding the node would take that audio for input. Only while the
        driver is proven, and only to the pad's own node: a node gone, or
        another device's now, gets nothing."""
        there = pads(self.hidraw, self.dev).get(pad)
        if mic.driver(self.mute_param) != "ok" or there is None or there.node != node:
            return
        try:
            fd = os.open(node, os.O_WRONLY)
        except OSError as err:
            log.debug("turning the microphone of %s off: %s", pad, err)
            return
        try:
            mic.turn_off(fd, 0)
        finally:
            os.close(fd)

    def yell(self, pad):
        """The pad's window is a yell: the triangle drawn, then told to
        Home Assistant (not retained: it is an event; a broker slow to
        answer delays no triangle), every window emptied and nothing heard
        for MIC_DEAF s."""
        window = list(self.windows[pad])
        at = self.now()
        self.warn(WARN_SECONDS)
        self.pub("yell", json.dumps({
            "at": iso(at),
            "pad": pad,
            "levels": [rms if math.isfinite(rms) else None for rms in window],  # null: silence
            "threshold": self.mic["threshold"],
        }), retain=False)
        self.windows.clear()
        self.deaf_until = self.uptime() + MIC_DEAF
        log.info("yell from %s: %s", pad, " ".join(f"{rms:.1f}" for rms in window))

    def warn(self, seconds):
        """The warning triangle on the screen for that many seconds."""
        self.draw(f"warn {seconds}")

    def draw(self, line):
        """A line for the overlay, started when none runs (but not to clear
        a screen with nothing on it). Nothing here waits for it: its stdin
        never blocks, and a line it cannot take is dropped."""
        self.overlaid()  # one that has ended is reaped: another starts
        if self.overlay is None:
            if line == "clear":
                return
            try:
                self.overlay = self.spawn_overlay()
            except OSError as err:
                log.warning("overlay: %s", err)
                return
        try:
            sent = self.overlay[0].stdin.write(f"{line}\n".encode())
        except OSError as err:  # it ended meanwhile: overlaid() tells how
            if line != "clear":
                log.warning("overlay: %s", err)
            return
        if sent is None:  # its pipe is full: stuck before reading it
            log.warning("overlay: it reads no more")

    def spawn_overlay(self):
        """overlay.py on the compositor: its commands on a pipe that never
        blocks, its stderr in an unnamed file, read once it has ended."""
        errors = tempfile.TemporaryFile()
        try:
            overlay = subprocess.Popen([sys.executable, str(OVERLAY)], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=errors,
                                       env={**WAYLAND, **self.env}, bufsize=0)
        except OSError:
            errors.close()
            raise
        os.set_blocking(overlay.stdin.fileno(), False)  # a write says None instead of waiting
        return overlay, errors

    def overlaid(self):
        """Once the overlay is done: a failed one says why. Whether one has
        just ended without failing."""
        if not self.overlay or (rc := self.overlay[0].poll()) is None:
            return False
        overlay, errors = self.overlay
        self.overlay = None
        overlay.stdin.close()
        ended = exit_text(rc, errors)
        if rc:
            log.warning("overlay: %s", ended)
        return rc == 0

    def mic_end(self):
        """The daemon leaving: every reader ended, the mute button's
        parameter put back, mic_state said once more, every pad off, and
        the overlay's stdin closed: it leaves at EOF, nothing waits."""
        for pad in list(self.readers):
            self.end_reader(pad, "leaving")
        self.restore_mute_button()
        if self.overlay:
            self.overlay[0].stdin.close()
        if self.mic_sent is not None:
            state = json.loads(self.mic_sent)
            for pad in state["pads"]:
                pad["state"] = "off"
            self.publish_mic_state(state)

    # --- the freeze ---------------------------------------------------------

    def is_locked(self):
        """Whether no game may start: Home Assistant's lock, or a freeze."""
        return self.locked or self.frozen_until is not None

    def freeze(self, seconds):
        """Freeze the running game for that many seconds, with a countdown
        over it, then thaw it: by the daemon's own timer, whatever becomes
        of Home Assistant or the broker. Without a game there is only the
        countdown, and the lock (is_locked). Whether a game was stopped.
        Raises hold()'s OSError: then there is no freeze."""
        stopped = self.hold()
        now = self.now()
        if stopped:
            self.game["frozen"].append([now, now + seconds])
        self.frozen_until = now + seconds
        self.at("thaw", seconds, self.thaw)
        self.draw(f"freeze {seconds}")  # first: a broker slow to answer delays no countdown
        self.pub("frozen", self.frozen_payload())
        log.info("frozen for %ds: %s", seconds, self.game["name"] if stopped else "no game")
        return stopped

    def thaw(self):
        """End the freeze: at its time, on request, or when the daemon
        leaves. Without one, nothing."""
        self.release()
        if self.frozen_until is None:
            return
        self.frozen_until = None
        self.timers.pop("thaw", None)
        self.draw("clear")
        self.pub("frozen", self.frozen_payload())
        log.info("thawed")

    def hold(self):
        """Stop the running game: its launcher first, which then starts
        nothing more, not even the emulator of a game that was starting, and
        every process under it. Looks until a look finds none it has not
        stopped: those a process started before its own stop came are found
        by the next one. Best effort for a process caught in the middle of a
        fork: since Linux 4.19 the signal does not make the fork start over,
        and the child, seen by no look when it comes that late, runs on.
        Whether there was a game. The guard is there before the first stop
        and is told of each process before it is stopped, so none is ever
        left stopped by a daemon that ends, however it ends. Raises OSError
        when the guard does not start, or ends meanwhile: nothing stays
        stopped."""
        if not self.game or not self.launcher_alive():
            return False
        guard = subprocess.Popen(GUARD, stdin=subprocess.PIPE, start_new_session=True, bufsize=0)
        new, pids = [self.game["pid"]], []
        self.held = guard, pids
        try:
            while new:
                guard.stdin.write("".join(f"{pid}\n" for pid in new).encode())
                pids += new
                send_signal(new, signal.SIGSTOP)
                new = [pid for pid in descendants(self.game["pid"]) if pid not in pids]
        except OSError:
            self.release()
            raise
        return True

    def release(self):
        """Continue what hold() stopped, and end the frozen interval it is
        in. Without anything held, nothing."""
        if not self.held:
            return
        guard, pids = self.held
        send_signal(pids, signal.SIGCONT)
        guard.stdin.close()
        guard.wait()
        if self.frozen_until is not None:
            self.game["frozen"][-1][1] = self.now()
        self.held = None

    def frozen_payload(self):
        """The freeze as the frozen topic says it: when it ends, null when
        there is none, and the running session's frozen intervals, the open
        one ending then. Empty when there is neither."""
        session = self.game["frozen"] if self.game else []
        if self.frozen_until is None and not session:
            return ""
        return json.dumps({"until": None if self.frozen_until is None else iso(self.frozen_until),
                           "session": spans(session)})

    # --- requests -----------------------------------------------------------

    def on_request(self, payload):
        """One request from Home Assistant on <base>/req."""
        if len(payload.encode()) > REQ_MAX:
            log.warning("request of %d bytes dropped", len(payload.encode()))
            return
        try:
            req = json.loads(payload)
        except ValueError:
            req = None
        rid = req.get("id") if isinstance(req, dict) else None
        if not isinstance(rid, str) or not REQ_ID.match(rid):
            log.warning("request without a valid id dropped: %.80r", payload)
            return
        op = req.get("op")
        handler = isinstance(op, str) and {
            "cover": self.req_cover,
            "freeze": self.req_freeze,
            "info": self.req_info,
            "launch": self.req_launch,
            "pause": self.req_pause,
            "refresh": self.req_refresh,
            "search": self.req_search,
            "shutdown": self.req_shutdown,
            "thaw": self.req_thaw,
        }.get(op)
        if not handler:
            log.warning("unknown request %.80r", payload)
            self.respond(rid, "bad_request")
        else:
            handler(rid, req)

    def respond(self, rid, error=None, **fields):
        answer = {"id": rid, "ok": error is None, **fields}
        if error:
            answer["error"] = error
        self.pub(f"resp/{rid}", json.dumps(answer), retain=False)

    def find_rom(self, req):
        """The catalog's game a request names, or None. Only ids are taken:
        never a path from the broker."""
        rom = self.roms.get(req.get("game")) if isinstance(req.get("game"), str) else None
        if rom and req.get("system") not in (None, rom.system):
            return None
        return rom

    def find_picture(self, req):
        """The file of the picture of the catalog's folder a request names,
        or None. Only a folder the catalog read is taken: never a path from
        the broker."""
        system, folder = req.get("system"), req.get("folder")
        found = self.catalog.get(system) if isinstance(system, str) else None
        return found.art.get(folder) if found and isinstance(folder, str) else None

    def req_cover(self, rid, req):
        """A game's cover, from EmulationStation, or with "folder" a
        folder's picture, from its file: a small JPEG."""
        if "folder" in req:
            image = self.find_picture(req)
            if image is None:
                return self.respond(rid, "no_cover")
            jpeg = make_cover(image, self.run, size=THUMB_SIZE, nice=True)
        else:
            rom = self.find_rom(req)
            if rom is None:
                return self.respond(rid, "unknown_game")
            if rom.media is None:
                return self.respond(rid, "no_cover")
            try:
                image = self.es.media(rom.system, rom.es_id, rom.media)
            except EsError as err:
                log.warning("cover of %s: %s", rom.path, err)
                return self.respond(rid, "es_unreachable")
            if not image:
                return self.respond(rid, "no_cover")
            with tempfile.NamedTemporaryFile(prefix="ha-batocera-") as src:
                src.write(image)
                src.flush()
                jpeg = make_cover(src.name, self.run, size=THUMB_SIZE, nice=True)
        if jpeg is None:
            return self.respond(rid, "failed")
        self.respond(rid, jpeg=base64.b64encode(jpeg).decode())

    def req_info(self, rid, req):
        """What the catalog leaves out of a game (game_details), read from
        EmulationStation one game at a time, as asked, and the space it
        takes (game_size), measured then."""
        rom = self.find_rom(req)
        if rom is None:
            return self.respond(rid, "unknown_game")
        try:
            game = self.es.game(rom.system, rom.es_id)
        except EsError as err:
            log.warning("info of %s: %s", rom.path, err)
            return self.respond(rid, "es_unreachable")
        if game is None:  # gone since the catalog was read
            return self.respond(rid, "unknown_game")
        details = game_details(game)
        if size := game_size(rom.path):
            details["size"] = size
        self.respond(rid, **details)

    def req_launch(self, rid, req):
        """Quit the running game, wait for EmulationStation to be idle, then
        have it launch the game, so that it and the hook see a normal launch."""
        rom = self.find_rom(req)
        if rom is None:
            return self.respond(rid, "unknown_game")
        if self.is_locked():
            log.info("locked: not launching %s", rom.path)
            return self.respond(rid, "locked")
        if self.shutting_down:
            return self.respond(rid, "shutting_down")
        if self.launching:
            return self.respond(rid, "busy")
        log.info("launch of %s requested", rom.path)
        if self.game:
            self.stop()
        self.launching = {"rid": rid, "rom": rom, "until": self.uptime() + LAUNCH_IDLE_WAIT}
        self.launch_step()

    def launch_step(self):
        job = self.launching
        if self.is_locked():  # the lock, or a freeze, came while waiting
            self.launching = None
            return self.respond(job["rid"], "locked")
        try:
            running = self.es.running()
        except EsError as err:
            log.warning("launch: %s", err)
            running = None
        if running is False:
            try:
                self.es.launch(job["rom"].path)
            except EsError as err:
                log.warning("launch of %s: %s", job["rom"].path, err)
                self.launching = None
                return self.respond(job["rid"], "es_unreachable")
            self.respond(job["rid"])
            job.update(rid=None, until=self.uptime() + LAUNCH_START_WAIT)
            self.at("launch", LAUNCH_START_WAIT, self.launch_timeout)
        elif self.uptime() >= job["until"]:
            log.warning("launch of %s: EmulationStation %s", job["rom"].path,
                        "is still busy" if running else "does not answer")
            self.launching = None
            self.respond(job["rid"], "busy" if running else "es_unreachable")
        else:
            self.at("launch", LAUNCH_POLL, self.launch_step)

    def launch_timeout(self):
        log.warning("%s did not start within %ds", self.launching["rom"].path, LAUNCH_START_WAIT)
        self.launching = None

    def req_pause(self, rid, req):
        """Pause or resume through the emulator's pause hotkey. It toggles and
        says nothing back: "paused" is what the daemon believes."""
        want = req.get("paused")
        if not isinstance(want, bool):
            return self.respond(rid, "bad_request")
        if not self.game:
            return self.respond(rid, "not_playing")
        if self.frozen_until is not None:  # the key would work at the thaw
            return self.respond(rid, "frozen")
        if self.game["pausable"] is False:
            return self.respond(rid, "not_pausable")
        if self.game["paused"] != want:
            try:
                out = self.run(["hotkeygen", "--send", "pause"], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError) as err:
                log.warning("pause: %s", err)
                return self.respond(rid, "failed")
            if out.returncode:
                log.warning("pause: hotkeygen rc %d %s", out.returncode,
                            out.stderr.decode(errors="replace").strip())
                return self.respond(rid, "failed")
            log.info("%s %s", "paused" if want else "resumed", self.game["name"])
            self.game["paused"] = want
            self.pub("paused", on_off(want))
        self.respond(rid, paused=self.game["paused"])

    def req_freeze(self, rid, req):
        """Freeze the running game (freeze); no other freeze meanwhile."""
        seconds = req.get("seconds")
        if not bounded(seconds, 1, FREEZE_MAX, int):
            return self.respond(rid, "bad_request")
        if self.frozen_until is not None:
            return self.respond(rid, "frozen")
        if self.shutting_down:
            return self.respond(rid, "shutting_down")
        try:
            stopped = self.freeze(seconds)
        except OSError as err:
            log.warning("freeze: %s", err)
            return self.respond(rid, "failed")
        self.respond(rid, until=iso(self.frozen_until), game=stopped)

    def req_thaw(self, rid, req):
        self.thaw()
        self.respond(rid)

    def hotkeys_text(self):
        """What hotkeygen keeps of the running emulator, from the file this
        release has; "" when there is none."""
        for path in self.hotkeys:
            try:
                return path.read_text()
            except OSError:
                continue
        return ""

    def check_pausable(self):
        """Read whether the running emulator has a pause hotkey."""
        if not self.game:
            return
        pausable = pausable_from(self.hotkeys_text())
        self.game["pausable"] = pausable
        self.pub("pausable", on_off(pausable))

    def req_refresh(self, rid, req):
        log.info("catalog refresh requested")
        self.respond(rid, None if self.refresh_catalog() else "es_unreachable")

    def req_search(self, rid, req):
        """The games whose description holds the query and whose name does
        not, from the catalog's descriptions: they never leave the box."""
        query, system = req.get("query"), req.get("system")
        if not isinstance(query, str) or not isinstance(system, (str, type(None))):
            return self.respond(rid, "bad_request")
        self.respond(rid, games=search_descriptions(self.catalog, query, system))

    def req_shutdown(self, rid, req):
        """Shut the box down the way EmulationStation's SHUTDOWN SYSTEM does.
        That one quits (saving the gamelists: a SIGTERM, as poweroff sends,
        saves nothing), touches SHUTDOWN_FLAG and runs POWEROFF. Its web API
        has no shutdown, so: the running game quit first, as stop does; then
        the flag, /quit, and POWEROFF once EmulationStation has left.
        Answered once EmulationStation was asked to quit."""
        if self.shutting_down:
            return self.respond(rid, "shutting_down")
        log.info("shutdown requested")
        if self.launching:  # a game started now would only be quit again
            if self.launching["rid"]:
                self.respond(self.launching["rid"], "shutting_down")
            self.launching = None
            self.timers.pop("launch", None)
        if self.game:
            self.stop()
        self.shutting_down = {"rid": rid, "until": self.uptime() + SHUTDOWN_IDLE_WAIT}
        self.shutdown_step()

    def shutdown_step(self):
        """Wait for EmulationStation to be idle after the game, then have it
        quit. Without EmulationStation there is nothing to save."""
        job = self.shutting_down
        if not self.es_alive():
            self.respond(job["rid"])
            return self.power_off()
        try:
            running = self.es.running()
        except EsError as err:
            log.warning("shutdown: %s", err)
            running = None
        if running is False:
            try:
                self.shutdown_flag.touch()
                self.es.quit()
            except (OSError, EsError) as err:
                log.warning("shutdown: %s", err)
                try:
                    self.shutdown_flag.unlink(missing_ok=True)
                except OSError:
                    pass
                self.shutting_down = None
                return self.respond(job["rid"],
                                    "es_unreachable" if isinstance(err, EsError) else "failed")
            self.respond(job["rid"])
            job.update(rid=None, until=self.uptime() + ES_QUIT_WAIT)
            self.at("shutdown", SHUTDOWN_POLL, self.shutdown_wait)
        elif self.uptime() >= job["until"]:
            log.warning("shutdown: EmulationStation %s",
                        "is still busy" if running else "does not answer")
            self.shutting_down = None
            self.respond(job["rid"], "busy" if running else "es_unreachable")
        else:
            self.at("shutdown", SHUTDOWN_POLL, self.shutdown_step)

    def shutdown_wait(self):
        """Power off once EmulationStation has saved and left; after
        ES_QUIT_WAIT, anyway: the box was asked to go off."""
        if self.es_alive():
            if self.uptime() < self.shutting_down["until"]:
                return self.at("shutdown", SHUTDOWN_POLL, self.shutdown_wait)
            log.warning("EmulationStation still runs %ds after /quit: shutting down anyway",
                        ES_QUIT_WAIT)
        self.power_off()

    def power_off(self):
        log.info("shutting down")
        try:
            out = self.run(POWEROFF, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as err:
            log.warning("shutdown: %s", err)
            out = None
        if out is not None and out.returncode:
            log.warning("shutdown: rc %d %s", out.returncode,
                        (out.stderr or b"").decode(errors="replace").strip())
        if out is None or out.returncode:
            self.shutting_down = None  # it can be asked again

    # --- the catalog --------------------------------------------------------

    def refresh_catalog(self, only=None):
        """Read the catalog from EmulationStation, all of it or one system,
        and publish what changed. Returns whether EmulationStation answered."""
        settings = self.settings()
        self.publish_public_web(settings)
        if not self.catalog_read:
            only = None  # one system alone would make an index of one
        try:
            systems = self.es.systems()
        except EsError as err:
            log.warning("catalog: %s, trying again in %ds", err, CATALOG_RETRY)
            if only is None:
                self.at("catalog", CATALOG_RETRY, self.scheduled_catalog)
            return False
        names = [s["name"] for s in catalog_systems(systems)]
        games = {}
        for name in names:
            if only in (None, name):
                try:
                    games[name] = self.es.games(name)
                except EsError as err:
                    log.warning("catalog of %s: %s", name, err)
        fresh = build_catalog(systems, games, settings, self.rom_root)
        catalog = {}
        for name in names:  # a system that was not read keeps what it had
            found = fresh.get(name) if name in games else self.catalog.get(name)
            if found:
                catalog[name] = found
        self.catalog = catalog
        self.roms = {gid: rom for s in catalog.values() for gid, rom in s.roms.items()}
        log.info("catalog: %d games in %d systems", len(self.roms), len(catalog))
        self.publish_catalog()
        if only is None:  # logos come with the theme, not with a game
            self.publish_logos()
            self.catalog_read = True
            self.at("catalog", CATALOG_EVERY, self.scheduled_catalog)
        return True

    def publish_public_web(self, settings):
        """Whether EmulationStation's web API is open to the network: Home
        Assistant warns about it. Empty when the settings cannot be read."""
        value = on_off(settings.get("PublicWebAccess") == "true") if settings else ""
        if value != self.public_web:
            self.public_web = value
            self.pub("public_web_access", value)

    def check_network(self):
        """Publish how Home Assistant can wake the box, when it changed: the
        interface of the default route, its MAC and IPv4 broadcast
        addresses, and its Wake-on-LAN setting. Home Assistant keeps them
        for when the box is off. With wake_on_lan=on in the settings,
        Wake-on-LAN off but supported is turned on to the magic packet
        ("g"), once per run; otherwise the card is left as it is."""
        iface = default_interface(self.run)
        if iface is None:  # the network is not up yet
            self.at("network", NETWORK_RETRY, self.check_network)
            return
        self.at("network", NETWORK_EVERY, self.check_network)
        mac, broadcast = interface_addresses(self.run, iface)
        wol, supported = wake_on(run_text(self.run, ["ethtool", iface]))
        if self.wake_on_lan and wol != "g" and "g" in supported and not self.wol_tried:
            self.wol_tried = True
            log.info("Wake-on-LAN on %s is %r: turning it on", iface, wol)
            if run_text(self.run, ["ethtool", "-s", iface, "wol", "g"]) is None:
                log.warning("ethtool -s %s wol g failed", iface)
            wol, supported = wake_on(run_text(self.run, ["ethtool", iface]))
        report = json.dumps({"interface": iface, "mac": mac, "broadcast": broadcast,
                             "wake_on": wol, "supports_wake_on": supported})
        if report != self.network_sent:
            log.info("network: %s, Wake-on %s", iface, wol or "unknown")
            self.pub("network", report)
            self.network_sent = report

    def scheduled_catalog(self):
        # Leave EmulationStation alone during a game, unless there is no
        # catalog yet (started during a game): without it, every cover and
        # launch request names an unknown game.
        if self.game and self.catalog:
            self.at("catalog", CATALOG_EVERY, self.scheduled_catalog)
        else:
            self.refresh_catalog()

    # --- events -----------------------------------------------------------

    def on_line(self, line):
        """One line from the launch hook."""
        parts = line.split("\t")
        try:
            event, pid = parts[0], int(parts[1])
        except (IndexError, ValueError):
            log.warning("bad hook line: %r", line)
            return
        if event == "gameStart" and len(parts) >= 6:
            # The hook gets a .squashfs game by its mount under /var/run/squashfs:
            # the launcher's -rom is the path ES and the catalog know.
            args = launcher_args(pid)
            self.start(pid, *parts[2:5], args[1] if args else parts[5])
        elif event == "gameStop":
            if self.game:
                self.end()
        else:
            log.warning("bad hook line: %r", line)

    def start(self, pid, system, emulator, core, rom, started=None):
        if self.game:
            log.info("%s never ended", self.game["name"])
            self.end()
        if self.launching and self.launching["rid"] is None:  # launched: done
            self.launching = None
            self.timers.pop("launch", None)
        name, image = game_info(rom)
        self.game = {
            "pid": pid,
            "starttime": starttime(pid),
            "name": name,
            "id": game_id(rom),
            "system": system,
            "emulator": emulator if core in ("", emulator) else f"{emulator}/{core}",
            "started": self.now() if started is None else started,
            "cover": make_cover(image, self.run) if image else None,
            "pausable": None,  # not known until the launcher sets the hotkeys
            "paused": False,
            "frozen": [],      # its freezes, [start, end] each: the open one ends at frozen_until
        }
        log.info("playing %s (%s)", name, system)
        self.publish_game()
        if self.readers:  # an emulator may open a pad now: look at once
            self.mic_scan()
        self.at("pausable", PAUSABLE_AFTER, self.check_pausable)
        if self.is_locked() or self.shutting_down:
            # The hook cannot refuse a launch: its exit code is ignored.
            log.info("%s: stopping %s", "locked" if self.is_locked() else "shutting down", name)
            self.stop()

    def adopt(self):
        """Report a game launched before the daemon started, as after an
        upgrade mid-game: its hook went to the previous daemon, or nowhere.

        The session counts from the launcher's start: Home Assistant counts a
        running session only while it is reported, and its end only from
        last_session, so the time before the restart was not counted yet.
        """
        found = running_launcher()
        if not found:
            return
        pid, system, rom = found
        log.info("launcher %d was already running", pid)
        self.start(pid, system, emulator_from(self.hotkeys_text()), "", rom,
                   started=started_at(pid))

    def end(self):
        self.release()  # a freeze goes on without its game: until its end no other starts
        g, self.game = self.game, None
        ended = self.now()
        self.timers.pop("pausable", None)
        # EmulationStation saves the play count once the launcher returns.
        self.at("catalog_game", CATALOG_AFTER_GAME,
                lambda: self.refresh_catalog(only=g["system"]))
        log.info("ended %s after %ds", g["name"], ended - g["started"])
        # Before "idle": Home Assistant counts the session from this, and
        # stops counting the running one when it sees the same started_at.
        self.pub("last_session", json.dumps({
            "game": g["name"],
            "game_id": g["id"],
            "system": g["system"],
            "emulator": g["emulator"],
            "started_at": iso(g["started"]),
            "ended_at": iso(ended),
            "seconds": round(ended - g["started"]),
            "frozen": spans(g["frozen"]),
        }))
        self.publish_game()

    def launcher_alive(self):
        st = self.game["starttime"]
        return st is not None and starttime(self.game["pid"]) == st

    def stop(self):
        """Quit the running game the way the hotkey does, then force it. A
        frozen one goes on first: stopped, it could not save and leave."""
        if not self.game:
            return
        self.release()
        try:
            # Sends the emulator a clean exit (saves are written), waits 5 s,
            # then SIGKILLs the launcher's children.
            self.run(["batocera-es-swissknife", "--emukill"],
                     capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as err:
            log.warning("emukill: %s", err)
        deadline = self.uptime() + STOP_GRACE
        while self.launcher_alive() and self.uptime() < deadline:
            time.sleep(0.5)
        if self.launcher_alive():
            pid = self.game["pid"]
            log.warning("launcher %d still alive, killing its tree", pid)
            send_signal([*reversed(descendants(pid)), pid], signal.SIGKILL)
        # emukill quits through "hotkeygen --send exit", which can leave the
        # exit keys (LEFTALT+F4) held on hotkeygen's keyboard: the next game
        # would then be closed as soon as it starts. Restarting hotkeygen
        # drops its keyboard, and the keys with it.
        init = sorted(INIT_D.glob("S[0-9][0-9]hotkeygen"))
        if not init:
            log.warning("hotkeygen restart: no %s/S??hotkeygen", INIT_D)
            return
        try:
            self.run([str(init[0]), "restart"], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as err:
            log.warning("hotkeygen restart: %s", err)

    def on_mqtt(self, line):
        """One "topic payload" line from mosquitto_sub -v."""
        topic, _, payload = line.partition(" ")
        leaf = topic.removeprefix(self.base + "/")
        if leaf == "cmd":
            if payload == "stop":
                log.info("stop requested")
                self.stop()
            else:
                log.warning("unknown command %r", payload)
        elif leaf == "lock":
            self.locked = payload.upper() == "ON"
            log.info("lock %s", "on" if self.locked else "off")
        elif leaf == "req":
            self.on_request(payload)
        elif leaf == "watch":
            self.watch(payload)
        elif leaf == "say":
            self.say(payload)
        elif leaf == "mic":
            self.mic_set(payload)
        elif leaf == "catalog/index":
            if self.index_sent is None and payload:  # left by an earlier run
                try:
                    self.published = {e["name"]: e["hash"] for e in json.loads(payload)}
                    # Its logos are not known: the first read publishes or
                    # clears each one, so none is left behind.
                    self.logos_sent = {name: LOGO_UNKNOWN for name in self.published}
                except (ValueError, TypeError, KeyError) as err:
                    log.warning("retained catalog index: %s", err)
                else:
                    self.index_sent = payload
                    self.at("catalog", 0, self.scheduled_catalog)  # no need to wait more
        elif leaf == "availability" and payload != "online" and not self.stopping:
            # Our will fired (connection dropped) or a stale "offline" was
            # retained: we are alive, say so again.
            log.info("availability was %r, republishing", payload)
            self.publish_all()

    def tick(self):
        if self.game and not self.launcher_alive():
            log.info("launcher %d is gone", self.game["pid"])
            self.end()
        self.said()
        if self.overlaid() and self.frozen_until is not None:
            # The compositor closed it, as it does when the TV goes off and
            # on. One that failed would fail again: it is left alone.
            if (left := self.timers["thaw"][0] - self.uptime()) > 0:
                self.draw(f"freeze {left:g}")

    # --- main loop --------------------------------------------------------

    def guarded(self, work, *args):
        """Run work on a thread. What it raises, the loop raises: the
        daemon ends on a failure there as on one of its own."""
        try:
            work(*args)
        except BaseException as err:
            self.inbox.put((None, err))

    def reads_only(self, payload):
        """Whether a request only reads (READS). One that cannot be told
        is the loop's, to drop."""
        if len(payload.encode()) > REQ_MAX:
            return False
        try:
            req = json.loads(payload)
        except ValueError:
            return False
        return isinstance(req, dict) and req.get("op") in READS

    def read_hook(self, fifo):
        """A thread's work: the launch hook's lines, to the loop."""
        for line in lines(fifo):
            self.inbox.put((self.on_line, line))

    def read_sub(self, pipe, pool):
        """A thread's work: what mosquitto_sub prints. A request that only
        reads goes to a thread of the pool; the rest to the loop, in
        order, then None: mosquitto_sub is gone."""
        for line in lines(pipe):
            topic, _, payload = line.partition(" ")
            if topic == f"{self.base}/req" and self.reads_only(payload):
                pool.submit(self.guarded, self.on_request, payload)
            else:
                self.inbox.put((self.on_mqtt, line))
        self.inbox.put((self.on_mqtt, None))

    def spawn_sub(self):
        avail = f"{self.base}/availability"
        return subprocess.Popen(
            ["mosquitto_sub", "-v", "-q", "1",
             "--will-topic", avail, "--will-payload", "offline",
             "--will-qos", "1", "--will-retain",
             "-t", f"{self.base}/cmd", "-t", f"{self.base}/lock", "-t", avail,
             "-t", f"{self.base}/req", "-t", f"{self.base}/watch",
             "-t", f"{self.base}/say", "-t", f"{self.base}/mic",
             "-t", f"{self.base}/catalog/index"],
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=self.env)

    def boot(self):
        """What serve() does first. The catalog waits a moment: mosquitto_sub
        hands back the index an earlier run left, and with it what is on the
        broker, so the first read leaves nothing behind (see on_mqtt)."""
        self.restore_mute_button()  # what a crash may have left
        self.adopt()  # before any publish: never say "idle" over a running game
        self.publish_all()
        self.at("catalog", INDEX_WAIT, self.scheduled_catalog)
        self.at("network", 0, self.check_network)
        self.at("mic", 0, self.mic_scan)
        if self.screen_every > 0:
            self.at("screen", 0, self.screen)

    def serve(self, fifo=FIFO):
        if fifo.exists() or fifo.is_symlink():
            fifo.unlink()
        os.mkfifo(fifo, 0o600)
        # Read-write: the open never sees EOF and writers never block on it.
        hook = open(fifo, "r+b", buffering=0)
        threading.Thread(target=self.guarded, args=(self.read_hook, hook), daemon=True).start()
        # The pool's threads end with the daemon, once done with what they
        # were asked.
        pool = ThreadPoolExecutor(thread_name_prefix="request")
        sub, sub_at = None, 0.0
        self.boot()
        try:
            while True:
                if sub is None and self.uptime() >= sub_at:
                    sub = self.spawn_sub()
                    threading.Thread(target=self.guarded, args=(self.read_sub, sub.stdout, pool),
                                     daemon=True).start()
                try:
                    handler, line = self.inbox.get(timeout=self.timeout())
                except queue.Empty:
                    pass
                else:
                    if isinstance(line, BaseException):  # a thread failed
                        raise line
                    if line is None:  # only mosquitto_sub ends
                        log.warning("mosquitto_sub exited (rc %s), retrying in %ds",
                                    sub.wait(), SUB_RETRY)
                        sub, sub_at = None, self.uptime() + SUB_RETRY
                    else:
                        handler(line)
                self.run_timers()
                self.tick()
        finally:
            try:
                try:
                    self.thaw()
                finally:
                    self.mic_end()
            finally:  # what either raises still leaves the box offline
                self.stopping = True
                if sub:
                    sub.terminate()
                    sub.wait()
                self.pub("screen", "")  # the box is going away: no stale screen
                self.pub("state", "off")
                self.pub("availability", "offline")
                fifo.unlink(missing_ok=True)


def main():
    logging.basicConfig(level=logging.INFO, filename=os.environ.get("HA_BATOCERA_LOG"),
                        format="%(asctime)s %(levelname)s %(message)s")
    if os.environ.get("HA_BATOCERA_LOG"):  # without it, the levels go nowhere
        mic_log.addHandler(mic_log_handler(os.environ["HA_BATOCERA_LOG"]))
    conf = read_conf(HOME / "ha-batocera.conf")
    device = conf.get("device") or socket.gethostname().lower()
    base = f"{conf.get('topic_prefix', 'batocera')}/{device}"
    env = dict(os.environ, XDG_CONFIG_HOME=str(HOME))
    es = EsApi(os.environ.get("HA_BATOCERA_ES_URL", ES_URL))  # tests use another
    try:
        screen_every = float(conf.get("screen_every", SCREEN_EVERY))
    except ValueError:
        log.warning("screen_every=%r is not a number, using %d",
                    conf["screen_every"], SCREEN_EVERY)
        screen_every = SCREEN_EVERY
    wake_on_lan = conf_on(conf, "wake_on_lan")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("starting %s, topics under %s/", VERSION, base)
    try:
        Daemon(base, env, es=es, screen_every=screen_every, wake_on_lan=wake_on_lan).serve()
    except Exception:
        log.exception("crashed")
        raise


if __name__ == "__main__":
    main()
