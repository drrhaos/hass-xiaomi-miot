from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE

from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.vacuum_schedule import next_run, parse_schedule
from custom_components.xiaomi_miot.core.vacuum_store import VacuumStore
from custom_components.xiaomi_miot.vacuum import MiotXiaomiVacuumEntity
from custom_components.xiaomi_miot.vacuum_schedule_sensor import VacuumScheduleSensor

MODEL = "xiaomi.vacuum.d103cn"
ALMOST_DAILY = "1-1-09:20-1101111-1-2-1-5-1,2,9"
WEEKLY = "2-1-10:45-0010000-1-2-1-5-9,1,4"
ZONE = ZoneInfo("Asia/Tokyo")  # without daylight saving, not the zone of the tests
MONDAY = datetime(2026, 12, 7, 9, 19, tzinfo=ZONE)


def test_fields_and_days_from_sunday():
    first, second = parse_schedule(f"{WEEKLY};{ALMOST_DAILY};")
    assert first == {
        "id": 1, "state": "enabled", "time": "09:20", "once": False, "map_id": 2,
        "days": ["sun", "mon", "wed", "thu", "fri", "sat"],
        "suction_level": 1, "water_volume": 5, "segments": [1, 2, 9],
    }
    assert second["days"] == ["tue"] and second["segments"] == [9, 1, 4]


def test_other_values():
    assert parse_schedule("") == parse_schedule(";") == []
    timer, = parse_schedule("7-0-8:05-10-0-1-0-1-0")
    assert (timer["time"], timer["days"], timer["once"], timer["segments"]) == ("08:05", ["fri"], True, None)
    states = [parse_schedule(f"1-{s}-09:20-1111111-1-2-1-5-3")[0]["state"] for s in "0123"]
    assert states == ["disabled", "enabled", "enabled", "invalid"]


@pytest.mark.parametrize("text", [
    "secret", "1-9-09:20-1101111-1-2-1-5-3", "1-1-24:00-1101111-1-2-1-5-3", "1-1-09:20-1112101-1-2-1-5-3",
    "1-1-09:20-11011111-1-2-1-5-3", "1-1-09:20-1101111-5-2-1-5-3", "1-1-09:20-1101111-1-2-1-5-a",
    "1-1-09:20-1101111-1-2-1-5", f"{ALMOST_DAILY}-1", "1-1-09:20-1101111-1-2-1-5-",
])
def test_unknown_timer_is_a_problem_and_does_not_hide_the_others(text):
    assert parse_schedule(f"{text};{WEEKLY}")[1] == {"state": "unknown_format"}
    assert parse_schedule(f"{text};{WEEKLY}")[0]["id"] == 2


def test_next_run():
    daily, weekly = parse_schedule(f"{ALMOST_DAILY};{WEEKLY}")
    assert next_run(daily, MONDAY) == MONDAY + timedelta(minutes=1)
    # It has started: Tuesday is skipped, the next one is on Wednesday.
    assert next_run(daily, MONDAY + timedelta(minutes=1)) == datetime(2026, 12, 9, 9, 20, tzinfo=ZONE)
    assert next_run(weekly, MONDAY) == datetime(2026, 12, 8, 10, 45, tzinfo=ZONE)
    # The only day is today, but its time is over.
    late = datetime(2026, 12, 8, 10, 45, tzinfo=ZONE)
    assert next_run(weekly, late) == late + timedelta(days=7)


@pytest.mark.parametrize("text", [
    ALMOST_DAILY.replace("1-1-", "1-0-", 1), ALMOST_DAILY.replace("1-1-", "1-3-", 1),
    "1-1-09:20-0000000-1-2-1-5-3", "1-1-09:20-1111111-0-2-1-5-3",
])
def test_no_next_run_without_a_known_day(text):
    assert next_run(parse_schedule(text)[0], MONDAY) is None


