"""The box's catalog as a media browser tree.

Content ids:
    ""                    the root: favourites, recently played, then the
                          systems by the name shown, case aside
    "fav", "fav:<s>"      favourite games, of all systems or of one
    "recent", "recent:<s>"  games played last, newest first
    "system:<s>"          a system: its sub-folders, then its games at the top
    "dir:<s>:<folder>"    a sub-folder of a system ("Fighter", "Extra/Demos";
                          everything after the second colon, colons included);
                          its thumbnail is its picture, when the box has one
    "game:<s>:<id>"       one game: playable, never expanded
    "all", "all:<s>", "all:<s>:<folder>"  every game of every system by name, a
                          system's games, or a folder's, sub-folders included,
                          as one list: the page's filters show it, the tree
                          never links to it
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from typing import Any
import unicodedata

from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaType,
    SearchMedia,
)

from .box import Box, BoxError, Game

_LOGGER = logging.getLogger(__name__)

RECENT = 50  # games in "recently played"
SEARCH_MAX = 200  # games a search answers with
DIRECTORY = "directory"  # media_content_type of the folders
# The descriptions are searched on the box, for a query of DESC_MIN
# characters or more (a shorter one is in nearly every description) and at
# most DESC_MAX (a request must stay small); the name matches wait for it
# at most DESC_TIMEOUT seconds.
DESC_MIN = 3
DESC_MAX = 100
DESC_TIMEOUT = 3


@dataclass(kw_only=True, frozen=True)
class GameSearch(SearchMedia):
    """A search's answer: the games by name (result), as any media search,
    then apart the games found by their description alone."""

    in_description: list[BrowseMedia] = field(default_factory=list)

    def as_dict(self, *, parent: bool = True) -> dict[str, Any]:
        return super().as_dict(parent=parent) | {
            "in_description": [item.as_dict(parent=parent) for item in self.in_description]
        }


def game_content_id(game: Game) -> str:
    return f"game:{game.system}:{game.id}"


def parse_game(box: Box, content_id: str) -> Game | None:
    """The catalog's game a content id names, or None."""
    kind, _, rest = content_id.partition(":")
    system, _, gid = rest.partition(":")
    game = box.games.get(gid) if kind == "game" else None
    return game if game and game.system == system else None


def parse_folder(box: Box, content_id: str) -> tuple[str, str, str] | None:
    """(system, folder, id of its picture) of the folder with a picture a
    content id names, or None."""
    kind, _, rest = content_id.partition(":")
    system, _, folder = rest.partition(":")
    picture = box.folder_art.get(system, {}).get(folder) if kind == "dir" else None
    return (system, folder, picture) if picture else None


