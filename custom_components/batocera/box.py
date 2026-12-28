"""One Batocera box: its state as published over MQTT, playtime and limits."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import hashlib
import json
import logging
import math
import re
import secrets
from typing import Any, NamedTuple
import zlib

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import mqtt
from homeassistant.components.mqtt import ReceiveMessage
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.event import async_track_point_in_time, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import speech
from .const import (
    CONF_CONTROL_USERS,
    CONF_MIC_PADS,
    CONF_TOPIC,
    CONF_VOICE,
    CONF_WAKE_BROADCAST,
    CONF_WAKE_MAC,
    DOMAIN,
    EVENT_WARNING,
    EVENT_YELL,
)
from .stats import Session, SessionLog, frozen_spans, instant
from .wake import LIMITED_BROADCAST, ipv4_address, mac_address

_LOGGER = logging.getLogger(__name__)

# How often Home Assistant tells the daemon the live screen is still watched;
# the daemon's lease (LIVE_LEASE) is longer, so one lost message is no gap.
WATCH_RENEW = timedelta(seconds=20)

RESEND_STOP = timedelta(minutes=1)
CATALOG_MAX = 32 * 1024 * 1024  # never inflate a catalog message beyond this
LOGO_MAX = 256 * 1024  # system logos bigger than this are ignored
GAME_ID = re.compile(r"^[0-9a-f]{12}$")
PICTURE_ID = re.compile(r"^[0-9a-f]{12}$")  # of a folder's picture: a file name in the cover cache
SYSTEM_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
FAVOURITE, HAS_COVER = 1, 2  # row flags, as the daemon sets them
WAKE_ON = re.compile(r"^[a-z]{0,16}$")  # ethtool's Wake-on letters ("g": magic packet)
INTERFACE = re.compile(r"^[\w.:-]{1,15}$")
# What the daemon listens for: the level a reading must pass (dBFS) by default
# and, in a window of seconds, how many readings make a yell.
YELL_THRESHOLD = -25
YELL_NEED = 8
YELL_WINDOW = 12
# The yell guard's ladder, by the yells of today: so many spoken warnings
# before every freeze, and the minutes of each, the last for all after it.
YELL_WARNINGS = 3
YELL_FREEZES = (1, 2, 5, 10, 15)
# watch counts the yells, on climbs the ladder.
YELL_MODES = ("watch", "on")
PAD_STATES = ("listening", "muted", "off", "absent", "busy", "failed")
PAD_NAME_MAX = 64


def _network(text: str) -> dict[str, str] | None:
    """The daemon's network report (see docs/internals.md), its fields
    checked; None when it is not one or names no MAC address, so that the
    last one is kept."""
    try:
        report = json.loads(text)
    except ValueError:
        return None
    if not isinstance(report, dict) or not (mac := mac_address(report.get("mac"))):
        return None
    network = {"mac": mac}
    if broadcast := ipv4_address(report.get("broadcast")):
        network["broadcast"] = broadcast
    if isinstance(iface := report.get("interface"), str) and INTERFACE.match(iface):
        network["interface"] = iface
    for key in ("wake_on", "supports_wake_on"):
        if isinstance(value := report.get(key), str) and WAKE_ON.match(value):
            network[key] = value
    return network


def _mic_pad(row: object) -> dict[str, Any] | None:
    if not isinstance(row, dict) or not (pad_id := mac_address(row.get("id"))):
        return None
    name, battery, state = row.get("name"), row.get("battery"), row.get("state")
    if not isinstance(name, str) or len(name) > PAD_NAME_MAX or state not in PAD_STATES:
        return None
    if isinstance(battery, bool) or not isinstance(battery, int) or not 0 <= battery <= 100:
        battery = None
    return {"id": pad_id, "name": name, "battery": battery, "state": state}


def _mic_state(text: str) -> dict[str, Any] | None:
    """The daemon's report on the microphones (see docs/internals.md), its
    fields checked; None when it is not one."""
    try:
        report = json.loads(text)
    except ValueError:
        return None
    if (
        not isinstance(report, dict)
        or report.get("driver") not in ("ok", "stock")
        or not isinstance(rows := report.get("pads"), list)
    ):
        return None
    pads = [pad for row in rows if (pad := _mic_pad(row))]
    return {"driver": report["driver"], "opus": report.get("opus") is True, "pads": pads}


def _frozen(text: str) -> tuple[datetime | None, tuple[tuple[datetime, datetime], ...]]:
    """The daemon's frozen topic (see docs/internals.md): when the freeze
    that runs ends, None when none does, and the running session's frozen
    intervals. What the payload does not say is left out."""
    try:
        report = json.loads(text)
    except ValueError:
        report = None
    if not isinstance(report, dict):
        return None, ()
    return instant(report.get("until")), frozen_spans(report.get("session"))


# The daemon keeps a window of 60 levels at most (its WINDOW_MAX).
YELL_LEVELS_MAX = 60


def _number(value: object) -> bool:
    """A JSON number, NaN and the infinities left out (Python's json reads them)."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _yell(text: str) -> dict[str, Any] | None:
    """A yell of the daemon (see docs/internals.md), its fields checked and
    its time parsed; None when it is not one."""
    try:
        yell = json.loads(text)
    except ValueError:
        return None
    if not isinstance(yell, dict):
        return None
    at, pad, levels, threshold = (yell.get(k) for k in ("at", "pad", "levels", "threshold"))
    try:
        when = dt_util.parse_datetime(at) if isinstance(at, str) else None
    except ValueError:  # well formed, but no such time
        return None
    if when is None or when.tzinfo is None:
        return None
    if (
        not (pad := mac_address(pad))
        or not isinstance(levels, list)
        or len(levels) > YELL_LEVELS_MAX
        or not all(level is None or _number(level) for level in levels)
        or not _number(threshold)
    ):
        return None
    return {"at": when, "pad": pad, "levels": levels, "threshold": threshold}


def yell_step(count: int) -> int:
    """What today's count-th yell brings: minutes of freeze, 0 a warning."""
    freezes, warned = divmod(count, YELL_WARNINGS + 1)
    return 0 if warned else YELL_FREEZES[min(freezes, len(YELL_FREEZES)) - 1]


class BoxError(Exception):
    """A request the box refused or did not answer. reason is the daemon's
    error (see docs/internals.md, "Requests"), or "timeout"."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Game(NamedTuple):
    """One game of the box's catalog. The box keeps its ROM path to itself."""

    id: str
    system: str
    name: str
    year: int | None
    genre: str
    players: str
    favourite: bool
    has_cover: bool
    playcount: int
    lastplayed: str  # EmulationStation's "20261102T183000", or ""
    folder: str  # under the system's ROM folder: "Fighter", "Extra/Demos", or ""
    rating: float | None = None  # 0 to 1; None when unrated
    gametime: int | None = None  # seconds played in all; None when the row does not say


# What may come before <svg>: blanks, an XML declaration, comments, a DOCTYPE
# (with its own entities, as Illustrator writes it). Skipped one piece at a
# time: one pattern repeating them all backtracks for ages on what is no SVG,
# and logos are told apart in Home Assistant's event loop.
SVG_PROLOGUE = re.compile(
    rb"\s+|<\?xml[^>]*>|<!--.*?-->|<!DOCTYPE[^>\[]*(?:\[[^\]]*\][^>]*)?>", re.S | re.I
)
SVG_TAG = re.compile(rb"<svg[\s/>][^>]*>?", re.I)
SVG_HEAD = 4096  # the prologue fits in this much, or it is no SVG
SVG_SIDE_MAX = 100_000.0  # a logo bigger than this, or not saying, is 300 x 150


def svg_tag(data: bytes) -> bytes | None:
    """The <svg ...> tag that starts an SVG, None when the bytes are not one."""
    head = data[:SVG_HEAD].removeprefix(b"\xef\xbb\xbf")
    pos = 0
    while found := SVG_PROLOGUE.match(head, pos):
        pos = found.end()
    tag = SVG_TAG.match(head, pos)
    return tag.group(0) if tag else None


def logo_type(data: bytes) -> str | None:
    """The media type of a system logo's bytes: SVG, PNG or JPEG, else None."""
    head = data[:4096].removeprefix(b"\xef\xbb\xbf").lstrip()
    if svg_tag(data) is not None:
        return "image/svg+xml"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return None


def _svg_size(tag: bytes) -> tuple[float, float]:
    """Width and height of an SVG from its <svg> tag, as browsers size it:
    width and height in px, else the viewBox; 300 x 150 when neither says."""

    def attr(name: bytes) -> str:
        found = re.search(rb"\s" + name + rb"""\s*=\s*["']([^"']*)["']""", tag)
        return found.group(1).decode("ascii", "replace").strip() if found else ""

    def side(text: str) -> float | None:
        try:
            value = float(text.removesuffix("px"))
        except ValueError:
            return None
        return value if 0 < value <= SVG_SIDE_MAX else None

    if (w := side(attr(b"width"))) and (h := side(attr(b"height"))):
        return w, h
    box = re.split(r"[\s,]+", attr(b"viewBox"))
    if len(box) == 4 and (w := side(box[2])) and (h := side(box[3])):
        return w, h
    return 300.0, 150.0


def contained_logo(data: bytes) -> bytes | None:
    """A system logo as Home Assistant serves it, or None when it is not one.

    PNG and JPEG as they are. An SVG can carry scripts, and Home Assistant
    serves it from its own origin: opened on its own, it would run as Home
    Assistant. So the SVG goes inside one of ours, as an <image>: an SVG drawn
    as an image runs no script and loads nothing, wherever it is shown."""
    kind = logo_type(data)
    if kind != "image/svg+xml":
        return data if kind else None
    w, h = _svg_size(svg_tag(data) or b"")
    href = "data:image/svg+xml;base64," + base64.b64encode(data).decode("ascii")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:g}" height="{h:g}" '
        f'viewBox="0 0 {w:g} {h:g}"><image width="{w:g}" height="{h:g}" href="{href}"/></svg>'
    ).encode("ascii")


