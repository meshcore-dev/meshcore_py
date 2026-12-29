from unittest.mock import AsyncMock

import pytest

from meshcore.commands import CommandHandler
from meshcore.events import Event, EventType


@pytest.mark.asyncio
async def test_sign_stops_when_a_chunk_is_not_confirmed():
    commands = CommandHandler()
    commands.send = AsyncMock(side_effect=[
        Event(EventType.SIGN_START, {"max_length": 8192}),
        Event(EventType.ERROR, {"reason": "no_event_received"}),
        Event(EventType.SIGNATURE, {"signature": bytes(64)}),
    ])
    result = await commands.sign(b"data")
    assert result.type == EventType.ERROR
