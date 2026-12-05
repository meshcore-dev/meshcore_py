"""Tests for reconnect-path fixes."""

import asyncio

import pytest

from meshcore.connection_manager import ConnectionManager
from meshcore.events import Event, EventDispatcher, EventType


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeConnection:
    """Minimal stub that satisfies ConnectionProtocol."""

    def __init__(self, connect_results=None):
        """
        Args:
            connect_results: iterator of return values for successive
                connect() calls.  ``None`` means soft failure; a string
                means success; raising is also supported via sentinel.
        """
        self._connect_results = list(connect_results or ["ok"])
        self._call_index = 0
        self.connect_calls = 0
        self.reader = None

    async def connect(self):
        self.connect_calls += 1
        if self._call_index < len(self._connect_results):
            result = self._connect_results[self._call_index]
            self._call_index += 1
        else:
            result = self._connect_results[-1]
        if isinstance(result, Exception):
            raise result
        return result

    async def disconnect(self):
        pass

    async def send(self, data):
        pass

    def set_reader(self, reader):
        self.reader = reader


class RaisingConnection(FakeConnection):
    """Connection that raises on every connect() attempt."""

    def __init__(self, exc=None):
        super().__init__()
        self._exc = exc or ConnectionError("boom")

    async def connect(self):
        raise self._exc


class _EventCollector:
    """Subscribes to all events and records them."""

    def __init__(self, dispatcher: EventDispatcher):
        self.events: list[Event] = []
        dispatcher.subscribe(None, self._on_event)

    async def _on_event(self, event: Event):
        self.events.append(event)


# ---------------------------------------------------------------------------
# TCP connect() should return a plain value, not an asyncio.Future
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tcp_connect_returns_plain_string():
    """TCPConnection.connect() returns self.host (a plain string), not an
    asyncio.Future.  We test indirectly via ConnectionManager — the
    CONNECTED event payload should contain a plain string, not a Future
    object."""
    conn = FakeConnection(connect_results=["10.0.0.1"])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        collector = _EventCollector(dispatcher)
        mgr = ConnectionManager(conn, dispatcher)

        result = await mgr.connect()

        assert result == "10.0.0.1"
        # Give the dispatcher a moment to deliver the event
        await asyncio.sleep(0.05)
        connected_events = [e for e in collector.events if e.type == EventType.CONNECTED]
        assert len(connected_events) == 1
        payload = connected_events[0].payload
        assert payload["connection_info"] == "10.0.0.1"
        # The payload value must NOT be an asyncio.Future
        assert not isinstance(payload["connection_info"], asyncio.Future)
    finally:
        await dispatcher.stop()


# ---------------------------------------------------------------------------
# Reconnect attempts must not compound (no tail-recursive create_task)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reconnect_loop_does_not_compound():
    """_attempt_reconnect must use a single iterative loop.  After
    max_reconnect_attempts failures, exactly that many connect() calls
    should have been made — no exponential fan-out from orphaned tasks."""
    # All attempts fail (return None)
    conn = FakeConnection(connect_results=[None, None, None, None])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        collector = _EventCollector(dispatcher)
        mgr = ConnectionManager(
            conn, dispatcher, auto_reconnect=True, max_reconnect_attempts=3,
        )
        mgr._is_connected = True  # simulate a live connection

        await mgr.handle_disconnect("test_disconnect")
        # Wait for the reconnect loop to exhaust all attempts
        # (3 attempts × 1s sleep each, but we can just await the task)
        if mgr._reconnect_task:
            await mgr._reconnect_task

        # Exactly 3 connect() calls should have been made
        assert conn._call_index == 3

        # A DISCONNECTED event with max_attempts_exceeded should have fired
        await asyncio.sleep(0.05)
        disconnected = [e for e in collector.events if e.type == EventType.DISCONNECTED]
        assert len(disconnected) == 1
        assert disconnected[0].payload.get("max_attempts_exceeded") is True
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
async def test_disconnect_cancels_reconnect_loop():
    """disconnect() during an active reconnect loop must cancel the
    single task cleanly — no orphaned tasks left running."""
    # Simulate a connection that always fails (returns None), giving us
    # time to call disconnect() mid-loop.
    conn = FakeConnection(connect_results=[None, None, None, None, None])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        mgr = ConnectionManager(
            conn, dispatcher, auto_reconnect=True, max_reconnect_attempts=5,
        )
        mgr._is_connected = True

        await mgr.handle_disconnect("test_disconnect")

        # Let the first attempt start (wait just past the 1s sleep)
        await asyncio.sleep(1.2)
        assert conn._call_index >= 1  # at least one attempt made

        # Now disconnect — should cancel the loop
        await mgr.disconnect()

        assert mgr._reconnect_task is None
        calls_at_cancel = conn._call_index

        # Wait a bit and confirm no more attempts happened
        await asyncio.sleep(2)
        assert conn._call_index == calls_at_cancel
    finally:
        await dispatcher.stop()