def logos_id(ids: dict[str, str]) -> str | None:
    """One hash for all the logos (Box.logo_ids), None when there is none."""
    if not ids:
        return None
    return hashlib.sha256(json.dumps(sorted(ids.items())).encode()).hexdigest()[:12]


def _folder(value: Any) -> str:
    """A row's folder, with no empty, "." or ".." parts; "" when there is none."""
    if not isinstance(value, str):
        return ""
    return "/".join(p for p in value.split("/") if p not in ("", ".", ".."))


def _folder_art(value: Any) -> dict[str, str]:
    """An index entry's "folders": folder -> the id of its picture. What is
    not a folder and an id is left out; older daemons send none."""
    if not isinstance(value, dict):
        return {}
    return {
        folder: picture
        for name, picture in value.items()
        if isinstance(picture, str) and PICTURE_ID.match(picture) and (folder := _folder(name))
    }


def _load_json(payload: bytes) -> Any:
    """JSON, gzip-compressed or not."""
    if payload[:2] == b"\x1f\x8b":
        inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)
        payload = inflate.decompress(payload, CATALOG_MAX)
        if inflate.unconsumed_tail:
            raise ValueError("catalog too big")
    return json.loads(payload)


def _rating(value: Any) -> float | None:
    """A row's rating, 0 to 1, or None: unrated, or not a rating."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 1:
        return float(value)
    return None


def _gametime(row: list[Any]) -> int | None:
    """A row's time played: None when it has no such column, 0 when garbage."""
    if len(row) <= 10:
        return None
    value = row[10]
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _game(system: str, row: Any) -> Game | None:
    """A catalog row: [id, name, year, genre, players, flags, playcount,
    lastplayed, folder, rating, gametime]; rows of daemons before 0.4 have
    no folder, before 0.7 no rating, before 0.10 no gametime."""
    if not isinstance(row, list) or len(row) < 8:
        return None
    gid, name, year, genre, players, flags, playcount, lastplayed = row[:8]
    if not isinstance(gid, str) or not GAME_ID.match(gid) or not isinstance(flags, int):
        return None
    return Game(
        gid,
        system,
        str(name),
        year if isinstance(year, int) else None,
        str(genre or ""),
        str(players or ""),
        bool(flags & FAVOURITE),
        bool(flags & HAS_COVER),
        playcount if isinstance(playcount, int) else 0,
        str(lastplayed or ""),
        _folder(row[8]) if len(row) > 8 else "",
        _rating(row[9]) if len(row) > 9 else None,
        _gametime(row),
    )


