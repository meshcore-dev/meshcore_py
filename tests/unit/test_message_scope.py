"""Message scope: matching an incoming packet's transport code to known scopes (#110).

The VECTORS were produced by compiling the firmware's own
src/helpers/TransportKeyStore.cpp (getAutoKeyFor + calcTransportCode, with the
rweather Crypto library) and running it on these inputs. They are not computed
by the Python helper under test. `code` is the two bytes the firmware puts on
the wire (memcpy of its uint16), as hex.
"""
import pytest
from Crypto.Cipher import AES
from Crypto.Hash import HMAC, SHA256

from meshcore.events import EventType
from meshcore.meshcore_parser import MeshcorePacketParser, calc_transport_code, scope_key
from meshcore.reader import MessageReader

# (scope name, payload type, payload hex, firmware code on the wire, firmware key)
VECTORS = [
    ("#test", 5, "00112233445566778899aabbccddeeff", "2703", "9cd8fcf22a47333b591d96a2b848b73f"),
    ("#test", 5, "", "0331", "9cd8fcf22a47333b591d96a2b848b73f"),  # empty payload
    ("#test", 2, "00112233445566778899aabbccddeeff", "d5cf", "9cd8fcf22a47333b591d96a2b848b73f"),  # type is in the HMAC
    ("#Test", 5, "00112233445566778899aabbccddeeff", "af05", "a93ffb88d444ada6c8cee147a1310886"),  # case matters
    ("#bot", 5, "a1b2c3d4e5f60718293a4b5c6d7e8f90", "78e7", "eb50a1bcb3e4e5d7bf69a57c9dada211"),
    ("#mesh-xyz", 1, "deadbeef", "b065", "6fccc06529f71753e4174abd4a3a82a0"),
    ("#test", 5, "00008964", "0100", "9cd8fcf22a47333b591d96a2b848b73f"),  # HMAC 0000 -> 0001
    ("#test", 5, "00020bf4", "feff", "9cd8fcf22a47333b591d96a2b848b73f"),  # HMAC ffff -> fffe
]

# GRP_TXT payload (channel hash ab, secret 01*16, text "hello") and the firmware's code for it
CHAN_PAYLOAD = bytes.fromhex("ab6fcd84dd6efa09532b4c786df53773a98510")
CHAN_CODES = {"#test": "36bf", "#bot": "a643", "#other": "f74d"}
# two names whose firmware codes collide on CHAN_PAYLOAD
COLLIDING = ("#c102", "#c293", "fb28")


def packet(route, ptype, payload, code="0000"):
    header = bytes([(ptype << 2) | route])
    tc = bytes.fromhex(code) + b"\x00\x00" if route in (0, 3) else b""
    return header + tc + b"\x00" + payload


@pytest.mark.parametrize("name,ptype,payload,code,key", VECTORS)
def test_helper_matches_firmware_vectors(name, ptype, payload, code, key):
    assert scope_key(name).hex() == key
    assert scope_key(name[1:]).hex() == key  # "#" is optional
    assert calc_transport_code(bytes.fromhex(key), ptype, bytes.fromhex(payload)).hex() == code


@pytest.mark.parametrize("route", [0, 3])  # TC_FLOOD, TC_DIRECT
@pytest.mark.parametrize("name,ptype,payload,code,key", VECTORS)
@pytest.mark.asyncio
async def test_parser_matches_scope_on_both_transport_routes(route, name, ptype, payload, code, key):
    parser = MeshcorePacketParser()
    parser.add_known_scope(name)
    parser.add_known_scope("#unrelated")
    log = await parser.parsePacketPayload(packet(route, ptype, bytes.fromhex(payload), code), {})
    assert log["transport_code"] == code + "0000"
    assert log["scope"] == name
    assert log["scope_matches"] == [name]


@pytest.mark.asyncio
async def test_name_without_hash_is_reported_with_hash():
    parser = MeshcorePacketParser()
    parser.add_known_scope("bot")
    log = await parser.parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#bot"]), {})
    assert log["scope"] == "#bot"