# ---------------------------------------------------------------------------
# reconnect_callback (send_appstart) is called after reconnect
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reconnect_callback_called_after_reconnect():
    """When ConnectionManager reconnects successfully, the
    reconnect_callback (e.g. send_appstart) must be invoked."""
    callback_called = []

    async def fake_appstart():
        callback_called.append(True)

    # First connect() fails (None), second succeeds
    conn = FakeConnection(connect_results=[None, "10.0.0.1"])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        mgr = ConnectionManager(
            conn, dispatcher,
            auto_reconnect=True,
            max_reconnect_attempts=3,
            reconnect_callback=fake_appstart,
        )
        mgr._is_connected = True

        await mgr.handle_disconnect("test_disconnect")
        if mgr._reconnect_task:
            await mgr._reconnect_task

        assert len(callback_called) == 1
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
async def test_reconnect_callback_failure_does_not_crash_loop():
    """If the reconnect_callback raises, the reconnect still counts as
    successful (transport is up) — the callback failure is logged but
    does not crash the loop or leave the manager in a broken state."""
    async def failing_callback():
        raise RuntimeError("appstart failed")

    # connect() succeeds on first attempt
    conn = FakeConnection(connect_results=["10.0.0.1"])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        collector = _EventCollector(dispatcher)
        mgr = ConnectionManager(
            conn, dispatcher,
            auto_reconnect=True,
            max_reconnect_attempts=3,
            reconnect_callback=failing_callback,
        )
        mgr._is_connected = True

        await mgr.handle_disconnect("test_disconnect")
        if mgr._reconnect_task:
            await mgr._reconnect_task

        # Despite callback failure, CONNECTED event should have fired
        await asyncio.sleep(0.05)
        connected = [e for e in collector.events if e.type == EventType.CONNECTED]
        assert len(connected) == 1
        assert mgr._is_connected is True
    finally:
        await dispatcher.stop()


# ---------------------------------------------------------------------------
# connect() returning None is a soft failure (BLE scan miss)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_connect_none_is_soft_failure():
    """When connect() returns None (e.g. BLE scan found no device),
    ConnectionManager.connect() should NOT set _is_connected and should
    NOT emit a CONNECTED event."""
    conn = FakeConnection(connect_results=[None])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        collector = _EventCollector(dispatcher)
        mgr = ConnectionManager(conn, dispatcher)

        result = await mgr.connect()

        assert result is None
        assert mgr._is_connected is False
        await asyncio.sleep(0.05)
        connected = [e for e in collector.events if e.type == EventType.CONNECTED]
        assert len(connected) == 0
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
async def test_no_reconnect_callback_is_noop():
    """When no reconnect_callback is provided (backwards compat for
    direct ConnectionManager users), reconnect should still work."""
    conn = FakeConnection(connect_results=["10.0.0.1"])
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        mgr = ConnectionManager(
            conn, dispatcher,
            auto_reconnect=True,
            max_reconnect_attempts=3,
            # No reconnect_callback — default None
        )
        mgr._is_connected = True

        await mgr.handle_disconnect("test_disconnect")
        if mgr._reconnect_task:
            await mgr._reconnect_task

        assert mgr._is_connected is True
    finally:
        await dispatcher.stop()


