"""An action must be sent by LAN only once, whatever happens to the answer."""
import asyncio
import json
from unittest.mock import patch

import pytest

from custom_components.xiaomi_miot.core import mini_miio
from custom_components.xiaomi_miot.core.device import MiotDevice
from custom_components.xiaomi_miot.core.utils import DeviceException

AsyncSocket = mini_miio.AsyncSocket  # it is replaced in the tests
HELLO_ANSWER = b"\x21\x31" + bytes(6) + (1).to_bytes(4, "big") + (100).to_bytes(4, "big") + bytes(16)


class Network:
    """`answers` are for the commands, `pings` for the handshakes."""

    def __init__(self, pings=(), answers=()):
        self.pings, self.answers = list(pings), list(answers)
        self.handshakes, self.commands = 0, []

    def make_socket(self):
        net = self

        class Socket(AsyncSocket):
            async def connect(self, addr):
                self.last = None

            def sendto(self, data):
                self.last = data
                if data == mini_miio.HELLO:
                    net.handshakes += 1
                else:
                    net.commands.append(json.loads(data))

            def close(self):
                pass

            async def recv(self, *args):
                if self.last == mini_miio.HELLO:
                    if net.pings and not net.pings.pop(0):
                        raise asyncio.TimeoutError
                    return HELLO_ANSWER
                answer = net.answers.pop(0) if net.answers else "ok"
                if answer == "lost":
                    raise asyncio.TimeoutError
                if answer == "empty":
                    return b""
                msg_id = net.commands[-1]["id"] + (answer == "wrong id")
                return json.dumps({"id": msg_id, "result": {"code": 0}}).encode()

        return Socket()


async def send(network, client=None, **kwargs):
    client = client or mini_miio.AsyncMiIO("192.0.2.1", "0" * 32)
    pack = lambda self, msg_id, method, params=None: json.dumps({"id": msg_id, "method": method}).encode()
    with patch.object(mini_miio, "AsyncSocket", network.make_socket), \
         patch.object(mini_miio.AsyncMiIO, "_pack_raw", pack), \
         patch.object(mini_miio.AsyncMiIO, "_unpack_raw", lambda self, raw: raw):
        return await MiotDevice(None, client).async_send("action", {}, **kwargs)


async def test_successful_answer_is_returned():
    network = Network()
    assert await send(network, repeat=False) == {"code": 0}
    assert len(network.commands) == 1


@pytest.mark.parametrize("answer", ["lost", "empty", "wrong id"])
async def test_action_without_an_answer_is_not_repeated(answer):
    network = Network(answers=[answer])
    with pytest.raises(DeviceException, match="No response"):
        await send(network, repeat=False)
    assert len(network.commands) == 1


async def test_only_the_handshake_is_retried():
    network = Network(pings=[False, False, True])
    assert await send(network, repeat=False) == {"code": 0}
    assert network.handshakes == 3 and len(network.commands) == 1

    # Sent after a failed handshake: it is not reported as an offline device.
    network = Network(pings=[False, True], answers=["lost"])
    with pytest.raises(DeviceException, match="No response"):
        await send(network, repeat=False)
    assert len(network.commands) == 1


async def test_nothing_is_sent_without_a_handshake():
    network = Network(pings=[False] * 3)
    with pytest.raises(DeviceException, match="Unable to discover"):
        await send(network, repeat=False)
    assert network.handshakes == 3 and not network.commands


async def test_handshake_is_fresh_because_an_old_one_would_lose_the_action():
    client = mini_miio.AsyncMiIO("192.0.2.1", "0" * 32)
    client.delta_ts = 5
    network = Network()
    await send(network, client, repeat=False)
    assert network.handshakes == 1

    client.delta_ts = 5
    network = Network()
    await send(network, client)
    assert network.handshakes == 0


async def test_other_requests_are_repeated_as_before():
    network = Network(answers=["lost", "wrong id", "ok"])
    assert await send(network) == {"code": 0}
    assert len({c["id"] for c in network.commands}) == 3
