"""BlueZ passkey pairing for BLE companion radios (Linux only).

``BleakClient.pair()`` runs ``Device1.Pair`` on bleak's own D-Bus connection.
BlueZ then uses the agent that belongs to that connection (none), else the
system default agent, else NoInputNoOutput. A radio that asks for a passkey
can't be paired that way unless some default agent happens to supply the PIN.

This module instead opens its own D-Bus connection, registers a short-lived
``org.bluez.Agent1`` on it, and calls ``Device1.Pair`` from that same
connection. BlueZ picks the agent by the caller of ``Pair`` (``agent_get(sender)``
in ``src/device.c``), so the agent applies to this one call only: it never
becomes the default agent (``RequestDefaultAgent`` is not used), never sees
other devices' requests in practice, and does not displace a desktop agent.

Design reference: the agent in meshcore-dev/meshcore-ha PR #294 by Drew McCal
(MIT licensed), which showed that a ``dbus_fast`` agent answering
``RequestPasskey`` fixes passkey pairing. This implementation differs: the agent
is per-call rather than the default agent, answers only the target device, and
rejects confirmations and authorizations.

``dbus_fast`` is imported lazily, so this module imports everywhere. Every
failure to *set up* (not Linux, no ``dbus_fast``, no system bus, no BlueZ, no
permission) returns ``PairingOutcome.UNAVAILABLE`` so the caller can keep its
previous behaviour. A failure of the pairing itself raises ``BlePairingError``.
The PIN is never logged.
"""

import asyncio
import enum
import logging
import re
import sys
import uuid
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("meshcore")

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
AGENT_MANAGER_IFACE = "org.bluez.AgentManager1"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
AGENT_CAPABILITY = "KeyboardOnly"
AGENT_PATH_PREFIX = "/org/meshcore/pairing_agent/"

ERR_ALREADY_EXISTS = "org.bluez.Error.AlreadyExists"
# BlueZ reports a link that never came up as ConnectionAttemptFailed with the
# text "Page Timeout" (device.c: new_authentication_return), even for LE.
ERR_CONNECTION_ATTEMPT_FAILED = "org.bluez.Error.ConnectionAttemptFailed"
ERR_REJECTED = "org.bluez.Error.Rejected"

# Every D-Bus call is bounded.
CONNECT_TIMEOUT = 5.0
CALL_TIMEOUT = 10.0
PAIR_TIMEOUT = 30.0
DISCOVERY_TIMEOUT = 15.0
CLEANUP_TIMEOUT = 5.0
DISCONNECT_WAIT = 5.0
# After our Disconnect the radio needs a moment before it advertises again; a
# connect attempted at once can fail with 0x3e ("Connection Failed to be Established").
ADVERT_WAIT = 5.0
RETRY_DELAY = 1.0

_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


class PairingOutcome(enum.Enum):
    PAIRED = "paired"                # we paired it now
    ALREADY_BONDED = "already_bonded"  # BlueZ already holds a bond; nothing done
    UNAVAILABLE = "unavailable"      # could not use BlueZ/D-Bus; caller keeps old behaviour
    NOT_FOUND = "not_found"          # BlueZ never saw the device; caller keeps old behaviour


class BlePairingError(Exception):
    """Pairing was attempted and failed. Never contains the PIN."""

    def __init__(self, message: str, dbus_error: Optional[str] = None):
        super().__init__(message)
        self.dbus_error = dbus_error


def is_supported_platform() -> bool:
    return sys.platform.startswith("linux")


def validate_pin(pin) -> str:
    """Return the PIN as a string of 1-6 digits, or raise ValueError.

    A BLE passkey is a number 0..999999. The value is not echoed in the error.
    """
    if isinstance(pin, bool):
        raise ValueError("BLE PIN must be 1 to 6 digits")
    if isinstance(pin, int):
        pin = str(pin) if pin >= 0 else ""
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{1,6}", pin):
        raise ValueError("BLE PIN must be 1 to 6 digits")
    return pin


def _device_path_matches(a: str, b: str) -> bool:
    return str(a).lower() == str(b).lower()


_agent_class = None


