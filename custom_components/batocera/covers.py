"""Covers of the catalog's games and pictures of its folders, as the box
sends them on request.

They are small JPEGs (256 px), kept in memory for the most recent ones
and on disk, in Home Assistant's cache folder, for a week. The box is
asked for at most a few at a time, and each one only once while it is
being fetched.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
import logging
from pathlib import Path
import shutil
import time

from homeassistant.core import HomeAssistant

from .box import Box, BoxError, Game

_LOGGER = logging.getLogger(__name__)

MEMORY = 300          # covers kept in memory
TTL = 7 * 24 * 3600   # seconds a cover stays on disk
CONCURRENT = 4        # covers asked of the box at once
TIMEOUT = 10          # seconds the box gets to send one


class CoverCache:
    def __init__(self, hass: HomeAssistant, box: Box, directory: Path) -> None:
        self.hass = hass
        self.box = box
        self.directory = directory
        self._memory: OrderedDict[str, bytes] = OrderedDict()
        self._fetching: dict[str, asyncio.Task[bytes | None]] = {}
        self._slots = asyncio.Semaphore(CONCURRENT)

    async def async_get(self, game: Game) -> bytes | None:
        """The game's cover as JPEG, or None if there is none or the box
        cannot send it now."""
        if not game.has_cover:
            return None
        return await self._get(game.id, game.name, system=game.system, game=game.id)

    async def async_get_folder(self, system: str, folder: str, picture: str) -> bytes | None:
        """The picture of a system's folder as JPEG, or None if the box
        cannot send it now. It is kept by picture, its id in the catalog: a
        new picture has another, and is asked of the box."""
        return await self._get(f"dir-{picture}", f"{system}/{folder}", system=system, folder=folder)

    async def _get(self, key: str, name: str, **named: str) -> bytes | None:
        """The JPEG kept as key, or what the box answers a cover request
        that names it so; name is for the log."""
        if (jpeg := self._memory.get(key)) is not None:
            self._memory.move_to_end(key)
            return jpeg
        task = self._fetching.get(key)
        if task is None:
            task = self.hass.async_create_task(self._load(key, name, named), eager_start=False)
            self._fetching[key] = task
            task.add_done_callback(lambda _: self._fetching.pop(key, None))
        return await asyncio.shield(task)

    def _remember(self, key: str, jpeg: bytes) -> None:
        self._memory[key] = jpeg
        self._memory.move_to_end(key)
        while len(self._memory) > MEMORY:
            self._memory.popitem(last=False)

    async def _load(self, key: str, name: str, named: dict[str, str]) -> bytes | None:
        jpeg = await self.hass.async_add_executor_job(self._read, key)
        if jpeg is None:
            jpeg = await self._fetch(name, named)
            if jpeg is None:
                return None
            await self.hass.async_add_executor_job(self._write, key, jpeg)
        self._remember(key, jpeg)
        return jpeg

    async def _fetch(self, name: str, named: dict[str, str]) -> bytes | None:
        if not self.box.online:
            return None
        async with self._slots:
            try:
                answer = await self.box.async_request("cover", timeout=TIMEOUT, **named)
            except BoxError as err:
                _LOGGER.debug("%s: no cover for %s: %s", self.box.name, name, err)
                return None
        try:
            jpeg = base64.b64decode(str(answer.get("jpeg", "")), validate=True)
        except (binascii.Error, ValueError):
            jpeg = b""
        if not jpeg.startswith(b"\xff\xd8"):
            _LOGGER.debug("%s: the cover of %s is not a JPEG", self.box.name, name)
            return None
        return jpeg

    # --- disk, in the executor -------------------------------------------

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.jpg"

    def _read(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            if time.time() - path.stat().st_mtime > TTL:
                return None
            return path.read_bytes()
        except OSError:
            return None

    def _write(self, key: str, jpeg: bytes) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = self._path(key).with_suffix(".tmp")
            tmp.write_bytes(jpeg)
            tmp.replace(self._path(key))
        except OSError as err:
            _LOGGER.warning("%s: cannot keep a cover in %s: %s", self.box.name, self.directory, err)

    def prune(self) -> None:
        """Delete the covers older than TTL. Blocking."""
        now = time.time()
        for path in self.directory.glob("*.jpg"):
            try:
                if now - path.stat().st_mtime > TTL:
                    path.unlink()
            except OSError:
                pass

    @staticmethod
    def remove(directory: Path) -> None:
        """Delete all covers of a box. Blocking."""
        shutil.rmtree(directory, ignore_errors=True)