class Block(NamedTuple):
    """The play in a row so far, in seconds, and the end of the break it
    earned: None until the block is filled."""

    played: float
    break_until: datetime | None


def play_block(
    sessions: Sequence[Session], block: timedelta, pause: timedelta, now: datetime
) -> Block:
    """The play in a row and the break it earned, as of now.

    sessions are oldest first and never overlap, the running one last and
    ending now. Play is in a row while no pause as long as pause splits it.
    Once it adds up to block, a break lasts pause from the end of that play:
    it moves while the game that filled the block still runs, and a game
    launched and ended within it counts for nothing."""
    first = len(sessions) - 1
    # Two sessions a pause apart have nothing of a block between them: the
    # walk starts after the newest such gap.
    while first > 0 and sessions[first].start - sessions[first - 1].end < pause:
        first -= 1
    played = timedelta()
    last_end = until = None
    for session in sessions[max(first, 0):]:
        start = session.start
        if until is not None:
            if session.end <= until:
                continue
            # What ran past the break's end is new play.
            start, played, until = max(start, until), timedelta(), None
        played += session.play(start)
        last_end = session.end
        if played >= block:
            until = session.end + pause
    if until is not None and until <= now:
        played, until = timedelta(), None
    elif until is None and last_end is not None and now - last_end >= pause:
        played = timedelta()
    return Block(played.total_seconds(), until)


