"""The manual lock of a Batocera box, and its microphone."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BatoceraConfigEntry
from .const import DOMAIN
from .entity import BatoceraEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BatoceraConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    box = entry.runtime_data
    async_add_entities(
        [ManualLock(box, "manual_lock", "Manual lock"), Microphone(box, "mic_on", "Microphone")]
    )


class ManualLock(BatoceraEntity, SwitchEntity):
    """Locks the box regardless of the limits, until turned off."""

    _attr_icon = "mdi:lock"

    @property
    def is_on(self) -> bool:
        return self.box.manual_lock

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_option("manual_lock", True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_option("manual_lock", False)


class Microphone(BatoceraEntity, SwitchEntity):
    """Whether the box listens, through the picked pads, for yells."""

    _attr_icon = "mdi:microphone"
    _attr_entity_registry_enabled_default = False

    @property
    def is_on(self) -> bool:
        return self.box.mic_on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "state": self.box.mic_summary(),
            "battery": self.box.mic_battery(),
            "driver": (self.box.mic_state or {}).get("driver"),
            "pads": self.box.mic_listening(),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.box.async_check_admin(self._context)
        if reason := self.box.mic_refusal():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=f"mic_{reason}",
                translation_placeholders={"name": self.box.name},
            )
        self.box.set_option("mic_on", True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.box.async_check_admin(self._context)
        self.box.set_option("mic_on", False)
