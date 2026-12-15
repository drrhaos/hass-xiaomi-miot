"""Tests for the go2rtc `xiaomi://` URL of Xiaomi cameras."""
from urllib.parse import parse_qs, urlparse

import pytest

from custom_components.xiaomi_miot.core import camera_p2p
from custom_components.xiaomi_miot.core.camera_p2p import (
    CameraP2PError,
    async_get_stream_url,
    generate_keys,
)


class FakeCloud:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def async_request_api(self, api, data, **kwargs):
        self.calls.append((api, data))
        return self.responses.pop(0)


def _query(url):
    parsed = urlparse(url)
    return parsed, {k: v[0] for k, v in parse_qs(parsed.query).items()}


def test_generate_keys_are_curve25519_hex():
    public, private = generate_keys()
    assert len(bytes.fromhex(public)) == 32
    assert len(bytes.fromhex(private)) == 32
    assert generate_keys()[0] != public


async def test_miss_cs2_url(monkeypatch):
    monkeypatch.setattr(camera_p2p, 'generate_keys', lambda: ('aa' * 32, 'bb' * 32))
    cloud = FakeCloud({'code': 0, 'message': 'ok', 'result': {
        'vendor': {'vendor': 4, 'vendor_params': {'p2p_id': 'XMSYCNA-1-ABC'}},
        'public_key': 'cc' * 32,
        'sign': 'dd' * 16,
    }})

    url = await async_get_stream_url(cloud, '192.168.88.88', 259893151, 'mijia.camera.v3', {'subtype': 'hd'})

    parsed, query = _query(url)
    assert parsed.scheme == 'xiaomi'
    assert parsed.hostname == '192.168.88.88'
    assert parsed.username is None  # go2rtc must not log in by itself
    assert query == {
        'did': '259893151',
        'model': 'mijia.camera.v3',
        'client_public': 'aa' * 32,
        'client_private': 'bb' * 32,
        'device_public': 'cc' * 32,
        'sign': 'dd' * 16,
        'vendor': 'cs2',
        'subtype': 'hd',
    }
    assert cloud.calls == [('v2/device/miss_get_vendor', {
        'app_pubkey': 'aa' * 32,
        'did': '259893151',
        'support_vendors': 'TUTK_CS2_MTP',
    })]


async def test_miss_tutk_url_has_uid():
    cloud = FakeCloud({'code': 0, 'result': {
        'vendor': {'vendor': 1, 'vendor_params': {'p2p_id': 'TUTKUID'}},
        'public_key': 'cc',
        'sign': 'dd',
    }})
    _, query = _query(await async_get_stream_url(cloud, '10.0.0.2', '1', 'chuangmi.camera.ipc019'))
    assert query['vendor'] == 'tutk'
    assert query['uid'] == 'TUTKUID'


async def test_legacy_fallback():
    cloud = FakeCloud(
        {'code': -2, 'message': 'no available vendor support'},
        {'code': 0, 'result': {'p2p_id': 'LEGACYUID', 'password': 'secret'}},
    )
    _, query = _query(await async_get_stream_url(cloud, '10.0.0.3', '2', 'chuangmi.camera.v2'))
    assert cloud.calls[1][0] == 'device/devicepass'
    assert query['uid'] == 'LEGACYUID'
    assert query['password'] == 'secret'
    assert 'vendor' not in query  # go2rtc picks xiaomi/legacy by its absence


@pytest.mark.parametrize('rsp', [None, {'code': -8, 'message': 'denied'}, {'code': 0, 'result': {}}])
async def test_cloud_errors(rsp):
    with pytest.raises(CameraP2PError):
        await async_get_stream_url(FakeCloud(rsp), '10.0.0.4', '3', 'mijia.camera.v3')


async def test_no_host():
    cloud = FakeCloud()
    with pytest.raises(CameraP2PError):
        await async_get_stream_url(cloud, '', '3', 'mijia.camera.v3')
    assert cloud.calls == []
