"""Tests for ble_pairing (BlueZ passkey agent) with a fake system bus, and its
integration into BLEConnection.connect(). No Bluetooth hardware or D-Bus needed.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

dbus_fast = pytest.importorskip("dbus_fast")
from dbus_fast import DBusError, Message, MessageType, Variant  # noqa: E402

from meshcore import ble_cx, ble_pairing  # noqa: E402
from meshcore.ble_pairing import BlePairingError, PairingOutcome  # noqa: E402

ADDR = "00:11:22:33:44:55"
DEV = "/org/bluez/hci0/dev_00_11_22_33_44_55"
ADAPTER = "/org/bluez/hci0"
PIN = "907351"  # distinctive, so a leak into logs is detectable


def run(coro):
    async def bounded():
        return await asyncio.wait_for(coro, 20)  # a failing test must not hang

    return asyncio.run(bounded())


def make_objects(addr=ADDR, paired=False, connected=False, present=True):
    objs = {ADAPTER: {"org.bluez.Adapter1": {}}}
    if present:
        objs[DEV] = {
            "org.bluez.Device1": {
                "Address": Variant("s", addr),
                "Paired": Variant("b", paired),
                "Connected": Variant("b", connected),
            }
        }
    return objs


class FakeBus:
    """Records calls; `script[member]` is a callable(msg, bus) -> body, or raises
    DBusError, or awaits forever (hang)."""

    def __init__(self, objects=None, script=None):
        self.objects = objects if objects is not None else make_objects()
        self.script = script or {}
        self.calls = []  # (member, path, body)
        self.exported = {}
        self.disconnected = False

    def members(self):
        return [c[0] for c in self.calls]

    def count(self, member):
        return self.members().count(member)

    async def call(self, msg):
        self.calls.append((msg.member, msg.path, list(msg.body)))
        msg.serial = 1  # replies need a serial to refer to
        try:
            fn = self.script.get(msg.member)
            if fn is not None:
                res = fn(msg, self)
                if asyncio.iscoroutine(res):
                    res = await res
                if res is not None:
                    return Message.new_method_return(msg, "", [])
            if msg.member == "GetManagedObjects":
                return Message.new_method_return(msg, "a{oa{sa{sv}}}", [self.objects])
            return Message.new_method_return(msg)
        except DBusError as e:
            return Message.new_error(msg, e.type, e.text)

    def export(self, path, iface):
        self.exported[path] = iface

    def unexport(self, path, interface=None):
        self.exported.pop(path, None)

    def disconnect(self):
        self.disconnected = True


def with_bus(bus):
    """Patch the bus factory to hand out `bus` (or successive buses from a list)."""
    buses = bus if isinstance(bus, list) else [bus]
    it = iter(buses)

    async def factory():
        return next(it)

    return patch("meshcore.ble_pairing._connect_bus", factory)


@pytest.fixture(autouse=True)
def _linux_and_fast(monkeypatch):
    monkeypatch.setattr(ble_pairing, "is_supported_platform", lambda: True)
    monkeypatch.setattr(ble_pairing, "RETRY_DELAY", 0)
    monkeypatch.setattr(ble_pairing, "CLEANUP_TIMEOUT", 0.5)
    monkeypatch.setattr(ble_pairing, "DISCONNECT_WAIT", 0.2)
    monkeypatch.setattr(ble_pairing, "ADVERT_WAIT", 0.1)


# --- PIN validation ------------------------------------------------------------


@pytest.mark.parametrize("pin,out", [("123456", "123456"), ("0", "0"), ("000001", "000001"), (1234, "1234")])
def test_validate_pin_ok(pin, out):
    assert ble_pairing.validate_pin(pin) == out


@pytest.mark.parametrize("pin", ["", "1234567", "12a456", "12 345", -1, 1234567, True, 1.5, b"123", " 123456"])
def test_validate_pin_rejected_without_echo(pin):
    with pytest.raises(ValueError) as e:
        ble_pairing.validate_pin(pin)
    assert str(pin) not in str(e.value) or str(pin) in ("", "True")


# --- successful pairing --------------------------------------------------------


def test_pairs_with_per_call_agent_and_never_sets_default():
    bus = FakeBus()
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.PAIRED
    m = bus.members()
    assert "RequestDefaultAgent" not in m
    assert m.index("RegisterAgent") < m.index("Pair") < m.index("UnregisterAgent") < m.index("Disconnect")
    reg = next(c for c in bus.calls if c[0] == "RegisterAgent")
    assert reg[2][1] == "KeyboardOnly"
    assert reg[2][0].startswith(ble_pairing.AGENT_PATH_PREFIX)
    pair_call = next(c for c in bus.calls if c[0] == "Pair")
    assert pair_call[1] == DEV
    assert bus.disconnected and not bus.exported


def test_waits_for_radio_to_advertise_again_before_returning():
    bus = FakeBus()
    polls = {"n": 0}
    orig_call = bus.call

    async def call(msg):
        if msg.member == "GetManagedObjects" and bus.members().count("Disconnect"):
            polls["n"] += 1
            if polls["n"] >= 4:  # RSSI is back after a few polls
                bus.objects[DEV]["org.bluez.Device1"]["RSSI"] = Variant("n", -60)
        return await orig_call(msg)

    bus.call = call
    ble_pairing.ADVERT_WAIT = 3.0
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.PAIRED
    m = bus.members()
    after = m[m.index("Disconnect"):]
    assert after.index("StartDiscovery") < after.index("StopDiscovery")
    assert bus.objects[DEV]["org.bluez.Device1"].get("RSSI") is not None  # it waited for it


def test_already_bonded_skips_everything():
    bus = FakeBus(make_objects(paired=True))
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.ALREADY_BONDED
    assert "RegisterAgent" not in bus.members() and "Pair" not in bus.members()
    assert bus.disconnected


def test_pair_already_exists_is_not_an_error():
    def pair(msg, bus):
        raise DBusError(ble_pairing.ERR_ALREADY_EXISTS, "Already Paired")

    bus = FakeBus(script={"Pair": pair})
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.ALREADY_BONDED
    assert "UnregisterAgent" in bus.members() and bus.disconnected


# --- failures ------------------------------------------------------------------


def test_retries_once_on_connection_attempt_failed():
    n = {"i": 0}

    def pair(msg, bus):
        n["i"] += 1
        if n["i"] == 1:
            raise DBusError(ble_pairing.ERR_CONNECTION_ATTEMPT_FAILED, "Page Timeout")

    bus = FakeBus(script={"Pair": pair})
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.PAIRED
    assert bus.count("Pair") == 2


def test_gives_up_after_one_retry():
    def pair(msg, bus):
        raise DBusError(ble_pairing.ERR_CONNECTION_ATTEMPT_FAILED, "Page Timeout")

    bus = FakeBus(script={"Pair": pair})
    with with_bus(bus), pytest.raises(BlePairingError) as e:
        run(ble_pairing.pair_with_passkey(ADDR, PIN))
    assert bus.count("Pair") == 2
    assert e.value.dbus_error == ble_pairing.ERR_CONNECTION_ATTEMPT_FAILED
    assert "UnregisterAgent" in bus.members() and "Disconnect" in bus.members() and bus.disconnected


@pytest.mark.parametrize(
    "err",
    [
        "org.bluez.Error.AuthenticationFailed",
        "org.bluez.Error.AuthenticationCanceled",
        "org.bluez.Error.AuthenticationRejected",
        "org.bluez.Error.AuthenticationTimeout",
        "org.bluez.Error.Failed",
        "org.bluez.Error.InProgress",
    ],
)
def test_never_retries_other_errors(err):
    def pair(msg, bus):
        raise DBusError(err, "boom")

    bus = FakeBus(script={"Pair": pair})
    with with_bus(bus), pytest.raises(BlePairingError) as e:
        run(ble_pairing.pair_with_passkey(ADDR, PIN))
    assert bus.count("Pair") == 1
    assert e.value.dbus_error == err
    assert "UnregisterAgent" in bus.members() and "Disconnect" in bus.members() and bus.disconnected
    assert "RemoveDevice" not in bus.members()  # a bond is never removed


def test_pair_timeout_cancels_pairing_and_cleans_up(monkeypatch):
    monkeypatch.setattr(ble_pairing, "PAIR_TIMEOUT", 0.05)

    async def hang(msg, bus):
        await asyncio.sleep(3600)

    bus = FakeBus(script={"Pair": hang})
    with with_bus(bus), pytest.raises(BlePairingError, match="timed out"):
        run(ble_pairing.pair_with_passkey(ADDR, PIN))
    m = bus.members()
    assert "CancelPairing" in m and "UnregisterAgent" in m and "Disconnect" in m and bus.disconnected


def test_cancellation_mid_pairing_cleans_up():
    async def hang(msg, bus):
        await asyncio.sleep(3600)

    bus = FakeBus(script={"Pair": hang})

    async def scenario():
        t = asyncio.create_task(ble_pairing.pair_with_passkey(ADDR, PIN))
        while bus.count("Pair") == 0:
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    with with_bus(bus):
        run(scenario())
    m = bus.members()
    assert "CancelPairing" in m and "UnregisterAgent" in m and "Disconnect" in m and bus.disconnected
    assert not bus.exported


# --- discovery -----------------------------------------------------------------


def test_discovers_unknown_device_then_pairs():
    bus = FakeBus(make_objects(present=False))
    polls = {"n": 0}
    orig_call = bus.call

    async def call(msg):
        if msg.member == "GetManagedObjects":
            polls["n"] += 1
            if polls["n"] == 3:
                bus.objects = make_objects()
        return await orig_call(msg)

    bus.call = call
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.PAIRED
    m = bus.members()
    assert m.index("StartDiscovery") < m.index("StopDiscovery") < m.index("RegisterAgent")


def test_device_never_seen_returns_not_found_and_stops_discovery(monkeypatch):
    monkeypatch.setattr(ble_pairing, "DISCOVERY_TIMEOUT", 0.3)
    bus = FakeBus(make_objects(present=False))
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.NOT_FOUND
    assert "StopDiscovery" in bus.members() and "RegisterAgent" not in bus.members() and bus.disconnected


# --- fall back to today's behaviour ---------------------------------------------


def test_unavailable_when_no_system_bus():
    async def boom():
        raise FileNotFoundError("/var/run/dbus/system_bus_socket")

    with patch("meshcore.ble_pairing._connect_bus", boom):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.UNAVAILABLE


def test_unavailable_when_bluez_not_running():
    def gmo(msg, bus):
        raise DBusError("org.freedesktop.DBus.Error.ServiceUnknown", "no org.bluez")

    bus = FakeBus(script={"GetManagedObjects": gmo})
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.UNAVAILABLE
    assert bus.disconnected


def test_unavailable_when_agent_registration_denied():
    def reg(msg, bus):
        raise DBusError("org.freedesktop.DBus.Error.AccessDenied", "policy")

    bus = FakeBus(script={"RegisterAgent": reg})
    with with_bus(bus):
        assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.UNAVAILABLE
    assert "Pair" not in bus.members() and bus.disconnected and not bus.exported


def test_unavailable_off_linux(monkeypatch):
    monkeypatch.setattr(ble_pairing, "is_supported_platform", lambda: False)
    assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.UNAVAILABLE


def test_unavailable_without_dbus_fast(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "dbus_fast", None)
    assert run(ble_pairing.pair_with_passkey(ADDR, PIN)) is PairingOutcome.UNAVAILABLE


def test_unavailable_for_non_mac_address():
    assert run(ble_pairing.pair_with_passkey("not-a-mac", PIN)) is PairingOutcome.UNAVAILABLE


def test_invalid_pin_raises_before_any_dbus():
    with patch("meshcore.ble_pairing._connect_bus", AsyncMock(side_effect=AssertionError("bus used"))):
        with pytest.raises(ValueError):
            run(ble_pairing.pair_with_passkey(ADDR, "12ab"))


# --- agent ---------------------------------------------------------------------


def ask(agent, name, *args):
    """Invoke the agent method's real body (dbus_fast's decorator wrapper hides its result)."""
    return getattr(type(agent), name).__wrapped__(agent, *args)


def test_agent_answers_only_the_target_device():
    agent = ble_pairing._get_agent_class()(DEV, PIN)
    assert ask(agent, "RequestPasskey", DEV) == int(PIN)
    assert ask(agent, "RequestPinCode", DEV.replace("dev_", "DEV_")) == PIN
    other = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
    for name in ("RequestPasskey", "RequestPinCode"):
        with pytest.raises(DBusError) as e:
            ask(agent, name, other)
        assert e.value.type == ble_pairing.ERR_REJECTED


def test_agent_rejects_confirmation_authorization_and_services():
    agent = ble_pairing._get_agent_class()(DEV, PIN)
    for name, args in [
        ("RequestConfirmation", (DEV, 123456)),
        ("RequestAuthorization", (DEV,)),
        ("AuthorizeService", (DEV, "0000180f-0000-1000-8000-00805f9b34fb")),
    ]:
        with pytest.raises(DBusError) as e:
            ask(agent, name, *args)
        assert e.value.type == ble_pairing.ERR_REJECTED
    ask(agent, "DisplayPasskey", DEV, 1, 0)  # notifications are harmless no-ops
    ask(agent, "DisplayPinCode", DEV, "0")
    ask(agent, "Cancel")
    ask(agent, "Release")


def test_pin_never_logged(caplog):
    caplog.set_level(logging.DEBUG, logger="meshcore")
    ok = FakeBus()
    with with_bus(ok):
        run(ble_pairing.pair_with_passkey(ADDR, PIN))

    def pair(msg, bus):
        raise DBusError("org.bluez.Error.AuthenticationFailed", "Authentication Failed")

    bad = FakeBus(script={"Pair": pair})
    with with_bus(bad), pytest.raises(BlePairingError) as e:
        run(ble_pairing.pair_with_passkey(ADDR, PIN))
    assert PIN not in caplog.text and PIN not in str(e.value)
    agent = ble_pairing._get_agent_class()(DEV, PIN)
    ask(agent, "RequestPasskey", DEV)
    assert PIN not in caplog.text and PIN not in repr(agent.requests)


def test_concurrent_pairings_do_not_collide():
    other_addr, other_pin = "AA:BB:CC:DD:EE:FF", "111222"
    other_dev = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"

    def objs():
        o = make_objects()
        o[other_dev] = {
            "org.bluez.Device1": {
                "Address": Variant("s", other_addr),
                "Paired": Variant("b", False),
                "Connected": Variant("b", False),
            }
        }
        return o

    seen = {}

    def make(name):
        def pair(msg, bus):
            # while both pairings are in flight, inspect the exported agents
            (path, agent), = bus.exported.items()
            seen[name] = (path, ask(agent, "RequestPasskey", msg.path))

        return pair

    async def gate_pair(msg, bus, name, ev_self, ev_other):
        ev_self.set()
        await ev_other.wait()
        make(name)(msg, bus)
        return None

    async def scenario():
        ea, eb = asyncio.Event(), asyncio.Event()
        bus_a = FakeBus(objs(), {"Pair": lambda m, b: gate_pair(m, b, "a", ea, eb)})
        bus_b = FakeBus(objs(), {"Pair": lambda m, b: gate_pair(m, b, "b", eb, ea)})
        with with_bus([bus_a, bus_b]):
            ra, rb = await asyncio.gather(
                ble_pairing.pair_with_passkey(ADDR, PIN),
                ble_pairing.pair_with_passkey(other_addr, other_pin),
            )
        return ra, rb

    ra, rb = run(scenario())
    assert ra is rb is PairingOutcome.PAIRED
    assert seen["a"][0] != seen["b"][0]
    assert {seen["a"][1], seen["b"][1]} == {int(PIN), int(other_pin)}


# --- BLEConnection integration ---------------------------------------------------

def mock_client(connected=False):
    c = MagicMock(spec=ble_cx.BleakClient)
    c.address = ADDR
    c.connect = AsyncMock(side_effect=lambda: setattr(c, "is_connected", True))
    c.disconnect = AsyncMock(side_effect=lambda: setattr(c, "is_connected", False))
    c.start_notify = AsyncMock()
    c.pair = AsyncMock()
    c.is_connected = connected
    service = MagicMock()
    service.get_characteristic.return_value = MagicMock()
    c.services.get_service.return_value = service
    return c


@pytest.fixture
def linux_cx(monkeypatch):
    monkeypatch.setattr(ble_cx.ble_pairing, "is_supported_platform", lambda: True)


def connect_with(outcome, *, pin=PIN, client=None, address=ADDR, **kw):
    client = client or mock_client()
    order = []
    async def connect():
        order.append("connect")
        client.is_connected = True

    client.connect.side_effect = connect
    client.pair.side_effect = lambda *a, **k: order.append("bleak_pair")
    client.start_notify.side_effect = lambda *a, **k: order.append("start_notify")

    async def fake_pair(addr, p):
        order.append(("agent_pair", addr))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    conn = ble_cx.BLEConnection(address=address, pin=pin, **kw)
    with patch("meshcore.ble_cx.BleakClient", return_value=client), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", side_effect=fake_pair
    ):
        try:
            result = run(conn.connect())
        except Exception as e:
            result = e
    return result, order, client


def test_cx_paired_before_connect_and_notify(linux_cx):
    result, order, client = connect_with(PairingOutcome.PAIRED)
    assert result == ADDR
    assert order == [("agent_pair", ADDR), "connect", "start_notify"]
    client.pair.assert_not_called()


def test_cx_already_bonded_skips_pair(linux_cx):
    result, order, client = connect_with(PairingOutcome.ALREADY_BONDED)
    assert result == ADDR and order == [("agent_pair", ADDR), "connect", "start_notify"]


@pytest.mark.parametrize("outcome", [PairingOutcome.UNAVAILABLE, PairingOutcome.NOT_FOUND])
def test_cx_falls_back_to_bleak_pair(linux_cx, outcome):
    result, order, client = connect_with(outcome)
    assert result == ADDR
    assert order == [("agent_pair", ADDR), "connect", "bleak_pair", "start_notify"]


def test_cx_failed_pairing_raises_and_never_connects(linux_cx):
    err = BlePairingError("BLE pairing failed: org.bluez.Error.AuthenticationFailed", "org.bluez.Error.AuthenticationFailed")
    result, order, client = connect_with(err)
    assert result is err
    client.connect.assert_not_called()
    client.start_notify.assert_not_called()


def test_cx_invalid_pin_raises_before_scan(linux_cx):
    with patch("meshcore.ble_cx.BleakScanner") as scanner, patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", AsyncMock()
    ) as pairing:
        conn = ble_cx.BLEConnection(address=None, pin="12ab")
        with pytest.raises(ValueError):
            run(conn.connect())
    scanner.find_device_by_filter.assert_not_called()
    pairing.assert_not_called()


def test_cx_invalid_pin_ignored_off_linux(monkeypatch):
    monkeypatch.setattr(ble_cx.ble_pairing, "is_supported_platform", lambda: False)
    client = mock_client()
    with patch("meshcore.ble_cx.BleakClient", return_value=client):
        conn = ble_cx.BLEConnection(address=ADDR, pin="not-a-number")
        assert run(conn.connect()) == ADDR  # behaviour unchanged: bleak pair() is attempted
    client.pair.assert_called_once()


def test_cx_no_pin_never_touches_agent(linux_cx):
    result, order, client = connect_with(PairingOutcome.PAIRED, pin=None)
    assert result == ADDR and order == ["connect", "start_notify"]


def test_cx_client_that_fails_to_disconnect_prevents_pairing(linux_cx):
    client = mock_client(connected=True)
    client.disconnect.side_effect = None  # native teardown did not close the link
    conn = ble_cx.BLEConnection(client=client, pin=PIN)
    with patch("meshcore.ble_cx.ble_pairing.pair_with_passkey", AsyncMock()) as pairing:
        assert run(conn.connect()) is None
    client.disconnect.assert_awaited_once()
    client.start_notify.assert_not_awaited()
    pairing.assert_not_called()


def test_cx_ble_device_and_scan_use_their_address(linux_cx):
    dev = MagicMock()
    dev.address = ADDR
    client = mock_client()
    conn = ble_cx.BLEConnection(device=dev, pin=PIN)
    with patch("meshcore.ble_cx.BleakClient", return_value=client), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED)
    ) as pairing:
        assert run(conn.connect()) == ADDR
    pairing.assert_awaited_once_with(ADDR, PIN)

    scanned = MagicMock()
    scanned.address = ADDR
    client2 = mock_client()
    conn2 = ble_cx.BLEConnection(address=None, pin=PIN)
    with patch("meshcore.ble_cx.BleakClient", return_value=client2), patch(
        "meshcore.ble_cx.BleakScanner.find_device_by_filter", AsyncMock(return_value=scanned)
    ), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED)
    ) as pairing2:
        assert run(conn2.connect()) == ADDR
    pairing2.assert_awaited_once_with(ADDR, PIN)


def test_cx_connect_failure_on_existing_bond_reports_failure_before_stale_bond(linux_cx, caplog):
    caplog.set_level(logging.ERROR, logger="meshcore")
    client = mock_client()
    client.connect.side_effect = RuntimeError("encryption failed")
    conn = ble_cx.BLEConnection(address=ADDR, pin=PIN)
    with patch("meshcore.ble_cx.BleakClient", return_value=client), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey",
        AsyncMock(return_value=PairingOutcome.ALREADY_BONDED),
    ) as pairing, patch("meshcore.ble_cx.ble_pairing.wait_until_advertising", AsyncMock()):
        with pytest.raises(RuntimeError, match="encryption failed"):
            run(conn.connect())
    text = caplog.text
    assert "Connecting failed (RuntimeError: encryption failed)" in text
    # the failure comes first; a stale bond is offered only as one possible cause
    assert text.index("Connecting failed") < text.index("may be stale")
    assert "often transient" in text and "is stale" not in text
    assert "not removed automatically" in text
    assert PIN not in text
    pairing.assert_awaited_once()


def test_cx_no_stale_bond_hint_when_this_call_paired(linux_cx, caplog):
    caplog.set_level(logging.ERROR, logger="meshcore")
    client = mock_client()
    client.connect.side_effect = RuntimeError("boom")
    conn = ble_cx.BLEConnection(address=ADDR, pin=PIN)
    with patch("meshcore.ble_cx.BleakClient", return_value=client), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey",
        AsyncMock(return_value=PairingOutcome.PAIRED),
    ), patch("meshcore.ble_cx.ble_pairing.wait_until_advertising", AsyncMock()):
        with pytest.raises(Exception):
            run(conn.connect())
    assert "stale" not in caplog.text


# --- one retry of the bleak connect, only right after this call paired ---------------

from bleak.exc import BleakDBusError, BleakDeviceNotFoundError  # noqa: E402

LINK_ERR = AttributeError("'NoneType' object has no attribute 'call'")


def connect_twice(outcome, first_exc, second_exc=None, pin=PIN, hang_second=False, reset_on_fail=False):
    c1, c2 = mock_client(), mock_client()
    order = []
    conn = ble_cx.BLEConnection(address=ADDR, pin=pin)

    async def c1_connect(*a, **k):
        order.append("connect1")
        if reset_on_fail:
            created[0][1]["disconnected_callback"](c1)
        raise first_exc

    async def c1_disc(*a, **k):
        order.append("disconnect1")

    async def c2_connect(*a, **k):
        order.append("connect2")
        if hang_second:
            await asyncio.sleep(3600)
        if second_exc:
            raise second_exc
        c2.is_connected = True

    c1.connect.side_effect, c1.disconnect.side_effect = c1_connect, c1_disc
    c2.connect.side_effect = c2_connect
    c1.start_notify.side_effect = lambda *a, **k: order.append("start_notify1")
    c2.start_notify.side_effect = lambda *a, **k: order.append("start_notify2")

    async def fake_pair(addr, p):
        order.append("pair")
        return outcome

    async def fake_wait(addr):
        order.append("wait_advertising")

    clients = iter([c1, c2])
    created = []

    def make_client(*a, **k):
        created.append((a, k))
        return next(clients)

    with patch("meshcore.ble_cx.BleakClient", side_effect=make_client), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", side_effect=fake_pair
    ), patch("meshcore.ble_cx.ble_pairing.wait_until_advertising", side_effect=fake_wait):
        try:
            result = run(conn.connect())
        except Exception as e:
            result = e
    return result, order, c1, c2, created, conn


def test_retry_after_pairing_uses_a_fresh_client_after_advertising():
    result, order, c1, c2, created, conn = connect_twice(PairingOutcome.PAIRED, LINK_ERR)
    assert result == ADDR
    assert order == ["pair", "connect1", "disconnect1", "wait_advertising", "connect2", "start_notify2"]
    assert len(created) == 2 and created[1][1].get("disconnected_callback") == conn.handle_disconnect
    assert conn.client is c2


def test_retry_survives_handle_disconnect_resetting_state():
    result, order, c1, c2, created, conn = connect_twice(PairingOutcome.PAIRED, LINK_ERR, reset_on_fail=True)
    assert result == ADDR and conn.client is c2 and conn.address == ADDR
    c1.disconnect.assert_awaited_once()
    c1.start_notify.assert_not_awaited()
    c2.start_notify.assert_awaited_once()


@pytest.mark.parametrize("release_finishes", [True, False])
async def test_retry_preserves_device_and_waits_for_first_release(
    monkeypatch, release_finishes
):
    device = MagicMock(address=ADDR)
    first, retry = mock_client(), mock_client()
    release_started = asyncio.Event()
    release_allowed = asyncio.Event()
    cx = ble_cx.BLEConnection(device=device, pin=PIN)
    if not release_finishes:
        cx.DISCONNECT_TIMEOUT = 0.05

    async def disconnect():
        release_started.set()
        try:
            await release_allowed.wait()
        except asyncio.CancelledError:
            await release_allowed.wait()
        first.is_connected = False

    first.connect.side_effect = LINK_ERR
    first.disconnect.side_effect = disconnect
    factory = MagicMock(side_effect=[first, retry])
    advertising = AsyncMock()
    monkeypatch.setattr(ble_cx, "BleakClient", factory)
    monkeypatch.setattr(ble_pairing, "wait_until_advertising", advertising)
    monkeypatch.setattr(
        ble_pairing, "pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED)
    )

    attempt = asyncio.create_task(cx.connect())
    try:
        await asyncio.wait_for(release_started.wait(), 2)
        factory.assert_called_once_with(
            device, disconnected_callback=cx.handle_disconnect
        )
        advertising.assert_not_awaited()
        first.start_notify.assert_not_awaited()
        if release_finishes:
            release_allowed.set()
            assert await asyncio.wait_for(attempt, 2) == ADDR
            assert factory.call_count == 2
            assert factory.call_args.args == (device,)
            retry.start_notify.assert_awaited_once()
        else:
            assert await asyncio.wait_for(attempt, 2) is None
            factory.assert_called_once()
            advertising.assert_not_awaited()
            assert cx.client is None
    finally:
        release_allowed.set()
        await asyncio.wait_for(asyncio.gather(attempt, *cx._background_tasks), 2)


async def test_retry_client_drop_is_deferred_until_its_attempt_unwinds(monkeypatch):
    first, retry = mock_client(), mock_client()
    cx = ble_cx.BLEConnection(address=ADDR, pin=PIN)
    first.connect.side_effect = LINK_ERR
    factory = MagicMock(side_effect=[first, retry])

    async def drop_during_retry():
        factory.call_args.kwargs["disconnected_callback"](retry)
        await asyncio.sleep(0)
        retry.disconnect.assert_not_awaited()

    retry.connect.side_effect = drop_during_retry
    monkeypatch.setattr(ble_cx, "BleakClient", factory)
    monkeypatch.setattr(ble_pairing, "wait_until_advertising", AsyncMock())
    monkeypatch.setattr(
        ble_pairing, "pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED)
    )

    with pytest.raises(ble_cx.BleConnectAfterPairingError, match="link dropped"):
        await cx.connect()
    await asyncio.wait_for(asyncio.gather(*cx._background_tasks), 2)
    first.disconnect.assert_awaited_once()
    retry.disconnect.assert_awaited_once()
    retry.start_notify.assert_not_awaited()
    assert cx.client is None


@pytest.mark.parametrize(
    "exc",
    [
        BleakDBusError("org.bluez.Error.Failed", ["le-connection-abort-by-local"]),
        BleakDBusError("org.bluez.Error.ConnectionAttemptFailed", ["Page Timeout"]),
        BleakDBusError("org.bluez.Error.Failed", ["Connection Failed to be Established"]),
    ],
)
def test_retry_on_other_link_not_established_forms(exc):
    result, order, *_ = connect_twice(PairingOutcome.PAIRED, exc)
    assert result == ADDR and order.count("connect2") == 1


def test_retry_failure_raises_clear_error_after_exactly_one_retry(caplog):
    caplog.set_level(logging.INFO, logger="meshcore")
    second = AttributeError("'NoneType' object has no attribute 'call'")
    result, order, c1, c2, created, conn = connect_twice(PairingOutcome.PAIRED, LINK_ERR, second)
    assert isinstance(result, ble_cx.BleConnectAfterPairingError)
    assert "failed twice" in str(result) and "bonded" in str(result)
    assert order.count("connect1") == 1 and order.count("connect2") == 1 and "start_notify2" not in order
    assert len(created) == 2  # no third client
    assert "retrying once" in caplog.text and "failed twice" in caplog.text
    assert PIN not in caplog.text and PIN not in str(result)
    c2.disconnect.assert_awaited()


@pytest.mark.parametrize(
    "exc",
    [
        BleakDBusError("org.bluez.Error.AuthenticationFailed", ["Authentication Failed"]),
        BleakDBusError("org.bluez.Error.AuthenticationCanceled", ["Authentication Canceled"]),
        BleakDBusError("org.bluez.Error.Failed", ["something else"]),
        BleakDBusError("org.bluez.Error.AuthenticationCanceled", ["Connection Failed to be Established"]),
        RuntimeError("boom"),
        AttributeError("no such thing"),
    ],
)
def test_no_retry_for_other_errors(exc):
    result, order, *_ = connect_twice(PairingOutcome.PAIRED, exc)
    assert result is exc and order == ["pair", "connect1", "disconnect1"]


def test_no_retry_for_already_bonded_or_without_pin():
    result, order, *_ = connect_twice(PairingOutcome.ALREADY_BONDED, LINK_ERR)
    assert result is LINK_ERR and order == ["pair", "connect1", "disconnect1"]
    result, order, *_ = connect_twice(PairingOutcome.UNAVAILABLE, LINK_ERR)
    assert result is LINK_ERR and order == ["pair", "connect1", "disconnect1"]
    c = mock_client()
    c.connect.side_effect = LINK_ERR
    conn = ble_cx.BLEConnection(address=ADDR, pin=None)
    with patch("meshcore.ble_cx.BleakClient", return_value=c):
        with pytest.raises(AttributeError):
            run(conn.connect())
    assert c.connect.await_count == 1


def test_retry_connect_is_time_bounded(monkeypatch):
    monkeypatch.setattr(ble_cx.BLEConnection, "CONNECT_RETRY_TIMEOUT", 0.05)
    result, order, c1, c2, *_ = connect_twice(PairingOutcome.PAIRED, LINK_ERR, hang_second=True)
    assert isinstance(result, ble_cx.BleConnectAfterPairingError) and "TimeoutError" in str(result)


def test_cancellation_during_retry_is_not_swallowed():
    c1, c2 = mock_client(), mock_client()
    c1.connect.side_effect = LINK_ERR
    started = {"n": 0}

    async def hang(*a, **k):
        started["n"] += 1
        await asyncio.sleep(3600)

    c2.connect.side_effect = hang
    clients = iter([c1, c2])
    conn = ble_cx.BLEConnection(address=ADDR, pin=PIN)

    async def scenario():
        t = asyncio.create_task(conn.connect())
        while started["n"] == 0:
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    with patch("meshcore.ble_cx.BleakClient", side_effect=lambda *a, **k: next(clients)), patch(
        "meshcore.ble_cx.ble_pairing.pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED)
    ), patch("meshcore.ble_cx.ble_pairing.wait_until_advertising", AsyncMock()):
        run(scenario())
    assert started["n"] == 1


@pytest.mark.parametrize(
    "exc,expected",
    [
        (AttributeError("'NoneType' object has no attribute 'call'"), True),
        (AttributeError("other"), False),
        (BleakDBusError("org.bluez.Error.ConnectionAttemptFailed", ["x"]), True),
        (BleakDBusError("org.bluez.Error.AuthenticationFailed", ["Authentication Failed"]), False),
        (BleakDeviceNotFoundError("x"), False),
        (TimeoutError(), False),
        (EOFError(), False),
        (asyncio.CancelledError(), False),
        (KeyboardInterrupt(), False),
    ],
)
def test_link_not_established_predicate(exc, expected):
    assert ble_cx._link_not_established(exc) is expected


def test_wait_until_advertising_never_raises_and_closes_bus():
    bus = FakeBus()
    with with_bus(bus):
        run(ble_pairing.wait_until_advertising(ADDR))
    assert bus.disconnected
    async def boom():
        raise FileNotFoundError("no bus")

    with patch("meshcore.ble_pairing._connect_bus", boom):
        run(ble_pairing.wait_until_advertising(ADDR))  # no exception


async def test_pairing_retry_does_not_replace_client_after_failed_down_release(monkeypatch):
    first, retry = mock_client(), mock_client()
    first.connect.side_effect = LINK_ERR
    first.disconnect.side_effect = OSError("D-Bus release failed")
    factory = MagicMock(side_effect=[first, retry])
    monkeypatch.setattr(ble_cx, "BleakClient", factory)
    monkeypatch.setattr(ble_pairing, "pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED))
    advertising = AsyncMock()
    monkeypatch.setattr(ble_pairing, "wait_until_advertising", advertising)
    cx = ble_cx.BLEConnection(address=ADDR, pin=PIN)
    assert await cx.connect() is None
    factory.assert_called_once()
    advertising.assert_not_awaited()
    assert cx._pending_release[0] is first
    first.disconnect.side_effect = None
    await cx.disconnect()
    assert cx._pending_release is None
    assert first.disconnect.await_count == 2


async def test_first_pairing_connect_returning_without_link_retries_once(monkeypatch):
    first, retry = mock_client(), mock_client()
    first.connect.side_effect = None  # normal return, no link established
    factory = MagicMock(side_effect=[first, retry])
    monkeypatch.setattr(ble_cx, "BleakClient", factory)
    monkeypatch.setattr(ble_pairing, "pair_with_passkey", AsyncMock(return_value=PairingOutcome.PAIRED))
    monkeypatch.setattr(ble_pairing, "wait_until_advertising", AsyncMock())
    cx = ble_cx.BLEConnection(address=ADDR, pin=PIN)
    assert await cx.connect() == ADDR
    assert factory.call_count == 2
    first.disconnect.assert_awaited_once()
    first.start_notify.assert_not_awaited()
    retry.start_notify.assert_awaited_once()
    await cx.disconnect()


async def test_meshcore_preserves_native_pair_error_when_cleanup_fails():
    from meshcore.meshcore import MeshCore

    native = TimeoutError("native pairing timeout")
    mc = MeshCore.__new__(MeshCore)
    mc.dispatcher = MagicMock(start=AsyncMock())
    mc.connection_manager = MagicMock(connect=AsyncMock(side_effect=native))
    mc.disconnect = AsyncMock(side_effect=OSError("cleanup failed"))
    with pytest.raises(TimeoutError) as error:
        await mc.connect()
    assert error.value is native
    mc.disconnect.assert_awaited_once()
