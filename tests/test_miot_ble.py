"""BLE advertisements of Xiaomi devices, read by the Bluetooth of Home Assistant.

The advertisements are real, from the tests of the `xiaomi_ble` integration of Home Assistant.
"""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from home_assistant_bluetooth import BluetoothServiceInfo

from custom_components.xiaomi_miot.core import miot_ble
from custom_components.xiaomi_miot.core.miot_ble import map_properties, parse_beaconkey
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec

MIBEACON = "0000fe95-0000-1000-8000-00805f9b34fb"
# CGDK2, encrypted (MiBeacon v5): 22.6 °C
CGDK2_MAC = "58:2D:34:12:20:89"
CGDK2_KEY = "a3bfe9853dd85a620debe3620caaa351"
CGDK2 = b"XXo\x06\x07\x89 \x124-X_\x17m\xd5O\x02\x00\x00/\xa4S\xfa"
# LYWSDCGQ, not encrypted: 25.4 °C and 58.4 %
LYWSDCGQ_MAC = "58:2D:34:35:93:21"
LYWSDCGQ = b"P \xaa\x01\xda!\x9354-X\r\x10\x04\xfe\x00H\x02"

SPEC = {
    "type": "urn:miot-spec-v2:device:temperature-humidity-sensor:0000A00A:miaomiaoce-t2:1",
    "services": [
        {"iid": 1, "type": "urn:miot-spec-v2:service:device-information:00007801:miaomiaoce-t2:1",
         "description": "Device Information", "properties": []},
        {"iid": 2, "type": "urn:miot-spec-v2:service:temperature-humidity-sensor:00007814:miaomiaoce-t2:1",
         "description": "Temperature Humidity Sensor", "properties": [
            {"iid": 1, "type": "urn:miot-spec-v2:property:temperature:00000020:miaomiaoce-t2:1",
             "description": "Temperature", "format": "float", "unit": "celsius",
             "access": ["read", "notify"], "value-range": [-30, 100, 0.1]},
            {"iid": 2, "type": "urn:miot-spec-v2:property:relative-humidity:0000000C:miaomiaoce-t2:1",
             "description": "Relative Humidity", "format": "float", "unit": "percentage",
             "access": ["read", "notify"], "value-range": [0, 100, 0.1]},
        ]},
        {"iid": 3, "type": "urn:miot-spec-v2:service:battery:00007805:miaomiaoce-t2:1",
         "description": "Battery", "properties": [
            {"iid": 1, "type": "urn:miot-spec-v2:property:battery-level:00000014:miaomiaoce-t2:1",
             "description": "Battery Level", "format": "uint8", "unit": "percentage",
             "access": ["read", "notify"], "value-range": [0, 100, 1]},
        ]},
    ],
}


def advertisement(mac, payload):
    return BluetoothServiceInfo(
        name="x", address=mac, rssi=-60, manufacturer_data={},
        service_data={MIBEACON: payload}, service_uuids=[MIBEACON], source="local",
    )


