"""Values of Xiaomi BLE devices from the Bluetooth of Home Assistant, without the cloud.

The advertisements are decoded by https://github.com/Bluetooth-Devices/xiaomi-ble
(Apache-2.0), the same library as the `xiaomi_ble` integration of Home Assistant.
The key comes once from the cloud and is stored on the disk.
"""
import logging
import time
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN

if TYPE_CHECKING:
    from .device import Device

_LOGGER = logging.getLogger(__name__)

# A value from an advertisement is newer than the one from the cloud for this long.
FRESH_SECONDS = 3600

# The key of xiaomi-ble: the miot property and its unit, which must be the same.
# Only values that mean the same in both, without a conversion.
PROPERTIES = {
    'temperature': ('temperature', 'celsius'),
    'humidity': ('relative_humidity', 'percentage'),
    'battery': ('battery_level', 'percentage'),
    'illuminance': ('illumination', 'lux'),
}


def is_ble_device(device: 'Device') -> bool:
    return 'blt.' in (device.did or '')


def map_properties(spec) -> dict:
    """The key of xiaomi-ble to the miot property of this device."""
    found = {}
    for key, (name, unit) in PROPERTIES.items():
        for prop in spec.get_properties(name):
            if prop.unit == unit and prop.readable:
                found[key] = prop
                break
    return found


def parse_beaconkey(value) -> bytes | None:
    """The cloud answers with a hex string of 12 bytes (MiBeacon v2/v3) or 16 bytes."""
    if isinstance(value, dict):
        value = value.get('beaconkey')
    try:
        key = bytes.fromhex(value)
    except (TypeError, ValueError):
        return None
    return key if len(key) in (12, 16) else None


class MiotBle:
    def __init__(self, device: 'Device', properties: dict):
        self.device = device
        self.properties = properties
        self._parser = None
        self._unsub = None
        self._seen = {}  # siid, piid: monotonic time
        self._seen_at = None
        self._key_failed = False
        self._store = Store(device.hass, 1, f'{DOMAIN}/ble-{device.did}.json', private=True, atomic_writes=True)

    async def async_start(self) -> bool:
        from homeassistant.components import bluetooth
        from xiaomi_ble import XiaomiBluetoothDeviceData

        key = await self._async_beaconkey()
        self._parser = XiaomiBluetoothDeviceData(key)
        self._unsub = bluetooth.async_register_callback(
            self.device.hass,
            self._on_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=self.device.info.mac.upper()),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
        _LOGGER.info('%s: Listen to BLE advertisements, properties: %s, key: %s',
                     self.device.name, list(self.properties), key is not None)
        return True

    def stop(self):
        if self._unsub:
            self._unsub()
            self._unsub = None

    async def _async_beaconkey(self) -> bytes | None:
        try:
            stored = await self._store.async_load() or {}
        except (ValueError, OSError, HomeAssistantError) as exc:
            _LOGGER.warning('%s: Can not read the stored BLE key: %s', self.device.name, type(exc).__name__)
            stored = {}
        if key := parse_beaconkey(stored.get('beaconkey')):
            return key
        if not (cloud := self.device.cloud):
            return None
        try:
            key = parse_beaconkey(await cloud.async_get_beaconkey(self.device.did))
        except Exception as exc:  # noqa: BLE001
            # Only the type: a message can contain the request url.
            _LOGGER.warning('%s: Failed to get the BLE key: %s', self.device.name, type(exc).__name__)
            return None
        if key:
            await self._store.async_save({'beaconkey': key.hex()})
        else:
            # An unencrypted device has no key, its advertisements are still read.
            _LOGGER.info('%s: No BLE key in the cloud', self.device.name)
        return key

    def _on_advertisement(self, service_info, change=None):
        update = self._parser.update(service_info)
        if self._parser.bindkey and self._parser.decryption_failed and not self._parser.pending:
            if not self._key_failed:
                _LOGGER.warning('%s: Can not decrypt the BLE advertisement, the key is wrong', self.device.name)
            self._key_failed = True
        results = []
        for device_key, value in update.entity_values.items():
            prop = self.properties.get(device_key.key)
            if not prop or value.native_value is None:
                continue
            val = value.native_value
            if prop.format.startswith(('int', 'uint')):
                val = round(val)
            results.append({'siid': prop.siid, 'piid': prop.iid, 'value': val, 'code': 0})
        if not results:
            return
        self._key_failed = False
        now = time.monotonic()
        self._seen_at = now
        for r in results:
            self._seen[(r['siid'], r['piid'])] = now
        self.device.on_ble_results(results)

    @property
    def recent(self) -> bool:
        """An advertisement with a value was received a short time ago."""
        return self._seen_at is not None and time.monotonic() - self._seen_at < FRESH_SECONDS

    def filter_cloud_results(self, results: list) -> list:
        """The cloud can keep an old value of a BLE device: a recent advertisement is newer."""
        now = time.monotonic()
        return [r for r in results if not self._is_fresh(r, now)]

    def _is_fresh(self, result, now) -> bool:
        if not isinstance(result, dict):
            return False
        seen = self._seen.get((result.get('siid'), result.get('piid')))
        return seen is not None and now - seen < FRESH_SECONDS
