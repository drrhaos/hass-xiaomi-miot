"""Live video of Xiaomi cameras through the go2rtc `xiaomi` source.

The integration asks the Xiaomi cloud for the camera's P2P keys and returns a
`xiaomi://` URL that already carries them. go2rtc (v1.9.13 and newer) then
connects to the camera in the local network itself, without its own Xiaomi
login. The go2rtc bundled with Home Assistant runs without the `xiaomi` module:
a separate go2rtc set as `go2rtc: url:` is needed.
"""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

_LOGGER = logging.getLogger(__name__)

API_MISS_VENDOR = 'v2/device/miss_get_vendor'
API_DEVICE_PASS = 'device/devicepass'

VENDOR_NAMES = {1: 'tutk', 3: 'agora', 4: 'cs2', 6: 'mtp'}


class CameraP2PError(Exception):
    """The cloud did not give the keys for the camera."""


def generate_keys() -> tuple[str, str]:
    """Return a Curve25519 key pair as hex, the same as NaCl box keys."""
    private = X25519PrivateKey.generate()
    private_hex = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ).hex()
    public_hex = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ).hex()
    return public_hex, private_hex


def _result(rsp, api: str) -> dict:
    if not isinstance(rsp, dict):
        raise CameraP2PError(f'{api}: no response from the Xiaomi cloud')
    if rsp.get('code'):
        raise CameraP2PError(f'{api}: {rsp.get("message") or rsp.get("code")}')
    result = rsp.get('result')
    if not isinstance(result, dict):
        raise CameraP2PError(f'{api}: empty result')
    return result


def miss_query(result: dict, public: str, private: str) -> dict:
    """Query of a `xiaomi/miss` camera from the miss_get_vendor result."""
    vendor = result.get('vendor') or {}
    vendor_id = vendor.get('vendor')
    if not result.get('public_key') or not result.get('sign') or vendor_id is None:
        raise CameraP2PError(f'{API_MISS_VENDOR}: no keys in the result')
    query = {
        'client_public': public,
        'client_private': private,
        'device_public': result['public_key'],
        'sign': result['sign'],
        'vendor': VENDOR_NAMES.get(vendor_id, str(vendor_id)),
    }
    if vendor_id == 1:
        query['uid'] = (vendor.get('vendor_params') or {}).get('p2p_id', '')
    return query


def legacy_query(result: dict, public: str, private: str) -> dict:
    """Query of a `xiaomi/legacy` camera from the devicepass result."""
    query = {'uid': result.get('p2p_id', '')}
    if result.get('signForAppData'):
        query.update({
            'client_public': public,
            'client_private': private,
            'device_public': result.get('p2p_dev_public_key', ''),
            'sign': result['signForAppData'],
        })
    else:
        query['password'] = result.get('password', '')
    return query


def build_url(host: str, did, model: str, query: dict, extra: dict | None = None) -> str:
    params = {'did': str(did), 'model': model, **query, **(extra or {})}
    return f'xiaomi://{host}?{urlencode(params)}'


async def async_get_stream_url(cloud, host: str, did, model: str, extra: dict | None = None) -> str:
    """Ask the cloud for the camera's keys and return the go2rtc URL."""
    if not host:
        raise CameraP2PError('the camera has no local IP')
    public, private = generate_keys()
    rsp = await cloud.async_request_api(API_MISS_VENDOR, {
        'app_pubkey': public,
        'did': str(did),
        'support_vendors': 'TUTK_CS2_MTP',
    }, debug=False)
    if isinstance(rsp, dict) and 'no available vendor support' in str(rsp.get('message', '')):
        # An old camera without the miss protocol.
        rsp = await cloud.async_request_api(API_DEVICE_PASS, {
            'did': str(did),
            'toSignAppData': public,
        }, debug=False)
        query = legacy_query(_result(rsp, API_DEVICE_PASS), public, private)
    else:
        query = miss_query(_result(rsp, API_MISS_VENDOR), public, private)
    return build_url(host, did, model, query, extra)