@pytest.fixture
def bluetooth(monkeypatch):
    """The Bluetooth of Home Assistant needs the USB packages, which the tests do not have."""
    fake = SimpleNamespace(
        async_register_callback=MagicMock(),
        BluetoothCallbackMatcher=dict,
        BluetoothScanningMode=SimpleNamespace(PASSIVE="passive"),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", fake)
    return fake


@pytest.fixture
def ble_device(hass, make_device, bluetooth):
    hass.config.components.add("bluetooth")

    def _make(mac=CGDK2_MAC, did="blt.3.abc", spec=SPEC, cloud_key=CGDK2_KEY):
        device = make_device(MiotSpec(hass, spec), model="miaomiaoce.sensor_ht.t2", unique_id=mac)
        device.info.data["did"] = did
        device.__dict__["did"] = did
        device.cloud = MagicMock(async_get_beaconkey=AsyncMock(return_value={"beaconkey": cloud_key}))
        device.dispatch = MagicMock()
        return device

    return _make


async def start(device):
    register = sys.modules["homeassistant.components.bluetooth"].async_register_callback
    register.reset_mock()
    await device.async_setup_ble()
    if not register.called:
        return None
    hass, callback, matcher, mode = register.call_args.args
    assert (matcher, mode) == ({"address": device.info.mac.upper()}, "passive")
    return callback


def prop(device, name):
    return device.props.get(device.spec.get_property(name).full_name)


def test_map_properties(hass):
    spec = MiotSpec(hass, SPEC)
    assert {k: (p.siid, p.iid) for k, p in map_properties(spec).items()} == {
        "temperature": (2, 1), "humidity": (2, 2), "battery": (3, 1),
    }
    # Another unit would need a conversion.
    spec.get_property("temperature").unit = "fahrenheit"
    assert "temperature" not in map_properties(spec)


@pytest.mark.parametrize(("value", "length"), [
    (CGDK2_KEY, 16), ({"beaconkey": CGDK2_KEY}, 16), ("00" * 12, 12),
    (None, None), ("", None), ("zz", None), ("00" * 8, None), ({"code": -1}, None),
])
def test_parse_beaconkey(value, length):
    key = parse_beaconkey(value)
    assert (len(key) if key else None) == length


async def test_encrypted_advertisement_updates_the_entities(ble_device, hass_storage):
    device = ble_device()
    callback = await start(device)
    device.cloud.async_get_beaconkey.assert_awaited_once_with("blt.3.abc")
    callback(advertisement(CGDK2_MAC, CGDK2), None)
    assert prop(device, "temperature") == 22.6
    payload, = device.dispatch.call_args.args
    assert list(payload.values()) == [22.6]
    assert device.available and device.ble.recent

    # The key is kept: no cloud after a restart.
    await device.async_unload(unload_spec=False)
    assert device.ble is None
    stored = next(v for k, v in hass_storage.items() if k.endswith("ble-blt.3.abc.json"))
    assert stored["data"] == {"beaconkey": CGDK2_KEY}
    device.cloud.async_get_beaconkey.reset_mock()
    await start(device)
    device.cloud.async_get_beaconkey.assert_not_awaited()


async def test_not_encrypted_advertisement_without_a_key(ble_device):
    device = ble_device(mac=LYWSDCGQ_MAC, cloud_key=None)
    callback = await start(device)
    callback(advertisement(LYWSDCGQ_MAC, LYWSDCGQ), None)
    assert prop(device, "temperature") == 25.4
    assert prop(device, "relative_humidity") == 58.4


async def test_wrong_key_is_logged_once(ble_device, caplog):
    device = ble_device(cloud_key="00" * 16)
    callback = await start(device)
    callback(advertisement(CGDK2_MAC, CGDK2), None)
    callback(advertisement(CGDK2_MAC, CGDK2), None)
    assert caplog.text.count("the key is wrong") == 1
    device.dispatch.assert_not_called()
    assert not device.ble.recent


async def test_failed_cloud_does_not_stop_the_listener(ble_device, caplog):
    device = ble_device(mac=LYWSDCGQ_MAC)
    device.cloud.async_get_beaconkey.side_effect = OSError("https://secret")
    callback = await start(device)
    assert "OSError" in caplog.text and "secret" not in caplog.text
    callback(advertisement(LYWSDCGQ_MAC, LYWSDCGQ), None)
    assert prop(device, "temperature") == 25.4


@pytest.mark.parametrize("case", ["no_bluetooth", "not_ble", "disabled", "no_mac", "no_properties"])
async def test_not_started(hass, ble_device, case):
    spec = {**SPEC, "services": SPEC["services"][:1]} if case == "no_properties" else SPEC
    device = ble_device(did="12345" if case == "not_ble" else "blt.3.abc", spec=spec)
    if case == "no_bluetooth":
        hass.config.components.remove("bluetooth")
    if case == "disabled":
        device.custom_config_bool = lambda key, default=None: False if key == "ble_local" else default
    if case == "no_mac":
        device.info.__dict__["mac"] = ""
    assert await start(device) is None
    assert device.ble is None


async def test_recent_value_is_newer_than_the_cloud(ble_device, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(miot_ble.time, "monotonic", lambda: clock[0])
    device = ble_device()
    callback = await start(device)
    cloud = [
        {"siid": 2, "piid": 1, "value": 19.0, "code": 0},
        {"siid": 2, "piid": 2, "value": 40.0, "code": 0},
    ]
    assert device.ble.filter_cloud_results(cloud) == cloud
    callback(advertisement(CGDK2_MAC, CGDK2), None)
    # Only the temperature was in the advertisement.
    assert device.ble.filter_cloud_results(cloud) == cloud[1:]
    clock[0] += miot_ble.FRESH_SECONDS
    assert device.ble.filter_cloud_results(cloud) == cloud
    assert not device.ble.recent


@pytest.mark.parametrize("heard", [True, False])
async def test_cloud_poll_keeps_the_ble_value_and_the_device(ble_device, heard):
    from custom_components.xiaomi_miot.core.xiaomi_cloud import MiCloudException

    device = ble_device()
    device.entry.get_config = lambda key=None, default=None: {
        "username": "u", "conn_mode": "cloud"}.get(key, default)
    callback = await start(device)
    if heard:
        callback(advertisement(CGDK2_MAC, CGDK2), None)
    device.cloud.async_get_properties_for_mapping = AsyncMock(return_value=[
        {"did": "blt.3.abc", "siid": 2, "piid": 1, "value": 19.0, "code": 0},
        {"did": "blt.3.abc", "siid": 2, "piid": 2, "value": 40.0, "code": 0},
    ])
    await device.update_miot_status()
    assert prop(device, "temperature") == (22.6 if heard else 19.0)
    assert prop(device, "relative_humidity") == 40.0

    device.cloud.async_get_properties_for_mapping.side_effect = MiCloudException("down")
    for _ in range(4):
        await device.update_miot_status()
    assert device.available is heard


# MJWSD07MMC (xiaomi.sensor_ht.new3pr) is not known by xiaomi-ble. Its frames are
# made here with a test key, in the format of a frame of a real sensor.
NEW3PR_MAC = "A4:C1:38:00:00:01"
NEW3PR_KEY = bytes(range(16))


def new3pr_frame(objects: bytes, counter=1, key=NEW3PR_KEY, mac=NEW3PR_MAC):
    import struct as _struct

    from cryptography.hazmat.primitives.ciphers.aead import AESCCM

    head = b"\x48\x59" + _struct.pack("<H", 0x9AB9) + bytes([counter])
    ext = b"\x00\x00\x00"
    nonce = bytes.fromhex(mac.replace(":", ""))[::-1] + head[2:5] + ext
    sealed = AESCCM(key, tag_length=4).encrypt(nonce, objects, b"\x11")
    return head + sealed[:-4] + ext + sealed[-4:]


TEMPERATURE_23_9 = bytes.fromhex("015c04") + bytes.fromhex("3333bf41")
HUMIDITY_41 = bytes.fromhex("025c01") + bytes([41])
BATTERY_87 = bytes.fromhex("034801") + bytes([87])
CO2_457 = bytes.fromhex("1d6002c901")


def test_decode_mibeacon_of_an_unknown_model():
    from cryptography.hazmat.primitives.ciphers.aead import AESCCM

    from custom_components.xiaomi_miot.core.miot_ble import MiBeaconKeyError, decode_mibeacon

    cipher = AESCCM(NEW3PR_KEY, tag_length=4)
    frame = new3pr_frame(TEMPERATURE_23_9 + HUMIDITY_41 + BATTERY_87 + CO2_457 + bytes.fromhex("ffff0100"))
    assert decode_mibeacon(frame, NEW3PR_MAC, cipher) == {
        "temperature": 23.9, "humidity": 41, "battery": 87, "carbon_dioxide": 457}
    # Another device, no key, a cut frame.
    assert decode_mibeacon(frame, NEW3PR_MAC, None) == {}
    assert decode_mibeacon(frame[:8], NEW3PR_MAC, cipher) == {}
    with pytest.raises(MiBeaconKeyError):
        decode_mibeacon(frame, "A4:C1:38:00:00:02", cipher)
    with pytest.raises(MiBeaconKeyError):
        decode_mibeacon(frame, NEW3PR_MAC, AESCCM(bytes(16), tag_length=4))
    # Not encrypted, with the MAC in the frame, a wrong MAC in the frame.
    mac = bytes.fromhex(NEW3PR_MAC.replace(":", ""))[::-1]
    plain = b"\x50\x59\xb9\x9a\x01" + mac + HUMIDITY_41
    assert decode_mibeacon(plain, NEW3PR_MAC, None) == {"humidity": 41}
    assert decode_mibeacon(plain, "A4:C1:38:00:00:02", None) == {}


NEW3PR_SPEC = {
    "type": "urn:miot-spec-v2:device:temperature-humidity-sensor:0000A00A:xiaomi-new3pr:1:0000D063",
    "services": [
        {"iid": 1, "type": "urn:miot-spec-v2:service:device-information:00007801:xiaomi-new3pr:1",
         "description": "Device Information", "properties": []},
        {"iid": 7, "type": "urn:miot-spec-v2:service:temperature-humidity-sensor:00007814:xiaomi-new3pr:1",
         "description": "Temperature Humidity Sensor", "properties": [
            {"iid": 1001, "type": "urn:miot-spec-v2:property:temperature:00000020:xiaomi-new3pr:1",
             "description": "Temperature", "format": "float", "unit": "celsius",
             "access": ["read", "notify"], "value-range": [-30, 100, 0.1]},
            {"iid": 1002, "type": "urn:miot-spec-v2:property:relative-humidity:0000000C:xiaomi-new3pr:1",
             "description": "Relative Humidity", "format": "uint8", "unit": "percentage",
             "access": ["read", "notify"], "value-range": [0, 100, 1]},
        ]},
        {"iid": 4, "type": "urn:miot-spec-v2:service:battery:00007805:xiaomi-new3pr:1",
         "description": "Dry Battery", "properties": [
            {"iid": 1003, "type": "urn:miot-spec-v2:property:battery-level:00000014:xiaomi-new3pr:1",
             "description": "Battery Level", "format": "uint8", "unit": "percentage",
             "access": ["notify", "read"], "value-range": [0, 100, 1]},
        ]},
        {"iid": 8, "type": "urn:miot-spec-v2:service:environment:0000780A:xiaomi-new3pr:1",
         "description": "Environment", "properties": [
            {"iid": 1029, "type": "urn:miot-spec-v2:property:co2-density:0000004B:xiaomi-new3pr:1",
             "description": "CO2 Density", "format": "uint16", "unit": "ppm",
             "access": ["notify", "read"], "value-range": [400, 5000, 1]},
        ]},
    ],
}


async def test_unknown_model_updates_the_entities(ble_device, caplog):
    device = ble_device(mac=NEW3PR_MAC, spec=NEW3PR_SPEC, cloud_key=NEW3PR_KEY.hex())
    callback = await start(device)
    for counter, obj in enumerate((TEMPERATURE_23_9, HUMIDITY_41, BATTERY_87, CO2_457), 1):
        callback(advertisement(NEW3PR_MAC, new3pr_frame(obj, counter)), None)
    names = ("temperature", "relative_humidity", "battery_level", "co2_density")
    assert [prop(device, n) for n in names] == [23.9, 41, 87, 457]
    assert device.available and device.ble.recent

    device.dispatch.reset_mock()
    callback(advertisement(NEW3PR_MAC, new3pr_frame(TEMPERATURE_23_9, 9, key=bytes(16))), None)
    callback(advertisement(NEW3PR_MAC, new3pr_frame(TEMPERATURE_23_9, 10, key=bytes(16))), None)
    assert caplog.text.count("the key is wrong") == 1
    device.dispatch.assert_not_called()
