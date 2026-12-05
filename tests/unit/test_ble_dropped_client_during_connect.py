"""A link drop while connect() is in flight does not release the client's
D-Bus connection under the running connect() (the a66dab8 follow-up).

On Linux, bleak releases a client's D-Bus connection only in disconnect().
When a link drops while BLEConnection.connect() is still working on that
client, the background release called disconnect() concurrently with the
in-flight connect(): the next D-Bus call of the attempt ran on a released
bus ('NoneType' object has no attribute 'call'), bleak's cancel path warned
'Failed to cancel connection' with an empty error, and pending calls failed
with '[Errno 9] Bad file descriptor'. The release is now deferred to the end
of the attempt.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meshcore import ble_pairing
from meshcore.ble_cx import BLEConnection

pytestmark = pytest.mark.asyncio

ADDRESS = "AA:BB:CC:DD:EE:FF"


class StubClient:
    """Stands in for a BleakClient, counting its disconnect() calls."""

    def __init__(self, address, disconnected_callback=None):
        self.address = address
        self.is_connected = False
        self.disconnected_callback = disconnected_callback
        self.disconnect_calls = 0
        self.disconnect_calls_at_drop = None
        self.services = MagicMock()

    async def connect(self):
        self.is_connected = True

    async def start_notify(self, uuid, callback):
        pass

    async def disconnect(self):
        # As bleak does: the callback runs only for a link that was up, and a
        # second call does nothing to the device.
        self.disconnect_calls += 1
        if self.is_connected:
            self.drop()

    def drop(self):
        """The link drops, and bleak calls the disconnected callback."""
        self.is_connected = False
        self.disconnect_calls_at_drop = self.disconnect_calls
        self.disconnected_callback(self)


class DroppingWhileConnectingClient(StubClient):
    """A client whose link drops before its own connect() finishes."""

    async def connect(self):
        self.is_connected = True
        # bleak reports the drop while the connect attempt is still in
        # flight: the disconnected callback runs inside this coroutine.
        self.drop()
        await asyncio.sleep(0)


class TwiceDroppingWhileConnectingClient(StubClient):
    """A client whose link drops twice inside one connect(): the board ends
    the first link, bleak's in-call retry re-establishes it, and the board
    drops the retried link before connect() finishes. Both drops run the
    disconnected callback while the attempt is in flight; the first callback
    has already reset the connection's self.client when the second fires."""

    def __init__(self, address, disconnected_callback=None):
        super().__init__(address, disconnected_callback)
        self.disconnect_calls_at_each_drop = []

    def drop(self):
        self.disconnect_calls_at_each_drop.append(self.disconnect_calls)
        super().drop()

    async def connect(self):
        self.is_connected = True
        self.drop()
        await asyncio.sleep(0)
        # the retry settled a new link, and the board drops it again
        self.is_connected = True
        self.drop()
        await asyncio.sleep(0)


class StalledConnectingClient(StubClient):
    """A client whose connect() stays in flight until released, the way a
    real acquisition holds its D-Bus connection before the link is up."""

    def __init__(self, address, disconnected_callback=None):
        super().__init__(address, disconnected_callback)
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    async def connect(self):
        self.entered.set()
        await self.gate.wait()
        await super().connect()


class ReleasingClient(StubClient):
    """A client whose disconnect() releases its D-Bus connection even when it
    found no link to close, as bleak 3.x does, and whose notification setup
    then fails on the released connection."""

    def __init__(self, address, disconnected_callback=None):
        super().__init__(address, disconnected_callback)
        self.bus = object()
        self.notifying = asyncio.Event()
        self.gate = asyncio.Event()

    async def start_notify(self, uuid, callback):
        self.notifying.set()
        await self.gate.wait()
        if self.bus is None:
            raise AttributeError("'NoneType' object has no attribute 'call'")

    async def disconnect(self):
        self.disconnect_calls += 1
        self.bus = None
        if self.is_connected:
            self.drop()


class Clients:
    """Replaces BleakClient: hands out one client in turn, and keeps them."""

    def __init__(self, *kinds):
        self.kinds = list(kinds)
        self.made = []
        self.created = asyncio.Event()

    def __call__(self, address, disconnected_callback=None):
        client = self.kinds.pop(0)(address, disconnected_callback)
        self.made.append(client)
        self.created.set()
        return client


