"""
mccli.py : CLI interface to MeschCore BLE companion app
"""

import asyncio
import logging
from typing import Optional

from . import ble_pairing


# Make bleak optional - only fail if BLE operations are attempted
try:
    from bleak import BleakClient, BleakScanner
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData
    from bleak.exc import BleakDBusError, BleakDeviceNotFoundError
    BLEAK_AVAILABLE = True
except ImportError:
    BLEAK_AVAILABLE = False
    BleakClient = None
    BleakGATTCharacteristic = None
    BleakDBusError = None

# Get logger
logger = logging.getLogger("meshcore")

UART_SERVICE_UUID = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
UART_RX_CHAR_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
UART_TX_CHAR_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

class _SetupDeadline(TimeoutError):
    """A deadline imposed by the transport, not a native TimeoutError."""


class BleConnectAfterPairingError(ConnectionError):
    """Pairing succeeded but the connection could not be established, twice.

    The radio is bonded; trying again normally works. Never contains the PIN.
    """


def _link_not_established(exc: BaseException) -> bool:
    """True for failures that mean the link to the radio never came up.

    That includes bleak's AttributeError ("'NoneType' object has no attribute
    'call'") raised when the link drops while connect() is still running.
    Authentication errors and cancellation are never retried.
    """
    if isinstance(exc, AttributeError):
        return "NoneType" in str(exc)
    if BleakDBusError is not None and isinstance(exc, BleakDBusError):
        text = str(exc).lower()
        if "authentication" in text:
            return False
        return any(k in text for k in (
            "connectionattemptfailed", "failed to be established",
            "page timeout", "le-connection-abort-by-local",
        ))
    return False


def _target_address(target):
    """Return the address of a connect target without asking a client for it.

    Home Assistant replaces BleakClient with a wrapper that has no backend
    until connect(), so its address property raises before then.
    """
    return target if isinstance(target, str) else target.address