class CallbackDuringDisconnectConnection(FakeConnection):
    """Transport whose disconnect() fires the disconnect callback, the way
    a BLE transport does for a link it closes."""

    def __init__(self):
        super().__init__()
        self.disconnect_callback = None
        self.disconnect_calls = 0

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_callback is not None:
            await self.disconnect_callback("ble_disconnect")


@pytest.mark.asyncio
async def test_manual_disconnect_does_not_start_auto_reconnect():
    """A disconnect callback the transport fires during disconnect() is
    planned teardown, not a link loss: auto_reconnect must not spawn a
    reconnect loop for it and must not reconnect the closed transport."""
    conn = CallbackDuringDisconnectConnection()
    dispatcher = EventDispatcher()
    await dispatcher.start()
    try:
        collector = _EventCollector(dispatcher)
        mgr = ConnectionManager(
            conn, dispatcher, auto_reconnect=True, max_reconnect_attempts=3,
        )
        await mgr.connect()
        conn.disconnect_callback = mgr.handle_disconnect

        await mgr.disconnect()

        assert mgr._reconnect_task is None
        assert mgr.is_connected is False
        assert conn.disconnect_calls == 1

        # past the reconnect loop's delay, no reconnect attempt happened
        await asyncio.sleep(1.2)
        assert conn.connect_calls == 1

        # the planned disconnect is reported once, as a manual disconnect
        await asyncio.sleep(0.05)
        disconnected = [e for e in collector.events if e.type == EventType.DISCONNECTED]
        assert len(disconnected) == 1
        assert disconnected[0].payload == {"reason": "manual_disconnect"}
    finally:
        await dispatcher.stop()


@pytest.mark.asyncio
async def test_manual_stop_owns_an_in_flight_initial_connection():
    entered = asyncio.Event()
    resume = asyncio.Event()
    closing = asyncio.Event()
    events = []

    class PendingConnection(FakeConnection):
        lock = asyncio.Lock()

        async def connect(self):
            async with self.lock:
                entered.set()
                await resume.wait()
                return await super().connect()

        async def disconnect(self):
            closing.set()
            async with self.lock:
                await manager.handle_disconnect("ble_disconnect")

    class Dispatcher:
        async def dispatch(self, event):
            events.append(event)

    conn = PendingConnection()
    manager = ConnectionManager(conn, Dispatcher(), auto_reconnect=True)
    attempt = asyncio.create_task(manager.connect())
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(manager.disconnect())
        await asyncio.sleep(0)
        assert manager._disconnecting
        assert not closing.is_set()
        resume.set()
        assert await asyncio.wait_for(attempt, 2) is None
        await asyncio.wait_for(stop, 2)
        assert manager.is_connected is False
        assert manager._reconnect_task is None
        assert conn.connect_calls == 1
        assert [e.type for e in events] == [EventType.DISCONNECTED]
        assert events[0].payload == {"reason": "manual_disconnect"}
    finally:
        resume.set()
        for task in (attempt, stop):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (attempt, stop) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed_closed", [False, True])
async def test_failed_manual_stop_preserves_only_an_open_connection(confirmed_closed):
    events = []

    class Dispatcher:
        async def dispatch(self, event):
            events.append(event)

    class FailingConnection(FakeConnection):
        async def disconnect(self):
            if confirmed_closed:
                await manager.handle_disconnect("ble_disconnect")
            raise OSError("teardown failed")

    conn = FailingConnection()
    manager = ConnectionManager(conn, Dispatcher(), auto_reconnect=True)
    await manager.connect()
    with pytest.raises(OSError, match="teardown failed"):
        await manager.disconnect()
    assert manager.is_connected is not confirmed_closed
    assert manager._reconnect_task is None
    conn.disconnect = FakeConnection().disconnect
    await manager.disconnect()
    assert not manager.is_connected
    assert [e.type for e in events] == [EventType.CONNECTED, EventType.DISCONNECTED]


