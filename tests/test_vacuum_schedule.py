import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import EntityComponent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_miot import DOMAIN, calendar as calendar_platform
from custom_components.xiaomi_miot.core.const import SUPPORTED_DOMAINS
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.hass_entry import HassEntry
from custom_components.xiaomi_miot.core.vacuum_schedule import next_run, parse_schedule, runs_between
from custom_components.xiaomi_miot.core.vacuum_store import VacuumStore
from custom_components.xiaomi_miot.vacuum import MiotXiaomiVacuumEntity
from custom_components.xiaomi_miot.vacuum_schedule_calendar import VacuumScheduleCalendar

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


def make_calendar(hass, raw=None, store=None, zone="Asia/Tokyo"):
    device = SimpleNamespace(
        unique_id="aa", name="Vacuum", hass_device_info=None, available=True,
        props={} if raw is None else {"t": raw, "z": zone},
    )
    rooms = [{"segment_id": 1, "name": "Kitchen"}, {"segment_id": 2, "name": None}]
    calendar = VacuumScheduleCalendar(device, store or VacuumStore(hass, "d"), "t", "z", lambda: rooms)
    calendar.hass = hass
    calendar.async_write_ha_state = MagicMock()
    return calendar


async def test_sensor(hass, freezer):
    freezer.move_to(MONDAY)
    calendar = make_calendar(hass, f"{ALMOST_DAILY};{WEEKLY};bad-secret")
    await calendar._async_refresh()
    attrs = calendar.extra_state_attributes
    assert calendar.available and calendar.event.start == MONDAY + timedelta(minutes=1)
    assert attrs["source"] == "device" and attrs["time_zone"] == "Asia/Tokyo"
    assert attrs["timers"][0]["rooms"] == ["Kitchen", "Room 2", "Room 9"]
    assert attrs["timers"][2] == {"state": "unknown_format"} and "secret" not in str(attrs)

    # Only a change is written, the next cleaning is updated without a new answer.
    await calendar._async_refresh()
    assert calendar.async_write_ha_state.call_count == 1
    freezer.move_to(MONDAY + timedelta(minutes=31))  # the event of 09:20 is over
    await calendar._async_refresh()
    assert calendar.event.start == datetime(2026, 12, 8, 10, 45, tzinfo=ZONE)
    assert calendar.async_write_ha_state.call_count == 2


async def test_week_of_events(hass):
    disabled, once = "3-0-07:00-1111111-1-2-1-5-1", "4-1-08:00-1111111-0-2-1-5-1"
    whole_map = "5-1-18:00-1000000-1-2-1-5-0"
    calendar = make_calendar(hass, ";".join([WEEKLY, ALMOST_DAILY, disabled, once, whole_map, "bad"]))
    assert await calendar.async_get_events(hass, MONDAY, MONDAY + timedelta(days=7)) == []
    await calendar._async_refresh()
    start = datetime(2026, 12, 6, tzinfo=ZONE)
    events = await calendar.async_get_events(hass, start, start + timedelta(days=7))
    assert [(e.start.astimezone(ZONE).strftime("%a %H:%M"), e.summary) for e in events] == [
        ("Sun 09:20", "Kitchen, Room 2, Room 9"), ("Sun 18:00", "All rooms"),
        ("Mon 09:20", "Kitchen, Room 2, Room 9"), ("Tue 10:45", "Room 9, Kitchen, Room 4"),
        ("Wed 09:20", "Kitchen, Room 2, Room 9"), ("Thu 09:20", "Kitchen, Room 2, Room 9"),
        ("Fri 09:20", "Kitchen, Room 2, Room 9"), ("Sat 09:20", "Kitchen, Room 2, Room 9"),
    ]
    # The timers that are not events are still listed.
    assert len(calendar.extra_state_attributes["timers"]) == 6


async def test_range_includes_an_event_that_is_not_over(hass):
    calendar = make_calendar(hass, ALMOST_DAILY)
    await calendar._async_refresh()
    run = MONDAY + timedelta(minutes=1)
    for start, end, count in ((0, 1, 1), (29, 40, 1), (30, 40, 0), (-10, 0, 0)):
        events = await calendar.async_get_events(
            hass, run + timedelta(minutes=start), run + timedelta(minutes=end))
        assert len(events) == count


async def test_clock_changes(hass):
    zone = ZoneInfo("Europe/Paris")
    timer, = parse_schedule("1-1-02:45-1111111-1-2-1-5-0")
    calendar = make_calendar(hass, "1-1-02:45-1111111-1-2-1-5-0", zone="Europe/Paris")
    await calendar._async_refresh()
    for day in (datetime(2026, 3, 29, tzinfo=zone), datetime(2026, 10, 25, tzinfo=zone)):
        end = day + timedelta(days=1)
        assert len(runs_between(timer, day, end, zone)) == 1
        event, = await calendar.async_get_events(hass, day, end)
        assert event.end - event.start == timedelta(minutes=30)
    # The local time is the same before and after the change.
    runs = runs_between(timer, datetime(2026, 3, 28, tzinfo=zone), datetime(2026, 3, 31, tzinfo=zone), zone)
    assert [r.astimezone(zone).strftime("%H:%M") for r in runs] == ["02:45", "03:45", "02:45"]