def _get_agent_class():
    """Build the Agent1 service class on first use (keeps dbus_fast lazy)."""
    global _agent_class
    if _agent_class is not None:
        return _agent_class
    from dbus_fast import DBusError
    from dbus_fast.service import ServiceInterface, method

    # dbus_fast reads the string annotations as D-Bus signatures.
    class PasskeyAgent(ServiceInterface):
        """Answers RequestPasskey/RequestPinCode for one device; rejects the rest."""

        def __init__(self, device_path: str, pin: str):
            super().__init__("org.bluez.Agent1")
            self._device_path = device_path
            self._pin = pin
            self.requests = []  # (method, accepted) -- never the PIN

        def _target(self, name: str, device: str) -> bool:
            ok = _device_path_matches(device, self._device_path)
            self.requests.append((name, ok))
            if ok:
                logger.debug("BLE pairing agent: answering %s", name)
            else:
                logger.warning("BLE pairing agent: rejecting %s for a different device", name)
            return ok

        @method()
        def Release(self):  # noqa: N802
            logger.debug("BLE pairing agent released by BlueZ")

        @method()
        def RequestPinCode(self, device: "o") -> "s":  # noqa: N802,F821
            if not self._target("RequestPinCode", device):
                raise DBusError(ERR_REJECTED, "not the device being paired")
            return self._pin

        @method()
        def RequestPasskey(self, device: "o") -> "u":  # noqa: N802,F821
            if not self._target("RequestPasskey", device):
                raise DBusError(ERR_REJECTED, "not the device being paired")
            return int(self._pin)

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):  # noqa: N802,F821
            pass

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):  # noqa: N802,F821
            pass

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):  # noqa: N802,F821
            self.requests.append(("RequestConfirmation", False))
            logger.warning("BLE pairing agent: rejecting a confirmation request")
            raise DBusError(ERR_REJECTED, "confirmation not supported")

        @method()
        def RequestAuthorization(self, device: "o"):  # noqa: N802,F821
            self.requests.append(("RequestAuthorization", False))
            logger.warning("BLE pairing agent: rejecting an authorization request")
            raise DBusError(ERR_REJECTED, "authorization not supported")

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):  # noqa: N802,F821
            self.requests.append(("AuthorizeService", False))
            raise DBusError(ERR_REJECTED, "service authorization not supported")

        @method()
        def Cancel(self):  # noqa: N802
            logger.debug("BLE pairing request cancelled by BlueZ")

    _agent_class = PasskeyAgent
    return _agent_class


async def _connect_bus():
    """Open our own system-bus connection (patched in tests)."""
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    return await MessageBus(bus_type=BusType.SYSTEM).connect()


async def _call(bus, path, iface, member, signature="", body=(), dest=BLUEZ, timeout=CALL_TIMEOUT):
    """One bounded D-Bus method call. Raises DBusError or TimeoutError."""
    from dbus_fast import DBusError, Message, MessageType

    reply = await asyncio.wait_for(
        bus.call(
            Message(
                destination=dest,
                path=path,
                interface=iface,
                member=member,
                signature=signature,
                body=list(body),
            )
        ),
        timeout,
    )
    if reply.message_type == MessageType.ERROR:
        text = reply.body[0] if reply.body else ""
        raise DBusError(reply.error_name, str(text))
    return reply.body


def _unwrap(value: Any) -> Any:
    return getattr(value, "value", value)


async def _managed_objects(bus) -> Dict[str, Dict[str, Dict[str, Any]]]:
    body = await _call(bus, "/", OBJECT_MANAGER_IFACE, "GetManagedObjects")
    return body[0]


