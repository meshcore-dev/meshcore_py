"""
Regression test for GH #97: after a BLE reconnect, the previous client's GATT
notification subscription was never torn down, so every notification fired
twice (once for the stale registration, once for the new one).

connect() must disconnect any existing self.client before overwriting it with
a fresh BleakClient.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meshcore.ble_cx import BLEConnection, UART_RX_CHAR_UUID


class _FakeBleakClient:
    """Stand-in for BleakClient whose constructor hands out pre-built
    instances, so tests can assert on a specific client object while
    connect()'s `isinstance(self.client, BleakClient)` check still holds."""

    _queue = []

    def __new__(cls, *args, **kwargs):
        return cls._queue.pop(0)


def _make_mock_client(address):
    """Build a mock client instance (bypassing __new__'s queue pop)."""
    client = object.__new__(_FakeBleakClient)
    client.address = address
    client.is_connected = True
    client.connect = AsyncMock()
    client.start_notify = AsyncMock()

    async def _disconnect():
        # Mirrors real BleakClient: once disconnected, is_connected flips.
        client.is_connected = False

    client.disconnect = AsyncMock(side_effect=_disconnect)

    mock_service = MagicMock()
    mock_char = MagicMock()
    mock_char.uuid = UART_RX_CHAR_UUID
    mock_service.get_characteristic.return_value = mock_char
    client.services = MagicMock()
    client.services.get_service.return_value = mock_service

    return client


@pytest.mark.asyncio
async def test_reconnect_disconnects_previous_client_before_replacing_it():
    """Calling connect() twice in a row (as happens on a BLE reconnect) must
    disconnect the first client before the second one is constructed, so its
    stale notify registration doesn't linger alongside the new one."""
    address = "00:11:22:33:44:55"
    first_client = _make_mock_client(address)
    second_client = _make_mock_client(address)
    _FakeBleakClient._queue = [first_client, second_client]

    with patch("meshcore.ble_cx.BleakClient", _FakeBleakClient):
        ble_conn = BLEConnection(address=address)

        result = await ble_conn.connect()
        assert result == address
        assert ble_conn.client is first_client
        first_client.disconnect.assert_not_awaited()

        result = await ble_conn.connect()
        assert result == address
        assert ble_conn.client is second_client

        # The stale first client must be disconnected before the second
        # client is used, so its GATT notify subscription doesn't survive
        # alongside the new one.
        first_client.disconnect.assert_awaited_once()
        second_client.start_notify.assert_awaited_once()

        assert _FakeBleakClient._queue == []


@pytest.mark.asyncio
async def test_a_retired_client_during_cleanup_does_not_report_a_link_loss():
    """connect() over a still-connected previous client disconnects that
    client to replace it (_cleanup_stale_client). The planned disconnect
    must not be reported as a link loss: the retiring client's callback
    must not reset the transport state and must not reach the manager's
    disconnect callback, so auto-reconnect cannot start next to the new
    attempt."""
    import asyncio
    from unittest.mock import AsyncMock

    address = "00:11:22:33:44:55"
    first_client = _make_mock_client(address)
    second_client = _make_mock_client(address)
    _FakeBleakClient._queue = [first_client, second_client]

    with patch("meshcore.ble_cx.BleakClient", _FakeBleakClient), patch(
        "meshcore.ble_cx.BleakScanner"
    ) as scanner:
        # nothing in this test may fall back to a scan
        scanner.find_device_by_filter.return_value = None

        ble_conn = BLEConnection(address=address)
        lost = AsyncMock()
        ble_conn.set_disconnect_callback(lost)

        assert await ble_conn.connect() == address
        assert ble_conn.client is first_client

        # bleak fires the disconnected callback while a planned disconnect
        # runs, and only for a link that was up
        async def _disconnect_first():
            was_up = first_client.is_connected
            first_client.is_connected = False
            if was_up:
                ble_conn.handle_disconnect(first_client)

        first_client.disconnect = AsyncMock(side_effect=_disconnect_first)

        assert await ble_conn.connect() == address
        assert ble_conn.client is second_client
        await asyncio.gather(*ble_conn._background_tasks, return_exceptions=True)

        # Planned teardown already owns the release; its callback must not
        # schedule a second disconnect alongside the replacement.
        assert first_client.disconnect.await_count == 1
        lost.assert_not_awaited()
        assert ble_conn.rx_char is not None
        assert ble_conn.address == address
        assert _FakeBleakClient._queue == []


@pytest.mark.asyncio
async def test_replacement_preserves_device_and_clears_old_characteristic():
    import asyncio

    device = MagicMock()
    device.address = "00:11:22:33:44:55"
    first = _make_mock_client(device.address)
    second = _make_mock_client(device.address)
    entered = asyncio.Event()
    gate = asyncio.Event()
    seen = []

    class Factory(_FakeBleakClient):
        def __new__(cls, address, **kwargs):
            seen.append(address)
            return cls._queue.pop(0)

    # Keep the isinstance contract of the actual BleakClient constructor.
    first.__class__ = Factory
    second.__class__ = Factory
    Factory._queue = [first, second]

    async def notify(*args):
        entered.set()
        await gate.wait()

    second.start_notify = AsyncMock(side_effect=notify)
    second.write_gatt_char = AsyncMock()
    with patch("meshcore.ble_cx.BleakClient", Factory):
        cx = BLEConnection(device=device)
        assert await cx.connect() == device.address
        assert cx.rx_char is not None
        attempt = asyncio.create_task(cx.connect())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert seen == [device, device]
            assert cx.rx_char is None
            assert await cx.send(b"not ready") is False
            second.write_gatt_char.assert_not_awaited()
            gate.set()
            assert await asyncio.wait_for(attempt, 2) == device.address
            assert cx.rx_char is not None
        finally:
            gate.set()
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)


@pytest.mark.asyncio
async def test_unsettled_stale_release_blocks_replacement_until_it_finishes():
    import asyncio

    address = "00:11:22:33:44:55"
    first = _make_mock_client(address)
    second = _make_mock_client(address)
    _FakeBleakClient._queue = [first, second]
    gate = asyncio.Event()

    async def disconnect():
        try:
            await gate.wait()
        except asyncio.CancelledError:
            await gate.wait()
        first.is_connected = False

    first.disconnect = AsyncMock(side_effect=disconnect)
    with patch("meshcore.ble_cx.BleakClient", _FakeBleakClient):
        cx = BLEConnection(address=address)
        cx.DISCONNECT_TIMEOUT = 0.02
        assert await cx.connect() == address
        try:
            assert await asyncio.wait_for(cx.connect(), 1) is None
            assert cx._pending_release is not None
            assert cx.client is None
            assert cx._pending_release[0] is first
            assert _FakeBleakClient._queue == [second]
            gate.set()
            await asyncio.wait_for(asyncio.gather(*cx._background_tasks), 2)
            assert await cx.connect() == address
            assert cx.client is second
            first.disconnect.assert_awaited_once()
        finally:
            gate.set()
            await asyncio.wait_for(asyncio.gather(*cx._background_tasks, return_exceptions=True), 2)
