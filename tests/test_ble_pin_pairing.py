import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from meshcore.ble_cx import (
    BLEConnection,
    UART_SERVICE_UUID,
    UART_TX_CHAR_UUID,
    UART_RX_CHAR_UUID,
)


class TestBLEPinPairing(unittest.TestCase):
    """Test BLE PIN pairing functionality (legacy bleak pair() fallback path).

    The BlueZ agent path is covered in test_ble_pairing.py; here the system bus
    is made unavailable so connect() falls back to bleak's own pair().
    """

    def setUp(self):
        patcher = patch(
            "meshcore.ble_pairing._connect_bus",
            AsyncMock(side_effect=OSError("no system bus in unit tests")),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("meshcore.ble_cx.BleakClient")
    def test_ble_connection_with_pin_successful_pairing(self, mock_bleak_client):
        """Test BLE connection with PIN when pairing succeeds"""
        # Arrange
        mock_client_instance = self._get_mock_bleak_client()
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        pin = "123456"
        ble_conn = BLEConnection(address=address, pin=pin)

        # Act
        result = asyncio.run(ble_conn.connect())

        # Assert
        mock_client_instance.connect.assert_called_once()
        mock_client_instance.pair.assert_called_once()
        mock_client_instance.start_notify.assert_awaited_once()
        uuid, callback = mock_client_instance.start_notify.call_args.args
        self.assertEqual(uuid, UART_TX_CHAR_UUID)
        self.assertTrue(callable(callback))
        self.assertEqual(result, address)

    @patch("meshcore.ble_cx.BleakClient")
    def test_ble_connection_with_pin_failed_pairing(self, mock_bleak_client):
        """Test BLE connection with PIN when pairing fails — re-raises (F17)."""
        # Arrange
        mock_client_instance = self._get_mock_bleak_client()
        mock_client_instance.pair = AsyncMock(side_effect=Exception("Pairing failed"))
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        pin = "123456"
        ble_conn = BLEConnection(address=address, pin=pin)

        # Act & Assert — pairing failure now re-raises instead of being
        # swallowed, because a half-usable transport is worse than a clean
        # failure (forensics finding F17).
        with self.assertRaises(Exception) as ctx:
            asyncio.run(ble_conn.connect())
        self.assertIn("Pairing failed", str(ctx.exception))
        mock_client_instance.connect.assert_called_once()
        mock_client_instance.pair.assert_called_once()
        # disconnect should be called to clean up the failed connection
        mock_client_instance.disconnect.assert_called_once()

    @patch("meshcore.ble_cx.BleakClient")
    def test_ble_connection_without_pin_no_pairing(self, mock_bleak_client):
        """Test BLE connection without PIN - no pairing should be attempted"""
        # Arrange
        mock_client_instance = self._get_mock_bleak_client()
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        ble_conn = BLEConnection(address=address)

        # Act
        result = asyncio.run(ble_conn.connect())

        # Assert
        mock_client_instance.connect.assert_called_once()
        mock_client_instance.pair.assert_not_called()
        mock_client_instance.start_notify.assert_awaited_once()
        uuid, callback = mock_client_instance.start_notify.call_args.args
        self.assertEqual(uuid, UART_TX_CHAR_UUID)
        self.assertTrue(callable(callback))
        self.assertEqual(result, address)

    @patch("meshcore.ble_cx.BleakClient")
    def test_ble_connection_pin_constructor_parameter(self, mock_bleak_client):
        """Test that PIN parameter is properly stored in constructor"""
        # Arrange
        address = "00:11:22:33:44:55"
        pin = "654321"

        # Act
        ble_conn = BLEConnection(address=address, pin=pin)

        # Assert
        self.assertEqual(ble_conn.pin, pin)
        self.assertEqual(ble_conn.address, address)

    def _get_mock_bleak_client(self):
        """
        Creates a mock BleakClient instance with all the necessary async methods and attributes.
        """
        mock_client = MagicMock()
        mock_client.address = "00:11:22:33:44:55"
        mock_client.connect = AsyncMock(side_effect=lambda: setattr(mock_client, "is_connected", True))
        mock_client.disconnect = AsyncMock(side_effect=lambda: setattr(mock_client, "is_connected", False))
        mock_client.start_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        mock_client.pair = AsyncMock()
        mock_client.is_connected = False

        mock_service = MagicMock()
        mock_char = MagicMock()
        mock_char.uuid = UART_RX_CHAR_UUID
        mock_char.write_gatt_char = mock_client.write_gatt_char
        mock_service.get_characteristic.return_value = mock_char
        mock_client.services.get_service.return_value = mock_service

        return mock_client


if __name__ == "__main__":
    unittest.main()