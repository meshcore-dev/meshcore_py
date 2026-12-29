"""start_auto_message_fetching() has to read every message the device holds."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from meshcore import MeshCore
from meshcore.events import EventType

MSGS_WAITING = b"\x83"
ERR = b"\x01\x03"
NO_MORE_MSGS = b"\x0a"


def channel_msg(text):
    return b"\x08\x00\xff\x00" + (1700000000).to_bytes(4, "little") + text.encode()


class FakeDevice:
    """Answers the commands the auto fetch uses from a queue of messages."""

    def __init__(self, texts):
        self.queue = [channel_msg(t) for t in texts]
        self.after_empty = []  # arrives right behind a "no more messages" answer
        self.errors = 0  # ERR replies meant for another command
        self.requests = 0
        self.reader = None

    def set_reader(self, reader):
        self.reader = reader

    def set_disconnect_callback(self, callback):
        pass

    async def connect(self):
        return "fake"

    async def disconnect(self):
        pass

    async def send(self, data):
        if data[0] != 0x0A:
            return
        self.requests += 1
        if self.errors:
            self.errors -= 1
            await self.reader.handle_rx(bytearray(ERR))
            # our own answer follows the other command's one
            asyncio.get_running_loop().call_later(
                0.05, lambda: asyncio.ensure_future(self._answer())
            )
            return
        await self._answer()

    async def _answer(self):
        if self.queue:
            await self.reader.handle_rx(bytearray(self.queue.pop(0)))
            return
        await self.reader.handle_rx(bytearray(NO_MORE_MSGS))
        if self.after_empty:
            self.queue.append(channel_msg(self.after_empty.pop(0)))
            await self.reader.handle_rx(bytearray(MSGS_WAITING))


async def start(device):
    mc = MeshCore(device)
    mc.commands.send_appstart = AsyncMock(return_value=MagicMock(type=EventType.SELF_INFO))
    await mc.connect()
    got = []
    mc.subscribe(EventType.CHANNEL_MSG_RECV, lambda e: got.append(e.payload["text"]))
    return mc, got


@pytest.mark.asyncio
async def test_start_reads_the_whole_queue():
    mc, got = await start(FakeDevice(["a", "b", "c"]))
    await mc.start_auto_message_fetching()
    await asyncio.sleep(0.6)
    await mc.disconnect()
    assert got == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_message_right_behind_the_last_answer_is_read():
    device = FakeDevice([])
    mc, got = await start(device)
    await mc.start_auto_message_fetching()
    await asyncio.sleep(0.2)
    device.queue = [channel_msg("a")]
    device.after_empty = ["b"]
    await device.reader.handle_rx(bytearray(MSGS_WAITING))
    await asyncio.sleep(0.6)
    await mc.disconnect()
    assert got == ["a", "b"]


@pytest.mark.asyncio
async def test_reconnect_reads_what_came_in_meanwhile():
    device = FakeDevice([])
    mc, got = await start(device)
    await mc.start_auto_message_fetching()
    await asyncio.sleep(0.2)
    device.queue = [channel_msg("a"), channel_msg("b")]
    await mc._on_reconnect()
    await asyncio.sleep(0.6)
    await mc.disconnect()
    assert got == ["a", "b"]


@pytest.mark.asyncio
async def test_reconnect_does_not_fake_a_push_to_subscribers():
    device = FakeDevice([])
    mc, got = await start(device)
    pushes = []
    mc.subscribe(EventType.MESSAGES_WAITING, lambda e: pushes.append(e))
    await mc.start_auto_message_fetching()
    await asyncio.sleep(0.2)
    device.queue = [channel_msg("a")]
    await mc._on_reconnect()
    await asyncio.sleep(0.6)
    await mc.disconnect()
    assert got == ["a"]
    assert pushes == []


@pytest.mark.asyncio
async def test_error_for_another_command_does_not_stop_the_fetch():
    device = FakeDevice(["a", "b", "c"])
    device.errors = 1
    mc, got = await start(device)
    await mc.start_auto_message_fetching()
    await asyncio.sleep(1.5)
    await mc.disconnect()
    assert got == ["a", "b", "c"]
    assert device.queue == []


@pytest.mark.asyncio
async def test_fetch_gives_up_when_every_request_fails(caplog):
    class Broken(FakeDevice):
        async def send(self, data):
            if data[0] == 0x0A:
                self.requests += 1
                await self.reader.handle_rx(bytearray(ERR))

    device = Broken([])
    mc, got = await start(device)
    await mc.start_auto_message_fetching()
    await asyncio.sleep(3)
    assert mc._auto_fetch_task.done()
    assert device.requests == 5
    assert "giving up" in caplog.text
    await mc.disconnect()


@pytest.mark.asyncio
async def test_starting_twice_keeps_one_reader():
    device = FakeDevice([])
    mc = MeshCore(device)
    reading = []
    release = asyncio.Event()

    async def slow_get_msg():
        reading.append(asyncio.current_task())
        await release.wait()
        return MagicMock(type=EventType.NO_MORE_MSGS)

    mc.commands.get_msg = slow_get_msg

    def watchers():
        subs = mc.dispatcher.subscriptions
        return sum(s.event_type == EventType.MESSAGES_WAITING for s in subs)

    await mc.start_auto_message_fetching()
    await asyncio.sleep(0)
    await mc.start_auto_message_fetching()
    await asyncio.sleep(0)
    assert len(reading) == 1
    assert watchers() == 1

    await mc.stop_auto_message_fetching()
    assert reading[0].done()
    assert watchers() == 0
