"""Robot position, rooms and path from the map of Dreame-made Xiaomi vacuums.

Only what is needed to show the robot on a floor plan is decoded, the map is
never rendered, so no numpy or pillow is required.

The frame format, the path syntax and the model key are taken from
https://github.com/Tasshack/dreame-vacuum
Copyright (c) 2022 Tasshack, MIT License.
"""
import base64
import hashlib
import json
import logging
import re
import struct
import zlib
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# Initialization vectors of the models with encrypted map files.
MAP_IVS = {
    'xiaomi.vacuum.d103cn': 'OFULk9To37qRdXY3',
}

HEADER = struct.Struct('<hhB11h')
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
UNKNOWN = 32767
SEGMENT_MASK = 0x3F
SEARCH_RADIUS = 6  # cells around the robot, it can be drawn next to a wall
CHARGER_STEP = 200  # mm, smaller moves of the charger are not stored
PATH_STEP = 120  # mm between the points to keep
PATH_LIMIT = 800
PATH_RE = re.compile(r'([MWSLl])(-?\d+),(-?\d+)')


class VacuumMapError(Exception):
    """The map can not be read or decoded."""


@dataclass
class Frame:
    map_id: int
    frame_id: int
    is_full: bool
    robot: tuple | None
    charger: tuple | None
    grid: int
    width: int
    height: int
    left: int
    top: int
    cells: bytes = b''
    data: dict = field(default_factory=dict)


def _position(x, y, angle):
    return None if UNKNOWN in (x, y) else (x, y, angle % 360)


def decode_frame(raw: str, iv: str | None = None) -> Frame:
    """Decode a full (I) or partial (P) frame, `raw` can have `,key` at the end."""
    try:
        text, _, key = raw.strip().partition(',')
        text = text.replace('_', '/').replace('-', '+')
        buf = base64.b64decode(text + '=' * (-len(text) % 4))
        if key:
            if not iv:
                raise VacuumMapError('No key for this model')
            aes_key = hashlib.sha256(key.encode()).hexdigest()[:32].encode()
            decryptor = Cipher(algorithms.AES(aes_key), modes.CBC(iv.encode())).decryptor()
            buf = decryptor.update(buf) + decryptor.finalize()
        inflater = zlib.decompressobj()
        buf = inflater.decompress(buf, MAX_FRAME_BYTES)
        if inflater.unconsumed_tail:
            raise VacuumMapError('Frame is too big')
        (
            map_id, frame_id, frame_type, rx, ry, ra, cx, cy, ca,
            grid, width, height, left, top,
        ) = HEADER.unpack_from(buf)
        end = HEADER.size + width * height
        if width < 0 or height < 0 or len(buf) < end:
            raise VacuumMapError('Wrong frame size')
        data = json.loads(buf[end:] or b'{}')
    except VacuumMapError:
        raise
    except (ValueError, TypeError, zlib.error, struct.error) as exc:
        # Only the type: a message can contain a part of the map.
        raise VacuumMapError(f'Can not decode the frame: {type(exc).__name__}') from None
    return Frame(
        map_id, frame_id, frame_type == ord('I'),
        _position(rx, ry, ra), _position(cx, cy, ca),
        grid, width, height, left, top,
        buf[HEADER.size:end], data if isinstance(data, dict) else {},
    )


def _segment_info(info) -> dict:
    result = {}
    for sid, seg in (info.items() if isinstance(info, dict) else ()):
        name = seg.get('name') or None
        if name:
            try:
                name = base64.b64decode(name, validate=True).decode()
            except ValueError:
                pass
        result[int(sid)] = {'room_id': seg.get('roomID') or None, 'name': name}
    return result


