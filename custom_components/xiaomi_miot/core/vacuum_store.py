"""The map and the rooms of a vacuum on the disk, to be used without the cloud."""
import asyncio
import logging

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SAVE_DELAY = 60


class VacuumStore:
    """Written only after a change. It is a plan of the home, so the file is private."""

    def __init__(self, hass, did):
        self._store = Store(hass, 1, f'{DOMAIN}/vacuum-{did}.json', private=True, atomic_writes=True)
        self._lock = asyncio.Lock()
        self._data = None

    async def async_load(self) -> dict:
        async with self._lock:
            if self._data is None:
                try:
                    data = await self._store.async_load()
                except (ValueError, OSError, HomeAssistantError) as exc:
                    # Only the type: a message can contain a part of the file.
                    _LOGGER.warning('Can not read the stored vacuum map: %s', type(exc).__name__)
                    data = None
                self._data = data if isinstance(data, dict) else {}
        return self._data

    async def async_update(self, **values) -> bool:
        data = await self.async_load()
        if all(data.get(k) == v for k, v in values.items()):
            return False
        data.update(values)
        # It is also written at the stop of Home Assistant.
        self._store.async_delay_save(lambda: dict(data), SAVE_DELAY)
        return True