def fold(text: str) -> str:
    """Text as a search compares it: no accents, no case."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _folder(
    content_id: str,
    title: str,
    children: list[BrowseMedia] | None = None,
    thumbnail: str | None = None,
) -> BrowseMedia:
    return BrowseMedia(
        media_class=MediaClass.DIRECTORY,
        media_content_id=content_id,
        media_content_type=DIRECTORY,
        title=title,
        can_play=False,
        can_expand=True,
        children=children,
        children_media_class=MediaClass.GAME if children is not None else None,
        thumbnail=thumbnail,
    )


def _item(game: Game, image_url: Callable[[str], str]) -> BrowseMedia:
    cid = game_content_id(game)
    return BrowseMedia(
        media_class=MediaClass.GAME,
        media_content_id=cid,
        media_content_type=MediaType.GAME,
        title=game.name,
        can_play=True,
        can_expand=False,
        thumbnail=image_url(cid) if game.has_cover else None,
    )


def _under(game: Game, folder: str) -> bool:
    """Whether a game sits in a folder or below it; "" is the whole system."""
    return not folder or game.folder == folder or game.folder.startswith(f"{folder}/")


def _in_folder(
    system: str,
    title: str,
    folder: str,
    games: list[Game],
    image_url: Callable[[str], str],
    art: dict[str, str],
) -> BrowseMedia:
    """A system's folder ("" for the top): the sub-folders right under it,
    each with its picture if it is in art, then its own games."""
    prefix = f"{folder}/" if folder else ""

    def tile(sub: str) -> BrowseMedia:
        cid = f"dir:{system}:{prefix}{sub}"
        return _folder(cid, sub, thumbnail=image_url(cid) if f"{prefix}{sub}" in art else None)

    subs = {
        g.folder[len(prefix):].split("/", 1)[0]
        for g in games
        if g.folder.startswith(prefix) and g.folder != folder
    }
    content_id = f"dir:{system}:{folder}" if folder else f"system:{system}"
    return _folder(
        content_id,
        title,
        [
            *(tile(sub) for sub in sorted(subs, key=str.casefold)),
            *(_item(g, image_url) for g in games if g.folder == folder),
        ],
    )


def search(
    box: Box, query: str, image_url: Callable[[str], str], system: str | None = None
) -> list[BrowseMedia]:
    """Games whose name holds the query, accents and case aside, of one
    system or all, by name: at most SEARCH_MAX."""
    wanted = fold(query.strip())
    if not wanted:
        return []
    found = sorted(
        (
            (key, g)
            for g in box.games.values()
            if (system is None or g.system == system) and wanted in (key := fold(g.name))
        ),
        key=lambda pair: (pair[0], pair[1].id),
    )
    return [_item(g, image_url) for _, g in found[:SEARCH_MAX]]


async def async_search_descriptions(
    box: Box, query: str, image_url: Callable[[str], str], system: str | None = None
) -> list[BrowseMedia]:
    """Games whose description holds the query and whose name does not (those
    are search's), of one system or all, by name: at most SEARCH_MAX. The box
    searches them, the descriptions staying there; none when it cannot now
    (offline, busy, slow, or a daemon too old for the request)."""
    wanted = fold(query.strip())
    size = len(" ".join(wanted.split()))  # as the box counts it
    if not box.online or not DESC_MIN <= size <= DESC_MAX:
        return []
    scope = {"system": system} if system else {}
    try:
        answer = await box.async_request(
            "search", timeout=DESC_TIMEOUT, query=query.strip(), **scope
        )
    except BoxError as err:  # bad_request: a daemon without it
        _LOGGER.debug("%s: descriptions not searched: %s", box.name, err)
        return []
    ids = answer.get("games")
    found = {}
    for gid in ids if isinstance(ids, list) else []:
        game = box.games.get(gid) if isinstance(gid, str) else None
        if game and system in (None, game.system) and wanted not in (key := fold(game.name)):
            found[gid] = (key, game)
    ordered = sorted(found.values(), key=lambda pair: (pair[0], pair[1].id))
    return [_item(g, image_url) for _, g in ordered[:SEARCH_MAX]]


def browse(box: Box, content_id: str | None, image_url: Callable[[str], str]) -> BrowseMedia:
    """The folder content_id names; image_url(content id) gives a game's
    cover, a system's logo or a folder's picture, through Home Assistant's
    authenticated image proxy."""
    content_id = content_id or ""

    names = {s["name"]: str(s.get("fullname") or s["name"]) for s in box.systems}
    if content_id == "":
        root = _folder("", box.name, [])
        root.children = [
            _folder("fav", "Favourites"),
            _folder("recent", "Recently played"),
            *(
                _folder(
                    f"system:{name}",
                    title,
                    thumbnail=image_url(f"system:{name}") if name in box.logos else None,
                )
                for name, title in sorted(names.items(), key=lambda s: (s[1].casefold(), s[0]))
            ),
        ]
        root.children_media_class = MediaClass.DIRECTORY
        return root

    kind, _, rest = content_id.partition(":")
    system, _, folder = rest.partition(":") if kind in ("dir", "all") else (rest, "", "")
    if system and system not in names:
        raise BrowseError(f"No system {system} on {box.name}")
    games = box.system_games(system) if system else list(box.games.values())
    art = box.folder_art.get(system, {})
    if kind == "system" and system:
        return _in_folder(system, names[system], "", games, image_url, art)
    if kind == "dir" and system and folder:
        if not any(_under(g, folder) for g in games):
            raise BrowseError(f"No folder {folder} in {system} on {box.name}")
        return _in_folder(system, folder.rsplit("/", 1)[-1], folder, games, image_url, art)
    if kind == "fav":
        title = "Favourites" + (f" · {names[system]}" if system else "")
        shown = sorted((g for g in games if g.favourite), key=lambda g: g.name.casefold())
    elif kind == "recent":
        title = "Recently played" + (f" · {names[system]}" if system else "")
        shown = sorted((g for g in games if g.lastplayed), key=lambda g: g.lastplayed, reverse=True)
        shown = shown[:RECENT]
    elif content_id == "all":
        title = box.name
        shown = sorted(games, key=lambda g: g.name.casefold())
    elif kind == "all" and system:
        shown = [g for g in games if _under(g, folder)]
        if folder and not shown:
            raise BrowseError(f"No folder {folder} in {system} on {box.name}")
        title = folder.rsplit("/", 1)[-1] if folder else names[system]
    else:
        raise BrowseError(f"Nothing to browse at {content_id!r}")
    return _folder(content_id, title, [_item(g, image_url) for g in shown])


def search_scope(content_id: str | None) -> str | None:
    """The system a search from content_id covers, or None for all."""
    kind, _, rest = (content_id or "").partition(":")
    if kind in ("system", "dir", "fav", "recent"):
        return rest.partition(":")[0] or None
    return None
