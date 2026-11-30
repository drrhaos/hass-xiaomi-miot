"""Whether a vacuum can be used in LAN, while it usually works by the cloud."""
import logging
from datetime import timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .core.utils import DeviceException

_LOGGER = logging.getLogger(__name__)

INTERVAL = timedelta(minutes=5)
MAX_FAILS = 2  # one lost answer is not a problem yet


class VacuumLanSensor(CoordinatorEntity, BinarySensorEntity):
    """It only reads the status, and does not change the availability of the vacuum."""
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, hass, device, prop):
        self.device = device
        self._mapping = {prop.full_name: {'siid': prop.siid, 'piid': prop.iid}}
        self._fails = 0
        super().__init__(DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=None,
            name=f'{device.unique_id}-vacuum-lan',
            update_method=self._async_check,
            update_interval=INTERVAL,
            always_update=False,
        ))
        self._attr_unique_id = f'{device.unique_id}-vacuum-lan'
        self._attr_name = f'{device.name} Local Connection'
        self._attr_device_info = device.hass_device_info

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        await self.coordinator.async_request_refresh()

    async def _async_check(self) -> dict:
        if self.device.cloud_only:
            return {'connected': False, 'reason': 'cloud_mode'}
        if not self.device.local:
            return {'connected': False, 'reason': 'no_address_or_token'}
        try:
            # The same request as the polls in LAN: a wrong token gets no answer.
            results = await self.device.local.async_get_properties_for_mapping(
                did=self.device.did, mapping=self._mapping, max_properties=1,
            )
            success = any(isinstance(r, dict) and r.get('code') == 0 for r in results or [])
            reason = 'bad_answer'
        except (DeviceException, OSError):
            success, reason = False, 'no_answer'
        if success:
            self._fails = 0
            return {'connected': True, 'reason': None}
        self._fails += 1
        if self._fails < MAX_FAILS:
            return self.coordinator.data or {'connected': None, 'reason': None}
        return {'connected': False, 'reason': reason}

    @property
    def is_on(self):
        return (self.coordinator.data or {}).get('connected')

    @property
    def extra_state_attributes(self):
        return {'reason': (self.coordinator.data or {}).get('reason')}