@pytest.mark.asyncio
async def test_unscoped_packet_has_no_transport_code_or_scope():
    parser = MeshcorePacketParser()
    parser.add_known_scope("#test")
    log = await parser.parsePacketPayload(packet(1, 5, CHAN_PAYLOAD), {})  # plain FLOOD
    assert "transport_code" not in log and "scope" not in log and "scope_matches" not in log


@pytest.mark.asyncio
async def test_scoped_but_unknown_scope():
    parser = MeshcorePacketParser()
    parser.add_known_scope("#bot")
    log = await parser.parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#other"]), {})
    assert log["transport_code"] == CHAN_CODES["#other"] + "0000"
    assert log["scope"] is None
    assert log["scope_matches"] == []


@pytest.mark.asyncio
async def test_no_scopes_registered_only_adds_the_new_fields():
    log = await MeshcorePacketParser().parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, "36bf"), {})
    assert log["transport_code"] == "36bf0000"
    assert log["scope"] is None and log["scope_matches"] == []


@pytest.mark.asyncio
async def test_collision_reports_all_matches_and_no_single_scope():
    a, b, code = COLLIDING
    parser = MeshcorePacketParser()
    parser.add_known_scope(a)
    parser.add_known_scope(b)
    log = await parser.parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, code), {})
    assert log["scope"] is None
    assert sorted(log["scope_matches"]) == [a, b]


