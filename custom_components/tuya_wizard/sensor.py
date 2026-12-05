"""Privacy guard state per device: bloqueada | janela_aberta | liberada | erro."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .privacy_guard import ALLOWED, BLOCKED, ERROR, SIGNAL_NEW, SIGNAL_UPDATE, WINDOW, PrivacyGuard


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    guard: PrivacyGuard = hass.data[DOMAIN]["privacy"]
    async_add_entities(PrivacySensor(guard, d) for d in guard.devices)

    @callback
    def _new(device_id: str) -> None:
        async_add_entities([PrivacySensor(guard, device_id)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW, _new))


class PrivacySensor(SensorEntity):
    _attr_has_entity_name = False
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [BLOCKED, WINDOW, ALLOWED, ERROR]

    def __init__(self, guard: PrivacyGuard, device_id: str) -> None:
        self._guard = guard
        self._device_id = device_id
        dev = guard.devices[device_id]
        self._attr_unique_id = f"{DOMAIN}_{device_id}_privacy_state"
        self._attr_name = f"Guarda de privacidade: {dev['name']}"
        self.entity_id = f"sensor.guarda_privacidade_{dev['slug']}"

    @property
    def available(self) -> bool:
        return self._device_id in self._guard.state

    @property
    def native_value(self) -> str | None:
        return self._guard.state.get(self._device_id, {}).get("state")

    @property
    def icon(self) -> str:
        return "mdi:shield-lock" if self.native_value == BLOCKED else "mdi:shield-alert"

    @property
    def extra_state_attributes(self) -> dict:
        return {k: v for k, v in self._guard.state.get(self._device_id, {}).items() if k != "state"}

    async def async_added_to_hass(self) -> None:
        @callback
        def _upd(device_id: str) -> None:
            if device_id == self._device_id:
                self.async_write_ha_state()

        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, _upd))