class VacuumMap:
    """The state collected from full and partial frames."""

    def __init__(self, iv: str | None = None):
        self.iv = iv
        self.rooms_frame: Frame | None = None
        self.rooms_raw = None  # changed only together with the rooms, see `_set_rooms`
        self.segments = {}
        self.robot = None
        self.charger = None
        self.path = []  # strokes, each is a list of [x, y]
        self.active_segments = None  # selected for the cleaning, None is unknown
        self._frame_id = None

    def apply(self, raw: str):
        frame = decode_frame(raw, self.iv)
        if frame.is_full:
            self.path = []
        elif self._frame_id is not None and frame.frame_id < self._frame_id:
            self.path = []  # a new cleaning
        elif frame.frame_id == self._frame_id:
            return  # already applied
        connected = self._frame_id is not None and frame.frame_id == self._frame_id + 1
        self._frame_id = frame.frame_id
        self.robot = frame.robot or self.robot
        self.charger = frame.charger or self.charger
        self._add_path(frame.data.get('tr') or '', connected)
        if isinstance(selected := frame.data.get('sa'), list):
            # [[segment id, and the settings of its cleaning], ...]
            self.active_segments = [
                item[0] for item in selected
                if isinstance(item, list) and item and isinstance(item[0], int)
            ]
        if saved := frame.data.get('rism'):
            # The saved map has the rooms, in the same coordinates.
            self._set_rooms(saved)

    def _set_rooms(self, raw):
        rooms = decode_frame(raw, self.iv)
        segments = _segment_info(rooms.data.get('seg_inf'))
        old = self.rooms_frame
        # The same rooms can come in another frame, e.g. with a new robot position.
        if not old or segments != self.segments or any(
            getattr(old, k) != getattr(rooms, k)
            for k in ('map_id', 'grid', 'width', 'height', 'left', 'top', 'cells')
        ):
            self.rooms_raw = raw
        self.rooms_frame = rooms
        self.segments = segments

    def stored(self) -> dict:
        """What does not depend on the current cleaning."""
        return {
            'rooms': self.rooms_raw,
            'charger': list(self.charger) if self.charger else None,
        }

    def restore(self, data: dict):
        if raw := data.get('rooms'):
            if not isinstance(raw, str):
                raise VacuumMapError('Wrong stored rooms')
            self._set_rooms(raw)
        charger = data.get('charger')
        if isinstance(charger, list) and len(charger) == 3 and all(isinstance(v, int) for v in charger):
            self.charger = tuple(charger)

    def _add_path(self, text, connected):
        x = y = 0
        for operator, dx, dy in PATH_RE.findall(text):
            if operator == 'L':
                x, y = x + int(dx), y + int(dy)
            else:
                x, y = int(dx), int(dy)
            # `l` continues the stroke of the previous frame, if none is missed.
            if operator in 'MWS' or (operator == 'l' and not connected) or not self.path:
                self.path.append([[x, y]])
                continue
            stroke = self.path[-1]
            last = stroke[-1]
            if abs(x - last[0]) + abs(y - last[1]) >= PATH_STEP:
                stroke.append([x, y])
        excess = sum(map(len, self.path)) - PATH_LIMIT
        while excess > 0:
            cut = min(excess, len(self.path[0]))
            del self.path[0][:cut]
            if not self.path[0]:
                del self.path[0]
            excess -= cut

    def segment_at(self, x, y) -> int | None:
        frame = self.rooms_frame
        if not frame or frame.grid <= 0:
            return None
        col, row = (x - frame.left) // frame.grid, (y - frame.top) // frame.grid
        best = None
        for dy in range(-SEARCH_RADIUS, SEARCH_RADIUS + 1):
            for dx in range(-SEARCH_RADIUS, SEARCH_RADIUS + 1):
                cx, cy = col + dx, row + dy
                if not (0 <= cx < frame.width and 0 <= cy < frame.height):
                    continue
                sid = frame.cells[cy * frame.width + cx] & SEGMENT_MASK
                distance = dx * dx + dy * dy
                if sid in self.segments and (best is None or distance < best[0]):
                    best = (distance, sid)
        return best[1] if best else None

    def as_dict(self) -> dict:
        sid = self.segment_at(*self.robot[:2]) if self.robot else None
        segment = self.segments.get(sid) or {}
        return {
            'robot': list(self.robot) if self.robot else None,
            'charger': list(self.charger) if self.charger else None,
            'segment_id': sid,
            'room_id': segment.get('room_id'),
            'room_name': segment.get('name') or (f'Room {sid}' if sid else None),
            'active_segments': self.active_segments,
            'path': [list(stroke) for stroke in self.path],
            'rooms': self.rooms(),
        }

    def rooms(self) -> list:
        return [
            {'segment_id': sid, 'room_id': seg['room_id'], 'name': seg['name']}
            for sid, seg in sorted(self.segments.items())
        ]

    def as_stored_dict(self) -> dict:
        """Without the robot and the cleaning: they are unknown while there is no connection."""
        return {
            'robot': None,
            'charger': list(self.charger) if self.charger else None,
            'segment_id': None,
            'room_id': None,
            'room_name': None,
            'active_segments': None,
            'path': [],
            'rooms': self.rooms(),
        }