@pytest.mark.asyncio
async def test_failed_reconnect_task_does_not_prevent_manual_teardown():
    conn = CallbackDuringDisconnectConnection()
    manager = ConnectionManager(conn, auto_reconnect=True)
    conn.disconnect_callback = manager.handle_disconnect
    await manager.connect()

    async def failed_reconnect():
        raise OSError("reconnect cleanup failed")

    task = asyncio.create_task(failed_reconnect())
    await asyncio.wait({task})
    manager._reconnect_task = task
    with pytest.raises(OSError, match="reconnect cleanup failed"):
        await manager.disconnect()
    assert conn.disconnect_calls == 1
    assert not manager.is_connected
    assert manager._reconnect_task is None


@pytest.mark.asyncio
async def test_cancelled_manual_stop_retains_ownership_until_teardown():
    entered = asyncio.Event()
    resume = asyncio.Event()
    closing = asyncio.Event()
    closed = asyncio.Event()

    class PendingConnection(FakeConnection):
        lock = asyncio.Lock()

        async def connect(self):
            async with self.lock:
                entered.set()
                await resume.wait()
                return await super().connect()

        async def disconnect(self):
            closing.set()
            async with self.lock:
                closed.set()
                await manager.handle_disconnect("ble_disconnect")

    manager = ConnectionManager(PendingConnection(), auto_reconnect=True)
    attempt = asyncio.create_task(manager.connect())
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(manager.disconnect())
        await asyncio.sleep(0)
        assert manager._disconnecting
        assert not closing.is_set()
        stop.cancel()
        await asyncio.sleep(0)
        assert not stop.done()
        assert manager._disconnecting
        assert not closed.is_set()
        resume.set()
        assert await asyncio.wait_for(attempt, 2) is None
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop, 2)
        assert closed.is_set()
        assert not manager.is_connected
        assert manager._reconnect_task is None
    finally:
        resume.set()
        for task in (attempt, stop):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in (attempt, stop) if t is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_stop_does_not_treat_old_loss_as_closure_of_new_link():
    entered = asyncio.Event()
    resume = asyncio.Event()
    closing = asyncio.Event()

    class PendingConnection(FakeConnection):
        lock = asyncio.Lock()

        async def connect(self):
            async with self.lock:
                entered.set()
                await resume.wait()
                # A loss from the old link is observed before this attempt
                # establishes its replacement.
                await manager.handle_disconnect("ble_disconnect")
                return await super().connect()

        async def disconnect(self):
            closing.set()
            async with self.lock:
                raise OSError("replacement still open")

    manager = ConnectionManager(PendingConnection(), auto_reconnect=True)
    attempt = asyncio.create_task(manager.connect())
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(manager.disconnect())
        await asyncio.sleep(0)
        assert manager._disconnecting
        assert not closing.is_set()
        resume.set()
        assert await asyncio.wait_for(attempt, 2) is None
        with pytest.raises(OSError, match="replacement still open"):
            await asyncio.wait_for(stop, 2)
        assert manager.is_connected
        assert manager._reconnect_task is None
    finally:
        resume.set()
        for task in (attempt, stop):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in (attempt, stop) if t is not None), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_kind", ["tcp", "serial"])