class Box:
    """State of one box, shared by all its entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.name = entry.title
        self.prefix: str = entry.data[CONF_TOPIC]

        # Mirrored from the daemon's retained topics.
        self.online = False
        self.state: str | None = None
        self.game: str | None = None
        self.system: str | None = None
        self.emulator: str | None = None
        self.started_at: datetime | None = None
        self.cover: bytes | None = None
        self.cover_hash: str | None = None
        self.screen: bytes | None = None  # a JPEG of what the TV shows
        self.screen_at: datetime | None = None  # when it arrived
        # The live screen, only while someone watches it (see watch()).
        self.live: bytes | None = None  # the latest big frame, never recorded
        self._live_changed = asyncio.Event()  # set, then replaced, on each frame
        self._viewers = 0
        self._watch_renew: Callable[[], None] | None = None
        self.version: str | None = None
        self.game_id: str | None = None
        self.pausable: bool | None = None  # None: not known
        self.public_web: bool | None = None  # EmulationStation's API open to the network
        self.paused = False
        # The end of the freeze that runs, as the box says. Not kept: the box
        # says it again.
        self.frozen_until: datetime | None = None
        # When the running session was frozen, as the box says. Kept in the
        # store: after a restart the game can be told before its freezes.
        self.frozen_session: tuple[tuple[datetime, datetime], ...] = ()
        # How to wake the box, as it last reported it: kept in the store,
        # for when it is off.
        self.network: dict[str, str] = {}

        # The catalog: systems as listed by catalog/index, their games, and
        # every game by id.
        self.systems: list[dict[str, Any]] = []
        self.catalog_hash: str | None = None
        self._system_games: dict[str, list[Game]] = {}
        self.games: dict[str, Game] = {}
        self.logos: dict[str, bytes] = {}  # system name -> contained_logo()
        self.logo_ids: dict[str, str] = {}  # system name -> hash of its logo
        # system name -> folder -> id of its picture, as the index says.
        self.folder_art: dict[str, dict[str, str]] = {}
        self.covers: Any = None  # a covers.CoverCache, set up with the entry
        self.game_info: Any = None  # an info.InfoCache, likewise

        # Limits, set from the config entities. 0 minutes means no daily
        # limit; equal bounds mean no time window.
        self.daily_limit = 0
        self.allowed_from = time(0)
        self.allowed_until = time(0)
        self.manual_lock = False
        # After play_block minutes of play in a row, play_break minutes
        # without games: off unless both are set.
        self.play_block = 0
        self.play_break = 0
        # Play before it counts for no block: a new one was given by hand,
        # or a break started by hand ends then.
        self.block_from: datetime | None = None
        # The end of a break started by hand; with no Break length, it has
        # none and lasts until a new block (break_open).
        self.break_until: datetime | None = None
        self.break_open = False
        # Minutes before a stop at which the warning comes; 0 means none.
        self.warn_before = 5

        # Playtime of the sessions that ended today.
        self.day = dt_util.now().date()
        self.played = 0.0
        # Everything played before it is in self.played. Sessions never
        # overlap: a session seen again, or reported again by a restarted
        # daemon, counts only what lies after it.
        self.counted_until: datetime | None = None
        # A store from before counted_until kept the start of the last
        # session counted instead: sessions up to that one are counted.
        self._counted_start: datetime | None = None
        # The box went away while it played (a power cut, the network): the
        # session was counted up to then, and is not counted on until the
        # daemon says it plays, once back.
        self._offline = False  # "offline" said; not just not known yet
        self._cut = False

        self.lock_reason: str | None = None
        # When no lock applies any more; None unlocked, and under the manual
        # lock. A timer makes the lock lift then, not at the next minute.
        self.locked_until: datetime | None = None
        self._unlock: Callable[[], None] | None = None
        # When the box last went from unlocked to locked: a game running
        # since before was caught by the lock, one started after defies it.
        self._locked_since: datetime | None = None
        self._lock_sent: bool | None = None
        # The microphone: whether the box listens for yells, and the level
        # that counts. mic_state is what the box reports, None until it does.
        self.mic_on = False
        self.yell_threshold = YELL_THRESHOLD
        self.yell_mode = "watch"
        self.mic_state: dict[str, Any] | None = None
        # The yells heard today, and the time of the last one heard.
        self.yell_count = 0
        self.yell_last: datetime | None = None
        self.yell_pad: str | None = None
        self._mic_sent = ""
        self._stop_sent: datetime | None = None
        self._warned: datetime | None = None
        self._listeners: list[Callable[[], None]] = []
        self._requests: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._store: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.session_log = SessionLog(hass, entry.entry_id)

    async def async_setup(self, entry: ConfigEntry) -> None:
        if data := await self._store.async_load():
            self.daily_limit = data["daily_limit"]
            self.allowed_from = time.fromisoformat(data["allowed_from"])
            self.allowed_until = time.fromisoformat(data["allowed_until"])
            self.manual_lock = data["manual_lock"]
            self.mic_on = data.get("mic_on", False)  # older stores have none
            self.yell_threshold = data.get("yell_threshold", YELL_THRESHOLD)
            self.yell_count = data.get("yell_count", 0)  # older stores have none
            self.yell_mode = data.get("yell_mode", "watch")
            if data.get("yell_last"):
                self.yell_last = dt_util.parse_datetime(data["yell_last"])
            self.yell_pad = data.get("yell_pad")
            for key in ("play_block", "play_break", "warn_before"):
                setattr(self, key, data.get(key, getattr(self, key)))  # older stores have none
            if data.get("warned"):
                self._warned = dt_util.parse_datetime(data["warned"])
            if data.get("block_from"):
                self.block_from = dt_util.parse_datetime(data["block_from"])
            if data.get("break_until"):
                self.break_until = dt_util.parse_datetime(data["break_until"])
            self.break_open = data.get("break_open", False)
            self.day = date.fromisoformat(data["day"])
            self.played = data["played"]
            if data.get("counted_until"):
                self.counted_until = dt_util.parse_datetime(data["counted_until"])
            elif data.get("counted_start"):
                self._counted_start = dt_util.parse_datetime(data["counted_start"])
            self.network = dict(data.get("network") or {})  # older stores have none
            self.frozen_session = frozen_spans(data.get("frozen_session"))
        await self.session_log.async_load()
        # The options say how to wake the box, too.
        entry.async_on_unload(entry.add_update_listener(self._options_changed))
        entry.async_on_unload(
            await mqtt.async_subscribe(
                self.hass, f"{self.prefix}/+", self._on_message, qos=1, encoding=None
            )
        )
        entry.async_on_unload(
            await mqtt.async_subscribe(
                self.hass, f"{self.prefix}/catalog/#", self._on_catalog, qos=1, encoding=None
            )
        )
        entry.async_on_unload(
            await mqtt.async_subscribe(
                self.hass, f"{self.prefix}/resp/+", self._on_response, qos=1, encoding=None
            )
        )
        entry.async_on_unload(
            async_track_time_interval(self.hass, self._tick, timedelta(minutes=1))
        )
        entry.async_on_unload(self._stop_renewing)
        entry.async_on_unload(self._drop_unlock)

    # --- who may control the box -----------------------------------------

    def may_control(self, user: User | None) -> bool:
        """Admins, and the users picked in the integration's options."""
        if user is None or not user.is_active:
            return False
        return user.is_admin or user.id in self.entry.options.get(CONF_CONTROL_USERS, [])

    async def async_check_control(self, context: Context | None) -> None:
        """Raise Unauthorized unless the caller may launch, pause or stop a
        game. Calls without a user, from automations and scripts that no user
        started, are allowed: whoever wrote them was allowed to."""
        if context is None or context.user_id is None:
            return
        user = await self.hass.auth.async_get_user(context.user_id)
        if not self.may_control(user):
            raise Unauthorized(context=context, permission=POLICY_CONTROL)

    async def async_check_admin(self, context: Context | None) -> None:
        """Raise Unauthorized unless the caller is an admin: the limits and
        the manual lock are theirs, whoever else may play. Calls without a
        user are allowed, as in async_check_control."""
        if context is None or context.user_id is None:
            return
        user = await self.hass.auth.async_get_user(context.user_id)
        if user is None or not user.is_active or not user.is_admin:
            raise Unauthorized(context=context, permission=POLICY_CONTROL)

    # --- listeners ------------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _update(self) -> None:
        self._evaluate()
        for listener in list(self._listeners):
            listener()

    async def _options_changed(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._update()

    # --- MQTT -----------------------------------------------------------

    @callback
    def _on_message(self, msg: ReceiveMessage) -> None:
        leaf = msg.topic.rsplit("/", 1)[1]
        payload: bytes = msg.payload  # type: ignore[assignment]
        if leaf == "cover":
            self.cover = payload or None
            self.cover_hash = hashlib.sha256(payload).hexdigest()[:16] if payload else None
            self._update()
            return
        if leaf == "live":
            # For the open streams only: no entity changes, so nothing reaches
            # the recorder, the logbook or the history.
            self.live = payload or None
            self._live_changed.set()
            self._live_changed = asyncio.Event()
            return
        if leaf == "screen":
            # The daemon publishes only changed screenshots.
            self.screen = payload or None
            self.screen_at = dt_util.utcnow() if payload else None
            self._update()
            return
        text = payload.decode(errors="replace")
        if leaf == "availability":
            if text != "online" and self.online and (cut := self.running_session()):
                self._count(cut)
                self.session_log.add(replace(cut, cut=True))
            self.online = text == "online"
            self._offline = not self.online
            if self._offline:  # a box that is gone freezes nothing: it says so again
                self.frozen_until = None
        elif leaf == "state":
            self.state = text or None
            if self.online:  # the daemon says it again, once back
                self._cut = False
        elif leaf in ("game", "system", "emulator", "version"):
            setattr(self, leaf, text or None)
        elif leaf == "game_id":
            self.game_id = text if GAME_ID.match(text) else None
        elif leaf == "pausable":
            self.pausable = {"ON": True, "OFF": False}.get(text)
        elif leaf == "paused":
            self.paused = text == "ON"
        elif leaf == "public_web_access":
            self.public_web = {"ON": True, "OFF": False}.get(text)
        elif leaf == "started_at":
            self.started_at = dt_util.parse_datetime(text) if text else None
        elif leaf == "network":
            if (network := _network(text)) is None or network == self.network:
                return
            self.network = network
            self._save()
        elif leaf == "frozen":
            self._on_frozen(text)
            return
        elif leaf == "last_session":
            self._count_session(text)
        elif leaf == "lock":  # our own retained message
            self._lock_sent = text == "ON"
            return
        elif leaf == "mic":  # likewise
            self._mic_sent = text
            return
        elif leaf == "mic_state":
            self.mic_state = _mic_state(text)
        elif leaf == "yell":
            self._on_yell(text)
            return
        else:
            return
        if self._offline and self.state == "playing":
            # Retained, whatever their order: a game the box is not there
            # to play, or no longer.
            self._cut = True
        self._update()

    @callback
    def _on_frozen(self, text: str) -> None:
        """What the box says of a freeze. One that ends is said, unless
        another lock keeps the games off."""
        until, session = _frozen(text)
        if self._offline:  # the broker keeps the freeze of a box that is gone
            until = None
        thawed = self.frozen_until is not None and until is None
        self.frozen_until = until
        if session != self.frozen_session:
            self.frozen_session = session
            self._save()
        self._update()
        if thawed and self.lock_reason is None:
            self._say(speech.thawed())

    def _on_yell(self, text: str) -> None:
        """A yell the box heard: counted, fired as an event and, with the
        yell guard on, answered with the ladder's step, while the microphone
        is on. A malformed one, one delivered again (the same time
        and pad as the last counted) and one heard with the microphone off are
        dropped."""
        if not self.mic_on or (yell := _yell(text)) is None:
            return
        at = yell["at"]
        if (at, yell["pad"]) == (self.yell_last, self.yell_pad):
            return
        self._roll_day()
        self.yell_count += 1
        self.yell_last, self.yell_pad = at, yell["pad"]
        self._save()
        # Under another lock there are no games to stop or to refuse.
        climbs = self.yell_mode == "on" and self.lock_reason in (None, "yell")
        minutes = yell_step(self.yell_count) if climbs else None
        if minutes is None:
            action = "detected"
        else:
            action = "freeze" if minutes else "warning"
        self.hass.bus.async_fire(
            EVENT_YELL,
            {
                "entry_id": self.entry_id,
                "name": self.name,
                "action": action,
                "count": self.yell_count,
                "minutes": minutes or None,
                "pad": yell["pad"],
                "levels": yell["levels"],
                "threshold": yell["threshold"],
            },
        )
        self._update()
        if minutes:
            self.entry.async_create_background_task(
                self.hass, self._async_freeze_for_yells(minutes), "batocera freeze"
            )
        elif minutes == 0:
            self._say(speech.too_loud(self.yell_count % (YELL_WARNINGS + 1), YELL_WARNINGS))

    async def _async_freeze_for_yells(self, minutes: int) -> None:
        """The ladder's freeze, said once the box has done it. One it refuses
        or does not answer is a line in the log: the yell stays counted."""
        try:
            answer = await self.async_freeze(minutes)
        except BoxError as err:
            _LOGGER.warning("%s: the box did not freeze: %s", self.name, err.reason)
            return
        self._say(speech.frozen(minutes, answer.get("game") is True))

    @callback
    def _on_catalog(self, msg: ReceiveMessage) -> None:
        part = msg.topic.removeprefix(f"{self.prefix}/catalog/")
        payload: bytes = msg.payload  # type: ignore[assignment]
        if part.startswith("logo/"):
            name = part.removeprefix("logo/")
            logo = None
            if SYSTEM_NAME.match(name) and len(payload) <= LOGO_MAX:
                logo = contained_logo(payload)
            if logo:
                self.logos[name] = logo
                self.logo_ids[name] = hashlib.sha256(logo).hexdigest()[:12]
            else:  # cleared, or nothing we can show
                self.logos.pop(name, None)
                self.logo_ids.pop(name, None)
            self._update()  # the panel shows the new logo
            return
        try:
            if part == "index":
                entries = _load_json(payload) if payload else []
                self.systems = [
                    e
                    for e in entries
                    if isinstance(e, dict) and SYSTEM_NAME.match(str(e.get("name", "")))
                ]
                self.folder_art = {e["name"]: _folder_art(e.get("folders")) for e in self.systems}
                self.catalog_hash = hashlib.sha256(payload).hexdigest()[:12] if payload else None
            elif part.startswith("system/"):
                name = part.removeprefix("system/")
                rows = _load_json(payload) if payload else []
                self._system_games[name] = [g for r in rows if (g := _game(name, r))]
            else:
                return
        except (ValueError, TypeError, zlib.error) as err:
            _LOGGER.warning("%s: bad catalog message on %s: %s", self.name, msg.topic, err)
            return
        listed = {e["name"] for e in self.systems}
        self.games = {
            g.id: g
            for name, games in self._system_games.items()
            if name in listed
            for g in games
        }
        self._update()

    def system_games(self, system: str) -> list[Game]:
        """The games of a system the index lists, by name."""
        if not any(e["name"] == system for e in self.systems):
            return []
        return self._system_games.get(system, [])

    def _publish(self, leaf: str, payload: str, retain: bool = False) -> None:
        self.hass.async_create_task(
            mqtt.async_publish(self.hass, f"{self.prefix}/{leaf}", payload, 1, retain)
        )

    async def async_request(self, op: str, timeout: float = 10, **fields: Any) -> dict[str, Any]:
        """Send a request on req and wait for its answer on resp/<id>.
        Raises BoxError when the box refuses or does not answer in time."""
        rid = secrets.token_hex(8)
        future: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        self._requests[rid] = future
        try:
            await mqtt.async_publish(
                self.hass, f"{self.prefix}/req", json.dumps({"id": rid, "op": op, **fields}), 1
            )
            async with asyncio.timeout(timeout):
                answer = await future
        except TimeoutError:
            raise BoxError("timeout") from None
        finally:
            self._requests.pop(rid, None)
        if answer.get("ok") is not True:
            raise BoxError(str(answer.get("error") or "failed"))
        return answer

    @callback
    def _on_response(self, msg: ReceiveMessage) -> None:
        future = self._requests.get(msg.topic.rsplit("/", 1)[1])
        if future is None or future.done():
            return  # not ours, or too late
        try:
            answer = json.loads(msg.payload)
        except ValueError:
            answer = None
        future.set_result(answer if isinstance(answer, dict) else {"error": "bad_answer"})

    # --- the live screen --------------------------------------------------

    @callback
    def watch(self) -> Callable[[], None]:
        """One more viewer of the live screen. The first one starts the
        daemon's frames, renewed while anyone watches; the callable returned
        ends this one, and the last one stops them."""
        self._viewers += 1
        if self._viewers == 1:
            self._send_watch()
            self._watch_renew = async_track_time_interval(
                self.hass, self._send_watch, WATCH_RENEW
            )
        ended = False

        @callback
        def end() -> None:
            nonlocal ended
            if ended:
                return
            ended = True
            self._viewers -= 1
            if self._viewers == 0 and self._watch_renew is not None:
                self._stop_renewing()
                self._publish("watch", "off")
                self.live = None

        return end

    @callback
    def _send_watch(self, _now: datetime | None = None) -> None:
        self._publish("watch", "live")

    @callback
    def _stop_renewing(self) -> None:
        if self._watch_renew is not None:
            self._watch_renew()
            self._watch_renew = None

    async def async_next_live(self, last: bytes | None, timeout: float) -> bytes | None:
        """The latest live frame as soon as it is not last; after timeout,
        whatever there is (last again, or None)."""
        if self.live is not None and self.live is not last:
            return self.live
        changed = self._live_changed
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                await changed.wait()
        return self.live

    async def async_stop(self) -> None:
        await mqtt.async_publish(self.hass, f"{self.prefix}/cmd", "stop", 1, False)

    # --- power -------------------------------------------------------------

    def wake_target(self) -> tuple[str, str] | None:
        """Where the magic packet goes, (MAC, broadcast address): the
        options' overrides, else what the box last reported; the limited
        broadcast when no subnet is known. None without a MAC."""
        options = self.entry.options
        if not (mac := options.get(CONF_WAKE_MAC) or self.network.get("mac")):
            return None
        broadcast = (
            options.get(CONF_WAKE_BROADCAST) or self.network.get("broadcast") or LIMITED_BROADCAST
        )
        return mac, broadcast

    # --- playtime -------------------------------------------------------

    def _count_session(self, text: str) -> None:
        try:
            session = json.loads(text)
            start = dt_util.parse_datetime(session["started_at"])
            end = dt_util.parse_datetime(session["ended_at"])
        except (ValueError, KeyError, TypeError):
            return
        if start is None or end is None or end < start:
            return
        game_id = session.get("game_id")
        ended = Session(
            start,
            end,
            str(session.get("system") or ""),
            game_id if isinstance(game_id, str) and GAME_ID.match(game_id) else None,
            str(session.get("game") or ""),
            frozen=frozen_spans(session.get("frozen")),
        )
        self.session_log.add(ended)
        if self._counted_start and start <= self._counted_start:
            ended = replace(ended, start=end)  # counted by an earlier version: nothing to add
        self._count(ended)

    def _session_running(self) -> bool:
        """Whether the running session is counted as it goes."""
        return self.online and not self._cut and self.state == "playing" and bool(self.started_at)

    def running_session(self, now: datetime | None = None) -> Session | None:
        """The running session as played so far, while it is counted."""
        if not self._session_running():
            return None
        start: datetime = self.started_at  # type: ignore[assignment]
        return Session(
            start,
            max(start, now or dt_util.now()),
            self.system or "",
            self.game_id,
            self.game or "",
            frozen=self.frozen_session,
        )

    def played_sessions(self, now: datetime | None = None) -> list[Session]:
        """The sessions kept, oldest first, the running one, as played so
        far, in place of those it overlaps."""
        sessions = self.session_log.sessions
        if running := self.running_session(now):
            return [s for s in sessions if not s.overlaps(running)] + [running]
        return list(sessions)

    def _count(self, session: Session) -> None:
        """Count a session's play: today's part of it that lies after
        counted_until."""
        self._roll_day()
        since = max(
            session.start, self.counted_until or session.start, dt_util.start_of_local_day()
        )
        self.played += session.play(since).total_seconds()
        if self.counted_until is None or session.end > self.counted_until:
            self.counted_until = session.end
        self._save()

    def _roll_day(self) -> None:
        if (today := dt_util.now().date()) != self.day:
            self.day, self.played, self.yell_count = today, 0.0, 0
            self._save()

    def yells_today(self) -> int:
        return self.yell_count if self.day == dt_util.now().date() else 0

    def reset_yells(self) -> None:
        """Today's yells from zero; the last one stays, so one delivered again
        is not counted."""
        self._roll_day()
        self.yell_count = 0
        self._save()
        self._update()

    def yell_next(self) -> int | str | None:
        """What the next yell brings: "warning" or minutes of freeze; None
        while the yell guard only watches."""
        if self.yell_mode != "on":
            return None
        return yell_step(self.yells_today() + 1) or "warning"

    def set_yell_mode(self, mode: str) -> None:
        """A new mode starts the ladder over."""
        if mode != self.yell_mode:
            self.yell_mode = mode
            self.reset_yells()

    def playtime(self) -> float:
        """Seconds played today, the running session included."""
        now = dt_util.now()
        total = self.played if self.day == now.date() else 0.0
        # The daemon sends last_session just before "idle": from then on the
        # running session is counted in self.played, up to counted_until.
        if running := self.running_session(now):
            since = max(
                running.start,
                self.counted_until or running.start,
                dt_util.start_of_local_day(now),
            )
            total += running.play(since).total_seconds()
        return total

    # --- the freeze -----------------------------------------------------

    def is_frozen(self, now: datetime | None = None) -> bool:
        """Whether a freeze runs: the box's end of it is still to come."""
        return self.frozen_until is not None and (now or dt_util.now()) < self.frozen_until

    async def async_freeze(self, minutes: int) -> dict[str, Any]:
        """Have the box freeze the running game; its answer says in "game"
        whether there was one. Raises BoxError."""
        return await self.async_request("freeze", seconds=minutes * 60)

    async def async_thaw(self) -> None:
        await self.async_request("thaw")

    # --- limits ---------------------------------------------------------

    def set_option(self, name: str, value: int | time | bool) -> None:
        setattr(self, name, value)
        self._save()
        self._update()

    # --- the microphone ---------------------------------------------------

    def mic_pads(self) -> list[str]:
        """The pads picked in the options."""
        return sorted(self.entry.options.get(CONF_MIC_PADS, []))

    def mic_listening(self) -> list[dict[str, Any]]:
        """The picked pads as the box reports them; one it does not list is absent."""
        reported = {pad["id"]: pad for pad in (self.mic_state or {}).get("pads", [])}
        return [
            reported.get(pad_id)
            or {"id": pad_id, "name": "", "battery": None, "state": "absent"}
            for pad_id in self.mic_pads()
        ]

    def mic_summary(self) -> str:
        """listening when every picked pad listens, else the state of the
        first that does not; off while nothing is asked of the box or it is away."""
        if not self._mic_payload() or not self.online:
            return "off"
        for pad in self.mic_listening():
            if pad["state"] != "listening":
                return pad["state"]
        return "listening"

    def mic_battery(self) -> int | None:
        """The lowest battery of the picked pads that report one."""
        levels = [b for pad in self.mic_listening() if (b := pad["battery"]) is not None]
        return min(levels, default=None)

    def mic_refusal(self) -> str | None:
        """Why the microphone cannot be turned on: no_daemon or no_pads."""
        if self.mic_state is None:
            return "no_daemon"
        return None if self.mic_pads() else "no_pads"

    def _mic_payload(self) -> str:
        """What the box is told on mic: empty is off."""
        if not self.mic_on or not (pads := self.mic_pads()):
            return ""
        return json.dumps(
            {"pads": pads, "threshold": self.yell_threshold, "need": YELL_NEED, "window": YELL_WINDOW},
            separators=(",", ":"),
        )

    def start_break(self) -> None:
        """A break from now, play_break minutes long; with no length, one
        with no end, until a new block. The play before its end counts for
        no block: the running game takes a few seconds to close, a pause
        that short of the break would join it to the next."""
        if self.play_break:
            self.break_until = dt_util.now() + timedelta(minutes=self.play_break)
            self.block_from = self.break_until
        else:
            self.break_open = True
        self._save()
        self._update()

    def new_block(self) -> None:
        """A new block of play from now: the play before it counts for no
        block, and the break, earned or started by hand, is over."""
        self.block_from, self._warned = dt_util.now(), None
        self.break_until, self.break_open = None, False
        self._save()
        self._update()

    def reset_playtime(self) -> None:
        """Today's playtime from zero: the play before now counts for no
        daily limit."""
        self._roll_day()
        self.played, self.counted_until, self._warned = 0.0, dt_util.now(), None
        self._save()
        self._update()

    def _window_left(self, now: datetime) -> float | None:
        """Seconds until the allowed window closes, 0 outside it, None if unset."""
        start, end = self.allowed_from, self.allowed_until
        if start == end:
            return None
        t = now.time()
        closes = datetime.combine(now.date(), end, now.tzinfo)
        if start < end:
            inside = start <= t < end
        else:  # overnight, e.g. 20:00-01:00
            inside = t >= start or t < end
            if t >= start:
                closes += timedelta(days=1)
        return (closes - now).total_seconds() if inside else 0.0

    def _window_opens(self, at: datetime) -> datetime:
        """at when games are allowed then, else when the window next opens."""
        if self._window_left(at) != 0:
            return at
        opens = datetime.combine(at.date(), self.allowed_from, at.tzinfo)
        return opens if opens > at else opens + timedelta(days=1)

    def _block(self, now: datetime) -> Block | None:
        """The play in a row and its break; None while that rule is off."""
        if not (self.play_block and self.play_break):
            return None
        sessions = self.played_sessions(now)
        if since := self.block_from:
            sessions = [replace(s, start=max(s.start, since)) for s in sessions if s.end > since]
        return play_block(
            sessions,
            timedelta(minutes=self.play_block),
            timedelta(minutes=self.play_break),
            now,
        )

    def _in_hand_break(self, now: datetime) -> bool:
        """Whether a break started by hand lasts."""
        return self.break_open or (self.break_until is not None and now < self.break_until)

    def _limits_left(self, now: datetime, block: Block | None) -> dict[str, float]:
        """Seconds of play left by reason, for the limits that are set: the
        daily limit, the window, the play block (nothing in its break, nor
        in one started by hand)."""
        left: dict[str, float] = {}
        if self.daily_limit:
            left["limit"] = self.daily_limit * 60 - self.playtime()
        if (window_left := self._window_left(now)) is not None:
            left["window"] = window_left
        if self._in_hand_break(now):
            left["break"] = 0.0
        elif block is not None:
            left["break"] = 0.0 if block.break_until else self.play_block * 60 - block.played
        return left

    def minutes_left(self) -> int | None:
        """Minutes of play left now; None when no limit applies."""
        now = dt_util.now()
        left = self._limits_left(now, self._block(now))
        return max(0, math.ceil(min(left.values()) / 60)) if left else None

    def _allowed_again(self, now: datetime, block: Block | None) -> datetime | None:
        """When no lock applies any more: after the freeze and the break (the
        latest of the freeze's end, the earned break's and that of the one
        started by hand), then after midnight if today's limit is used up, then
        at the window's next opening. None under the manual lock and in a break
        with no end, which only a hand lifts."""
        if self.manual_lock or self.break_open:
            return None
        at = now
        earned = block.break_until if block else None
        for end in (earned, self.break_until, self.frozen_until):
            if end and end > at:
                at = dt_util.as_local(end)
        if self.daily_limit and at.date() == now.date():
            if self.playtime() >= self.daily_limit * 60:
                at = dt_util.start_of_local_day(now.date() + timedelta(days=1))
        return self._window_opens(at)

    def allowed_at(self) -> datetime | None:
        """locked_until as a clock shows it: local, up to the next minute."""
        if self.locked_until is None:
            return None
        at = dt_util.as_local(self.locked_until)
        minute = at.replace(second=0, microsecond=0)
        return minute if minute == at else minute + timedelta(minutes=1)

    @callback
    def _arm_unlock(self) -> None:
        self._drop_unlock()
        if self.locked_until is not None:
            self._unlock = async_track_point_in_time(self.hass, self._tick, self.locked_until)

    @callback
    def _drop_unlock(self) -> None:
        if self._unlock is not None:
            self._unlock()
            self._unlock = None

    @callback
    def _evaluate(self) -> None:
        now = dt_util.now()
        block = self._block(now)
        left = self._limits_left(now, block)
        if self.manual_lock:
            reason = "manual"
        elif left.get("window") == 0:
            reason = "window"
        elif "limit" in left and left["limit"] <= 0:
            reason = "limit"
        elif left.get("break") == 0:
            reason = "break"
        elif self.is_frozen(now):
            reason = "yell"
        else:
            reason = None
        # A freeze is the box's own lock: it refuses launches itself and thaws
        # by its timer, so it is not told the lock, and the game it froze is
        # not stopped. The other reasons do both.
        locked = reason not in (None, "yell")
        if locked and self.lock_reason in (None, "yell"):
            self._locked_since = now
        self.lock_reason = reason

        until = self._allowed_again(now, block) if reason else None
        if until != self.locked_until:
            self.locked_until = until
            self._arm_unlock()
        if locked != self._lock_sent:
            self._lock_sent = locked
            self._publish("lock", "ON" if locked else "OFF", retain=True)
        if (mic := self._mic_payload()) != self._mic_sent:
            self._mic_sent = mic
            self._publish("mic", mic, retain=True)

        if self.state != "playing":
            return
        if locked:
            if self._stop_sent is None or now - self._stop_sent >= RESEND_STOP:
                self._stop_sent = now
                self._publish("cmd", "stop")
                self._say(self._stop_sentence(now))
            return
        if not left or not self.warn_before:
            return
        reason = min(left, key=left.__getitem__)
        if left[reason] <= self.warn_before * 60 and self._warned != self.started_at:
            self._warned = self.started_at
            self._save()  # a restart does not warn again
            minutes = math.ceil(left[reason] / 60)
            self.hass.bus.async_fire(
                EVENT_WARNING,
                {
                    "entry_id": self.entry_id,
                    "name": self.name,
                    "reason": reason,
                    "minutes_left": minutes,
                },
            )
            self._say(speech.warning(minutes, reason, self.play_break))

    def _stop_sentence(self, now: datetime) -> str:
        """What a stop says: to a game the lock came upon, that time is up;
        to one launched under the lock, that there are no games now."""
        until = self.allowed_at()
        if self.started_at and self._locked_since and self.started_at >= self._locked_since:
            return speech.no_games(until, now)
        pause = 0 if self.break_open else self.play_break
        return speech.time_up(self.lock_reason or "", pause, until, now)

    def _say(self, text: str) -> None:
        """Say text on the box, with the voice of the options: without one,
        nothing is said."""
        if self.entry.options.get(CONF_VOICE):
            self.entry.async_create_background_task(
                self.hass, speech.async_say(self.hass, self, text), "batocera say"
            )

    @callback
    def _tick(self, _now: datetime) -> None:
        self._roll_day()
        self._update()

    # --- persistence ----------------------------------------------------

    def _save(self) -> None:
        self._store.async_delay_save(self._data, 1)

    def _data(self) -> dict:
        return {
            "daily_limit": self.daily_limit,
            "allowed_from": self.allowed_from.isoformat(),
            "allowed_until": self.allowed_until.isoformat(),
            "manual_lock": self.manual_lock,
            "mic_on": self.mic_on,
            "yell_threshold": self.yell_threshold,
            "yell_count": self.yell_count,
            "yell_mode": self.yell_mode,
            "yell_last": self.yell_last.isoformat() if self.yell_last else None,
            "yell_pad": self.yell_pad,
            "play_block": self.play_block,
            "play_break": self.play_break,
            "warn_before": self.warn_before,
            "warned": self._warned.isoformat() if self._warned else None,
            "block_from": self.block_from.isoformat() if self.block_from else None,
            "break_until": self.break_until.isoformat() if self.break_until else None,
            "break_open": self.break_open,
            "day": self.day.isoformat(),
            "played": self.played,
            "counted_until": self.counted_until.isoformat() if self.counted_until else None,
            "network": self.network,
            "frozen_session": [
                [start.isoformat(), end.isoformat()] for start, end in self.frozen_session
            ],
        }
