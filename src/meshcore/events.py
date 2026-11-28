from enum import Enum
import inspect
import logging
from typing import Any, Dict, Optional, Callable, List, Union
import asyncio
from dataclasses import dataclass, field

logger = logging.getLogger("meshcore")


# Public event types for users to subscribe to
class EventType(Enum):
    CONTACTS = "contacts"
    SELF_INFO = "self_info"
    CONTACT_MSG_RECV = "contact_message"
    CHANNEL_MSG_RECV = "channel_message"
    CHANNEL_DATA_RECV = "channel_data"
    CURRENT_TIME = "time_update"
    NO_MORE_MSGS = "no_more_messages"
    CONTACT_URI = "contact_uri"
    BATTERY = "battery_info"
    DEVICE_INFO = "device_info"
    MSG_SENT = "message_sent"
    NEW_CONTACT = "new_contact"
    NEXT_CONTACT = "next_contact"
    AUTOADD_CONFIG = "autoadd_config"
    ADVERT_PATH = "advert_path"
    CLI_REPLY = "cli_reply"

    # Push notifications
    ADVERTISEMENT = "advertisement"
    PATH_UPDATE = "path_update"
    ACK = "acknowledgement"
    MESSAGES_WAITING = "messages_waiting"
    RAW_DATA = "raw_data"
    LOGIN_SUCCESS = "login_success"
    LOGIN_FAILED = "login_failed"
    STATUS_RESPONSE = "status_response"
    LOG_DATA = "log_data"
    TRACE_DATA = "trace_data"
    RX_LOG_DATA = "rx_log_data"
    TELEMETRY_RESPONSE = "telemetry_response"
    PUSHED_TELEMETRY = "pushed_telemetry"
    BINARY_RESPONSE = "binary_response"
    MMA_RESPONSE = "mma_response"
    ACL_RESPONSE = "acl_response"
    CUSTOM_VARS = "custom_vars"
    STATS_CORE = "stats_core"
    STATS_RADIO = "stats_radio"
    STATS_PACKETS = "stats_packets"
    CHANNEL_INFO = "channel_info"
    PATH_RESPONSE = "path_response"
    PRIVATE_KEY = "private_key"
    DISABLED = "disabled"
    CONTACT_DELETED = "contact_deleted"
    CONTACTS_FULL = "contacts_full"
    TUNING_PARAMS = "tuning_params"
    CONTROL_DATA = "control_data"
    DISCOVER_RESPONSE = "discover_response"
    NEIGHBOURS_RESPONSE = "neighbours_response"
    SIGN_START = "sign_start"
    SIGNATURE = "signature"
    ALLOWED_REPEAT_FREQ = "allowed_repeat_freq"
    DEFAULT_FLOOD_SCOPE = "default_flood_scope"

    # Command response types
    OK = "command_ok"
    ERROR = "command_error"

    # Connection events
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"

# a dict to associate a message to an error code
ErrorMessages = {
    1: "ERR_CODE_UNSUPPORTED_CMD",
    2: "ERR_CODE_NOT_FOUND",
    3: "ERR_CODE_TABLE_FULL",
    4: "ERR_CODE_BAD_STATE",
    5: "ERR_CODE_FILE_IO_ERROR",
    6: "ERR_CODE_ILLEGAL_ARG",
}

