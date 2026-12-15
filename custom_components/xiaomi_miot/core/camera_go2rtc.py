"""Talk to go2rtc for the live video of a Xiaomi camera.

The go2rtc provider of Home Assistant lists all go2rtc streams before each
WebRTC offer and snapshot. go2rtc lists a running `xiaomi` producer without
`url`, so the go2rtc client of Home Assistant fails to read the list and
refuses the offer: "Unable to update the stream in go2rtc". The camera entity
therefore runs its own WebRTC with go2rtc and checks only its own stream.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DEFAULT_GO2RTC_URL = 'http://127.0.0.1:1984/'


def go2rtc_server(hass: HomeAssistant, url: str | None = None):
    """Return (url, session) of the go2rtc server Home Assistant uses."""
    if not url:
        config = hass.data.get('go2rtc')  # Go2RtcConfig of the go2rtc integration
        if config is not None and getattr(config, 'url', None):
            return str(config.url), config.session
        url = DEFAULT_GO2RTC_URL
    return url, async_get_clientsession(hass)


class Go2rtcStream:
    """One go2rtc stream of a camera, with its WebRTC sessions."""

    def __init__(self, hass: HomeAssistant, name: str, server_url: str | None = None):
        self.hass = hass
        self.name = name
        self.server_url = server_url
        self._added_source = None
        self._sessions: dict = {}

    def _server(self):
        return go2rtc_server(self.hass, self.server_url)

    async def _stream_info(self, url, session) -> dict | None:
        """This stream as go2rtc lists it, read without the strict model."""
        async with session.get(f'{url.rstrip("/")}/api/streams', params={'src': self.name}) as resp:
            if resp.status == 404:
                return None
            resp.raise_for_status()
            return await resp.json(content_type=None)

    async def async_ensure(self, get_source: Callable[[bool], Awaitable[str | None]]):
        """Add the stream to go2rtc, unless it already runs.

        get_source(fresh) returns the xiaomi:// URL; fresh asks for new keys.
        """
        from go2rtc_client import Go2RtcRestClient

        url, session = self._server()
        try:
            info = await self._stream_info(url, session)
        except Exception as exc:
            raise HomeAssistantError(f'go2rtc at {url} is not reachable: {exc}') from exc
        producers = (info or {}).get('producers') or []
        if any(p.get('format_name') for p in producers if isinstance(p, dict)):
            # Connected to the camera: its keys are only needed to connect
            return url, session
        # Not connected: the keys may be old, ask for new ones
        source = await get_source(bool(info) and self._added_source is not None)
        if not source:
            raise HomeAssistantError('The camera has no stream source')
        if info is None or source != self._added_source:
            try:
                await Go2RtcRestClient(session, url).streams.add(self.name, [source])
            except Exception as exc:
                raise HomeAssistantError(f'Unable to add the stream to go2rtc: {exc}') from exc
            self._added_source = source
        return url, session

    async def async_snapshot(self, get_source, width=None, height=None) -> bytes | None:
        from go2rtc_client import Go2RtcRestClient

        url, session = await self.async_ensure(get_source)
        try:
            return await Go2RtcRestClient(session, url).get_jpeg_snapshot(self.name, width, height)
        except Exception as exc:
            raise HomeAssistantError(f'Unable to get image from go2rtc: {exc}') from exc

    async def async_webrtc_offer(self, get_source, offer_sdp, session_id, send_message, ice_servers):
        from go2rtc_client.ws import (
            Go2RtcWsClient,
            ReceiveMessages,
            WebRTCAnswer,
            WebRTCCandidate,
            WebRTCOffer,
            WsError,
        )
        from homeassistant.components.camera import WebRTCAnswer as HAWebRTCAnswer
        from homeassistant.components.camera import WebRTCCandidate as HAWebRTCCandidate
        from homeassistant.components.camera import WebRTCError
        from webrtc_models import RTCIceCandidateInit

        try:
            url, session = await self.async_ensure(get_source)
        except HomeAssistantError as exc:
            send_message(WebRTCError('go2rtc_webrtc_offer_failed', str(exc)))
            return

        ws_client = Go2RtcWsClient(session, url, source=self.name)
        self._sessions[session_id] = ws_client

        def on_messages(message: ReceiveMessages):
            if isinstance(message, WebRTCCandidate):
                value = HAWebRTCCandidate(RTCIceCandidateInit(message.candidate))
            elif isinstance(message, WebRTCAnswer):
                value = HAWebRTCAnswer(message.sdp)
            elif isinstance(message, WsError):
                value = WebRTCError('go2rtc_webrtc_offer_failed', message.error)
            else:
                return
            send_message(value)

        ws_client.subscribe(on_messages)
        await ws_client.send(WebRTCOffer(offer_sdp, ice_servers))

    async def async_webrtc_candidate(self, session_id, candidate):
        from go2rtc_client.ws import WebRTCCandidate

        if ws_client := self._sessions.get(session_id):
            await ws_client.send(WebRTCCandidate(candidate.candidate))

    def close_session(self, session_id):
        if ws_client := self._sessions.pop(session_id, None):
            self.hass.async_create_task(ws_client.close())

    def close_all(self):
        for session_id in list(self._sessions):
            self.close_session(session_id)