def make_sensor(hass, raw=None, store=None, zone="Asia/Tokyo"):
    device = SimpleNamespace(
        unique_id="aa", name="Vacuum", hass_device_info=None, available=True,
        props={} if raw is None else {"t": raw, "z": zone},
    )
    rooms = [{"segment_id": 1, "name": "Kitchen"}, {"segment_id": 2, "name": None}]
    sensor = VacuumScheduleSensor(device, store or VacuumStore(hass, "d"), "t", "z", lambda: rooms)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()
    return sensor


async def test_sensor(hass, freezer):
    freezer.move_to(MONDAY)
    sensor = make_sensor(hass, f"{ALMOST_DAILY};{WEEKLY};bad-secret")
    await sensor._async_refresh()
    attrs = sensor.extra_state_attributes
    assert sensor.available and sensor.native_value == MONDAY + timedelta(minutes=1)
    assert attrs["source"] == "device" and attrs["time_zone"] == "Asia/Tokyo"
    assert attrs["timers"][0]["rooms"] == ["Kitchen", "Room 2", "Room 9"]
    assert attrs["timers"][2] == {"state": "unknown_format"} and "secret" not in str(attrs)

    # Only a change is written, the next cleaning is updated without a new answer.
    await sensor._async_refresh()
    assert sensor.async_write_ha_state.call_count == 1
    freezer.move_to(MONDAY + timedelta(minutes=1))
    await sensor._async_refresh()
    assert sensor.native_value == datetime(2026, 12, 8, 10, 45, tzinfo=ZONE)
    assert sensor.async_write_ha_state.call_count == 2


async def test_stored_schedule_after_a_restart_and_deleted_timers(hass, hass_storage, freezer):
    freezer.move_to(MONDAY)
    await make_sensor(hass, ALMOST_DAILY)._async_refresh()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()

    sensor = make_sensor(hass)  # no answer yet
    await sensor._async_refresh()
    assert sensor.native_value == MONDAY + timedelta(minutes=1)
    assert sensor.extra_state_attributes["source"] == "stored"

    sensor.device.props.update(t="", z="Asia/Tokyo")
    await sensor._async_refresh()
    assert sensor.available and sensor.native_value is None
    assert sensor.extra_state_attributes["timers"] == []


async def test_lost_vacuum_is_shown_as_stored(hass):
    sensor = make_sensor(hass, ALMOST_DAILY)
    sensor.device.available = False
    await sensor._async_refresh()
    assert sensor.extra_state_attributes["source"] == "stored"


async def test_nothing_is_known_and_wrong_file(hass):
    sensor = make_sensor(hass)
    await sensor._async_refresh()
    assert not sensor.available
    for wrong in ([], {"timers": 5}):
        await sensor._store.async_update(schedule=wrong)
        await sensor._async_refresh()
        assert not sensor.available


@pytest.mark.parametrize("zone", [None, "", "wrong/zone", 5])
async def test_unknown_zone_is_the_zone_of_home_assistant(hass, zone):
    await hass.config.async_set_time_zone("Europe/Paris")
    sensor = make_sensor(hass, ALMOST_DAILY, zone=zone)
    await sensor._async_refresh()
    assert sensor.extra_state_attributes["time_zone"] == "Europe/Paris"


async def test_vacuum_adds_the_sensor_once_and_polls_the_timers(hass, make_device, load_miot_spec):
    spec = load_miot_spec(f"{MODEL}.json")
    device = make_device(spec, model=MODEL, customizes=DEVICE_CUSTOMIZES[MODEL])
    entity = MiotXiaomiVacuumEntity({"device": device, "name": "Vacuum"}, spec.get_service("vacuum"))
    entity.setup_schedule_sensor()  # the platform is not ready yet
    add = device.entry.adders["sensor"] = MagicMock()
    entity.setup_schedule_sensor()
    entity.setup_schedule_sensor()
    add.assert_called_once()
    sensor = add.call_args.args[0][0]
    assert sensor._rooms_getter() == []
    assert {sensor._timers_key, sensor._zone_key} <= set(device.miot_mapping())
    with patch.object(sensor, "_async_refresh", AsyncMock()) as refresh:
        sensor.hass = hass
        await sensor.async_added_to_hass()
        refresh.assert_awaited_once()
    sensor._call_on_remove_callbacks()
