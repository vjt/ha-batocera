"""The yell guard of a Batocera box: whether yells are only counted, or climb
the ladder to a frozen game."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BatoceraConfigEntry
from .box import YELL_MODES
from .entity import BatoceraEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BatoceraConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([YellGuard(entry.runtime_data, "yell_mode", "Yell guard")])


class YellGuard(BatoceraEntity, SelectEntity):
    """watch: yells are counted. on: they warn, then freeze the game."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:snowflake-alert"
    _attr_options = list(YELL_MODES)
    _attr_translation_key = "yell_mode"  # the states' names

    @property
    def current_option(self) -> str:
        return self.box.yell_mode

    async def async_select_option(self, option: str) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_yell_mode(option)
