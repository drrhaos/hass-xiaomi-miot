"""The next cleaning and all the timers of a vacuum, see `core/vacuum_schedule.py`."""
from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .core.vacuum_schedule import next_run, parse_schedule

INTERVAL = timedelta(minutes=1)


class VacuumScheduleSensor(SensorEntity):
    """It asks nothing by itself: the timers are already in the polls of the device."""
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = 'mdi:calendar-clock'
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({'timers'})

    def __init__(self, device, store, timers_key, zone_key, rooms_getter):
        self.device = device
        self._store = store
        self._timers_key = timers_key
        self._zone_key = zone_key
        self._rooms_getter = rooms_getter
        self._written = None
        self._attr_available = False
        self._attr_unique_id = f'{device.unique_id}-vacuum-schedule'
        self._attr_name = f'{device.name} Cleaning Schedule'
        self._attr_device_info = device.hass_device_info
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(self.hass, self._async_refresh, INTERVAL))
        await self._async_refresh()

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
        now = dt_util.utcnow().astimezone(tz or dt_util.get_default_time_zone())
        names = {r['segment_id']: r['name'] for r in self._rooms_getter() or []}
        timers = parse_schedule(data['timers'])
        runs = []
        for timer in timers:
            if 'time' not in timer:
                continue
            if run := next_run(timer, now):
                runs.append(run)
            timer['next'] = run.isoformat() if run else None
            if timer['segments'] is not None:
                timer['rooms'] = [names.get(s) or f'Room {s}' for s in timer['segments']]
        self._attr_available = True
        self._attr_native_value = min(runs) if runs else None
        self._attr_extra_state_attributes = {
            'timers': timers,
            'time_zone': str(now.tzinfo),
            'source': 'device' if received and self.device.available else 'stored',
        }
        written = (self._attr_native_value, self._attr_extra_state_attributes)
        if written != self._written:
            self._written = written
            self.async_write_ha_state()
