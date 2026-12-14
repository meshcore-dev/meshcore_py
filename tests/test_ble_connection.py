import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from meshcore.ble_cx import (
    BLEConnection,
    UART_TX_CHAR_UUID,
    UART_RX_CHAR_UUID,
)

class TestBLEConnection(unittest.TestCase):
    @patch("meshcore.ble_cx.BleakClient")

    def test_ble_connection_and_disconnection(self, mock_bleak_client):
        """
        Tests the BLEConnection class for connecting and disconnecting from a BLE device.
        """
        # Arrange
        mock_client_instance = self._get_mock_bleak_client()
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        ble_conn = BLEConnection(address=address)

        # Act
        async def connect_and_disconnect():
            assert await ble_conn.connect() == address
            await ble_conn.disconnect()

        asyncio.run(connect_and_disconnect())

        # Assert
        mock_client_instance.connect.assert_called_once()
        mock_client_instance.start_notify.assert_awaited_once()
        uuid, callback = mock_client_instance.start_notify.call_args.args
        self.assertEqual(uuid, UART_TX_CHAR_UUID)
        self.assertTrue(callable(callback))
        mock_client_instance.disconnect.assert_called_once()

    @patch("meshcore.ble_cx.BleakClient")

    def test_send_data(self, mock_bleak_client):
        """
        Tests the send method of the BLEConnection class.
        """
        # Arrange
        mock_client_instance = self._get_mock_bleak_client()
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        ble_conn = BLEConnection(address=address)
        asyncio.run(ble_conn.connect())

        # Act
        data_to_send = b"Hello, BLE"
        asyncio.run(ble_conn.send(data_to_send))

        # Assert
        ble_conn.rx_char.write_gatt_char.assert_called_once_with(
            ble_conn.rx_char, data_to_send, response=True
        )

    @patch("meshcore.ble_cx.BleakClient")
    def test_connect_does_not_read_client_address_before_connecting(self, mock_bleak_client):
        """Home Assistant's BleakClient wrapper has no backend, so no address, until connect()."""
        mock_client_instance = self._get_mock_bleak_client()
        # Drop the plain attribute so the class property below is what answers.
        del mock_client_instance.address

        class NoAddressUntilConnected(type(mock_client_instance)):
            @property
            def address(self):
                if not self.is_connected:
                    raise AttributeError("'NoneType' object has no attribute 'address'")
                return "00:11:22:33:44:55"

        mock_client_instance.__class__ = NoAddressUntilConnected
        mock_bleak_client.return_value = mock_client_instance

        address = "00:11:22:33:44:55"
        ble_conn = BLEConnection(address=address)

        async def connect_and_disconnect():
            assert await ble_conn.connect() == address
            await ble_conn.disconnect()

        asyncio.run(connect_and_disconnect())
        mock_bleak_client.assert_called_once()
        self.assertEqual(mock_bleak_client.call_args.args[0], address)

    @patch("meshcore.ble_cx.BleakClient")
    def test_disconnect_is_reported_when_the_client_has_no_address(self, mock_bleak_client):
        """Home Assistant clears the backend before it runs the disconnect callback."""
        mock_client_instance = self._get_mock_bleak_client()
        mock_bleak_client.return_value = mock_client_instance
        ble_conn = BLEConnection(address="00:11:22:33:44:55")
        on_disconnect = AsyncMock()
        ble_conn.set_disconnect_callback(on_disconnect)

        async def drop_link():
            await ble_conn.connect()
            del mock_client_instance.address

            class NoAddress(type(mock_client_instance)):
                @property
                def address(self):
                    raise AttributeError("'NoneType' object has no attribute 'address'")

            mock_client_instance.__class__ = NoAddress
            mock_client_instance.is_connected = False
            ble_conn.handle_disconnect(mock_client_instance)
            await asyncio.sleep(0)

        asyncio.run(drop_link())
        on_disconnect.assert_awaited_once_with("ble_disconnect")

    def _get_mock_bleak_client(self):
        """
        Creates a mock BleakClient instance with all the necessary async methods and attributes.
        """
        mock_client = MagicMock()

        async def connect():
            mock_client.is_connected = True

        async def disconnect():
            mock_client.is_connected = False

        mock_client.address = "00:11:22:33:44:55"
        mock_client.is_connected = False
        mock_client.connect = AsyncMock(side_effect=connect)
        mock_client.disconnect = AsyncMock(side_effect=disconnect)
        mock_client.start_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        mock_service = MagicMock()
        mock_char = MagicMock()
        mock_char.uuid = UART_RX_CHAR_UUID
        mock_char.write_gatt_char = mock_client.write_gatt_char 
        mock_service.get_characteristic.return_value = mock_char
        mock_client.services.get_service.return_value = mock_service

        return mock_client

if __name__ == '__main__':

    unittest.main()
