"""The room and the position of a vacuum, see `core/vacuum_map.py`."""
import logging
from datetime import timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .core.vacuum_map import VacuumMapClient, VacuumMapError
from .core.xiaomi_cloud import CLOUD_NETWORK_ERRORS, MiCloudException

_LOGGER = logging.getLogger(__name__)

MOVING_INTERVAL = timedelta(seconds=5)
IDLE_INTERVAL = timedelta(minutes=5)


class VacuumMapSensor(CoordinatorEntity, SensorEntity):
    _attr_icon = 'mdi:map-marker-radius'
    _attr_should_poll = False
    # They change every few seconds while cleaning.
    _unrecorded_attributes = frozenset({'robot', 'charger', 'path', 'segment_id', 'room_id'})

    def __init__(self, hass, device):
        self.device = device
        self.client = VacuumMapClient(hass, lambda: device.cloud, device.did, device.model)
        self._moving = False
        super().__init__(DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=None,
            name=f'{device.unique_id}-vacuum-map',
            update_method=self._async_fetch,
            update_interval=IDLE_INTERVAL,
            always_update=False,
        ))
        self._attr_unique_id = f'{device.unique_id}-vacuum-map'
        self._attr_name = f'{device.name} Map Position'
        self._attr_device_info = device.hass_device_info
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # Do not wait for the cloud while the platform is being set up.
        await self.coordinator.async_request_refresh()

    def set_moving(self, moving: bool):
        """Ask the cloud often only while the vacuum is moving."""
        if moving == self._moving:
            return
        self._moving = moving
        self.coordinator.update_interval = MOVING_INTERVAL if moving else IDLE_INTERVAL
        if self.hass:
            # Also after the stop, to get the final position.
            self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def _async_fetch(self):
        if self.device.cloud_paused:
            raise UpdateFailed('Cloud is unavailable')
        try:
            return await self.client.async_update()
        except (VacuumMapError, MiCloudException, *CLOUD_NETWORK_ERRORS) as exc:
            # Only own messages are safe, others can contain the request url.
            reason = str(exc) if isinstance(exc, VacuumMapError) else type(exc).__name__
            raise UpdateFailed(reason) from None

    def _handle_coordinator_update(self):
        if self.coordinator.last_update_success and (data := dict(self.coordinator.data or {})):
            self._attr_native_value = data.pop('room_name', None)
            self._attr_extra_state_attributes = data
        super()._handle_coordinator_update()
