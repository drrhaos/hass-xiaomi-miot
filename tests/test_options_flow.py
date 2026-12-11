"""Tests for Xiaomi Miot options flow."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.xiaomi_miot.config_flow import OptionsFlowHandler


def _fake_show_form(*args, **kwargs):
    return {"type": "form", **kwargs}


async def test_options_cloud_schema_has_no_micoapi_verify():
    flow = OptionsFlowHandler.__new__(OptionsFlowHandler)
    entry = SimpleNamespace(
        data={
            "username": "u",
            "password": "p",
            "server_country": "cn",
        },
        options={},
    )
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda entry_id: entry,
        ),
    )
    flow.handler = "eid"
    flow.context = {}
    with patch.object(
        OptionsFlowHandler,
        "async_show_form",
        MagicMock(side_effect=_fake_show_form),
    ):
        result = await flow.async_step_cloud()

    schema_keys = {key.schema for key in result["data_schema"].schema}
    assert "micoapi_verify" not in schema_keys


def test_options_step_micoapi_is_removed():
    assert not hasattr(OptionsFlowHandler, "async_step_micoapi")


def _options_flow(entry):
    flow = OptionsFlowHandler.__new__(OptionsFlowHandler)
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_known_entry=lambda entry_id: entry))
    flow.handler = entry.entry_id
    flow.context = {}
    return flow


async def test_account_options_start_with_a_menu():
    entry = SimpleNamespace(entry_id="eid", data={"username": "u", "password": "p"}, options={"x": 1})
    flow = _options_flow(entry)
    result = await flow.async_step_init()
    assert result["type"] == "menu" and result["menu_options"] == ["cloud", "tokens"]
    assert flow.config_data["x"] == 1


async def test_tokens_of_the_devices(hass, monkeypatch):
    from unittest.mock import AsyncMock

    from custom_components.xiaomi_miot.core import miot_ble
    from custom_components.xiaomi_miot.core.hass_entry import HassEntry

    def device(name, did, model, host="", token=""):
        info = SimpleNamespace(host=host, token=token)
        return SimpleNamespace(name=name, did=did, model=model, info=info)

    lamp = device("Lamp | hall", "123", "yeelink.light.lamp1", "192.168.1.5", "a" * 32)
    sensor = device("Sensor", "blt.3.abc", "xiaomi.sensor_ht.new3pr", token="cloud-token-of-a-ble-device")
    get_key = AsyncMock(return_value=bytes(range(16)))
    monkeypatch.setattr(miot_ble, "async_get_beaconkey", get_key)
    entry = SimpleNamespace(entry_id="eid", data={"username": "u"}, options={})
    monkeypatch.setitem(HassEntry.ALL, "eid", SimpleNamespace(devices={"1": sensor, "2": lamp}))

    result = await _options_flow(entry).async_step_tokens()
    assert result["type"] == "abort" and result["reason"] == "show_tokens"
    lines = result["description_placeholders"]["tokens"].splitlines()
    assert lines[2] == f"| Lamp \\| hall | yeelink.light.lamp1 | 192.168.1.5 | `{'a' * 32}` | — |"
    assert lines[3] == f"| Sensor | xiaomi.sensor_ht.new3pr | — | — | `{bytes(range(16)).hex()}` |"
    get_key.assert_awaited_once_with(sensor)


async def test_tokens_without_the_loaded_integration():
    entry = SimpleNamespace(entry_id="not-loaded", data={"username": "u"}, options={})
    result = await _options_flow(entry).async_step_tokens()
    assert result["reason"] == "no_devices_loaded"