@dataclass
class Event:
    type: EventType
    payload: Any
    attributes: Dict[str, Any] = field(default_factory=dict)

    def __init__(
        self,
        type: EventType,
        payload: Any,
        attributes: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        """
        Initialize an Event

        Args:
            type: The event type
            payload: The event payload
            attributes: Dictionary of event attributes for filtering
            **kwargs: Additional attributes to add to the attributes dictionary
        """
        self.type = type
        self.payload = payload
        self.attributes = attributes or {}

        # Add any keyword arguments to the attributes dictionary
        if kwargs:
            self.attributes.update(kwargs)

    def is_error(self) -> bool:
        """Return True if this event represents an error response.

        Callers that include ``EventType.ERROR`` in their expected-events
        list **must** check ``result.is_error()`` (or ``result.type ==
        EventType.ERROR``) before accessing keyed payload fields, because
        an ERROR payload contains ``{"reason": "..."}`` — not the
        command-specific keys the caller expects on the happy path.
        """
        return self.type == EventType.ERROR

    def clone(self):
        """
        Create a copy of the event.

        Returns:
            A new Event object with the same type, payload, and attributes.
        """
        copied_payload = (
            self.payload.copy() if isinstance(self.payload, dict) else self.payload
        )
        return Event(self.type, copied_payload, self.attributes.copy())


class Subscription:
    def __init__(self, dispatcher, event_type, callback, attribute_filters=None):
        self.dispatcher = dispatcher
        self.event_type = event_type
        self.callback = callback
        self.attribute_filters = attribute_filters or {}

    def unsubscribe(self):
        self.dispatcher._remove_subscription(self)


class EventDispatcher:
    """Event dispatch engine.

    .. note::
        ``start()`` must be called before dispatching or processing events.
        The internal ``asyncio.Queue`` is created lazily inside ``start()``
        so that it binds to the correct running event loop (required for
        Python 3.9/3.10 compatibility).
    """

    def __init__(self):
        self.queue: Optional[asyncio.Queue[Event]] = None
        self.subscriptions: List[Subscription] = []
        self.running = False
        self._task = None
        self._background_tasks: set[asyncio.Task] = set()

    def _spawn_background(self, coro) -> asyncio.Task:
        """Create a tracked background task (prevents GC of fire-and-forget tasks)."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def subscribe(
        self,
        event_type: Union[EventType, None],
        callback: Callable[[Event], Union[None, asyncio.Future]],
        attribute_filters: Optional[Dict[str, Any]] = None,
    ) -> Subscription:
        """
        Subscribe to events with optional attribute filtering.

        Parameters:
        -----------
        event_type : EventType or None
            The type of event to subscribe to, or None to subscribe to all events.
        callback : Callable
            Function to call when a matching event is received.
        attribute_filters : Dict[str, Any], optional
            Dictionary of attribute key-value pairs that must match for the event to trigger the callback.

        Returns:
        --------
        Subscription object that can be used to unsubscribe.
        """
        subscription = Subscription(self, event_type, callback, attribute_filters)
        self.subscriptions.append(subscription)
        return subscription

    def _remove_subscription(self, subscription: Subscription):
        if subscription in self.subscriptions:
            self.subscriptions.remove(subscription)

    async def dispatch(self, event: Event):
        if self.queue is None:
            raise RuntimeError(
                "EventDispatcher.start() must be called before dispatching events"
            )
        await self.queue.put(event)

    async def _process_events(self):
        # Runs until stop() cancels it, once the queue has drained.
        while True:
            event = await self.queue.get()
            logger.debug(
                f"Dispatching event: {event.type}, {event.payload}, {event.attributes}"
            )

            for subscription in self.subscriptions.copy():
                # Check if event type matches
                if (
                    subscription.event_type is None
                    or subscription.event_type == event.type
                ):
                    # Check if all attribute filters match
                    if (
                        subscription.attribute_filters
                        and subscription.attribute_filters != {}
                    ):
                        # Skip if any filter doesn't match the corresponding event attribute
                        if not all(
                            event.attributes.get(key) == value
                            for key, value in subscription.attribute_filters.items()
                        ):
                            continue
                    
                    # Call sync callbacks inline so futures are resolved before asyncio.wait()
                    # returns - avoids the race where create_task schedules the callback after
                    # the waiter has already timed out with done=set().
                    if inspect.iscoroutinefunction(subscription.callback):
                        self._spawn_background(self._execute_callback(subscription.callback, event.clone()))
                    else:
                        try:
                            subscription.callback(event.clone())
                        except Exception as e:
                            logger.error(f"Error in event handler for {event.type}: {e}", exc_info=True)
                        
            self.queue.task_done()

    async def _execute_callback(self, callback, event):
        """Execute a callback with proper error handling"""
        try:
            if inspect.iscoroutinefunction(callback):
                await callback(event)
            else:
                result = callback(event)
                if inspect.iscoroutine(result):
                    await result
        except Exception as e:
            logger.error(f"Error in event handler for {event.type}: {e}", exc_info=True)

    async def start(self):
        if not self.running:
            if self.queue is None:
                self.queue = asyncio.Queue()
            self.running = True
            self._task = asyncio.create_task(self._process_events())

    async def stop(self):
        if self.running:
            self.running = False
            if self._task:
                if self.queue is not None:
                    await self.queue.join()
                # Wait for any in-flight async callbacks to complete before
                # tearing down (F07: task_done fires before callbacks finish).
                if self._background_tasks:
                    await asyncio.gather(*self._background_tasks, return_exceptions=True)
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
                self._task = None

    async def wait_for_event(
        self,
        event_type: EventType,
        attribute_filters: Optional[Dict[str, Any]] = None,
        timeout: float | None = None,
    ) -> Optional[Event]:
        """
        Wait for an event of the specified type that matches all attribute filters.

        Parameters:
        -----------
        event_type : EventType
            The type of event to wait for.
        attribute_filters : Dict[str, Any], optional
            Dictionary of attribute key-value pairs that must match for the event to be returned.
        timeout : float | None, optional
            Maximum time to wait for the event, in seconds.

        Returns:
        --------
        The matched event, or None if timeout occurred before a matching event.
        """
        future = asyncio.Future()

        def event_handler(event: Event):
            if not future.done():
                future.set_result(event)

        subscription = self.subscribe(event_type, event_handler, attribute_filters)

        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            subscription.unsubscribe()