async def test_stop_closes_a_native_transport_opened_after_stop_begins(transport_kind, monkeypatch):
    from unittest.mock import MagicMock
    from meshcore.serial_cx import SerialConnection
    from meshcore.tcp_cx import TCPConnection

    entered, resume = asyncio.Event(), asyncio.Event()
    native = MagicMock()

    async def open_tcp(factory, *args, **kwargs):
        entered.set()
        await resume.wait()
        protocol = factory()
        protocol.connection_made(native)
        return native, protocol

    async def open_serial(loop, factory, *args, **kwargs):
        return await open_tcp(factory, *args, **kwargs)

    if transport_kind == "tcp":
        conn = TCPConnection("localhost", 4000)
        monkeypatch.setattr(asyncio.get_running_loop(), "create_connection", open_tcp)
    else:
        conn = SerialConnection("/dev/null", 115200)
        monkeypatch.setattr("meshcore.serial_cx.serial_asyncio.create_serial_connection", open_serial)

    manager = ConnectionManager(conn, auto_reconnect=True)
    attempt = asyncio.create_task(manager.connect())
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(manager.disconnect())
        await asyncio.sleep(0)
        assert manager._disconnecting
        assert not stop.done()
        native.close.assert_not_called()
        resume.set()
        assert await asyncio.wait_for(attempt, 2) is None
        await asyncio.wait_for(stop, 2)
        native.close.assert_called_once()
        assert conn.transport is None
        assert not manager.is_connected
    finally:
        resume.set()
        await asyncio.gather(*(t for t in (attempt, stop) if t), return_exceptions=True)


@pytest.mark.asyncio
async def test_manual_stop_retires_reconnect_callback_without_lock_cycle():
    entered = asyncio.Event()
    cleanup_done = asyncio.Event()
    conn = CallbackDuringDisconnectConnection()

    async def callback():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            await manager.disconnect()
            cleanup_done.set()

    manager = ConnectionManager(conn, auto_reconnect=True, reconnect_callback=callback)
    conn.disconnect_callback = manager.handle_disconnect
    await manager.connect()
    await manager.handle_disconnect("ble_disconnect")
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(manager.disconnect(), 2)
    assert cleanup_done.is_set()
    assert conn.disconnect_calls == 1
    assert not manager.is_connected


@pytest.mark.asyncio
async def test_manual_stop_closes_transport_even_when_callback_resists_cancellation():
    entered, resume, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    conn = CallbackDuringDisconnectConnection()

    async def callback():
        try:
            entered.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await resume.wait()
            # A retired callback cannot restart or tear down a newer link.
            assert await manager.connect() is None
            await manager.disconnect()

    manager = ConnectionManager(conn, auto_reconnect=True, reconnect_callback=callback)
    manager.RECONNECT_STOP_TIMEOUT = 0.02
    conn.disconnect_callback = manager.handle_disconnect
    await manager.connect()
    await manager.handle_disconnect("ble_disconnect")
    old = manager._reconnect_task
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(manager.disconnect(), 2)
        assert cancelled.is_set()
        assert not old.done()
        assert conn.disconnect_calls == 1
        assert not manager.is_connected
        assert await manager.connect() == "ok"
        resume.set()
        await asyncio.wait_for(old, 2)
        assert manager.is_connected
        assert conn.disconnect_calls == 1
        assert conn.connect_calls == 3
    finally:
        resume.set()
        await asyncio.gather(old, return_exceptions=True)


@pytest.mark.asyncio
async def test_superseded_reconnect_callback_cannot_publish_old_link():
    first_entered, first_resume = asyncio.Event(), asyncio.Event()
    second_done = asyncio.Event()
    events = []
    callback_count = 0

    class Dispatcher:
        async def dispatch(self, event):
            events.append(event)
            if event.type == EventType.CONNECTED and event.payload.get("connection_info") == "B":
                second_done.set()

    async def callback():
        nonlocal callback_count
        callback_count += 1
        if callback_count == 1:
            first_entered.set()
            await first_resume.wait()

    manager = ConnectionManager(FakeConnection(["initial", "A", "B"]), Dispatcher(),
                                auto_reconnect=True, reconnect_callback=callback)
    await manager.connect()
    await manager.handle_disconnect("ble_disconnect")
    first = manager._reconnect_task
    try:
        await asyncio.wait_for(first_entered.wait(), 2)
        await manager.handle_disconnect("ble_disconnect")
        await asyncio.wait_for(second_done.wait(), 2)
        first_resume.set()
        await asyncio.wait_for(first, 2)
        assert [e.payload["connection_info"] for e in events if e.type == EventType.CONNECTED] == ["initial", "B"]
        assert manager.is_connected
    finally:
        first_resume.set()
        await manager.disconnect()
        await asyncio.gather(first, return_exceptions=True)
