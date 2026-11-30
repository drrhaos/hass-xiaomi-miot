"""Vacuum map decoder, all the maps here are synthetic."""
import base64
import hashlib
import json
import struct
import zlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from custom_components.xiaomi_miot.core import vacuum_map as vm
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.vacuum_map_sensor import (
    IDLE_INTERVAL,
    MOVING_INTERVAL,
    VacuumMapSensor,
)

MODEL = "xiaomi.vacuum.d103cn"
IV = vm.MAP_IVS[MODEL]
NONE = (vm.UNKNOWN,) * 3


def frame(frame_id=0, kind="I", robot=(100, 100, 90), charger=(0, 0, 0), cells=b"", width=0, **data):
    height = len(cells) // width if width else 0
    head = vm.HEADER.pack(1, frame_id, ord(kind), *robot, *charger, 50, width, height, 0, 0)
    body = zlib.compress(head + cells + json.dumps(data).encode())
    return base64.b64encode(body).decode().replace("/", "_").replace("+", "-")


def encrypt(raw, key):
    body = base64.b64decode(raw.replace("_", "/").replace("-", "+"))
    padder = padding.PKCS7(128).padder()
    aes_key = hashlib.sha256(key.encode()).hexdigest()[:32].encode()
    enc = Cipher(algorithms.AES(aes_key), modes.CBC(IV.encode())).encryptor()
    body = enc.update(padder.update(body) + padder.finalize()) + enc.finalize()
    return base64.b64encode(body).decode()


def rooms(**kwargs):
    # 20 x 10 cells: room 2 on the left, a wall (with the room bits), room 4 on the right.
    row = bytes([2] * 9 + [128 + 2, 0] + [4] * 9)
    return frame(cells=row * 10, width=20, seg_inf={
        "2": {"name": base64.b64encode("кухня".encode()).decode(), "roomID": "777"},
        "4": {"nei_id": [2]},
    }, **kwargs)


@pytest.fixture
def full_map():
    result = vm.VacuumMap(IV)
    result.apply(frame(rism=rooms()))
    return result


def test_only_d103cn_is_enabled_and_has_a_key():
    assert [m for m, c in DEVICE_CUSTOMIZES.items() if c.get("vacuum_map")] == [MODEL]
    assert len(IV) == 16


def test_encrypted_frame():
    raw = frame(robot=(-5, 7, 370))
    result = vm.decode_frame(f"{encrypt(raw, 'abc')},abc", IV)
    assert result.is_full and result.robot == (-5, 7, 10)
    for text, iv in ((f"{encrypt(raw, 'abc')},other", IV), (f"{encrypt(raw, 'abc')},abc", None)):
        with pytest.raises(vm.VacuumMapError):
            vm.decode_frame(text, iv)


@pytest.mark.parametrize("raw", [
    "", "abc", "%%%", base64.b64encode(zlib.compress(b"short")).decode(),
    base64.b64encode(zlib.compress(vm.HEADER.pack(1, 1, 73, *NONE, *NONE, 50, 500, 500, 0, 0))).decode(),
    base64.b64encode(zlib.compress(b"\0" * (vm.MAX_FRAME_BYTES + 10))).decode(),
    "AAAA,key",
])
def test_bad_frames_raise_only_the_own_error(raw):
    with pytest.raises(vm.VacuumMapError):
        vm.decode_frame(raw, IV)


@pytest.mark.parametrize("pos,segment", [
    ((100, 100), 2), ((900, 100), 4), ((460, 100), 2), ((-100, 100), 2), ((5000, 5000), None),
])
def test_room(full_map, pos, segment):
    assert full_map.segment_at(*pos) == segment


def test_names_and_unknown_positions(full_map):
    data = full_map.as_dict()
    assert (data["room_name"], data["room_id"], data["segment_id"]) == ("кухня", "777", 2)
    full_map.apply(frame(1, "P", robot=(900, 100, 0)))
    data = full_map.as_dict()
    assert (data["room_name"], data["room_id"]) == ("Room 4", None)
    full_map.apply(frame(2, "P", robot=NONE, charger=NONE))
    assert full_map.robot == (900, 100, 0) and full_map.charger == (0, 0, 0)


def test_active_segments(full_map):
    assert full_map.as_dict()["active_segments"] is None
    full_map.apply(frame(1, "P", sa=[[7, 2, 0, 0, 1], [9, 2], "bad", [], ["x"]]))
    assert full_map.as_dict()["active_segments"] == [7, 9]
    full_map.apply(frame(2, "P"))  # not in this frame, nothing is changed
    assert full_map.as_dict()["active_segments"] == [7, 9]
    full_map.apply(frame(3, "P", sa=[]))
    assert full_map.as_dict()["active_segments"] == []
    full_map.apply(frame(4, "P", sa="wrong"))
    assert full_map.as_dict()["active_segments"] == []


def test_path(full_map):
    full_map.apply(frame(1, "P", tr="S0,0L500,0L0,500"))
    full_map.apply(frame(2, "P", tr="l500,1000"))
    assert full_map.path == [[[0, 0], [500, 0], [500, 500], [500, 1000]]]
    full_map.apply(frame(2, "P", tr="l9000,9000"))  # the same frame again
    full_map.apply(frame(4, "P", tr="l2000,0L500,0"))  # frame 3 is missed: no false line
    assert full_map.path[1:] == [[[2000, 0], [2500, 0]]]
    full_map.apply(frame(1, "P", tr="S1,1"))  # a new cleaning
    assert full_map.path == [[[1, 1]]]
    full_map.apply(frame(0))
    assert full_map.path == []


