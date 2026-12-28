"""Media player for a Batocera box: what is playing, a stop button, and
the box's games to browse."""

from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    SearchMediaQuery,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import BatoceraConfigEntry
from .box import Box, BoxError, logo_type, logos_id
from .browse import (
    GameSearch,
    async_search_descriptions,
    browse,
    parse_folder,
    parse_game,
    search,
    search_scope,
)
from .const import DOMAIN
from .entity import LiveEntity

# Seconds a launch may take before the box answers: it quits the running
# game first (up to 15 s) and waits for EmulationStation (up to 10 s).
LAUNCH_TIMEOUT = 40
# The daemon's refusals that have a message of their own.
LAUNCH_ERRORS = ("busy", "es_unreachable", "locked", "shutting_down", "timeout", "unknown_game")
PAUSE_ERRORS = ("frozen", "not_playing", "not_pausable", "timeout")

STATES = {
    "playing": MediaPlayerState.PLAYING,
    "idle": MediaPlayerState.IDLE,
    "off": MediaPlayerState.OFF,
}


def _until(box: Box) -> str:
    """When the lock lifts, for a message: the time, and the day when it is
    not today; nothing when no time says so."""
    if (at := box.allowed_at()) is None:
        return ""
    return at.strftime("%H:%M" if at.date() == dt_util.now().date() else "%Y-%m-%d %H:%M")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BatoceraConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([BatoceraMediaPlayer(entry.runtime_data, "media_player", None)])


class BatoceraMediaPlayer(LiveEntity, MediaPlayerEntity):
    _attr_media_content_type = MediaType.GAME
    _attr_icon = "mdi:nintendo-game-boy"
    # Hashes for the panel, not history: at start one state per logo.
    _unrecorded_attributes = frozenset({"logos"})

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = (
            MediaPlayerEntityFeature.STOP
            | MediaPlayerEntityFeature.BROWSE_MEDIA
            | MediaPlayerEntityFeature.PLAY_MEDIA
            | MediaPlayerEntityFeature.SEARCH_MEDIA
        )
        # Pause unless the running emulator is known to have no pause
        # hotkey: when the box cannot tell, trying is the only way to know.
        if self.box.state == "playing" and self.box.pausable is not False:
            features |= MediaPlayerEntityFeature.PAUSE | MediaPlayerEntityFeature.PLAY
        return features

    @property
    def state(self) -> MediaPlayerState | None:
        if self.box.state == "playing" and self.box.paused:
            return MediaPlayerState.PAUSED
        return STATES.get(self.box.state or "")

    @property
    def media_title(self) -> str | None:
        return self.box.game

    @property
    def media_content_id(self) -> str | None:
        """The running game, as the media browser names it."""
        if self.box.state == "playing" and self.box.game_id and self.box.system:
            return f"game:{self.box.system}:{self.box.game_id}"
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        playing = self.box.state == "playing"
        return {
            # Changes when the catalog does: the panel then reads it again.
            "catalog": self.box.catalog_hash,
            # How many games the box has: the panel's home says it before
            # every game's facts are asked, which waits for a filter.
            "games": len(self.box.games),
            # Changes when a system's logo does: the panel shows the new one.
            "logos": logos_id(self.box.logo_ids),
            # True or False when the box knows whether the game can pause.
            "pausable": self.box.pausable if playing else None,
            # Only while playing: it would change every minute otherwise.
            "minutes_left": self.box.minutes_left() if playing else None,
        }

    @property
    def source(self) -> str | None:
        return self.box.system

    @property
    def app_name(self) -> str | None:
        return self.box.emulator

    @property
    def media_image_hash(self) -> str | None:
        return self.box.cover_hash

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        if self.box.cover:
            return self.box.cover, "image/jpeg"
        return None, None

    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        return browse(self.box, media_content_id, self._image_url)

    async def async_search_media(self, query: SearchMediaQuery) -> GameSearch:
        """Games by name, of the system the search starts from, or of all;
        apart, those found by their description alone."""
        system = search_scope(query.media_content_id)
        text = query.search_query
        return GameSearch(
            result=search(self.box, text, self._image_url, system),
            in_description=await async_search_descriptions(
                self.box, text, self._image_url, system
            ),
        )

    def _image_url(self, content_id: str) -> str:
        # A logo's URL changes with the logo, and a folder's with its
        # picture, so no cache keeps the old one.
        if content_id.startswith("system:"):
            image_id = self.box.logo_ids.get(content_id.removeprefix("system:"))
        else:
            folder = parse_folder(self.box, content_id)
            image_id = folder[2] if folder else None
        return self.get_browse_image_url(MediaType.GAME, content_id, image_id)

    async def async_get_browse_image(
        self, media_content_type: str, media_content_id: str, media_image_id: str | None = None
    ) -> tuple[bytes | None, str | None]:
        if media_content_id.startswith("system:"):
            logo = self.box.logos.get(media_content_id.removeprefix("system:"))
            return (logo, logo_type(logo)) if logo else (None, None)
        if folder := parse_folder(self.box, media_content_id):
            jpeg = await self.box.covers.async_get_folder(*folder)
            return (jpeg, "image/jpeg") if jpeg else (None, None)
        game = parse_game(self.box, media_content_id)
        jpeg = await self.box.covers.async_get(game) if game else None
        return (jpeg, "image/jpeg") if jpeg else (None, None)

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Launch a game of the catalog, quitting the running one."""
        await self.box.async_check_control(self._context)
        name = {"name": self.box.name}
        game = parse_game(self.box, media_id)
        if game is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_game",
                translation_placeholders={**name, "media_id": media_id},
            )
        if self.box.lock_reason:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=f"locked_{self.box.lock_reason}",
                translation_placeholders={**name, "until": _until(self.box)},
            )
        if not self.box.online or self.box.state == "off":
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="offline", translation_placeholders=name
            )
        try:
            await self.box.async_request(
                "launch", timeout=LAUNCH_TIMEOUT, system=game.system, game=game.id
            )
        except BoxError as err:
            reason = err.reason if err.reason in LAUNCH_ERRORS else "failed"
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=f"launch_{reason}",
                translation_placeholders={**name, "game": game.name, "reason": err.reason},
            ) from err

    async def async_media_pause(self) -> None:
        await self._async_pause(True)

    async def async_media_play(self) -> None:
        await self._async_pause(False)

    async def _async_pause(self, paused: bool) -> None:
        """The emulator's pause hotkey toggles: the box sends it only when
        it believes the game is not already where it is asked to be."""
        await self.box.async_check_control(self._context)
        try:
            await self.box.async_request("pause", paused=paused)
        except BoxError as err:
            reason = err.reason if err.reason in PAUSE_ERRORS else "failed"
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=f"pause_{reason}",
                translation_placeholders={"name": self.box.name, "reason": err.reason},
            ) from err

    async def async_media_stop(self) -> None:
        await self.box.async_check_control(self._context)
        await self.box.async_stop()
