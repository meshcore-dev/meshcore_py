"""
Connection manager that orchestrates reconnection logic for any connection type.
"""

import asyncio
import logging
from typing import Optional, Any, Awaitable, Callable, Protocol
from .events import Event, EventType

logger = logging.getLogger("meshcore")


class ConnectionProtocol(Protocol):
    """Protocol defining the interface that connection classes must implement.

    Return contract for connect():
        - On success: return a truthy value (typically an address string)
          that identifies the connection. This value is included in the
          CONNECTED event payload as ``connection_info``.
        - On failure: return ``None`` (soft failure — triggers a retry in
          ``_attempt_reconnect``) **or** raise an exception (hard failure —
          also triggers a retry, logged as an error).
    """

    async def connect(self) -> Optional[Any]:
        """Connect and return connection info, or None if failed."""
        ...

    async def disconnect(self):
        """Disconnect from the device/server."""
        ...

    async def send(self, data):
        """Send data through the connection."""
        ...

    def set_reader(self, reader):
        """Set the message reader."""
        ...


class ConnectionManager:
    """Manages connection lifecycle with auto-reconnect and event emission."""

    RECONNECT_STOP_TIMEOUT = 10.0

    def __init__(
        self,
        connection: ConnectionProtocol,
        event_dispatcher=None,
        auto_reconnect: bool = False,
        max_reconnect_attempts: int = 3,
        reconnect_callback: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        self.connection = connection
        self.event_dispatcher = event_dispatcher
        self.auto_reconnect = auto_reconnect
        self.max_reconnect_attempts = max_reconnect_attempts
        self._reconnect_callback = reconnect_callback

        self._reconnect_attempts = 0
        self._is_connected = False
        self._reconnect_task = None
        self._disconnecting = False
        self._stop_lock = asyncio.Lock()
        self._transport_lock = asyncio.Lock()
        self._reconnect_tasks: set[asyncio.Task] = set()
        self._manual_stop_pending = False
        self._generation = 0
        self._stop_had_connection = False
        self._stop_closed = False
        self._disconnect_callback: Optional[Callable] = None

    def set_disconnect_callback(self, callback: Callable):
        """Set a callback to be called when disconnection is detected."""
        self._disconnect_callback = callback

    def _retired_reconnect(self) -> bool:
        task = asyncio.current_task()
        return task in self._reconnect_tasks and task is not self._reconnect_task

    async def _connect_transport(self, generation: int) -> Optional[Any]:
        # Serialize native opens with manual teardown for every transport,
        # not just BLE. A stop must close any link opened by a pending attempt.
        if self._disconnecting or self._retired_reconnect():
            return None
        async with self._transport_lock:
            if self._disconnecting or generation != self._generation or self._retired_reconnect():
                return None
            result = await self.connection.connect()
            if generation != self._generation:
                if self._disconnecting and result is not None:
                    self._stop_had_connection = True
                    self._stop_closed = False
                return None
            return result

    async def connect(self) -> Optional[Any]:
        """Connect with event handling and state management."""
        generation = self._generation
        try:
            result = await self._connect_transport(generation)
        except Exception:
            if (not self._disconnecting and generation == self._generation
                    and not self._retired_reconnect() and not getattr(self.connection, "is_usable", True)):
                self._is_connected = False
            raise
        if self._disconnecting or generation != self._generation or self._retired_reconnect():
            return None

        if result is not None:
            self._is_connected = True
            self._manual_stop_pending = False
            # An explicit connect may supersede a pending reconnect callback.
            if asyncio.current_task() is not self._reconnect_task:
                self._reconnect_task = None
            self._reconnect_attempts = 0
            await self._emit_event(EventType.CONNECTED, {"connection_info": result})
            logger.debug(f"Connected successfully: {result}")
        else:
            if not getattr(self.connection, "is_usable", True):
                self._is_connected = False
            logger.debug("Connection failed")
        return result

    async def disconnect(self):
        """Disconnect, retaining stop ownership through caller cancellation."""
        caller = asyncio.current_task()
        # A reconnect callback may request stop in its cancellation cleanup.
        # It cannot wait for an external stop that is joining that callback.
        if self._retired_reconnect() or (
            self._disconnecting and caller is self._reconnect_task
        ):
            return
        async with self._stop_lock:
            self._disconnecting = True
            self._generation += 1
            self._stop_had_connection = self._is_connected or self._manual_stop_pending
            self._stop_closed = False
            cancelled = False

            async def wait_for_stop(task: asyncio.Task) -> None:
                nonlocal cancelled
                while not task.done():
                    try:
                        await asyncio.wait({task})
                    except asyncio.CancelledError:
                        cancelled = True

            async def teardown():
                # Wait for native connect to finish before cancellation of
                # reconnect callbacks or teardown. In particular TCP/serial
                # may publish their transport only after the stop begins.
                async with self._transport_lock:
                    tasks = self._reconnect_tasks.copy()
                    if self._reconnect_task is not None:
                        tasks.add(self._reconnect_task)
                    tasks.discard(caller)
                    self._reconnect_task = None
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    try:
                        await self.connection.disconnect()
                        self._stop_closed = True
                    finally:
                        # Application callback cleanup must not prevent native
                        # teardown. Keep any unfinished tasks fenced until exit.
                        if tasks:
                            done, pending = await asyncio.wait(
                                tasks, timeout=self.RECONNECT_STOP_TIMEOUT
                            )
                            if pending:
                                logger.warning("Reconnect callback cleanup is still pending")
                            for task in done:
                                if not task.cancelled():
                                    error = task.exception()
                                    if error is not None:
                                        if self._stop_closed:
                                            raise error
                                        logger.warning("Reconnect cleanup failed: %s", error)

            try:
                task = asyncio.create_task(teardown())
                await wait_for_stop(task)
                task.result()
            finally:
                # A BLE transport can retain a physically open but unusable
                # link for retryable cleanup. Do not advertise it as active.
                usable = getattr(self.connection, "is_usable", True)
                self._is_connected = self._stop_had_connection and not self._stop_closed and usable
                self._manual_stop_pending = self._stop_had_connection and not self._stop_closed
                self._disconnecting = False
                if self._stop_closed and self._stop_had_connection:
                    await self._emit_event(
                        EventType.DISCONNECTED, {"reason": "manual_disconnect"}
                    )
                if cancelled:
                    raise asyncio.CancelledError

    async def handle_disconnect(self, reason: str = "unknown"):
        """Handle unexpected disconnections with optional auto-reconnect."""
        native_closure = reason in {
            "ble_disconnect", "serial_disconnect", "tcp_disconnect", "ble_manual_disconnect"
        }
        if reason == "ble_manual_disconnect" or (self._manual_stop_pending and native_closure):
            # A release may finish after the original stop's deadline.
            if self._disconnecting:
                self._stop_closed = True
                self._is_connected = False
            elif self._manual_stop_pending:
                self._manual_stop_pending = False
                self._is_connected = False
                await self._emit_event(EventType.DISCONNECTED, {"reason": "manual_disconnect"})
            return
        if self._disconnecting:
            # Write failures and response timeouts do not prove that the
            # underlying link closed. Native loss callbacks do.
            if native_closure:
                self._stop_closed = True
                self._is_connected = False
            return
        if self._manual_stop_pending or not self._is_connected:
            return

        self._is_connected = False
        logger.debug(f"Connection lost: {reason}")

        if (
            self.auto_reconnect
            and self._reconnect_attempts < self.max_reconnect_attempts
        ):
            self._reconnect_task = asyncio.create_task(self._attempt_reconnect())
            self._reconnect_tasks.add(self._reconnect_task)
            self._reconnect_task.add_done_callback(self._reconnect_finished)
        else:
            await self._emit_event(
                EventType.DISCONNECTED,
                {
                    "reason": reason,
                    "reconnect_failed": self._reconnect_attempts
                    >= self.max_reconnect_attempts,
                },
            )

    def _reconnect_finished(self, task: asyncio.Task):
        self._reconnect_tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.debug("Reconnect task failed: %s", error)

    async def _attempt_reconnect(self):
        """Attempt to reconnect using an iterative loop.

        Runs as a single persistent task for the entire reconnect session.
        Previous implementation used tail-recursion via create_task which
        orphaned the running task reference — disconnect() could only cancel
        the newest pointer, leaving earlier attempts in flight (F03).
        """
        generation = self._generation
        while self._reconnect_attempts < self.max_reconnect_attempts:
            if self._disconnecting or generation != self._generation or self._retired_reconnect():
                return
            self._reconnect_attempts += 1
            logger.debug(
                f"Attempting reconnection ({self._reconnect_attempts}/{self.max_reconnect_attempts})"
            )

            # Flat 1 second delay for all attempts
            await asyncio.sleep(1)

            try:
                result = await self._connect_transport(generation)
                if self._disconnecting or generation != self._generation or self._retired_reconnect():
                    return
                if result is not None:
                    self._is_connected = True
                    self._manual_stop_pending = False
                    self._reconnect_attempts = 0

                    # Invoke reconnect callback (e.g. send_appstart) if provided
                    if self._reconnect_callback is not None:
                        try:
                            await self._reconnect_callback()
                        except Exception as cb_err:
                            logger.warning(
                                f"Reconnect callback failed: {cb_err}"
                            )

                    if (
                        self._disconnecting
                        or generation != self._generation
                        or not self._is_connected
                        or self._retired_reconnect()
                    ):
                        return
                    await self._emit_event(
                        EventType.CONNECTED,
                        {"connection_info": result, "reconnected": True},
                    )
                    logger.debug("Reconnected successfully")
                    return
            except Exception as e:
                logger.debug(f"Reconnection attempt failed: {e}")

        # All attempts exhausted
        if self._disconnecting or generation != self._generation or self._retired_reconnect():
            return
        await self._emit_event(
            EventType.DISCONNECTED,
            {"reason": "reconnect_failed", "max_attempts_exceeded": True},
        )

    async def _emit_event(self, event_type: EventType, payload: dict):
        """Emit connection events if dispatcher is available."""
        if self.event_dispatcher:
            event = Event(event_type, payload)
            await self.event_dispatcher.dispatch(event)

    @property
    def is_connected(self) -> bool:
        """Check if the connection is active."""
        return self._is_connected and not self._disconnecting

    async def send(self, data):
        """Send data through the managed connection."""
        if self._disconnecting or self._retired_reconnect():
            return False
        return await self.connection.send(data)

    def set_reader(self, reader):
        """Set the message reader on the underlying connection."""
        self.connection.set_reader(reader)
