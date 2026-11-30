"""The stored map and rooms, all the maps here are synthetic."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.xiaomi_miot.core import vacuum_map as vm
from custom_components.xiaomi_miot.core.vacuum_store import SAVE_DELAY, VacuumStore

from .test_vacuum_map import MODEL, FakeCloud, encrypt, frame, make_sensor, rooms

KEY = "xiaomi_miot/vacuum-d.json"
ROOMS = [
    {"segment_id": 2, "room_id": "777", "name": "кухня"},
    {"segment_id": 4, "room_id": None, "name": None},
]


async def async_flush(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SAVE_DELAY + 5))
    await hass.async_block_till_done()


def item(time, raw):
    return {"time": time, "value": json.dumps([raw])}


def make_client(hass, cloud):
    return vm.VacuumMapClient(hass, lambda: cloud, "d", MODEL, VacuumStore(hass, "d"))


@pytest.fixture
async def cloud(hass, aioclient_mock):
    aioclient_mock.get("https://map.invalid/x", text=encrypt(frame(rism=rooms(), tr="S0,0L500,0"), "abc"))
    return FakeCloud()


async def test_offline_start_after_a_restart(hass, hass_storage, cloud):
    await make_client(hass, cloud).async_update()
    await async_flush(hass)
    # Nothing about the cleaning, neither the key nor the name of the map file.
    assert set(hass_storage[KEY]["data"]["map"]) == {"rooms", "charger"}
    assert "abc" not in json.dumps({**hass_storage[KEY]["data"]["map"], "rooms": ""})

    sensor = make_sensor(hass, paused=True, store=VacuumStore(hass, "d"))
    with patch.object(sensor.client, "async_update", AsyncMock()) as update:
        await sensor.coordinator.async_refresh()
    update.assert_not_awaited()
    sensor._handle_coordinator_update()
    attrs = sensor.extra_state_attributes
    assert sensor.available and sensor.native_value is None
    assert attrs["source"] == "stored" and attrs["rooms"] == ROOMS and attrs["charger"] == [0, 0, 0]
    assert set(attrs) == sensor._unrecorded_attributes
    # A room can be found again as soon as there is any position.
    assert sensor.client.map.segment_at(900, 100) == 4


async def test_old_position_is_not_shown_as_the_current_one(hass, cloud, caplog):
    sensor = make_sensor(hass, store=VacuumStore(hass, "d"))
    sensor.device.cloud = cloud
    cloud.frames = [item(11, frame(1, "P", sa=[[2, 1]], tr="l0,500"))]
    await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    attrs = sensor.extra_state_attributes
    assert attrs["source"] == "cloud" and attrs["robot"] and attrs["path"] and attrs["active_segments"] == [2]

    sensor.device.cloud_paused = True
    for _ in range(3):
        await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    attrs = sensor.extra_state_attributes
    assert sensor.available and attrs["source"] == "stored" and attrs["rooms"] == ROOMS
    assert (attrs["robot"], attrs["path"], attrs["active_segments"], sensor.native_value) == (None, [], None, None)
    assert caplog.text.count("Use the stored vacuum map") == 1

    sensor.device.cloud_paused = False
    await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    assert sensor.extra_state_attributes["source"] == "cloud" and sensor.extra_state_attributes["robot"]


async def test_stored_rooms_are_not_an_answer_of_the_cloud(hass, hass_storage, cloud):
    await make_client(hass, cloud).async_update()
    await async_flush(hass)
    cloud.objects, cloud.frames = [], []
    sensor = make_sensor(hass, store=VacuumStore(hass, "d"))
    sensor.device.cloud = cloud
    await sensor.coordinator.async_refresh()
    sensor._handle_coordinator_update()
    assert sensor.extra_state_attributes["source"] == "stored"


async def test_only_changes_are_written(hass, cloud):
    client = make_client(hass, cloud)
    with patch.object(client.store._store, "async_delay_save") as save:
        await client.async_update()
        assert save.call_count == 1
        # Driving, the same rooms in another frame, a small move of the charger.
        cloud.frames = [item(11, frame(1, "P", robot=(900, 100, 5), tr="l0,500"))]
        await client.async_update()
        cloud.frames = [item(12, frame(2, "I", rism=rooms(frame_id=7, robot=(1, 2, 3))))]
        await client.async_update()
        cloud.frames = [item(13, frame(3, "P", charger=(vm.CHARGER_STEP - 1, 0, 90)))]
        await client.async_update()
        assert save.call_count == 1
        # The charger is in another place.
        cloud.frames = [item(14, frame(4, "P", charger=(vm.CHARGER_STEP, 0, 90)))]
        await client.async_update()
        assert save.call_count == 2
        # Another map.
        cloud.frames = [item(15, frame(5, "I", rism=frame(cells=bytes([2] * 20), width=20, seg_inf={"2": {}})))]
        await client.async_update()
        assert save.call_count == 3
        assert save.call_args.args[0]()["map"] == client.map.stored()


@pytest.mark.parametrize("data", [
    [], {"map": []}, {"map": {}}, {"map": {"rooms": 5}}, {"map": {"rooms": "broken-secret"}},
    {"map": {"rooms": None, "charger": ["x", 1]}},
])
async def test_bad_file_is_ignored_and_replaced(hass, hass_storage, cloud, caplog, data):
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": data}
    client = make_client(hass, cloud)
    assert await client.async_stored() is None
    assert (await client.async_update())["rooms"] == ROOMS
    await async_flush(hass)
    assert hass_storage[KEY]["data"]["map"] == client.map.stored()
    own = [r.getMessage() for r in caplog.records if r.name.startswith("custom_components.")]
    assert "broken-secret" not in "".join(own)


async def test_unreadable_file(hass, caplog):
    store = VacuumStore(hass, "d")
    with patch.object(store._store, "async_load", side_effect=ValueError("secret")):
        assert await store.async_load() == {}
    assert "Can not read" in caplog.text and "secret" not in caplog.text


async def test_map_and_rooms_do_not_replace_each_other(hass, hass_storage):
    store = VacuumStore(hass, "d")
    assert store._store._private and store._store._atomic_writes
    assert await store.async_update(map={"rooms": "x"})
    assert await store.async_update(rooms={"1": "Hall"})
    assert not await store.async_update(rooms={"1": "Hall"})
    # It is not lost if Home Assistant is stopped before the delay.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert hass_storage[KEY]["data"] == {"map": {"rooms": "x"}, "rooms": {"1": "Hall"}}
