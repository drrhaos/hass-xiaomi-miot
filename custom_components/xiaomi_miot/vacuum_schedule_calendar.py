"""The timers of a vacuum as a calendar, see `core/vacuum_schedule.py`."""
from datetime import timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .core.vacuum_schedule import next_run, runs_between, parse_schedule

INTERVAL = timedelta(minutes=1)
# A timer has only the start. This is the size of an event, not a forecast.
EVENT_DURATION = timedelta(minutes=30)


class VacuumScheduleCalendar(CalendarEntity):
    """It asks nothing by itself: the timers are already in the polls of the device."""
    _attr_icon = 'mdi:calendar-clock'
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({'timers'})

    def __init__(self, device, store, timers_key, zone_key, rooms_getter):
        self.device = device
        self._store = store
        self._timers_key = timers_key
        self._zone_key = zone_key
        self._rooms_getter = rooms_getter
        self._timers = []
        self._tz = None
        self._written = None
        self._attr_available = False
        self._attr_unique_id = f'{device.unique_id}-vacuum-schedule'
        self._attr_name = f'{device.name} Cleaning Schedule'
        self._attr_device_info = device.hass_device_info
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(self.hass, self._async_refresh, INTERVAL))
        await self._async_refresh()

    @property
    def event(self) -> CalendarEvent | None:
        """The current or the next cleaning. Home Assistant also asks for it when one ends."""
        now = dt_util.utcnow()
        # A weekly timer can be exactly 7 days ahead.
        return next(iter(self._events(now, now + timedelta(days=8))), None)

    async def async_get_events(self, hass, start_date, end_date) -> list[CalendarEvent]:
        return self._events(start_date, end_date)

    def _events(self, start, end) -> list[CalendarEvent]:
        """Also the events that have begun before `start`, but are not over yet."""
        events = [
            CalendarEvent(
                start=run,
                end=run + EVENT_DURATION,
                summary=', '.join(timer['rooms']) if 'rooms' in timer else 'All rooms',
                description=f"Suction level: {timer['suction_level']}, water volume: {timer['water_volume']}",
            )
            for timer in self._timers
            for run in runs_between(timer, start - EVENT_DURATION, end, self._tz)
        ]
        return sorted(events, key=lambda e: e.start)

    async def _async_refresh(self, _=None):
        raw = self.device.props.get(self._timers_key)
        received = isinstance(raw, str)
        if received:
            await self._store.async_update(schedule={
                'timers': raw, 'time_zone': self.device.props.get(self._zone_key),
            })
        data = (await self._store.async_load()).get('schedule')
        if not isinstance(data, dict) or not isinstance(data.get('timers'), str):
            return
        zone = data.get('time_zone')
        tz = await dt_util.async_get_time_zone(zone) if zone and isinstance(zone, str) else None
        self._tz = tz or dt_util.get_default_time_zone()
        now = dt_util.utcnow().astimezone(self._tz)
        names = {r['segment_id']: r['name'] for r in self._rooms_getter() or []}
        timers = parse_schedule(data['timers'])
        for timer in timers:
            if 'time' not in timer:
                continue
            run = next_run(timer, now)
            timer['next'] = run.isoformat() if run else None
            if timer['segments'] is not None:
                timer['rooms'] = [names.get(s) or f'Room {s}' for s in timer['segments']]
        self._timers = timers
        self._attr_available = True
        self._attr_extra_state_attributes = {
            # Also the timers without a known day, which can not be events.
            'timers': timers,
            'time_zone': str(now.tzinfo),
            'source': 'device' if received and self.device.available else 'stored',
        }
        written = (self.event, self._attr_extra_state_attributes)
        if written != self._written:
            self._written = written
            self.async_write_ha_state()
