"""'High privacy' switch per device guarded by privacy_guard (on = cloud blocked)."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .privacy_guard import SIGNAL_NEW, SIGNAL_UPDATE, PrivacyGuard


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    guard: PrivacyGuard = hass.data[DOMAIN]["privacy"]
    async_add_entities(PrivacySwitch(guard, d) for d in guard.devices)

    @callback
    def _new(device_id: str) -> None:
        async_add_entities([PrivacySwitch(guard, device_id)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, _new))


class PrivacySwitch(SwitchEntity):
    _attr_has_entity_name = False
    _attr_should_poll = False
    _attr_icon = "mdi:shield-lock"

    def __init__(self, guard: PrivacyGuard, device_id: str) -> None:
        self._guard = guard
        self._device_id = device_id
        dev = guard.devices[device_id]
        self._attr_unique_id = f"{DOMAIN}_{device_id}_privacy"
        self._attr_name = f"Alta privacidade: {dev['name']}"
        self.entity_id = f"switch.alta_privacidade_{dev['slug']}"

    @property
    def available(self) -> bool:
        return self._device_id in self._guard.devices

    @property
    def is_on(self) -> bool:
        return bool(self._guard.devices.get(self._device_id, {}).get("enabled", True))

    async def async_turn_on(self, **kwargs) -> None:
        await self._guard.async_set_enabled(self._device_id, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self._guard.async_set_enabled(self._device_id, False)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        @callback
        def _upd(device_id: str) -> None:
            if device_id == self._device_id:
                self.async_write_ha_state()

        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, _upd))