def _find_device(objects, address: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    want = address.upper()
    for path, ifaces in objects.items():
        dev = ifaces.get(DEVICE_IFACE)
        if dev and str(_unwrap(dev.get("Address", ""))).upper() == want:
            return path, {k: _unwrap(v) for k, v in dev.items()}
    return None


def _adapter_path(objects) -> Optional[str]:
    adapters = sorted(p for p, i in objects.items() if ADAPTER_IFACE in i)
    if "/org/bluez/hci0" in adapters:
        return "/org/bluez/hci0"
    return adapters[0] if adapters else None


async def _ensure_known(bus, address: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Return (path, props) for the device, discovering it if BlueZ doesn't know it."""
    objects = await _managed_objects(bus)
    found = _find_device(objects, address)
    if found:
        return found
    adapter = _adapter_path(objects)
    if adapter is None:
        raise RuntimeError("no Bluetooth adapter")
    logger.debug("BLE device %s not known to BlueZ; starting discovery", address)
    await _call(bus, adapter, ADAPTER_IFACE, "StartDiscovery")
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DISCOVERY_TIMEOUT
        while loop.time() < deadline:
            found = _find_device(await _managed_objects(bus), address)
            if found:
                return found
            await asyncio.sleep(0.25)
        return None
    finally:
        await _quiet(_call(bus, adapter, ADAPTER_IFACE, "StopDiscovery"), "StopDiscovery")


async def _quiet(coro, what: str):
    """Run a cleanup step: bounded, never raises (except cancellation of the caller)."""
    try:
        return await asyncio.wait_for(coro, CLEANUP_TIMEOUT)
    except Exception as e:
        logger.debug("BLE pairing cleanup step %s failed: %s", what, type(e).__name__)
        return None


async def _quiet_for(coro, timeout: float, what: str):
    try:
        return await asyncio.wait_for(coro, timeout)
    except Exception as e:
        logger.debug("BLE pairing step %s failed: %s", what, type(e).__name__)
        return None


async def _wait_disconnected(bus, address: str):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DISCONNECT_WAIT
    while loop.time() < deadline:
        found = _find_device(await _managed_objects(bus), address)
        if found is None or not found[1].get("Connected"):
            return
        await asyncio.sleep(0.25)


async def _wait_advertising(bus, address: str):
    """Wait until BlueZ sees the device advertising again (its RSSI reappears).

    RSSI is cleared while connected and set again by the next advertisement, so
    this tells us the radio has restarted advertising after our Disconnect.
    Best effort: gives up after ADVERT_WAIT and lets the caller connect anyway.
    """
    objects = await _managed_objects(bus)
    adapter = _adapter_path(objects)
    if adapter is None:
        return
    await _call(bus, adapter, ADAPTER_IFACE, "StartDiscovery")
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ADVERT_WAIT
        while loop.time() < deadline:
            found = _find_device(await _managed_objects(bus), address)
            if found and not found[1].get("Connected") and found[1].get("RSSI") is not None:
                return
            await asyncio.sleep(0.2)
        logger.debug("BLE device %s not seen advertising after pairing; connecting anyway", address)
    finally:
        await _quiet(_call(bus, adapter, ADAPTER_IFACE, "StopDiscovery"), "StopDiscovery")


async def wait_until_advertising(address: str) -> None:
    """Best effort, bounded: wait until BlueZ sees the radio advertising again.

    Opens its own D-Bus connection. Never raises (other than cancellation); when
    D-Bus or BlueZ is unavailable it returns at once.
    """
    if not is_supported_platform():
        return
    bus = None
    try:
        bus = await asyncio.wait_for(_connect_bus(), CONNECT_TIMEOUT)
        await _quiet_for(_wait_advertising(bus, address), ADVERT_WAIT + CLEANUP_TIMEOUT, "wait_advertising")
    except Exception as e:
        logger.debug("BLE wait for advertising skipped: %s", type(e).__name__)
    finally:
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:
                pass


async def pair_with_passkey(address: str, pin) -> PairingOutcome:
    """Pair with the radio at ``address`` using ``pin`` through a per-call BlueZ agent.

    Returns PAIRED, ALREADY_BONDED, UNAVAILABLE (cannot use BlueZ here) or
    NOT_FOUND (BlueZ never saw the device). Raises ValueError for an invalid
    PIN and BlePairingError when pairing was attempted and failed. A stale
    bond is never removed.
    """
    if not is_supported_platform():
        return PairingOutcome.UNAVAILABLE
    pin = validate_pin(pin)
    if not isinstance(address, str) or not _MAC_RE.match(address):
        logger.debug("BLE passkey agent skipped: %r is not a Bluetooth address", address)
        return PairingOutcome.UNAVAILABLE
    try:
        import dbus_fast  # noqa: F401
    except ImportError:
        logger.info("dbus_fast not installed; BLE pairing falls back to bleak's default agent")
        return PairingOutcome.UNAVAILABLE

    bus = None
    agent_path = None
    dev_path = None
    registered = False
    pairing_started = False
    failed = False
    try:
        # --- setup: any failure here means "cannot use BlueZ"; keep old behaviour
        try:
            bus = await asyncio.wait_for(_connect_bus(), CONNECT_TIMEOUT)
            found = await _ensure_known(bus, address)
        except Exception as e:
            logger.warning(
                "BLE passkey agent unavailable (%s: %s); using bleak's default pairing",
                type(e).__name__, e,
            )
            return PairingOutcome.UNAVAILABLE
        if found is None:
            logger.warning("BlueZ did not discover %s; cannot pair before connecting", address)
            return PairingOutcome.NOT_FOUND
        dev_path, props = found
        if props.get("Paired"):
            logger.debug("BLE device %s is already bonded; skipping pairing", address)
            return PairingOutcome.ALREADY_BONDED

        agent_path = AGENT_PATH_PREFIX + uuid.uuid4().hex
        try:
            bus.export(agent_path, _get_agent_class()(dev_path, pin))
            await _call(
                bus, "/org/bluez", AGENT_MANAGER_IFACE, "RegisterAgent",
                "os", [agent_path, AGENT_CAPABILITY],
            )
            registered = True
        except Exception as e:
            logger.warning(
                "Could not register a BlueZ pairing agent (%s: %s); using bleak's default pairing",
                type(e).__name__, e,
            )
            return PairingOutcome.UNAVAILABLE

        # --- pairing: failures from here on raise
        from dbus_fast import DBusError

        outcome = PairingOutcome.PAIRED
        for attempt in (1, 2):
            pairing_started = True
            try:
                await _call(bus, dev_path, DEVICE_IFACE, "Pair", timeout=PAIR_TIMEOUT)
                pairing_started = False
                break
            except DBusError as e:
                pairing_started = False
                if e.type == ERR_ALREADY_EXISTS:
                    outcome = PairingOutcome.ALREADY_BONDED
                    break
                if e.type == ERR_CONNECTION_ATTEMPT_FAILED and attempt == 1:
                    # The link never came up (a transient failure). Retry once.
                    logger.info("BLE pairing: connection attempt failed; retrying once")
                    await asyncio.sleep(RETRY_DELAY)
                    found = await _ensure_known(bus, address)
                    if found is None:
                        raise BlePairingError(
                            "BLE device disappeared before the pairing retry", e.type
                        ) from None
                    dev_path = found[0]
                    continue
                raise BlePairingError(f"BLE pairing failed: {e.type}: {e.text}", e.type) from None
            except asyncio.TimeoutError:
                raise BlePairingError(f"BLE pairing timed out after {PAIR_TIMEOUT:.0f}s") from None

        if outcome is PairingOutcome.PAIRED:
            logger.info("BLE pairing with %s succeeded", address)
        # Release our agent and the link so bleak can connect normally.
        await _quiet(
            _call(bus, "/org/bluez", AGENT_MANAGER_IFACE, "UnregisterAgent", "o", [agent_path]),
            "UnregisterAgent",
        )
        registered = False
        await _quiet(_call(bus, dev_path, DEVICE_IFACE, "Disconnect"), "Disconnect")
        await _quiet(_wait_disconnected(bus, address), "wait_disconnected")
        await _quiet_for(_wait_advertising(bus, address), ADVERT_WAIT + CLEANUP_TIMEOUT, "wait_advertising")
        return outcome
    except BaseException:
        failed = True
        raise
    finally:
        if bus is not None:
            if pairing_started and dev_path:
                await _quiet(_call(bus, dev_path, DEVICE_IFACE, "CancelPairing"), "CancelPairing")
            if registered and agent_path:
                await _quiet(
                    _call(bus, "/org/bluez", AGENT_MANAGER_IFACE, "UnregisterAgent", "o", [agent_path]),
                    "UnregisterAgent",
                )
            if failed and dev_path:
                await _quiet(_call(bus, dev_path, DEVICE_IFACE, "Disconnect"), "Disconnect")
            try:
                if agent_path:
                    bus.unexport(agent_path)
            except Exception:
                pass
            try:
                bus.disconnect()
            except Exception:
                pass