async def test_calendar_state_and_service(hass, freezer):
    """In Home Assistant itself, as the calendar panel and card use it."""
    freezer.move_to(MONDAY)
    calendar = make_calendar(hass, f"{ALMOST_DAILY};{WEEKLY}")
    del calendar.async_write_ha_state
    component = EntityComponent(logging.getLogger(__name__), "calendar", hass)
    await component.async_add_entities([calendar])
    state = hass.states.get(calendar.entity_id)
    assert calendar.entity_id == "calendar.vacuum_cleaning_schedule"
    assert state.state == "off" and state.attributes["message"] == "Kitchen, Room 2, Room 9"
    freezer.move_to(MONDAY + timedelta(minutes=1))
    calendar.async_write_ha_state()
    assert hass.states.get(calendar.entity_id).state == "on"
    freezer.move_to(MONDAY + timedelta(minutes=31))
    calendar.async_write_ha_state()
    state = hass.states.get(calendar.entity_id)
    assert state.state == "off" and state.attributes["message"] == "Room 9, Kitchen, Room 4"
    await calendar.async_remove()


async def test_stored_schedule_after_a_restart_and_deleted_timers(hass, hass_storage, freezer):
    freezer.move_to(MONDAY)
    await make_calendar(hass, ALMOST_DAILY)._async_refresh()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()

    calendar = make_calendar(hass)  # no answer yet
    await calendar._async_refresh()
    assert calendar.event.start == MONDAY + timedelta(minutes=1)
    assert calendar.extra_state_attributes["source"] == "stored"

    calendar.device.props.update(t="", z="Asia/Tokyo")
    await calendar._async_refresh()
    assert calendar.available and calendar.event is None
    assert calendar.extra_state_attributes["timers"] == []


async def test_lost_vacuum_is_shown_as_stored(hass):
    calendar = make_calendar(hass, ALMOST_DAILY)
    calendar.device.available = False
    await calendar._async_refresh()
    assert calendar.extra_state_attributes["source"] == "stored"


async def test_nothing_is_known_and_wrong_file(hass):
    calendar = make_calendar(hass)
    await calendar._async_refresh()
    assert not calendar.available
    for wrong in ([], {"timers": 5}):
        await calendar._store.async_update(schedule=wrong)
        await calendar._async_refresh()
        assert not calendar.available


@pytest.mark.parametrize("zone", [None, "", "wrong/zone", 5])
async def test_unknown_zone_is_the_zone_of_home_assistant(hass, zone):
    await hass.config.async_set_time_zone("Europe/Paris")
    calendar = make_calendar(hass, ALMOST_DAILY, zone=zone)
    await calendar._async_refresh()
    assert calendar.extra_state_attributes["time_zone"] == "Europe/Paris"


async def test_vacuum_adds_the_sensor_once_and_polls_the_timers(hass, make_device, load_miot_spec):
    spec = load_miot_spec(f"{MODEL}.json")
    device = make_device(spec, model=MODEL, customizes=DEVICE_CUSTOMIZES[MODEL])
    entity = MiotXiaomiVacuumEntity({"device": device, "name": "Vacuum"}, spec.get_service("vacuum"))
    ent_reg = er.async_get(hass)
    old = ent_reg.async_get_or_create("sensor", "xiaomi_miot", f"{device.unique_id}-vacuum-schedule")
    entity.setup_schedule_calendar()  # the platform is not ready yet
    add = device.entry.adders["calendar"] = MagicMock()
    entity.setup_schedule_calendar()
    entity.setup_schedule_calendar()
    add.assert_called_once()
    assert not ent_reg.async_get(old.entity_id)  # replaced by the calendar
    calendar = add.call_args.args[0][0]
    assert calendar._rooms_getter() == []
    assert {calendar._timers_key, calendar._zone_key} <= set(device.miot_mapping())
    with patch.object(calendar, "_async_refresh", AsyncMock()) as refresh:
        calendar.hass = hass
        await calendar.async_added_to_hass()
        refresh.assert_awaited_once()
    calendar._call_on_remove_callbacks()


async def test_platform_gives_the_adder_to_the_vacuum(hass):
    assert "calendar" in SUPPORTED_DOMAINS
    entry, add = MockConfigEntry(domain=DOMAIN), MagicMock()
    try:
        await calendar_platform.async_setup_entry(hass, entry, add)
        assert HassEntry.ALL[entry.entry_id].adders["calendar"] is add
    finally:
        HassEntry.ALL.pop(entry.entry_id, None)
