"""Live video of mijia.camera.v3 through the go2rtc `xiaomi` source."""
from unittest.mock import AsyncMock

from homeassistant.components.camera import CameraEntityFeature

from custom_components.xiaomi_miot.camera import CameraEntity

MODEL = "mijia.camera.v3"
VENDOR = {"code": 0, "message": "ok", "result": {
    "vendor": {"vendor": 4, "vendor_params": {"p2p_id": "XMSYCNA-1-ABC"}},
    "public_key": "cc" * 32,
    "sign": "dd" * 16,
}}


def _camera(make_device, load_miot_spec, customizes):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL, customizes=customizes)
    device.info.data["localip"] = "192.168.88.88"
    device.cloud = AsyncMock()
    device.cloud.async_request_api = AsyncMock(return_value=VENDOR)
    camera = CameraEntity(device, device.find_converter("camera.camera_control"))
    return device, camera


async def test_p2p_stream_is_off_by_default(make_device, load_miot_spec):
    device, camera = _camera(make_device, load_miot_spec, {})
    assert CameraEntityFeature.STREAM not in camera.supported_features
    assert await camera.stream_source() is None
    device.cloud.async_request_api.assert_not_called()


async def test_p2p_stream_url_is_reused(make_device, load_miot_spec):
    device, camera = _camera(make_device, load_miot_spec, {"use_p2p_stream": True})
    assert CameraEntityFeature.STREAM in camera.supported_features

    url = await camera.stream_source()
    assert url.startswith("xiaomi://192.168.88.88?did=")
    assert "vendor=cs2" in url
    assert await camera.stream_source() == url
    assert device.cloud.async_request_api.await_count == 1

    # Old keys are asked again after the TTL
    camera._p2p_url_time -= 3600
    assert (await camera.stream_source()).startswith("xiaomi://")
    assert device.cloud.async_request_api.await_count == 2


async def test_p2p_stream_keeps_old_url_on_cloud_error(make_device, load_miot_spec):
    device, camera = _camera(make_device, load_miot_spec, {"use_p2p_stream": True})
    url = await camera.stream_source()

    device.cloud.async_request_api.return_value = None  # cloud timeout
    camera._p2p_url_time -= 3600
    assert await camera.stream_source() == url
    assert camera.extra_state_attributes["p2p_stream_error"]

    device.cloud.async_request_api.return_value = VENDOR
    await camera.stream_source()
    assert camera.extra_state_attributes["p2p_stream_error"] is None


async def test_p2p_stream_availability_follows_device(make_device, load_miot_spec):
    device, camera = _camera(make_device, load_miot_spec, {"use_p2p_stream": True})
    device.available = True
    camera.on_device_update({"camera_control.on": True})
    assert camera.available is True

    device.available = False
    camera.on_device_update({"camera_control.on": True})
    assert camera.available is False


async def test_p2p_stream_has_no_hls_worker(make_device, load_miot_spec):
    # The HLS worker of HA cannot open xiaomi:// and would mark the camera unavailable
    device, camera = _camera(make_device, load_miot_spec, {"use_p2p_stream": True})
    assert await camera.async_create_stream() is None
    assert camera.stream is None
    device.cloud.async_request_api.assert_not_called()


async def test_p2p_camera_runs_its_own_webrtc(make_device, load_miot_spec):
    # HA's go2rtc provider cannot read a running xiaomi producer, so the camera
    # must not hand its WebRTC to it
    _, camera = _camera(make_device, load_miot_spec, {"use_p2p_stream": True})
    assert camera._supports_native_async_webrtc is True
    assert camera._go2rtc.name == "xiaomi_miot_test-device"

    _, plain = _camera(make_device, load_miot_spec, {})
    assert plain._supports_native_async_webrtc is False
    assert plain._go2rtc is None