@pytest.mark.asyncio
async def test_explicit_key_and_clear():
    parser = MeshcorePacketParser()
    parser.add_known_scope("anything", key=scope_key("#test"))  # name -> key
    log = await parser.parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#test"]), {})
    assert log["scope"] == "#anything"
    parser.clear_known_scopes()
    log = await parser.parsePacketPayload(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#test"]), {})
    assert log["scope"] is None


@pytest.mark.parametrize("bad", ["", "*", "0", "None", 5])
def test_unusable_scope_names_rejected(bad):
    with pytest.raises(ValueError):
        MeshcorePacketParser().add_known_scope(bad)


def test_bad_key_length_rejected():
    with pytest.raises(ValueError):
        MeshcorePacketParser().add_known_scope("#a", key=b"short")


@pytest.mark.parametrize("cut", [1, 2, 4, 5])
@pytest.mark.asyncio
async def test_truncated_transport_packet_does_not_raise(cut):
    parser = MeshcorePacketParser()
    parser.add_known_scope("#test")
    raw = packet(0, 5, CHAN_PAYLOAD, "36bf")[:cut]
    log = await parser.parsePacketPayload(raw, {})
    assert "scope" not in log


# --- reader: RX log, channel messages -------------------------------------

class MockDispatcher:
    def __init__(self):
        self.dispatched_events = []

    async def dispatch(self, event):
        self.dispatched_events.append(event)


def make_reader(decrypt=True, scopes=("#test",)):
    d = MockDispatcher()
    r = MessageReader(d)
    r.decrypt_channels = decrypt
    r.packet_parser.channels[0] = {
        "channel_idx": 0, "channel_name": "ch", "channel_hash": "ab", "channel_secret": b"\x01" * 16,
    }
    for s in scopes:
        r.packet_parser.add_known_scope(s)
    return r, d


def log_frame(pkt):
    return bytearray([0x88, 0x10, 0xC4]) + pkt


TS = (0).to_bytes(4, "little")
CHAN_V2 = bytearray([0x08, 0, 0, 0]) + TS + b"hello"            # CHANNEL_MSG_RECV
CHAN_V3 = bytearray([0x11, 0x10, 0, 0, 0, 0, 0]) + TS + b"hello"  # CHANNEL_MSG_RECV_V3


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.parametrize("route", [0, 3])
@pytest.mark.asyncio
async def test_channel_message_carries_scope_from_rx_log(frame, route):
    r, d = make_reader()
    await r.handle_rx(log_frame(packet(route, 5, CHAN_PAYLOAD, CHAN_CODES["#test"])))
    await r.handle_rx(bytearray(frame))
    rx, msg = d.dispatched_events
    assert rx.type == EventType.RX_LOG_DATA and rx.payload["scope"] == "#test"
    assert msg.type == EventType.CHANNEL_MSG_RECV
    assert msg.payload["scope"] == "#test"
    assert msg.payload["scope_matches"] == ["#test"]
    assert msg.payload["transport_code"] == CHAN_CODES["#test"] + "0000"
    assert msg.attributes["scope"] == "#test"


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.asyncio
async def test_correlated_unscoped_message_is_none_but_present(frame):
    r, d = make_reader()
    await r.handle_rx(log_frame(packet(1, 5, CHAN_PAYLOAD)))
    await r.handle_rx(bytearray(frame))
    msg = d.dispatched_events[-1]
    assert msg.payload["transport_code"] is None and msg.payload["scope"] is None
    assert msg.payload["scope_matches"] is None
    assert "scope" not in msg.attributes


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.asyncio
async def test_correlated_unknown_scope_keeps_transport_code(frame):
    r, d = make_reader(scopes=("#bot",))
    await r.handle_rx(log_frame(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#other"])))
    await r.handle_rx(bytearray(frame))
    msg = d.dispatched_events[-1]
    assert msg.payload["transport_code"] == CHAN_CODES["#other"] + "0000"
    assert msg.payload["scope"] is None and msg.payload["scope_matches"] == []


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.asyncio
async def test_uncorrelated_message_has_no_scope_keys(frame):
    r, d = make_reader()  # no RX log entry seen
    await r.handle_rx(bytearray(frame))
    msg = d.dispatched_events[-1]
    for k in ("scope", "scope_matches", "transport_code"):
        assert k not in msg.payload
    assert "scope" not in msg.attributes


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.asyncio
async def test_decrypt_channels_off_has_no_scope_keys(frame):
    r, d = make_reader(decrypt=False)
    await r.handle_rx(log_frame(packet(0, 5, CHAN_PAYLOAD, CHAN_CODES["#test"])))
    await r.handle_rx(bytearray(frame))
    rx, msg = d.dispatched_events
    assert rx.payload["scope"] == "#test"  # the RX log itself still reports it
    for k in ("scope", "scope_matches", "transport_code"):
        assert k not in msg.payload


@pytest.mark.parametrize("frame", [CHAN_V2, CHAN_V3], ids=["v2", "v3"])
@pytest.mark.asyncio
async def test_log_entry_lacking_scope_fields_does_not_raise(frame):
    r, d = make_reader()
    await r.handle_rx(log_frame(packet(1, 5, CHAN_PAYLOAD)))
    for entry in r.packet_parser.channels_log:
        for k in ("transport_code", "scope", "scope_matches"):
            entry.pop(k, None)
    await r.handle_rx(bytearray(frame))
    assert d.dispatched_events[-1].payload["scope"] is None


@pytest.mark.asyncio
async def test_set_flood_scope_wire_bytes_unchanged():
    """The sender and the matcher share one derivation; what is sent must not change."""
    from unittest.mock import AsyncMock
    from meshcore.commands.messaging import MessagingCommands
    h = MessagingCommands()
    h.send = AsyncMock()
    key = bytes.fromhex("9cd8fcf22a47333b591d96a2b848b73f")  # firmware key for "#test"

    async def sent(*a, **kw):
        h.send.reset_mock()
        await h.set_flood_scope(*a, **kw)
        return bytes(h.send.call_args[0][0])[1:]  # drop the command byte

    assert await sent("test") == b"\x00" + key
    assert await sent("#test") == b"\x00" + key
    assert await sent(None) == b"\x00" + b"\0" * 16
    for reset in ("0", "None", ""):
        assert await sent(reset) == b"\x00" + b"\0" * 16
    assert await sent("*") == b"\x01"
    assert await sent(b"\x07" * 16) == b"\x00" + b"\x07" * 16

    h.send.reset_mock()
    await h.set_default_flood_scope("test")
    assert bytes(h.send.call_args[0][0])[-16:] == key


def test_meshcore_scope_api():
    from unittest.mock import MagicMock
    from meshcore import MeshCore
    m = MeshCore(MagicMock())
    known = lambda: m._reader.packet_parser.known_scopes
    m.set_known_scopes(["#north", "south"])
    assert sorted(known()) == ["#north", "#south"]
    m.set_known_scopes({"east": scope_key("x")})  # replaces, name -> key
    assert known() == {"#east": scope_key("x")}
    m.add_known_scope("west")
    assert sorted(known()) == ["#east", "#west"]
    m.clear_known_scopes()
    assert known() == {}
