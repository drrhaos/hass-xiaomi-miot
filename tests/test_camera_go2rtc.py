"""The camera talks to go2rtc without the strict stream list of Home Assistant."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import go2rtc_client
import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot.core.camera_go2rtc import Go2rtcStream, go2rtc_server

RUNNING = {"producers": [{"id": 2, "format_name": "xiaomi/miss", "protocol": "cs2+udp"}]}
IDLE = {"producers": [{"url": "xiaomi://192.168.88.88?did=1"}]}


class FakeResponse:
    def __init__(self, status, data=None):
        self.status = status
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(self.status)

    async def json(self, content_type=None):
        return self.data


@pytest.fixture
def server(hass, monkeypatch):
    session = MagicMock()
    hass.data["go2rtc"] = SimpleNamespace(url="http://go2rtc:1984/", session=session)
    rest = MagicMock()
    rest.streams.add = AsyncMock()
    rest.get_jpeg_snapshot = AsyncMock(return_value=b"jpeg")
    monkeypatch.setattr(go2rtc_client, "Go2RtcRestClient", MagicMock(return_value=rest))
    return session, rest


def _source():
    calls = []

    async def get_source(fresh=False):
        calls.append(fresh)
        return f"xiaomi://cam?n={len(calls)}"

    return get_source, calls


async def test_server_from_go2rtc_integration(hass, server):
    session, _ = server
    assert go2rtc_server(hass) == ("http://go2rtc:1984/", session)
    assert go2rtc_server(hass, "http://other:1984/")[0] == "http://other:1984/"


async def test_new_stream_is_added(hass, server):
    session, rest = server
    session.get = MagicMock(return_value=FakeResponse(404))
    get_source, calls = _source()

    stream = Go2rtcStream(hass, "xiaomi_miot_1")
    assert await stream.async_snapshot(get_source) == b"jpeg"
    rest.streams.add.assert_awaited_once_with("xiaomi_miot_1", ["xiaomi://cam?n=1"])
    assert calls == [False]
    rest.get_jpeg_snapshot.assert_awaited_once_with("xiaomi_miot_1", None, None)


async def test_running_stream_is_not_touched(hass, server):
    # A connected camera keeps its keys: no cloud request, no stream update
    session, rest = server
    session.get = MagicMock(return_value=FakeResponse(200, RUNNING))
    get_source, calls = _source()

    await Go2rtcStream(hass, "xiaomi_miot_1").async_ensure(get_source)
    assert calls == []
    rest.streams.add.assert_not_awaited()


async def test_idle_stream_gets_fresh_keys(hass, server):
    session, rest = server
    get_source, calls = _source()
    stream = Go2rtcStream(hass, "xiaomi_miot_1")

    session.get = MagicMock(return_value=FakeResponse(404))
    await stream.async_ensure(get_source)
    session.get = MagicMock(return_value=FakeResponse(200, IDLE))
    await stream.async_ensure(get_source)

    assert calls == [False, True]
    assert rest.streams.add.await_count == 2
    assert rest.streams.add.await_args.args == ("xiaomi_miot_1", ["xiaomi://cam?n=2"])


async def test_unreachable_go2rtc(hass, server):
    session, _ = server
    session.get = MagicMock(side_effect=OSError("refused"))
    get_source, _ = _source()
    with pytest.raises(HomeAssistantError):
        await Go2rtcStream(hass, "xiaomi_miot_1").async_ensure(get_source)


async def test_webrtc_offer_error_is_sent(hass, server):
    session, _ = server
    session.get = MagicMock(side_effect=OSError("refused"))
    get_source, _ = _source()
    messages = []
    await Go2rtcStream(hass, "xiaomi_miot_1").async_webrtc_offer(
        get_source, "v=0", "sid", messages.append, [],
    )
    assert messages and messages[0].code == "go2rtc_webrtc_offer_failed"