def test_path_is_limited(full_map):
    full_map.apply(frame(1, "P", tr="S0,0" + "L200,0" * 3000))
    assert sum(map(len, full_map.path)) == vm.PATH_LIMIT
    assert full_map.path[-1][-1] == [600000, 0]


class FakeCloud:
    def __init__(self):
        self.objects = [{"time": 10, "value": json.dumps(["u/d/1,abc"])}]
        self.frames, self.asked = [], []
        self.async_request_api = AsyncMock(return_value={"result": {"url": "https://map.invalid/x"}})

    async def async_get_user_device_data(self, did, key, **kwargs):
        self.asked.append((key, kwargs))
        return self.objects if key == "6.3" else self.frames


async def test_client(hass, aioclient_mock):
    cloud = FakeCloud()
    aioclient_mock.get("https://map.invalid/x", text=encrypt(frame(rism=rooms()), "abc"))
    item = lambda t, raw: {"time": t, "value": json.dumps([raw])}
    # The newest is the first, a broken one is skipped.
    cloud.frames = [item(12, frame(2, "P", robot=(900, 100, 5))), item(11, frame(1, "P")), item(11, "broken")]
    client = vm.VacuumMapClient(hass, lambda: cloud, "d", MODEL)
    data = await client.async_update()
    assert data["segment_id"] == 4 and data["robot"] == [900, 100, 5]
    cloud.frames = []
    await client.async_update()
    assert aioclient_mock.call_count == 1  # the file is not loaded again
    assert cloud.asked[-1] == ("6.1", {"limit": 20, "time_start": 13})


async def test_client_survives_a_replaced_file(hass, aioclient_mock):
    cloud = FakeCloud()
    aioclient_mock.get("https://map.invalid/x", text=encrypt(frame(), "new"))
    client = vm.VacuumMapClient(hass, lambda: cloud, "d", MODEL)
    with pytest.raises(vm.VacuumMapError):
        await client.async_update()
    cloud.frames = [{"time": 11, "value": json.dumps([frame(1, "P")])}]
    assert (await client.async_update())["robot"] == [100, 100, 90]
    assert aioclient_mock.call_count == 1


async def test_client_falls_back_to_the_old_url_api(hass, aioclient_mock):
    cloud = FakeCloud()
    cloud.async_request_api.side_effect = [{"code": -8}, {"result": {"url": "https://map.invalid/x"}}]
    aioclient_mock.get("https://map.invalid/x", text=encrypt(frame(), "abc"))
    await vm.VacuumMapClient(hass, lambda: cloud, "d", MODEL).async_update()
    assert [c.args[0] for c in cloud.async_request_api.await_args_list] == list(vm.VacuumMapClient.URL_APIS)


def make_sensor(hass, paused=False, store=None):
    device = SimpleNamespace(
        cloud=None, did="d", model=MODEL, unique_id="aa", name="Vacuum",
        hass_device_info=None, cloud_paused=paused,
    )
    sensor = VacuumMapSensor(hass, device, store)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()
    return sensor


async def test_sensor_polls_often_only_while_moving(hass):
    sensor = make_sensor(hass)
    sensor.coordinator.async_request_refresh = AsyncMock()
    assert sensor.coordinator.update_interval == IDLE_INTERVAL >= timedelta(minutes=5)
    for moving, interval, calls in (
        (True, MOVING_INTERVAL, 1), (True, MOVING_INTERVAL, 1), (False, IDLE_INTERVAL, 2),
    ):
        sensor.set_moving(moving)
        await hass.async_block_till_done()
        assert sensor.coordinator.update_interval == interval
        assert sensor.coordinator.async_request_refresh.await_count == calls


async def test_sensor_state_and_outage_without_details(hass, caplog):
    sensor = make_sensor(hass)
    data = {"robot": [1, 2, 3], "path": [], "room_name": "кухня", "segment_id": 2, "room_id": "7", "charger": None,
            "active_segments": [2], "rooms": []}
    with patch.object(sensor.client, "async_update", AsyncMock(return_value=data)):
        await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    assert sensor.native_value == "кухня" and sensor.available
    assert set(sensor.extra_state_attributes) == sensor._unrecorded_attributes
    error = aiohttp.ClientConnectionError("https://host/?secret=1")
    with patch.object(sensor.client, "async_update", AsyncMock(side_effect=error)):
        await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    assert not sensor.available and "secret" not in caplog.text


async def test_sensor_does_not_ask_a_paused_cloud(hass):
    sensor = make_sensor(hass, paused=True)
    with patch.object(sensor.client, "async_update", AsyncMock()) as update:
        await sensor.coordinator.async_refresh()
    update.assert_not_awaited()


@pytest.mark.parametrize("status,moving", [
    ("Sweeping", True), ("Go Charging", True), ("Charging", False), ("Idle", False),
])
async def test_vacuum_status_drives_the_sensor_at_once(make_device, load_miot_spec, status, moving):
    from custom_components.xiaomi_miot.vacuum import MiotXiaomiVacuumEntity

    spec = load_miot_spec(f"{MODEL}.json")
    device = make_device(spec, model=MODEL)
    entity = MiotXiaomiVacuumEntity({"device": device, "name": "Vacuum"}, spec.get_service("vacuum"))
    entity._map_sensor = SimpleNamespace(set_moving=MagicMock())
    prop = entity._prop_status
    values = prop.list_search(status)
    assert values, [v.get("description") for v in prop.value_list]
    entity._vars["is_main_entity"] = True
    device.props[prop.full_name] = values[0]
    device.available = True
    with patch.object(device, "update_main_status", AsyncMock()), \
         patch.object(entity, "async_update_for_main_entity", AsyncMock()), \
         patch.object(entity, "async_write_ha_state", MagicMock()):
        await entity.async_update()
    entity._map_sensor.set_moving.assert_called_with(moving)
