from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.utils import DeviceException
from custom_components.xiaomi_miot.vacuum import MiotXiaomiVacuumEntity
from custom_components.xiaomi_miot.vacuum_lan_sensor import INTERVAL, VacuumLanSensor

MODEL = "xiaomi.vacuum.d103cn"
OK = [{"siid": 2, "piid": 1, "code": 0, "value": 13}]


def make_sensor(hass, answer=OK, **kwargs):
    local = SimpleNamespace(async_get_properties_for_mapping=AsyncMock(side_effect=[answer] * 9))
    device = SimpleNamespace(
        did="d", unique_id="aa", name="Vacuum", hass_device_info=None,
        cloud_only=False, available=True, **{"local": local, **kwargs},
    )
    prop = SimpleNamespace(full_name="vacuum.status", siid=2, iid=1)
    return VacuumLanSensor(hass, device, prop)


async def check(sensor):
    await sensor.coordinator.async_refresh()
    return sensor.is_on, sensor.extra_state_attributes["reason"]


async def test_connected_by_reading_one_property(hass):
    sensor = make_sensor(hass)
    assert sensor.is_on is None and INTERVAL.total_seconds() >= 300
    assert await check(sensor) == (True, None)
    call = sensor.device.local.async_get_properties_for_mapping
    call.assert_awaited_once_with(did="d", mapping={"vacuum.status": {"siid": 2, "piid": 1}}, max_properties=1)


@pytest.mark.parametrize("answer,reason", [
    (DeviceException("No response"), "no_answer"),  # also a wrong token
    (OSError("unreachable"), "no_answer"),
    ([], "bad_answer"), (None, "bad_answer"), ([{"code": -4004}], "bad_answer"),
])
async def test_second_failure_is_shown_and_then_recovers(hass, answer, reason):
    sensor = make_sensor(hass)
    call = sensor.device.local.async_get_properties_for_mapping
    call.side_effect = [OK, answer, OK, answer, answer, OK]
    results = [await check(sensor) for _ in range(6)]
    assert results == [(True, None)] * 4 + [(False, reason), (True, None)]
    # The vacuum itself stays available, and so does the sensor.
    assert sensor.device.available and sensor.available


async def test_first_failure_is_unknown(hass):
    sensor = make_sensor(hass, DeviceException("x"))
    assert await check(sensor) == (None, None)
    assert await check(sensor) == (False, "no_answer")


@pytest.mark.parametrize("kwargs,reason", [
    ({"cloud_only": True}, "cloud_mode"), ({"local": None}, "no_address_or_token"),
])
async def test_settings_which_do_not_allow_lan(hass, kwargs, reason):
    sensor = make_sensor(hass)
    vars(sensor.device).update(kwargs)
    assert await check(sensor) == (False, reason)


@pytest.mark.parametrize("enabled", [True, False])
async def test_vacuum_adds_the_sensor_once(hass, make_device, load_miot_spec, enabled):
    spec = load_miot_spec(f"{MODEL}.json")
    customizes = {**DEVICE_CUSTOMIZES[MODEL], "prefer_cloud": enabled}
    device = make_device(spec, model=MODEL, customizes=customizes)
    entity = MiotXiaomiVacuumEntity({"device": device, "name": "Vacuum"}, spec.get_service("vacuum"))
    entity.hass = hass
    entity.setup_lan_sensor()  # the platform is not ready yet
    add = device.entry.adders["binary_sensor"] = MagicMock()
    entity.setup_lan_sensor()
    entity.setup_lan_sensor()
    assert add.call_count == int(enabled)
    if enabled:
        sensor = add.call_args.args[0][0]
        assert list(sensor._mapping.values()) == [{"siid": 2, "piid": 1}]
        with patch.object(sensor.coordinator, "async_request_refresh", AsyncMock()):
            assert sensor.unique_id.endswith("-vacuum-lan")