class VacuumMapClient:
    """Read the map history and the map file from the cloud, read only."""
    KEY_MAP = '6.1'
    KEY_OBJECT = '6.3'
    URL_APIS = ('v2/home/get_interim_file_url_pro', 'v2/home/get_interim_file_url')

    def __init__(self, hass, cloud_getter, did, model, store=None):
        self.hass = hass
        self.store = store
        self._restored = store is None
        self._received = False  # something from the cloud since the start
        self.did = did
        self._cloud_getter = cloud_getter
        self.map = VacuumMap(MAP_IVS.get(model))
        self._object_time = None
        self._frame_time = 0

    async def async_restore(self):
        """Read the stored rooms once, before anything from the cloud."""
        if self._restored:
            return
        self._restored = True
        data = (await self.store.async_load()).get('map')
        if not isinstance(data, dict):
            return
        try:
            await self.hass.async_add_executor_job(self.map.restore, data)
        except VacuumMapError as exc:
            _LOGGER.warning('Can not use the stored vacuum map: %s', exc)

    async def async_stored(self) -> dict | None:
        await self.async_restore()
        if not self.map.segments and not self.map.charger:
            return None
        return await self.hass.async_add_executor_job(self.map.as_stored_dict)

    async def _async_save(self):
        if not self.store or not self.map.rooms_raw:
            return
        new = self.map.stored()
        old = (await self.store.async_load()).get('map')
        if isinstance(old, dict) and old.get('rooms') == new['rooms']:
            a, b = old.get('charger'), new['charger']
            if b is None or (a and max(abs(a[0] - b[0]), abs(a[1] - b[1])) < CHARGER_STEP):
                return
        await self.store.async_update(map=new)

    async def async_update(self) -> dict:
        await self.async_restore()
        cloud = self._cloud_getter()
        if not cloud:
            raise VacuumMapError('No cloud')
        objects = await cloud.async_get_user_device_data(self.did, self.KEY_OBJECT, limit=1) or []
        if objects and objects[0].get('time') != self._object_time:
            await self._async_load_file(cloud, objects[0])
        frames = await cloud.async_get_user_device_data(
            self.did, self.KEY_MAP, limit=20, time_start=self._frame_time + 1,
        ) or []
        for item in sorted(frames, key=lambda i: i.get('time') or 0):
            try:
                raw = json.loads(item['value'])[0]
                await self.hass.async_add_executor_job(self.map.apply, raw)
                self._received = True
            except (VacuumMapError, ValueError, KeyError, IndexError, TypeError) as exc:
                _LOGGER.debug('Skip a map frame: %s', type(exc).__name__)
            self._frame_time = max(self._frame_time, item.get('time') or 0)
        # The restored rooms are not an answer of the cloud.
        if not self._received or (not self.map.robot and not self.map.segments):
            raise VacuumMapError('No map yet')
        await self._async_save()
        return await self.hass.async_add_executor_job(self.map.as_dict)

    async def _async_load_file(self, cloud, item):
        try:
            name, _, key = json.loads(item['value'])[0].partition(',')
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise VacuumMapError('Wrong object name') from None
        url = None
        for api in self.URL_APIS:
            rdt = await cloud.async_request_api(api, {'obj_name': name}, debug=False) or {}
            if url := (rdt.get('result') or {}).get('url'):
                break
        if not url:
            raise VacuumMapError('No url of the map file')
        async with async_get_clientsession(self.hass).get(url, timeout=15) as resp:
            if resp.status != 200:
                raise VacuumMapError(f'Map file status {resp.status}')
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body += chunk
                if len(body) > MAX_FILE_BYTES:
                    raise VacuumMapError('Map file is too big')
        raw = body.decode(errors='replace').strip()
        # The file can already be replaced with one which has another key. It is
        # not asked again until the vacuum uploads the next one.
        self._object_time = item.get('time')
        await self.hass.async_add_executor_job(self.map.apply, f'{raw},{key}' if key else raw)
        self._received = True
        self._frame_time = max(self._frame_time, item.get('time') or 0)
