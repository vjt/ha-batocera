"""The minutes of a Batocera box's limits: the daily limit, the play block
and its break, and how long before a stop the warning comes; and the level
of a yell."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BatoceraConfigEntry
from .box import Box
from .entity import BatoceraEntity

# Key (the Box attribute, and the store's), name, most, step.
MINUTES = (
    ("daily_limit", "Daily limit", 1440, 5),
    ("play_block", "Play block", 1440, 5),
    ("play_break", "Break", 1440, 5),
    ("warn_before", "Warning", 60, 1),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BatoceraConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    box = entry.runtime_data
    async_add_entities(
        [Minutes(box, *minutes) for minutes in MINUTES]
        + [YellThreshold(box, "yell_threshold", "Yell threshold")]
    )


class Minutes(BatoceraEntity, NumberEntity):
    """Minutes of one of the limits; 0 turns it off."""

    _attr_device_class = NumberDeviceClass.DURATION
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, box: Box, key: str, name: str, most: int, step: int) -> None:
        super().__init__(box, key, name)
        self._attr_native_max_value = most
        self._attr_native_step = step

    @property
    def native_value(self) -> float:
        return getattr(self.box, self.key)

    async def async_set_native_value(self, value: float) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_option(self.key, int(value))


class YellThreshold(BatoceraEntity, NumberEntity):
    """The loudness, in dBFS, a reading of the pads' microphones must pass to count as a yell."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = -40
    _attr_native_max_value = -10
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "dBFS"

    @property
    def native_value(self) -> float:
        return self.box.yell_threshold

    async def async_set_native_value(self, value: float) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_option("yell_threshold", int(value))