async def settle(cx):
    """Waits for the connection's background tasks."""
    while cx._background_tasks:
        await asyncio.gather(*cx._background_tasks, return_exceptions=True)


async def test_a_drop_while_connect_is_in_flight_releases_nothing_under_the_attempt():
    with patch(
        "meshcore.ble_cx.BleakClient", Clients(DroppingWhileConnectingClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        # The attempt ends in the reconnectable failure the adapter knows:
        # the drop reset the client mid-flight, so start_notify sees no
        # client and connect() reports failure without raising.
        assert await cx.connect() is None

        client = clients.made[0]
        # Nothing was released while the attempt was running.
        assert client.disconnect_calls_at_drop == 0
        assert client.disconnect_calls == 0

        # The deferred release runs once the attempt has finished.
        await settle(cx)
        assert client.disconnect_calls == 1


async def test_a_drop_after_a_finished_connect_still_releases_at_once():
    with patch("meshcore.ble_cx.BleakClient", Clients(StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        assert await cx.connect() == ADDRESS
        client = clients.made[0]

        client.drop()
        await settle(cx)

    assert client.disconnect_calls == 1
    assert client.disconnect_calls_at_drop == 0


async def test_a_failed_attempt_still_flushes_a_deferred_release():
    with patch(
        "meshcore.ble_cx.BleakClient", Clients(DroppingWhileConnectingClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        await cx.connect()

        # Whatever way the attempt ends, the deferred client is released.
        await settle(cx)
        assert clients.made[0].disconnect_calls == 1
        assert cx._deferred_release is None


async def test_a_second_drop_of_the_connecting_client_stays_deferred():
    """The board ends the link, bleak's retry re-establishes it, and the
    board drops the retried link too - both drops land in one connect().
    handle_disconnect #1 resets self.client when it returns, so the guard
    must not compare against self.client: neither drop may release under
    the attempt, and the client is released exactly once afterwards."""
    with patch(
        "meshcore.ble_cx.BleakClient", Clients(TwiceDroppingWhileConnectingClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        assert await cx.connect() is None

        client = clients.made[0]
        # Neither drop saw a release, in particular not the second one,
        # which arrived after the first callback had reset self.client.
        assert client.disconnect_calls_at_each_drop == [0, 0]
        assert client.disconnect_calls == 0

        # One deferred release afterwards, not two.
        await settle(cx)
        assert client.disconnect_calls == 1
        assert cx._deferred_release is None


async def test_a_late_callback_from_an_abandoned_client_leaves_the_new_attempt_alone():
    with patch(
        "meshcore.ble_cx.BleakClient", Clients(StubClient, StalledConnectingClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        assert await cx.connect() == ADDRESS
        old = clients.made[0]
        # The old link is down; its callback has not arrived yet.
        old.is_connected = False
        lost = AsyncMock()
        cx.set_disconnect_callback(lost)
        clients.created.clear()
        attempt = asyncio.create_task(cx.connect())
        try:
            await asyncio.wait_for(clients.created.wait(), 2)
            new = clients.made[1]
            await asyncio.wait_for(new.entered.wait(), 2)
            assert cx._connect_client is new
            old.disconnected_callback(old)
            await asyncio.wait_for(settle(cx), 2)
            assert old.disconnect_calls == 1
            assert cx.client is new
            assert cx._deferred_release is None
            lost.assert_not_awaited()
            new.gate.set()
            assert await asyncio.wait_for(attempt, 2) == ADDRESS
            assert cx.client is new
            assert new.disconnect_calls == 0
        finally:
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)


async def test_overlapping_attempts_wait_for_live_deferred_teardown():
    entered = asyncio.Event()
    resume = asyncio.Event()
    releasing = asyncio.Event()
    released = asyncio.Event()

    class RestoredClient(StubClient):
        async def connect(self):
            self.is_connected = True
            self.drop()
            entered.set()
            await resume.wait()
            self.is_connected = True

        async def disconnect(self):
            releasing.set()
            await released.wait()
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(RestoredClient, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        lost = AsyncMock()
        cx.set_disconnect_callback(lost)
        first = asyncio.create_task(cx.connect())
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            second = asyncio.create_task(cx.connect())
            await asyncio.sleep(0)
            assert len(clients.made) == 1
            assert cx._deferred_release is clients.made[0]
            resume.set()
            await asyncio.wait_for(releasing.wait(), 2)
            assert len(clients.made) == 1
            assert not second.done()
            released.set()
            assert await asyncio.wait_for(first, 2) is None
            assert await asyncio.wait_for(second, 2) == ADDRESS
            await asyncio.wait_for(settle(cx), 2)
            assert cx.client is clients.made[1]
            assert clients.made[0].disconnect_calls == 1
            lost.assert_awaited_once_with("ble_disconnect")
        finally:
            resume.set()
            released.set()
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)


async def test_a_release_cancelled_past_its_timeout_still_tears_the_client_down():
    """A timed-out release can close the link without proving native cleanup.
    Keep ownership until a subsequent release succeeds."""
    entered = asyncio.Event()
    dropped = asyncio.Event()
    resume = asyncio.Event()

    class TimedOutSettleClient(StubClient):
        async def connect(self):
            self.is_connected = True
            self.drop()
            dropped.set()
            await resume.wait()
            self.is_connected = True

        async def disconnect(self):
            entered.set()
            try:
                # still in flight when the release timeout lands
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                # bleak's failure path: client-side teardown, then raise
                if self.is_connected:
                    self.drop()
                raise

    with patch(
        "meshcore.ble_cx.BleakClient", Clients(TimedOutSettleClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        cx.DISCONNECT_TIMEOUT = 0.05
        attempt = asyncio.create_task(cx.connect())
        try:
            await asyncio.wait_for(dropped.wait(), 2)
            client = clients.made[0]
            assert cx._deferred_release is client
            resume.set()
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert await asyncio.wait_for(attempt, timeout=5) is None
            await asyncio.wait_for(settle(cx), timeout=2)
            assert client.is_connected is False
            assert client.disconnect_calls == 0  # the disconnect never completed
            assert cx._deferred_release is None
            assert cx._connecting is False
            assert cx.client is None
            assert cx._pending_release is not None
            client.disconnect = StubClient.disconnect.__get__(client)
            await cx.disconnect()
            assert cx._pending_release is None
        finally:
            resume.set()
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)


async def test_pairing_does_not_use_reset_client_after_drop(monkeypatch):
    monkeypatch.setattr(
        ble_pairing,
        "pair_with_passkey",
        AsyncMock(return_value=ble_pairing.PairingOutcome.UNAVAILABLE),
    )
    with patch("meshcore.ble_cx.BleakClient", Clients(DroppingWhileConnectingClient)) as clients:
        cx = BLEConnection(address=ADDRESS, pin="1234")
        assert await cx.connect() is None
        await asyncio.wait_for(settle(cx), 2)
        assert clients.made[0].disconnect_calls == 1


async def test_stop_during_an_in_flight_connect_waits_for_the_attempt():
    """disconnect() landing while connect() is still working must not touch
    the attempt client: on bleak 3.x a disconnect() releases the client's
    D-Bus connection even when it found no link to close, and the attempt
    keeps using that connection. The disconnect waits for the attempt to
    settle, then closes the link the attempt established."""
    with patch(
        "meshcore.ble_cx.BleakClient", Clients(StalledConnectingClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        attempt = asyncio.create_task(cx.connect())
        stop = None
        try:
            await asyncio.wait_for(clients.created.wait(), 2)
            client = clients.made[0]
            await asyncio.wait_for(client.entered.wait(), 2)
            assert cx._connect_client is client
            stop = asyncio.create_task(cx.disconnect())
            await asyncio.sleep(0)
            assert client.disconnect_calls == 0
            assert not stop.done()
            client.gate.set()
            assert await asyncio.wait_for(attempt, timeout=2) == ADDRESS
            await asyncio.wait_for(stop, timeout=2)
            assert client.is_connected is False
            await asyncio.wait_for(settle(cx), timeout=2)
            assert client.disconnect_calls == 1
        finally:
            for task in (attempt, stop):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (attempt, stop) if task is not None), return_exceptions=True)


async def test_stop_during_notification_setup_releases_nothing_under_the_attempt():
    """A manual stop waits until notification setup has unwound."""
    with patch("meshcore.ble_cx.BleakClient", Clients(ReleasingClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        attempt = asyncio.create_task(cx.connect())
        stop = None
        try:
            await asyncio.wait_for(clients.created.wait(), 2)
            client = clients.made[0]
            await asyncio.wait_for(client.notifying.wait(), 2)
            assert cx._connect_client is client
            stop = asyncio.create_task(cx.disconnect())
            await asyncio.sleep(0)
            assert not stop.done()
            assert client.disconnect_calls == 0
            client.gate.set()
            assert await asyncio.wait_for(attempt, timeout=2) == ADDRESS
            await asyncio.wait_for(stop, timeout=2)
            assert client.is_connected is False
            await asyncio.wait_for(settle(cx), timeout=2)
            assert client.disconnect_calls == 1
        finally:
            for task in (attempt, stop):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (attempt, stop) if task is not None), return_exceptions=True)


async def test_stalled_notification_setup_times_out_before_manual_stop():
    with patch("meshcore.ble_cx.BleakClient", Clients(ReleasingClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        cx.SETUP_TIMEOUT = 0.05
        attempt = asyncio.create_task(cx.connect())
        stop = None
        try:
            await asyncio.wait_for(clients.created.wait(), 2)
            client = clients.made[0]
            await asyncio.wait_for(client.notifying.wait(), 2)
            stop = asyncio.create_task(cx.disconnect())
            assert await asyncio.wait_for(attempt, 2) is None
            await asyncio.wait_for(stop, 2)
            assert not client.is_connected
            assert cx.rx_char is None
            await asyncio.wait_for(settle(cx), 2)
        finally:
            for task in (attempt, stop):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (attempt, stop) if task is not None), return_exceptions=True)


async def test_a_cancelled_attempt_keeps_ownership_until_the_settle_finishes():
    """connect() cancelled while it settles a link that bleak's in-call retry
    restored: the cancellation is absorbed until the release has finished, so
    the attempt lock stays held - a disconnect() cannot return while the
    restored link is still up, and a second connect() cannot create its
    client next to the release - and only then propagates to the caller."""
    entered = asyncio.Event()
    dropped = asyncio.Event()
    resume = asyncio.Event()
    release_gate = asyncio.Event()

    class CancelledSettleClient(StubClient):
        async def connect(self):
            self.is_connected = True
            self.drop()
            dropped.set()
            await resume.wait()
            self.is_connected = True

        async def disconnect(self):
            entered.set()
            await release_gate.wait()
            await super().disconnect()

    with patch(
        "meshcore.ble_cx.BleakClient", Clients(CancelledSettleClient, StubClient)
    ) as clients:
        cx = BLEConnection(address=ADDRESS)
        attempt = asyncio.create_task(cx.connect())
        stop = None
        second = None
        try:
            await asyncio.wait_for(dropped.wait(), 2)
            client = clients.made[0]
            assert cx._deferred_release is client
            resume.set()
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert not attempt.done()  # the settle is still running

            attempt.cancel()
            await asyncio.sleep(0)
            # the cancellation is absorbed while the settle is in flight
            assert not attempt.done()
            assert client.is_connected  # the restored link is still up

            # a disconnect() waits behind the teardown instead of returning
            # with the restored link up
            stop = asyncio.create_task(cx.disconnect())
            await asyncio.sleep(0)
            assert not stop.done()
            assert client.is_connected

            # a second attempt waits too: no client is created next to the
            # release
            second = asyncio.create_task(cx.connect())
            for _ in range(3):
                await asyncio.sleep(0)
            assert len(clients.made) == 1
            assert not second.done()

            release_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(attempt, timeout=2)
            await asyncio.wait_for(stop, timeout=2)
            assert await asyncio.wait_for(second, timeout=2) == ADDRESS
            await asyncio.wait_for(settle(cx), timeout=2)
            assert client.is_connected is False
            assert cx._deferred_release is None
            assert cx.client is clients.made[1]
            # the settle's release closed the restored link; its drop callback
            # re-deferred the client and the finished attempt cleared the slot
            assert client.disconnect_calls == 1
        finally:
            resume.set()
            release_gate.set()
            for task in (attempt, stop, second):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(t for t in (attempt, stop, second) if t is not None),
                return_exceptions=True,
            )
            await asyncio.wait_for(settle(cx), timeout=2)


async def test_cancelled_release_does_not_cancel_the_waiting_attempt():
    class CancelledReleaseClient(StubClient):
        async def connect(self):
            self.is_connected = True
            self.drop()
            self.is_connected = True

        async def disconnect(self):
            if not self.disconnect_calls:
                self.disconnect_calls += 1
                self.drop()
                raise asyncio.CancelledError
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(CancelledReleaseClient, StubClient)):
        cx = BLEConnection(address=ADDRESS)
        cx.DISCONNECT_TIMEOUT = 0.05
        assert await asyncio.wait_for(cx.connect(), 2) is None
        assert cx._pending_release is not None
        assert await asyncio.wait_for(cx.connect(), 2) == ADDRESS


async def test_release_completion_does_not_swallow_attempt_cancellation():
    cx = BLEConnection(address=ADDRESS)
    gate = asyncio.Event()
    release = asyncio.create_task(gate.wait())
    waiter = asyncio.create_task(cx._settle_release(release))
    try:
        await asyncio.sleep(0)
        release.add_done_callback(lambda _: waiter.cancel())
        gate.set()
        assert await asyncio.wait_for(waiter, 2) is True
        assert not release.cancelled()
    finally:
        gate.set()
        await asyncio.gather(release, waiter, return_exceptions=True)


async def test_unsettled_pending_release_blocks_replacement_and_stop():
    gate = asyncio.Event()

    class ResistantReleaseClient(StubClient):
        async def connect(self):
            self.is_connected = True
            self.drop()
            self.is_connected = True

        async def disconnect(self):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await gate.wait()
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(ResistantReleaseClient, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        cx.DISCONNECT_TIMEOUT = 0.02
        try:
            assert await asyncio.wait_for(cx.connect(), 2) is None
            assert cx._pending_release is not None
            assert await asyncio.wait_for(cx.connect(), 2) is None
            assert len(clients.made) == 1
            with pytest.raises(TimeoutError, match="unsettled"):
                await asyncio.wait_for(cx.disconnect(), 2)
            gate.set()
            await asyncio.wait_for(settle(cx), 2)
            assert await asyncio.wait_for(cx.connect(), 2) == ADDRESS
        finally:
            gate.set()
            await asyncio.wait_for(settle(cx), 2)


async def test_manual_disconnect_failure_after_closure_does_not_reconnect():
    from meshcore.connection_manager import ConnectionManager

    class FailingDisconnectClient(StubClient):
        async def disconnect(self):
            await super().disconnect()
            raise OSError("native cleanup failed")

    with patch("meshcore.ble_cx.BleakClient", Clients(FailingDisconnectClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        manager = ConnectionManager(cx, auto_reconnect=True)
        cx.set_disconnect_callback(manager.handle_disconnect)
        assert await manager.connect() == ADDRESS
        with pytest.raises(OSError, match="native cleanup failed"):
            await manager.disconnect()
        await asyncio.wait_for(settle(cx), 2)
        assert manager.is_connected is False
        assert manager._reconnect_task is None
        assert clients.made[0].disconnect_calls == 1
        assert cx.rx_char is None


@pytest.mark.parametrize("missing_service", [False, True])
async def test_failed_uart_setup_retires_client_without_a_drop_callback(missing_service):
    class IncompleteClient(StubClient):
        async def connect(self):
            await super().connect()
            if missing_service:
                self.services.get_service.return_value = None
            else:
                self.services.get_service.return_value.get_characteristic.return_value = None

        async def disconnect(self):
            self.disconnect_calls += 1
            self.is_connected = False

    with patch("meshcore.ble_cx.BleakClient", Clients(IncompleteClient, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        assert await cx.connect() is None
        assert cx.client is None
        assert cx.rx_char is None
        assert clients.made[0].disconnect_calls == 1
        assert not clients.made[0].is_connected
        assert await cx.connect() == ADDRESS


async def test_unsettled_manual_release_blocks_replacement_until_it_finishes():
    gate = asyncio.Event()

    class ResistantClient(StubClient):
        async def disconnect(self):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await gate.wait()
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(ResistantClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        cx.DISCONNECT_TIMEOUT = 0.02
        assert await cx.connect() == ADDRESS
        try:
            with pytest.raises(TimeoutError, match="unsettled"):
                await asyncio.wait_for(cx.disconnect(), 1)
            assert cx._pending_release is not None
            assert await asyncio.wait_for(cx.connect(), 1) is None
            assert len(clients.made) == 1
            assert clients.made[0].is_connected
            assert cx.rx_char is None
            gate.set()
            await asyncio.wait_for(settle(cx), 2)
            await cx.disconnect()
            assert cx._pending_release is None
            assert cx.client is None
            assert clients.made[0].disconnect_calls == 1
        finally:
            gate.set()
            await asyncio.wait_for(settle(cx), 2)


async def test_failed_manual_release_is_retryable_without_replacing_the_client():
    from meshcore.connection_manager import ConnectionManager

    class RetryClient(StubClient):
        async def disconnect(self):
            if self.disconnect_calls == 0:
                self.disconnect_calls += 1
                raise OSError("link still open")
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(RetryClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        manager = ConnectionManager(cx, auto_reconnect=True)
        cx.set_disconnect_callback(manager.handle_disconnect)
        assert await manager.connect() == ADDRESS
        with pytest.raises(OSError, match="link still open"):
            await manager.disconnect()
        assert not manager.is_connected
        assert cx._pending_release is not None
        assert cx.rx_char is None
        assert await manager.send(b"test") is False
        await manager.disconnect()
        assert not manager.is_connected
        assert manager._reconnect_task is None
        assert cx.client is None
        assert cx._pending_release is None
        assert clients.made[0].disconnect_calls == 2


async def test_down_client_release_failure_blocks_retry_until_cleanup_succeeds():
    class FailedReleaseClient(DroppingWhileConnectingClient):
        async def disconnect(self):
            self.disconnect_calls += 1
            if self.disconnect_calls <= 2:
                raise OSError("native session still owned")

    with patch("meshcore.ble_cx.BleakClient", Clients(FailedReleaseClient, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        assert await cx.connect() is None
        await asyncio.wait_for(settle(cx), 2)
        assert not clients.made[0].is_connected
        assert cx._pending_release is not None
        assert await cx.connect() is None
        assert len(clients.made) == 1
        assert await cx.connect() == ADDRESS
        assert clients.made[0].disconnect_calls == 3
        await cx.disconnect()


async def test_late_manual_release_reports_closure_once_without_reconnect():
    from meshcore.connection_manager import ConnectionManager
    from meshcore.events import EventType

    gate = asyncio.Event()
    events = []

    class Dispatcher:
        async def dispatch(self, event):
            events.append(event)

    class ResistantRelease(StubClient):
        async def disconnect(self):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await gate.wait()
            await super().disconnect()

    with patch("meshcore.ble_cx.BleakClient", Clients(ResistantRelease, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS)
        cx.DISCONNECT_TIMEOUT = 0.02
        manager = ConnectionManager(cx, Dispatcher(), auto_reconnect=True)
        cx.set_disconnect_callback(manager.handle_disconnect)
        assert await manager.connect() == ADDRESS
        try:
            with pytest.raises(TimeoutError, match="unsettled"):
                await asyncio.wait_for(manager.disconnect(), 1)
            assert clients.made[0].is_connected
            assert not manager.is_connected
            assert await manager.send(b"blocked") is False
            assert not [e for e in events if e.type == EventType.DISCONNECTED]
            gate.set()
            await asyncio.wait_for(settle(cx), 2)
            assert not manager.is_connected
            assert manager._reconnect_task is None
            assert [e.payload for e in events if e.type == EventType.DISCONNECTED] == [{"reason": "manual_disconnect"}]
            assert await manager.connect() == ADDRESS
            clients.made[0].disconnected_callback(clients.made[0])
            await asyncio.wait_for(settle(cx), 2)
            assert manager.is_connected
            assert len([e for e in events if e.type == EventType.DISCONNECTED]) == 1
        finally:
            gate.set()
            await manager.disconnect()
            await asyncio.wait_for(settle(cx), 2)


@pytest.mark.parametrize("stage", ["notification", "fallback_pair", "agent_pair"])
async def test_resistant_setup_remains_owned_after_deadline(stage, monkeypatch):
    entered, cancelled, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def resistant(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await resume.wait()
        return ble_pairing.PairingOutcome.UNAVAILABLE

    class ResistantSetup(StubClient):
        async def start_notify(self, *args):
            if stage == "notification":
                await resistant()

        async def pair(self):
            if stage == "fallback_pair":
                await resistant()

    if stage == "agent_pair":
        monkeypatch.setattr(ble_pairing, "pair_with_passkey", resistant)
    else:
        monkeypatch.setattr(ble_pairing, "pair_with_passkey", AsyncMock(return_value=ble_pairing.PairingOutcome.UNAVAILABLE))

    with patch("meshcore.ble_cx.BleakClient", Clients(ResistantSetup, StubClient)) as clients:
        cx = BLEConnection(address=ADDRESS, pin=None if stage == "notification" else "1234")
        cx.SETUP_TIMEOUT = cx.PAIRING_SETUP_TIMEOUT = 0.02
        cx.DISCONNECT_TIMEOUT = 0.02
        attempt = asyncio.create_task(cx.connect())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(cancelled.wait(), 2)
            assert await asyncio.wait_for(attempt, 2) is None
            assert clients.made[0].disconnect_calls == 0
            with pytest.raises(TimeoutError, match="unsettled"):
                await asyncio.wait_for(cx.disconnect(), 1)
            assert await asyncio.wait_for(cx.connect(), 1) is None
            assert len(clients.made) == 1
            resume.set()
            await asyncio.wait_for(settle(cx), 2)
            assert clients.made[0].disconnect_calls == 1
            await cx.disconnect()
            assert cx._pending_release is None
        finally:
            resume.set()
            await asyncio.gather(attempt, return_exceptions=True)
            await asyncio.wait_for(settle(cx), 2)


async def test_native_pairing_timeout_is_not_a_soft_setup_deadline(monkeypatch):
    native = TimeoutError("backend pairing timeout")

    class PairTimeout(StubClient):
        async def pair(self):
            raise native

    monkeypatch.setattr(ble_pairing, "pair_with_passkey", AsyncMock(return_value=ble_pairing.PairingOutcome.UNAVAILABLE))
    with patch("meshcore.ble_cx.BleakClient", Clients(PairTimeout)) as clients:
        cx = BLEConnection(address=ADDRESS, pin="1234")
        with pytest.raises(TimeoutError) as error:
            await cx.connect()
        assert error.value is native
        assert clients.made[0].disconnect_calls == 1
        assert cx.client is None


async def test_supplied_client_preserves_backend_and_fences_old_callbacks():
    from types import SimpleNamespace

    original = MagicMock()

    class ConfiguredClient(StubClient):
        def __init__(self):
            super().__init__(ADDRESS)
            self._backend = SimpleNamespace(adapter="hci1", _disconnected_callback=original)
            self._backend.set_disconnected_callback = lambda callback: setattr(self._backend, "_disconnected_callback", callback)
            self.notifications = []

        async def start_notify(self, uuid, callback):
            self.notifications.append(callback)

        def drop(self):
            self.is_connected = False
            self._backend._disconnected_callback()

    client = ConfiguredClient()
    with patch("meshcore.ble_cx.BleakClient") as factory:
        cx = BLEConnection(client=client)
        reader = MagicMock(handle_rx=AsyncMock())
        cx.set_reader(reader)
        lost = AsyncMock()
        cx.set_disconnect_callback(lost)
        assert await cx.connect() == ADDRESS
        first_callback = client._backend._disconnected_callback
        old_notify = client.notifications[-1]
        assert await cx.connect() == ADDRESS
        assert cx.client is client
        assert client._backend.adapter == "hci1"
        factory.assert_not_called()
        first_callback()
        old_notify(None, b"old")
        client.notifications[-1](None, b"new")
        await asyncio.wait_for(settle(cx), 2)
        assert cx.client is client
        lost.assert_not_awaited()
        reader.handle_rx.assert_awaited_once_with(b"new")
        assert client.disconnect_calls == 1
        assert original.call_count == 2
        await cx.disconnect()


async def test_supplied_client_connects_when_backend_lacks_callback_attribute():
    """A backend with the setter but a renamed callback attribute degrades to
    SDK-only disconnect detection instead of failing the connect."""
    from types import SimpleNamespace

    class RenamedBackendClient(StubClient):
        def __init__(self):
            super().__init__(ADDRESS)
            self._backend = SimpleNamespace(adapter="hci1")
            self._backend.set_disconnected_callback = lambda callback: setattr(
                self._backend, "installed_callback", callback
            )

        def drop(self):
            self.is_connected = False
            callback = getattr(self._backend, "installed_callback", None)
            if callback is not None:
                callback()

    client = RenamedBackendClient()
    with patch("meshcore.ble_cx.BleakClient") as factory:
        cx = BLEConnection(client=client)
        assert await cx.connect() == ADDRESS
        assert cx.client is client
        assert client._backend.adapter == "hci1"
        factory.assert_not_called()
        await cx.disconnect()
        assert cx.client is None