class BLEConnection:
    # Upper bound on a single write (lock acquisition included). Healthy writes
    # measured 0.06-0.17s against real hardware; observed stalls ran 20s to
    # minutes, so this preempts them rather than waiting for CoreBluetooth.
    WRITE_TIMEOUT = 10.0
    # Upper bound on releasing a client whose link dropped (see
    # _release_dropped_client).
    DISCONNECT_TIMEOUT = 10.0
    # Upper bound on the one connect retry made right after a successful pairing.
    CONNECT_RETRY_TIMEOUT = 30.0
    # Bound notification and fallback pairing waits before a stop can proceed.
    SETUP_TIMEOUT = 30.0
    # The BlueZ agent has its own per-call limits and a two-attempt pairing
    # policy. Allow that sequence, but retain ownership if it will not cancel.
    PAIRING_SETUP_TIMEOUT = 240.0

    def __init__(self, address=None, device=None, client=None, pin=None):
        """
        Constructor: specify address or an existing BleakClient.

        Args:
            address (str, optional): The Bluetooth address of the device.
            device (BLEDevice, optional): A BLEDevice instance.
            client (BleakClient, optional): An existing BleakClient instance.
            pin (str, optional): PIN for BLE pairing authentication. On
                Linux/BlueZ the PIN is answered by a short-lived agent that is
                registered on our own D-Bus connection for the duration of one
                Device1.Pair call (see ble_pairing). An existing link must
                close before pairing and setup can start.
        """
        if not BLEAK_AVAILABLE:
          raise ImportError(
              f"BLE requires 'bleak' package to be installed."
          )

        self.address = address
        self._user_provided_address = address
        self.client = client
        self._user_provided_client = client
        self.device = device
        self._user_provided_device = device
        self.pin = pin
        self.rx_char = None
        self.reader = None
        self._notify_session = None
        self._supplied_callback_installed = False
        self._supplied_original_callback = None
        self._supplied_callback_token = None
        self._supplied_used = False
        self._pending_setup: Optional[asyncio.Task] = None
        self._manual_release_client: Optional[BleakClient] = None
        self._disconnect_callback = None
        self._background_tasks: set[asyncio.Task] = set()
        self._write_lock_obj: Optional[asyncio.Lock] = None
        self._connect_lock_obj: Optional[asyncio.Lock] = None
        # True while connect() is working on self.client; a disconnect callback
        # for that client must not release its D-Bus connection yet (see
        # handle_disconnect).
        self._connecting = False
        # The client the in-flight connect() is working on. handle_disconnect
        # resets self.client when the current client drops, so the deferral
        # decision must not go through self.client; it compares against this
        # reference instead (set in _connect, cleared in connect()'s finally).
        self._connect_client: Optional[BleakClient] = None
        # A client whose link dropped during connect(); released once the
        # attempt has finished instead of under the running connect().
        self._deferred_release: Optional[BleakClient] = None
        # A retired client, including a failed or unfinished release. The
        # link being down does not prove its native session is gone.
        self._pending_release: Optional[tuple[BleakClient, asyncio.Task]] = None

    @property
    def _write_lock(self) -> asyncio.Lock:
        """Serialises write_gatt_char().

        Two overlapping writes to the same characteristic drop the link outright
        (observed on macOS/CoreBluetooth: "BLE write failed: 19", connection
        gone). Nothing above this layer guarantees callers are sequential --
        schedulers, health checks and user commands all issue independently --
        so the transport has to enforce it.

        Lazily created so it binds to the running loop, mirroring the
        _mesh_request_lock property in commands/base.py. Read through getattr so
        an instance built without __init__ still works.
        """
        lock = getattr(self, "_write_lock_obj", None)
        if lock is None:
            lock = asyncio.Lock()
            self._write_lock_obj = lock
        return lock

    @property
    def _connect_lock(self) -> asyncio.Lock:
        """One owner of connection-attempt state, including deferred teardown."""
        lock = getattr(self, "_connect_lock_obj", None)
        if lock is None:
            lock = asyncio.Lock()
            self._connect_lock_obj = lock
        return lock

    def _spawn_background(self, coro) -> asyncio.Task:
        """Create a tracked background task (prevents GC of fire-and-forget tasks)."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _cleanup_stale_client(self) -> bool:
        """Retire the old notification session before replacing or reusing it."""
        client = self.client
        if client is None:
            return True
        if client is self._user_provided_client and not self._supplied_used and not client.is_connected:
            return True
        self._reset_client()
        release = self._start_release(client)
        return await self._settle_client_release(client, release)

    async def _run_setup(self, operation, timeout):
        """Bound the wait without releasing the client under a native call.

        A backend can delay cancellation indefinitely. In that case retirement
        owns the still-running task and waits for it before disconnecting.
        """
        task = asyncio.create_task(operation)
        self._pending_setup = task
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                task.cancel()
                raise _SetupDeadline("BLE setup deadline expired")
            return task.result()
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            if task.done():
                if not task.cancelled():
                    task.exception()
                self._pending_setup = None

    def _start_release(self, client, *, manual=False) -> asyncio.Task:
        """Record ownership before the callback or attempt returns."""
        if manual:
            self._manual_release_client = client
        pending_setup = self._pending_setup
        self._pending_setup = None

        async def retire():
            try:
                if pending_setup is not None:
                    await asyncio.gather(pending_setup, return_exceptions=True)
                return await self._release_dropped_client(client)
            finally:
                await self._report_manual_closure(client)

        release = self._spawn_background(retire())
        self._pending_release = (client, release)
        return release

    async def _report_manual_closure(self, client):
        if self._manual_release_client is client and not client.is_connected:
            self._manual_release_client = None
            if self.client is client:
                self._reset_client()
            if self._disconnect_callback:
                try:
                    await self._disconnect_callback("ble_manual_disconnect")
                except Exception:
                    logger.exception("BLE manual closure callback failed")

    async def _release_dropped_client(self, client) -> Optional[Exception]:
        """Release a dropped or retiring client, returning any native error.

        On Linux, bleak releases the D-Bus connection it opened for a link only
        in disconnect(), not when the link drops. BlueZ keeps the notify
        session that connection started and turns it back on at the next
        connect, so every later notification would arrive once more for each
        link that dropped before. With the link already down, disconnect()
        leaves the device alone and only lets go of the bus.

        Request cancellation at DISCONNECT_TIMEOUT. A backend that delays
        cancellation can outlive that timeout; live releases remain tracked
        separately until settlement. A failed release must be retried even
        if the link is down: that alone does not prove the bus was released.
        """
        try:
            await asyncio.wait_for(client.disconnect(), timeout=self.DISCONNECT_TIMEOUT)
        except Exception as exc:
            logger.debug("BLE client release failed", exc_info=True)
            return exc
        return None

    async def _settle_release(self, release: asyncio.Task) -> bool:
        """Observe cleanup without cancelling it or losing caller cancellation.

        Wait at most twice DISCONNECT_TIMEOUT. The caller retains ownership
        of an unfinished release even after that deadline; no replacement
        can proceed until release has succeeded and its link is down.
        Return whether the waiting caller was cancelled.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2 * self.DISCONNECT_TIMEOUT
        cancelled = False
        while not release.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                # Observe completion without consuming the task's cancellation.
                # Unlike wait_for(shield(...)), this also preserves cancellation
                # of the waiter when completion races it on Python 3.10.
                await asyncio.wait({release}, timeout=remaining)
                break
            except asyncio.CancelledError:
                cancelled = True
                if release.done():
                    break
        if release.cancelled():
            logger.debug("BLE cleanup task was cancelled")
        return cancelled

    @staticmethod
    def _release_succeeded(client, release: asyncio.Task) -> bool:
        return (
            release.done()
            and not release.cancelled()
            and release.exception() is None
            and release.result() is None
            and not client.is_connected
        )

    async def _settle_client_release(self, client, release: asyncio.Task) -> bool:
        """Keep a failed or unfinished release reachable for the next call."""
        cancelled = await self._settle_release(release)
        if self._release_succeeded(client, release):
            await self._report_manual_closure(client)
            self._pending_release = None
        if cancelled:
            raise asyncio.CancelledError
        return self._pending_release is None

    async def _finish_pending_release(self) -> bool:
        if self._pending_release is None:
            # Advertising discovery between pairing attempts owns a separate
            # bus; do not start another setup while that operation is pending.
            if self._pending_setup is not None:
                task = self._pending_setup
                cancelled = await self._settle_release(task)
                if task.done():
                    if not task.cancelled():
                        task.exception()
                    self._pending_setup = None
                if cancelled:
                    raise asyncio.CancelledError
                return self._pending_setup is None
            return True
        client, release = self._pending_release
        if release.done() and not self._release_succeeded(client, release):
            release = self._start_release(client)
        return await self._settle_client_release(client, release)

    async def connect(self):
        """
        Connects to the device.

        If a BleakClient was provided to the constructor, it uses that.
        Otherwise, it will scan or connect based on the provided address.

        Returns:
            The address used for connection, or None on failure.
        """
        result = None
        async with self._connect_lock:
            if not await self._finish_pending_release():
                logger.debug("Previous BLE client release is still unsettled")
                return None
            # Reject invalid PINs before changing an existing session.
            if self.pin is not None and ble_pairing.is_supported_platform():
                ble_pairing.validate_pin(self.pin)
            self._connecting = True
            self.rx_char = None
            self._notify_session = None
            try:
                result = await self._connect()
            except _SetupDeadline:
                logger.debug("BLE setup deadline expired")
            finally:
                try:
                    deferred = self._deferred_release
                    # Failed or cancelled setup may leave a link open without
                    # a drop callback. Retire that client after setup unwinds.
                    if deferred is None and result is None:
                        deferred = self._connect_client
                    if deferred is not None:
                        await self._retire_attempt_client(deferred)
                finally:
                    self._deferred_release = None
                    self._connect_client = None
                    self._connecting = False
        return result

    async def _retire_attempt_client(self, client, *, wait_for_release=False) -> bool:
        """Detach the attempt before releasing it and block reuse as needed."""
        if self.client is client:
            self._reset_client()
        self._connect_client = None
        self._deferred_release = None

        # A same-call retry waits even if the link is down. Otherwise an
        # already-down client can retire in the background; the next
        # lifecycle operation must still settle that release.
        release = self._start_release(client)
        if wait_for_release or client.is_connected:
            return await self._settle_client_release(client, release)
        return False

    async def _connect(self):
        logger.debug(f"Connecting with client: {self.client}, address: {self.address}, device: {self.device}")

        if not await self._cleanup_stale_client():
            logger.debug("Previous BLE client release is still unsettled")
            return None

        if self._user_provided_client is not None:
            logger.debug("Using pre-configured BleakClient.")
            target = self._user_provided_client.address
        elif self.device:
            logger.debug("Directly using a passed device.")
            target = self.device
        else:

            def match_meshcore_device(d: BLEDevice, adv: AdvertisementData):
                """Filter to match MeshCore devices."""
                if adv.local_name and adv.local_name.startswith("MeshCore"):
                    if self.address is None or self.address in adv.local_name:
                        return True
                if d and d.address == self.address:
                    return True
                return False

            if self.address is None or ":" not in self.address:
                logger.info("Scanning for devices...")
                device = await BleakScanner.find_device_by_filter(match_meshcore_device)
                if device is None:
                    logger.warning("No MeshCore device found during scan.")
                    return None
                logger.info(f"Found device: {device}")
                target = device
            else:
                logger.debug("Connecting using provided address")
                target = self.address

        client = self._new_client(target)
        self.client = self._connect_client = client
        self.address = _target_address(target)

        # Pair through a private BlueZ agent before connect and notifications.
        pairing = None
        if self.pin is not None:
            pairing = await self._run_setup(
                ble_pairing.pair_with_passkey(self.address, self.pin),
                self.PAIRING_SETUP_TIMEOUT,
            )
            if self.client is not client:
                return None
        agent_handled = pairing in (
            ble_pairing.PairingOutcome.PAIRED,
            ble_pairing.PairingOutcome.ALREADY_BONDED,
        )

        try:
            client = await self._connect_with_pairing_retry(client, pairing, target)
            if client is None or self.client is not client or not client.is_connected:
                return None

        except BleakDeviceNotFoundError:
            return None
        except TimeoutError:
            return None
        except Exception as exc:
            self._warn_if_stale_bond(pairing, exc)
            raise

        # Keep native pairing failures distinct from our setup deadline.
        if self.pin is not None and not agent_handled:
            logger.debug("Attempting BLE pairing with PIN")
            try:
                await self._run_setup(client.pair(), self.SETUP_TIMEOUT)
                logger.info("BLE pairing successful")
            except _SetupDeadline:
                return None
            except Exception as exc:
                logger.error("BLE pairing failed: %s", exc)
                self._warn_if_stale_bond(pairing, exc)
                raise
            if self._deferred_release is client or self.client is not client or not client.is_connected:
                return None

        session = object()
        self._notify_session = session

        def notify(characteristic, data):
            if self.client is not client or self._notify_session is not session:
                return

            async def forward():
                # A notification queued before retirement can run afterwards.
                if self.client is client and self._notify_session is session:
                    if self.reader is not None:
                        await self.reader.handle_rx(data)

            self._spawn_background(forward())

        try:
            await self._run_setup(
                client.start_notify(UART_TX_CHAR_UUID, notify), self.SETUP_TIMEOUT
            )
        except (AttributeError, TimeoutError, asyncio.TimeoutError):
            logger.info("Connection is not established, need to restart it")
            logger.debug("in ble_cx.connect()")
            return None
        except Exception as exc:
            self._warn_if_stale_bond(pairing, exc)
            raise

        if self._deferred_release is client or self.client is not client or not client.is_connected:
            return None
        nus = client.services.get_service(UART_SERVICE_UUID)
        if nus is None:
            logger.error("Could not find UART service")
            return None
        self.rx_char = nus.get_characteristic(UART_RX_CHAR_UUID)
        if self.rx_char is None:
            logger.error("Could not find UART RX characteristic")
            return None

        logger.info("BLE Connection started")
        return self.address

    def _new_client(self, target):
        """Keep the configuration of an explicitly supplied client."""
        client = self._user_provided_client
        if client is None:
            return BleakClient(target, disconnected_callback=self.handle_disconnect)
        # Bleak 2.x/3.x expose the setter on BaseBleakClient, not the
        # public wrapper. Retain the caller's callback and configured backend
        # instead of reconstructing the client from its address. A backend
        # without either attribute degrades to SDK-only disconnect detection
        # instead of failing the connect.
        backend = getattr(client, "_backend", None)
        setter = getattr(backend, "set_disconnected_callback", None)
        token = object()
        self._supplied_callback_token = token
        if callable(setter):
            if not self._supplied_callback_installed:
                self._supplied_original_callback = getattr(
                    backend, "_disconnected_callback", None
                )

            def disconnected():
                try:
                    if self._supplied_callback_token is token:
                        self.handle_disconnect(client)
                finally:
                    if self._supplied_original_callback is not None:
                        self._supplied_original_callback()

            setter(disconnected)
        elif callable(getattr(client, "set_disconnected_callback", None)):
            def disconnected_legacy(dropped):
                if self._supplied_callback_token is token:
                    self.handle_disconnect(dropped)

            client.set_disconnected_callback(disconnected_legacy)
        else:
            raise TypeError("Supplied BleakClient does not support a disconnect callback")
        self._supplied_callback_installed = True
        self._supplied_used = True
        return client

    async def _connect_with_pairing_retry(self, client, pairing, target):
        """Retry once after pairing and settling the first native session."""
        address = _target_address(target)
        try:
            await client.connect()
            if self.client is client and client.is_connected:
                return client
            if pairing is not ble_pairing.PairingOutcome.PAIRED:
                return None
            first_err = "ConnectionError: BLE link dropped after pairing"
        except Exception as first:
            if (
                pairing is not ble_pairing.PairingOutcome.PAIRED
                or not _link_not_established(first)
            ):
                raise
            first_err = f"{type(first).__name__}: {first}"

        if not await self._retire_attempt_client(client, wait_for_release=True):
            logger.warning(
                "BLE retry after pairing blocked by an unsettled client release"
            )
            return None
        logger.warning(
            "BLE connect right after pairing failed (%s); retrying once", first_err
        )
        await self._run_setup(
            ble_pairing.wait_until_advertising(address), self.SETUP_TIMEOUT
        )
        retry = self._new_client(target)
        self.client = self._connect_client = retry
        self.address = address
        try:
            await self._run_setup(retry.connect(), self.CONNECT_RETRY_TIMEOUT)
            if self.client is not retry or not retry.is_connected:
                raise ConnectionError("BLE link dropped during the pairing retry")
        except Exception as second:
            error_name = "TimeoutError" if isinstance(second, _SetupDeadline) else type(second).__name__
            second_err = f"{error_name}: {second}"
            logger.error(
                "BLE connect failed twice after a successful pairing (first: %s; retry: %s)",
                first_err, second_err,
            )
            await self._retire_attempt_client(retry, wait_for_release=True)
            raise BleConnectAfterPairingError(
                "Pairing succeeded but connecting failed twice "
                f"(first: {first_err}; retry: {second_err}). The radio is bonded; try again."
            ) from second
        logger.info("BLE connect succeeded on the retry after pairing")
        return retry

    @staticmethod
    def _warn_if_stale_bond(pairing, error):
        """Log a failed connect on an existing bond. Never removes the bond."""
        if pairing is ble_pairing.PairingOutcome.ALREADY_BONDED:
            logger.error(
                f"Connecting failed ({type(error).__name__}: {error}). "
                "BlueZ already holds a bond for this device, so pairing was skipped. "
                "A failed connect on an existing bond is often transient: try again. "
                "If it keeps failing and the radio was reset, re-flashed or its PIN "
                "changed, the bond may be stale: remove it (for example "
                "'bluetoothctl remove <address>') and connect again. "
                "The bond is not removed automatically."
            )

    def handle_disconnect(self, client: BleakClient):
        """Callback to handle disconnection"""
        logger.debug(
            f"BLE device disconnected: {client.address} (is_connected: {client.is_connected})"
        )
        # Release the client that dropped -- the one bleak passes, not
        # self.client -- so its notify session doesn't outlive the link.
        # Not while a connect() is in flight on that same client: on Linux
        # bleak releases the client's D-Bus connection only in disconnect(),
        # so releasing now pulls the bus out from under the running
        # connect() and its next D-Bus call fails ('NoneType' object has no
        # attribute 'call', 'Failed to cancel connection', [Errno 9] Bad
        # file descriptor). Defer the release to the end of the attempt.
        # Compare against the recorded in-flight client, not self.client:
        # this callback resets self.client when it returns, so a second drop
        # of the same client (bleak's connect() retry re-established the
        # link and the board dropped it again) would otherwise find
        # self.client already reset and release under the live retry.
        if self._pending_release is not None and client is self._pending_release[0]:
            # Client-session closure may arrive after a failed manual release.
            # The original owner still reports it without starting reconnect.
            if self._manual_release_client is client and not client.is_connected:
                self._spawn_background(self._report_manual_closure(client))
            return
        if self._connecting and client is self._connect_client:
            self._deferred_release = client
        elif client is self.client:
            self._start_release(client)
        else:
            # Every previously owned client is retired before replacement.
            # A late callback cannot start a second teardown of that session.
            return

        if client is not self.client:
            return
        self._reset_client()
        if self._disconnect_callback:
            self._spawn_background(self._disconnect_callback("ble_disconnect"))

    def _reset_client(self):
        self.rx_char = None
        self._notify_session = None
        self.address = self._user_provided_address
        self.client = None
        self.device = self._user_provided_device

    @property
    def is_usable(self) -> bool:
        """Whether the retained link is available for SDK writes."""
        return bool(
            self.client is not None
            and self.client.is_connected
            and self.rx_char is not None
            and self._pending_release is None
        )

    def set_disconnect_callback(self, callback):
        """Set callback to handle disconnections."""
        self._disconnect_callback = callback

    def set_reader(self, reader):
        self.reader = reader

    def handle_rx(self, _: BleakGATTCharacteristic, data: bytearray):
        if self.reader is not None:
            self._spawn_background(self.reader.handle_rx(data))

    def _owns_write(self, client, characteristic, session):
        return (
            self.client is client and self.rx_char is characteristic
            and getattr(self, "_notify_session", None) is session
        )

    async def _write_locked(self, client, characteristic, session, data):
        async with self._write_lock:
            if not self._owns_write(client, characteristic, session):
                return False
            await client.write_gatt_char(characteristic, bytes(data), response=True)
            return True

    async def send(self, data):
        if not self.client:
            logger.error("Client is not connected")
            if self._disconnect_callback:
                await self._disconnect_callback("ble_transport_lost")
            return False
        if not self.rx_char:
            logger.error("RX characteristic not found")
            return False
        # Bound the whole acquire-plus-write. A stalled write has been seen to
        # hang for minutes, and CommandHandler's own timeout does not cover this
        # -- it starts only after _sender_func returns -- so without a bound the
        # serialising lock would queue every other command behind the stall
        # indefinitely, with nothing logged and no disconnect raised. Turning one
        # hung command into a silent whole-client stall would be worse than the
        # overlap the lock exists to prevent.
        client, characteristic = self.client, self.rx_char
        session = getattr(self, "_notify_session", None)
        try:
            written = await asyncio.wait_for(
                self._write_locked(client, characteristic, session, data), timeout=self.WRITE_TIMEOUT
            )
            if not written:
                return False
        except asyncio.TimeoutError:
            # Do not simply release and carry on: the underlying write may still
            # be in flight, and a second write racing it re-creates the exact
            # overlap that kills the link. Tear the connection down so the
            # reconnect path takes over -- bounded and self-healing.
            logger.warning(f"BLE write timed out after {self.WRITE_TIMEOUT}s")
            if self._disconnect_callback and self._owns_write(client, characteristic, session):
                await self._disconnect_callback("ble_write_timeout")
            return False
        except Exception as exc:
            logger.warning(f"BLE write failed: {exc}")
            if self._disconnect_callback and self._owns_write(client, characteristic, session):
                await self._disconnect_callback(f"ble_write_failed: {exc}")
            return False

    async def disconnect(self):
        """Disconnect after in-flight setup, without losing release ownership."""
        async with self._connect_lock:
            if not await self._finish_pending_release():
                if self._pending_release is not None:
                    _, release = self._pending_release
                    if release.done() and not release.cancelled():
                        error = release.result()
                        if error is not None:
                            raise error
                raise TimeoutError("Previous BLE client release is still unsettled")
            client = self.client
            self.rx_char = None
            self._notify_session = None
            if client is None:
                return
            release = self._start_release(client, manual=True)
            settled = await self._settle_client_release(client, release)
            if release.done() and not release.cancelled():
                error = release.result()
                if error is not None:
                    raise error
            if not settled:
                if not release.done():
                    raise TimeoutError("BLE client release is still unsettled")
                raise ConnectionError("BLE client release did not complete successfully")
            logger.debug("BLE Connection closed")
