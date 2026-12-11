"""Values of Xiaomi BLE devices from the Bluetooth of Home Assistant, without the cloud.

The advertisements are decoded by https://github.com/Bluetooth-Devices/xiaomi-ble
(Apache-2.0), the same library as the `xiaomi_ble` integration of Home Assistant.
A model that it does not know yet is decoded here, with the objects of
https://github.com/custom-components/ble_monitor (MIT).
The key comes once from the cloud and is stored on the disk.
"""
import logging
import struct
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
    'carbon_dioxide': ('co2_density', 'ppm'),
}


MIBEACON_UUID = '0000fe95-0000-1000-8000-00805f9b34fb'


def _float(obj):
    return round(struct.unpack('<f', obj)[0], 2) if len(obj) == 4 else None


def _byte(obj):
    return obj[0] if len(obj) == 1 else None


def _uint16(obj):
    return obj[0] | obj[1] << 8 if len(obj) == 2 else None


# Objects of the models that xiaomi-ble does not know, e.g. MJWSD07MMC (xiaomi.sensor_ht.new3pr).
OBJECTS = {
    0x4803: ('battery', _byte),
    0x5C01: ('temperature', _float),
    0x5C02: ('humidity', _byte),
    0x601D: ('carbon_dioxide', _uint16),
}


class MiBeaconKeyError(Exception):
    """The advertisement can not be decrypted with the key."""


def decode_mibeacon(data: bytes, address: str, cipher) -> dict:
    """The values of a MiBeacon v4/v5 advertisement, by the keys of xiaomi-ble."""
    if len(data) < 5:
        return {}
    frctrl = data[0] | data[1] << 8
    version, mesh = frctrl >> 12, frctrl >> 7 & 1
    if version < 4 or mesh or not frctrl >> 6 & 1:
        return {}
    mac = bytes.fromhex(address.replace(':', ''))
    i = 5
    if frctrl >> 4 & 1:
        if data[5:11][::-1] != mac:
            return {}
        i = 11
    if frctrl >> 5 & 1:
        i += 2 if len(data) > i and data[i] & 0x20 else 1
    payload = data[i:]
    if frctrl >> 3 & 1:
        if not cipher:
            return {}
        if len(payload) < 9:
            return {}
        from cryptography.exceptions import InvalidTag
        nonce = mac[::-1] + data[2:5] + payload[-7:-4]
        try:
            payload = cipher.decrypt(nonce, payload[:-7] + payload[-4:], b'\x11')
        except InvalidTag as exc:
            raise MiBeaconKeyError from exc
    values = {}
    while len(payload) >= 3:
        code, size = payload[0] | payload[1] << 8, payload[2]
        obj, payload = payload[3:3 + size], payload[3 + size:]
        if len(obj) != size:
            break
        if code in OBJECTS:
            key, decode = OBJECTS[code]
            if (val := decode(obj)) is not None:
                values[key] = val
    return values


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


def _key_store(device: 'Device') -> Store:
    return Store(device.hass, 1, f'{DOMAIN}/ble-{device.did}.json', private=True, atomic_writes=True)


async def async_get_beaconkey(device: 'Device') -> bytes | None:
    """The stored key, or the one of the cloud, which is then stored."""
    store = _key_store(device)
    try:
        stored = await store.async_load() or {}
    except (ValueError, OSError, HomeAssistantError) as exc:
        _LOGGER.warning('%s: Can not read the stored BLE key: %s', device.name, type(exc).__name__)
        stored = {}
    if key := parse_beaconkey(stored.get('beaconkey')):
        return key
    if not (cloud := device.cloud):
        return None
    try:
        key = parse_beaconkey(await cloud.async_get_beaconkey(device.did))
    except Exception as exc:  # noqa: BLE001
        # Only the type: a message can contain the request url.
        _LOGGER.warning('%s: Failed to get the BLE key: %s', device.name, type(exc).__name__)
        return None
    if key:
        await store.async_save({'beaconkey': key.hex()})
    else:
        # An unencrypted device has no key, its advertisements are still read.
        _LOGGER.info('%s: No BLE key in the cloud', device.name)
    return key


class MiotBle:
    def __init__(self, device: 'Device', properties: dict):
        self.device = device
        self.properties = properties
        self._parser = None
        self._cipher = None
        self._unsub = None
        self._seen = {}  # siid, piid: monotonic time
        self._seen_at = None
        self._key_failed = False

    async def async_start(self) -> bool:
        from homeassistant.components import bluetooth
        from xiaomi_ble import XiaomiBluetoothDeviceData

        key = await async_get_beaconkey(self.device)
        self._parser = XiaomiBluetoothDeviceData(key)
        if key and len(key) == 16:
            from cryptography.hazmat.primitives.ciphers.aead import AESCCM
            self._cipher = AESCCM(key, tag_length=4)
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

    def _decode(self, service_info) -> dict | None:
        """The values by the keys of xiaomi-ble, None if the key is wrong."""
        from xiaomi_ble.devices import DEVICE_TYPES
        data = service_info.service_data.get(MIBEACON_UUID) or b''
        if len(data) >= 4 and data[2] | data[3] << 8 not in DEVICE_TYPES:
            try:
                return decode_mibeacon(data, service_info.address, self._cipher)
            except MiBeaconKeyError:
                return None
        update = self._parser.update(service_info)
        if self._parser.bindkey and self._parser.decryption_failed and not self._parser.pending:
            return None
        return {k.key: v.native_value for k, v in update.entity_values.items()}

    def _on_advertisement(self, service_info, change=None):
        values = self._decode(service_info)
        if values is None:
            if not self._key_failed:
                _LOGGER.warning('%s: Can not decrypt the BLE advertisement, the key is wrong', self.device.name)
            self._key_failed = True
            return
        results = []
        for key, val in values.items():
            prop = self.properties.get(key)
            if not prop or val is None:
                continue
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
