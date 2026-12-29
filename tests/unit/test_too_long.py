"""The firmware does not answer a frame that is too long, so do not send it."""

from unittest.mock import AsyncMock

import pytest

from meshcore.commands import CommandHandler
from meshcore.commands.base import MAX_FRAME_SIZE
from meshcore.events import EventDispatcher, EventType

DST = bytes(32)


@pytest.fixture
def commands():
    handler = CommandHandler(default_timeout=0.1)
    handler.set_dispatcher(EventDispatcher())
    handler._sender_func = AsyncMock()
    return handler


@pytest.mark.asyncio
async def test_too_long_frame_is_refused_at_once(commands):
    result = await commands.send(bytes(MAX_FRAME_SIZE + 1), [EventType.OK], timeout=30)
    assert result.payload["reason"] == "frame_too_long"
    commands._sender_func.assert_not_awaited()
    await commands.send(bytes(MAX_FRAME_SIZE), [EventType.OK])
    commands._sender_func.assert_awaited_once()


@pytest.mark.asyncio
async def test_message_limit_is_counted_in_bytes(commands):
    result = await commands.send_msg(DST, "ż" * 81)
    assert result.payload["reason"] == "message_too_long"
    commands._sender_func.assert_not_awaited()
    await commands.send_msg(DST, "ż" * 80)
    commands._sender_func.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_gives_up_and_keeps_the_path(commands):
    commands.set_contact_getter_by_prefix(lambda prefix: None)
    commands.reset_path = AsyncMock()
    assert await commands.send_msg_with_retry(DST, "x" * 161) is None
    commands.reset_path.assert_not_awaited()
    commands._sender_func.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_keeps_the_path_when_flooding_from_the_start(commands):
    commands.set_contact_getter_by_prefix(lambda prefix: None)
    commands.reset_path = AsyncMock()
    assert await commands.send_msg_with_retry(DST, "x" * 161, flood_after=0) is None
    commands.reset_path.assert_not_awaited()
    commands._sender_func.assert_not_awaited()
