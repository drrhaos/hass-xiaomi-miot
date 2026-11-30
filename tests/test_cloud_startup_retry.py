"""Setup without network must be retried, not left loaded without devices."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import pytest
import requests
from homeassistant.config_entries import ConfigEntryAuthFailed, ConfigEntryState
from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_miot import DOMAIN, async_setup_xiaomi_cloud
from custom_components.xiaomi_miot import sensor as sensor_module
from custom_components.xiaomi_miot.core.hass_entry import HassEntry
from custom_components.xiaomi_miot.core.xiaomi_cloud import (
    MiCloudAuthenticationError,
    MiCloudException,
    MiotCloud,
)

NETWORK_ERRORS = [
    aiohttp.ClientConnectionError("dns"),
    asyncio.TimeoutError(),
    requests.exceptions.ConnectionError("dns"),
    requests.exceptions.ReadTimeout("slow"),
]


def _cloud(timeouts=0, **kwargs):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.sid = "xiaomiio"
    cloud.user_id = "u"
    cloud.default_server = "cn"
    cloud.attrs = {"timeouts": timeouts}
    cloud.service_token = "token"
    cloud.async_check_auth = AsyncMock(return_value=True)
    for k, v in kwargs.items():
        setattr(cloud, k, v)
    return cloud


async def _setup(hass, cloud, **overrides):
    entry = SimpleNamespace(entry_id="eid", async_on_unload=lambda cb: None)
    hass_entry = SimpleNamespace(
        async_get_cloud=AsyncMock(return_value=cloud),
        get_config=lambda k=None, d=None: {"username": "u"} if k is None else d,
        get_cloud_devices=AsyncMock(return_value={}),
        load_cached_cloud_devices=AsyncMock(return_value={}),
        new_device=AsyncMock(),
        devices={},
        clouds={},
    )
    for k, v in overrides.items():
        setattr(hass_entry, k, v)
    with patch("custom_components.xiaomi_miot.HassEntry.init", return_value=hass_entry):
        return await async_setup_xiaomi_cloud(hass, entry)


@pytest.mark.parametrize("exc", NETWORK_ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("stage", ["login", "auth", "devices"])
async def test_network_error_is_retried(hass, stage, exc):
    cloud, overrides = _cloud(), {}
    failing = AsyncMock(side_effect=exc)
    if stage == "login":
        overrides["async_get_cloud"] = failing
    elif stage == "auth":
        cloud.async_check_auth = failing
    else:
        overrides["get_cloud_devices"] = failing
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, cloud, **overrides)


async def test_unanswered_auth_probe_does_not_ask_for_reauth(hass):
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, _cloud(async_check_auth=AsyncMock(return_value=None)))


async def test_empty_list_after_timeout_is_retried(hass):
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, _cloud(timeouts=1))


async def test_really_empty_account_is_not_retried(hass):
    assert await _setup(hass, _cloud()) is True


@pytest.mark.parametrize("result", [
    {"return_value": False},
    {"side_effect": MiCloudAuthenticationError("bad password")},
])
async def test_rejected_login_asks_for_reauth_and_is_not_retried(hass, result):
    with pytest.raises(ConfigEntryAuthFailed):
        await _setup(hass, _cloud(async_check_auth=AsyncMock(**result)))


@pytest.mark.parametrize("exc", [MiCloudException("x"), ValueError("x")])
async def test_other_errors_are_not_retried(hass, exc):
    assert await _setup(hass, _cloud(async_check_auth=AsyncMock(side_effect=exc))) is False


async def test_entry_goes_to_setup_retry_and_then_loads(hass, enable_custom_integrations):
    """The real config entry state: offline start -> retry -> loaded."""
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "u", "password": "p"})
    entry.add_to_hass(hass)
    cloud = _cloud(async_check_auth=AsyncMock(
        side_effect=[aiohttp.ClientConnectionError("dns"), True],
    ))
    with patch("custom_components.xiaomi_miot.async_setup", AsyncMock(return_value=True)), \
         patch.object(HassEntry, "async_get_cloud", AsyncMock(return_value=cloud)), \
         patch.object(HassEntry, "get_cloud_devices", AsyncMock(return_value={})), \
         patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()) as forward:
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        forward.assert_not_awaited()
        assert entry.entry_id not in HassEntry.ALL

        # What the Home Assistant retry timer does.
        await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        forward.assert_awaited_once()


async def test_sensor_platform_survives_failing_cloud(hass):
    """Real coordinators: a failed refresh must not drop the device sensors."""
    cloud = SimpleNamespace(
        user_id="1", default_server="cn", account_key="1-cn",
        unique_id="1-cn-xiaomiio",
        async_request_api=AsyncMock(side_effect=aiohttp.ClientConnectionError("dns")),
        async_get_homerooms=AsyncMock(return_value=[{"id": 2, "uid": 1}]),
    )
    entry = SimpleNamespace(
        get_cloud=AsyncMock(return_value=cloud), get_config=lambda k=None, d=None: d,
    )
    entry.new_adder = lambda *a, **k: entry
    add, devices = Mock(), AsyncMock()
    with patch.object(sensor_module.HassEntry, "init", return_value=entry), \
         patch.object(sensor_module, "_migrate_message_entity"), \
         patch.object(sensor_module, "async_setup_config_entry", devices):
        await sensor_module.async_setup_entry(hass, SimpleNamespace(), add)

    devices.assert_awaited_once()
    added = [call.args[0][0] for call in add.call_args_list]
    assert len(added) == 2
    assert not any(e.coordinator.last_update_success for e in added)


async def test_sensor_platform_survives_failing_home_list(hass):
    cloud = SimpleNamespace(
        user_id="1", account_key="1-cn",
        async_get_homerooms=AsyncMock(side_effect=aiohttp.ClientConnectionError("dns")),
    )
    entry = SimpleNamespace(
        get_cloud=AsyncMock(return_value=cloud),
        get_config=lambda k=None, d=None: {"disable_message": True}.get(k, d),
    )
    entry.new_adder = lambda *a, **k: entry
    devices = AsyncMock()
    with patch.object(sensor_module.HassEntry, "init", return_value=entry), \
         patch.object(sensor_module, "async_setup_config_entry", devices):
        await sensor_module.async_setup_entry(hass, SimpleNamespace(), Mock())
    devices.assert_awaited_once()


LAN_DEVICE = {"did": "1", "mac": "aa", "model": "m", "localip": "192.0.2.1", "token": "0" * 32}


def _offline(hass, conn_mode="auto", cached=None, services=True, **kwargs):
    """Return setup overrides for a cloud which does not answer."""
    device = MagicMock(conn_mode=conn_mode, prefer_cloud=True)
    device.spec.services = {2: object()} if services else {}
    device.get_urn = AsyncMock(return_value="urn")
    device.async_unload = AsyncMock()
    config = {"username": "u", "conn_mode": conn_mode}
    return device, {
        "get_config": lambda k=None, d=None: config if k is None else config.get(k, d),
        "load_cached_cloud_devices": AsyncMock(
            return_value={"1": LAN_DEVICE} if cached is None else cached
        ),
        "get_cloud_devices": AsyncMock(side_effect=AssertionError("no requests expected")),
        "new_device": AsyncMock(return_value=device),
        "devices": {"1": device},
        **kwargs,
    }


@pytest.mark.parametrize("probe", [
    {"return_value": None}, {"side_effect": aiohttp.ClientConnectionError("dns")},
])
async def test_offline_start_uses_cached_devices(hass, probe):
    device, overrides = _offline(hass)
    assert await _setup(hass, _cloud(async_check_auth=AsyncMock(**probe)), **overrides) is True
    runtime = hass.data[DOMAIN]["eid"]
    assert runtime["cloud_offline"] is True
    assert len(runtime["configs"]) == 1
    device.pause_cloud.assert_called_once()


@pytest.mark.parametrize("kwargs", [
    {"cached": {}},
    {"cached": {"1": {**LAN_DEVICE, "localip": ""}}},
    {"cached": {"1": {**LAN_DEVICE, "token": ""}}},
    {"conn_mode": "cloud"},
    {"services": False},
])
async def test_offline_start_without_usable_device_is_retried(hass, kwargs):
    device, overrides = _offline(hass, **kwargs)
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, _cloud(async_check_auth=AsyncMock(return_value=None)), **overrides)
    assert "eid" not in hass.data[DOMAIN]
    if kwargs == {"services": False}:
        device.async_unload.assert_awaited_once()


async def test_offline_start_needs_a_service_token(hass):
    _, overrides = _offline(hass)
    cloud = _cloud(async_check_auth=AsyncMock(return_value=None), service_token=None)
    with pytest.raises(ConfigEntryNotReady):
        await _setup(hass, cloud, **overrides)


async def test_rejected_login_never_uses_the_cache(hass):
    _, overrides = _offline(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await _setup(hass, _cloud(async_check_auth=AsyncMock(return_value=False)), **overrides)
    overrides["load_cached_cloud_devices"].assert_not_awaited()


def _stored_cloud(hass, hass_storage, **kwargs):
    """A real cloud client with a device list which is a month old."""
    hass_storage["xiaomi_miot/devices-u-cn.json"] = {
        "version": 1, "key": "xiaomi_miot/devices-u-cn.json",
        "data": {
            "update_time": time.time() - 30 * 86400,
            "devices": [LAN_DEVICE, {**LAN_DEVICE, "did": "2", "model": "other"}],
            "homes": [{"id": 5}],
        },
    }
    return _cloud(hass=hass, username="u", **kwargs)


async def test_cached_list_is_old_filtered_and_needs_no_request(hass, hass_storage):
    request = AsyncMock(side_effect=AssertionError("no requests expected"))
    cloud = _stored_cloud(hass, hass_storage, async_request_api=request)
    config = {"username": "u", "filter_model": "include", "model_list": ["m"]}
    entry = MockConfigEntry(domain=DOMAIN, data=config)
    hass_entry = HassEntry(hass, entry)
    with patch.object(HassEntry, "async_get_cloud", AsyncMock(return_value=cloud)):
        assert list(await hass_entry.load_cached_cloud_devices()) == ["1"]
    assert await cloud.async_get_homerooms(cached=True) == [{"id": 5}]
    request.assert_not_awaited()


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_renew_falls_back_to_the_stored_list(hass, hass_storage, failure):
    cloud = _stored_cloud(hass, hass_storage)
    if failure == "error":
        cloud.async_request_api = AsyncMock(side_effect=aiohttp.ClientConnectionError("dns"))
    else:
        cloud.attrs["timeouts"] = 2
        cloud.async_request_api = AsyncMock(return_value=None)
    assert len(await cloud.async_get_devices(renew=True)) == 2


async def test_sensors_do_not_wait_for_an_offline_cloud(hass):
    hass.data[DOMAIN]["eid"] = {"cloud_offline": True}
    request = AsyncMock(side_effect=AssertionError("no requests expected"))
    cloud = SimpleNamespace(
        user_id="1", default_server="cn", account_key="1-cn", unique_id="1-cn-xiaomiio",
        async_request_api=request,
        async_get_homerooms=AsyncMock(return_value=[{"id": 2, "uid": 1}]),
    )
    entry = SimpleNamespace(
        get_cloud=AsyncMock(return_value=cloud), get_config=lambda k=None, d=None: d,
    )
    entry.new_adder = lambda *a, **k: entry
    add = Mock()
    with patch.object(sensor_module.HassEntry, "init", return_value=entry), \
         patch.object(sensor_module, "_migrate_message_entity"), \
         patch.object(sensor_module, "async_setup_config_entry", AsyncMock()):
        await sensor_module.async_setup_entry(hass, SimpleNamespace(entry_id="eid"), add)
    assert add.call_count == 2
    request.assert_not_awaited()
    cloud.async_get_homerooms.assert_awaited_once_with(cached=True)


async def test_hanging_cloud_starts_offline_without_more_requests(hass):
    """The real auth probe swallows a timeout and reports success."""
    device, overrides = _offline(hass)
    cloud = _cloud(
        async_request_rc4_api=AsyncMock(side_effect=asyncio.TimeoutError()),
        hass_entry=None,
    )
    del cloud.async_check_auth
    assert await _setup(hass, cloud, **overrides) is True
    assert hass.data[DOMAIN]["eid"]["cloud_offline"] is True
    assert cloud.async_request_rc4_api.await_count == 1
    device.pause_cloud.assert_called_once()
