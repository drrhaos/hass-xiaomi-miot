"""Timers of Dreame-made Xiaomi vacuums, read only.

The fields are taken from
https://github.com/Tasshack/dreame-vacuum
Copyright (c) 2022 Tasshack, MIT License.
"""
import re
from datetime import datetime, time, timedelta, timezone, tzinfo

# From left to right, checked with a timer in the Mi Home app.
DAYS = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')
STATES = {'0': 'disabled', '1': 'enabled', '2': 'enabled', '3': 'invalid'}
TIME_RE = re.compile(r'([01]?\d|2[0-3]):([0-5]\d)')


def _parse_timer(text: str) -> dict:
    # More fields can mean something that changes the timer, so it is not guessed.
    tid, state, at, days, repeat, map_id, suction, water, rooms = text.split('-')
    hour, minute = map(int, TIME_RE.fullmatch(at).groups())
    if not re.fullmatch('[01]{1,7}', days) or repeat not in ('0', '1'):
        raise ValueError
    return {
        'id': int(tid),
        'state': STATES[state],
        'time': f'{hour:02}:{minute:02}',
        'days': [d for d, on in zip(DAYS, days.zfill(7)) if on == '1'],
        'once': repeat == '0',
        'map_id': int(map_id),
        'suction_level': int(suction),
        'water_volume': int(water),
        # None is the whole map.
        'segments': None if rooms == '0' else [int(r) for r in rooms.split(',')],
    }


def parse_schedule(raw: str) -> list:
    """An unknown timer is kept as a problem, not skipped."""
    timers = []
    for text in raw.split(';'):
        if not text.strip():
            continue
        try:
            timers.append(_parse_timer(text.strip()))
        except (ValueError, KeyError, AttributeError):
            timers.append({'state': 'unknown_format'})
    return sorted(timers, key=lambda t: (t.get('time') or '99', t.get('id') or 0))


def runs_between(timer: dict, start: datetime, end: datetime, tz: tzinfo) -> list:
    """The runs after `start` and before `end`, in UTC. `tz` is the time zone of the vacuum.

    UTC, because a local time can be skipped or repeated when the clocks change.
    The day of a one-time timer is unknown.
    """
    if timer['state'] != 'enabled' or timer['once']:
        return []
    at = time.fromisoformat(timer['time'])
    day, last = start.astimezone(tz).date(), end.astimezone(tz).date()
    runs = []
    while day <= last:
        if DAYS[day.isoweekday() % 7] in timer['days']:
            run = datetime.combine(day, at, tz).astimezone(timezone.utc)
            if start < run < end:
                runs.append(run)
        day += timedelta(days=1)
    return runs


def next_run(timer: dict, now: datetime) -> datetime | None:
    """`now` is in the time zone of the vacuum."""
    # A weekly timer can be exactly 7 days ahead.
    runs = runs_between(timer, now, now + timedelta(days=8), now.tzinfo)
    return runs[0].astimezone(now.tzinfo) if runs else None
