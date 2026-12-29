"""The firmware only adds the SNR to messages after CMD_DEVICE_QUERY."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from meshcore import MeshCore
from meshcore.events import Event, EventType


@pytest.mark.asyncio
async def test_connect_and_reconnect_send_the_device_query():
    connection = MagicMock()
    connection.connect = AsyncMock(return_value="fake")
    connection.disconnect = AsyncMock()
    mc = MeshCore(connection)
    sent = []

    async def send(data, *args, **kwargs):
        sent.append(bytes(data[:2]))
        return Event(EventType.SELF_INFO, {})

    mc.commands.send = send
    await mc.connect()
    assert sent[0][0] == 0x01 and sent[1] == b"\x16\x03"
    sent.clear()
    await mc._on_reconnect()
    assert sent[0][0] == 0x01 and sent[1] == b"\x16\x03"
    await mc.disconnect()
