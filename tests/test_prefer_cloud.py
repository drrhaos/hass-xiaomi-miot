"""`prefer_cloud`: cloud first, LAN only while the cloud is unreachable."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.utils import DeviceException
from custom_components.xiaomi_miot.core.xiaomi_cloud import MiCloudException

from .test_device_connection_modes import MAPPING, RESULT, make_mode_device

VACUUM = "xiaomi.vacuum.d103cn"
PROP = {"did": "test-device", "siid": 2, "piid": 1, "value": False}

# The connection was not opened, so the command surely was not sent.
NOT_SENT = aiohttp.ClientConnectorError(MagicMock(), OSError("dns"))
# The command may have reached the device.
AMBIGUOUS = [
    asyncio.TimeoutError(),
    aiohttp.ServerDisconnectedError(),
    aiohttp.ClientOSError("reset"),
]


def make_device(hass, mode="auto", enabled=True):
    device = make_mode_device(hass, mode)
    # miot_local makes it a LAN device, as the models in MIOT_LOCAL_MODELS are.
    keys = ("miot_local", "prefer_cloud") if enabled else ("miot_local",)
    device.custom_config_bool = lambda key, default=None: key in keys
    return device


def reads(device):
    return (
        device.cloud.async_get_properties_for_mapping.await_count,
        device.local.async_get_properties_for_mapping.await_count,
    )


async def poll(device):
    return await device.update_miot_status(mapping=MAPPING, max_properties=6)


def test_enabled_only_for_d103cn():
    models = [m for m, c in DEVICE_CUSTOMIZES.items() if c.get("prefer_cloud")]
    assert models == [VACUUM]


@pytest.mark.parametrize("mode,enabled,expected", [
    ("auto", True, (1, 0)),
    ("auto", False, (0, 1)),
    ("local", True, (0, 1)),
    ("cloud", True, (1, 0)),
])
async def test_first_choice(hass, mode, enabled, expected):
    device = make_device(hass, mode, enabled)
    await poll(device)
    assert reads(device) == expected


@pytest.mark.parametrize("failure", [
    {"side_effect": NOT_SENT},
    {"side_effect": asyncio.TimeoutError()},
    {"side_effect": MiCloudException("x")},
    {"return_value": None},
])
async def test_poll_uses_lan_at_once_and_returns_to_cloud(hass, failure):
    device = make_device(hass)
    device.cloud.async_get_properties_for_mapping = AsyncMock(**failure)
    result = await poll(device)
    assert reads(device) == (1, 1)
    assert result.updater == "local"
    assert device.available

    # The cloud is not asked on every poll.
    await poll(device)
    assert reads(device) == (1, 2)

    # After the pause it is asked again, and used again.
    device._cloud_retry_at = hass.loop.time() - 1
    device.cloud.async_get_properties_for_mapping = AsyncMock(return_value=RESULT)
    result = await poll(device)
    assert reads(device) == (1, 2)
    assert result.updater == "cloud"
    assert device._cloud_retry_at is None


async def test_both_unavailable_then_recovers(hass):
    device = make_device(hass)
    device.entry.get_cloud_device = AsyncMock(return_value=None)
    device.cloud.async_get_properties_for_mapping.side_effect = NOT_SENT
    device.local.async_get_properties_for_mapping.side_effect = DeviceException("offline")
    for _ in range(3):
        await poll(device)
    assert not device.available

    device._cloud_retry_at = hass.loop.time() - 1
    device.cloud.async_get_properties_for_mapping.side_effect = None
    await poll(device)
    assert device.available


async def test_outage_is_logged_once_without_details(hass, caplog):
    device = make_device(hass)
    device.cloud.async_get_properties_for_mapping.side_effect = (
        aiohttp.ClientConnectionError("https://host/?secret=1")
    )
    for _ in range(3):
        await poll(device)
        device._cloud_retry_at = hass.loop.time() - 1
    assert caplog.text.count("Cloud is unavailable, use LAN") == 1
    assert "secret" not in caplog.text


async def test_manual_read_falls_back_to_lan(hass):
    device = make_device(hass)
    device.spec = SimpleNamespace()
    device.cloud.async_get_properties_for_mapping.side_effect = NOT_SENT
    assert await device.async_get_properties(MAPPING, update_entity=False) == {"switch.on": True}
    assert reads(device) == (1, 1)


async def test_commands_use_cloud_first(hass):
    device = make_device(hass)
    await device.async_call_action(2, 1)
    await device.async_set_properties([PROP])
    device.cloud.async_do_action.assert_awaited_once()
    device.cloud.async_set_props.assert_awaited_once()
    device.local.async_send.assert_not_awaited()


async def test_unsent_command_goes_to_lan_once(hass):
    device = make_device(hass)
    device.cloud.async_do_action.side_effect = NOT_SENT
    result = await device.async_call_action(2, 1)
    assert result.is_success
    assert device.cloud.async_do_action.await_count == 1
    assert device.local.async_send.await_count == 1

    # The next one does not wait for the cloud.
    await device.async_call_action(2, 1, force_params=True)
    assert device.cloud.async_do_action.await_count == 1
    assert device.local.async_send.await_count == 2


@pytest.mark.parametrize("failure", [
    *({"side_effect": exc} for exc in AMBIGUOUS), {"return_value": None},
])
async def test_possibly_sent_action_is_never_repeated(hass, failure):
    device = make_device(hass)
    device.cloud.async_do_action = AsyncMock(**failure)
    result = await device.async_call_action(2, 1)
    assert not result.is_success
    assert device.cloud.async_do_action.await_count == 1
    device.local.async_send.assert_not_awaited()
    assert device.cloud_paused


@pytest.mark.parametrize("exc", AMBIGUOUS, ids=lambda e: type(e).__name__)
async def test_possibly_sent_property_is_never_repeated(hass, exc):
    device = make_device(hass)
    device.cloud.async_set_props.side_effect = exc
    result = await device.async_set_miot_property(2, 1, False)
    assert not result.is_success
    assert device.cloud.async_set_props.await_count == 1
    device.local.async_send.assert_not_awaited()


async def test_unsent_property_goes_to_lan(hass):
    device = make_device(hass)
    device.cloud.async_set_props.side_effect = NOT_SENT
    await device.async_set_properties([PROP])
    device.local.async_send.assert_awaited_once_with("set_properties", [PROP])


async def test_rejected_command_is_not_sent_by_lan(hass):
    device = make_device(hass)
    device.cloud.async_do_action.side_effect = MiCloudException("denied")
    assert not (await device.async_call_action(2, 1)).is_success
    device.local.async_send.assert_not_awaited()


@pytest.mark.parametrize("paused", [False, True])
async def test_room_sweep_params_are_the_same_by_lan(hass, load_miot_spec, paused):
    device = make_device(hass)
    device.spec = load_miot_spec(f"{VACUUM}.json")
    srv = device.spec.get_service("vacuum")
    action = srv.get_action("start_room_sweep")
    params = action.in_params(["101,102"])
    if paused:
        device.pause_cloud("test")
    else:
        device.cloud.async_do_action.side_effect = NOT_SENT
    await device.async_call_action(srv.iid, action.iid, params)
    method, sent = device.local.async_send.await_args.args
    assert method == "action"
    assert sent["in"] == [{"piid": 4, "value": "101,102"}]
    assert (sent["siid"], sent["aiid"]) == (srv.iid, action.iid)


async def test_commands_wait_for_a_poll_to_confirm_the_cloud(hass):
    device = make_device(hass)
    device.pause_cloud("test")
    device._cloud_retry_at = hass.loop.time() - 1
    device._local_state = False  # from an old outage
    assert not device.cloud_paused and device.cloud_unconfirmed

    # The pause is over, but a hanging cloud would lose the command.
    device.cloud.async_do_action.side_effect = asyncio.TimeoutError()
    device.cloud.async_set_props.side_effect = asyncio.TimeoutError()
    assert (await device.async_call_action(2, 1, force_params=True)).is_success
    await device.async_set_properties([PROP])
    device.cloud.async_do_action.assert_not_awaited()
    device.cloud.async_set_props.assert_not_awaited()
    assert [c.args[0] for c in device.local.async_send.await_args_list] == ["action", "set_properties"]

    # A failed poll keeps LAN, a good one returns the commands to the cloud.
    device.cloud.async_get_properties_for_mapping = AsyncMock(side_effect=NOT_SENT)
    await poll(device)
    assert device.cloud_unconfirmed
    device._cloud_retry_at = hass.loop.time() - 1
    device.cloud.async_get_properties_for_mapping = AsyncMock(return_value=RESULT)
    await poll(device)
    assert not device.cloud_unconfirmed
    device.cloud.async_do_action = AsyncMock(return_value={"code": 0})
    await device.async_call_action(2, 1)
    device.cloud.async_do_action.assert_awaited_once()


async def test_command_during_the_check_of_the_cloud_uses_lan(hass):
    device = make_device(hass)
    device.pause_cloud("test")
    device._cloud_retry_at = hass.loop.time() - 1
    started, finish = asyncio.Event(), asyncio.Event()

    async def hang(*args):
        started.set()
        await finish.wait()
        raise asyncio.TimeoutError

    device.cloud.async_get_properties_for_mapping = hang
    task = asyncio.create_task(poll(device))
    await started.wait()
    assert (await device.async_call_action(2, 1, force_params=True)).is_success
    device.cloud.async_do_action.assert_not_awaited()
    finish.set()
    await task


async def test_lan_action_failure_is_not_sent_by_cloud(hass):
    device = make_device(hass)
    device.pause_cloud("test")
    device.local.async_send.side_effect = DeviceException("no answer")
    assert not (await device.async_call_action(2, 1, force_params=True)).is_success
    device.cloud.async_do_action.assert_not_awaited()
    assert device.local.async_send.await_count == 1


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_lan_actions_are_sent_once_only_for_this_option(hass, enabled, paused):
    device = make_device(hass, "auto", enabled)
    if paused:
        device.pause_cloud("test")
    else:
        device.cloud.async_do_action.side_effect = NOT_SENT
    await device.async_call_action(2, 1, force_params=True)
    assert device.local.async_send.await_args.kwargs == ({"repeat": False} if enabled else {})
    await device.local.async_send("get_properties")
