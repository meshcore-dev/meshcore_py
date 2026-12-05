import logging
import json
import time
import io
from hashlib import sha256
from typing import Any, Dict, Optional
from Crypto.Cipher import AES
from Crypto.Hash import HMAC, SHA256
import hmac as _hmac

logger = logging.getLogger("meshcore")

PAYLOAD_TYPENAMES = ["REQ", "RESPONSE", "TEXT_MSG", "ACK", "ADVERT", "GRP_TXT", "GRP_DATA", "ANON_REQ", "PATH", "TRACE", "MULTIPART", "CONTROL"]
ROUTE_TYPENAMES = ["TC_FLOOD", "FLOOD", "DIRECT", "TC_DIRECT"]
CONTACT_TYPENAMES = ["NONE","CLI","REP","ROOM","SENS"]

def scope_name(scope: str) -> str:
    """Canonical "#name" form of a scope (region) name."""
    return scope if scope.startswith("#") else "#" + scope


def scope_key(scope: str) -> bytes:
    """Firmware's auto key for a scope name: SHA256("#name")[:16].

    Shared by set_flood_scope (sending) and the known-scope registry
    (matching what was received).
    """
    return sha256(scope_name(scope).encode("utf-8")).digest()[0:16]


def calc_transport_code(key: bytes, payload_type: int, pkt_payload: bytes) -> bytes:
    """Transport code (2 bytes, as they appear on the wire) the firmware
    computes for a packet sent in the scope with this key.

    HMAC-SHA256(key, payload_type || payload)[:2], then 0000 -> 0001 and
    FFFF -> FFFE as uint16 (TransportKey::calcTransportCode). The code is
    written to the wire by memcpy of the uint16, so for the clamped values the
    wire bytes are 01 00 and fe ff.
    """
    code = _hmac.new(key, bytes([payload_type]) + pkt_payload, "sha256").digest()[0:2]
    if code == b"\x00\x00":
        return b"\x01\x00"
    if code == b"\xff\xff":
        return b"\xfe\xff"
    return code


class MeshcorePacketParser:
    def __init__(self):
        self.known_scopes: Dict[str, bytes] = {}  # "#name" -> 16-byte key
        self.channels = [{} for _ in range(40)] # keep our own copy of channels, 40 elements by default
        self.channels_log = [] # stores the channel msg events
        self.decrypt_channels = False
        # When False, channel secrets are not kept (newChannel does nothing),
        # so group posts in the RX log are neither named nor decrypted.
        self.keep_channel_secrets = True

    def forget_channels(self):
        """Drop every channel (and its secret) held, and the channel log."""
        self.channels = [{} for _ in range(40)]
        self.channels_log = []

    async def newChannel(self, chan):
        if not self.keep_channel_secrets:
            return
        idx = chan['channel_idx']
        if len(self.channels) <= idx:
            self.channels.extend([{} for _ in range(1 + idx - len(self.channels))])
        self.channels[idx] = chan 

    def add_known_scope(self, scope: str, key: Optional[bytes] = None):
        """Register a scope to recognise in received packets. The key is
        derived from the name unless one is given."""
        if not isinstance(scope, str) or scope in ("", "0", "None", "*"):
            raise ValueError(f"not a usable scope name: {scope!r}")
        if key is None:
            key = scope_key(scope)
        elif not isinstance(key, (bytes, bytearray)) or len(key) != 16:
            raise ValueError("a scope key must be 16 bytes")
        self.known_scopes[scope_name(scope)] = bytes(key)

    def clear_known_scopes(self):
        self.known_scopes = {}

    def _match_scopes(self, transport_code: bytes, payload_type: int, pkt_payload: bytes):
        """Names of the known scopes whose code for this packet equals
        transport_codes[0] (the first two bytes of the transport code)."""
        return [name for name, key in self.known_scopes.items()
                if calc_transport_code(key, payload_type, pkt_payload) == transport_code[0:2]]

    async def findLogChannelMsg(self, msg_hash):
        # search for the same packet
        return next((l for l in reversed(self.channels_log) if 'msg_hash' in l and l['msg_hash'] == msg_hash), None)

    async def findLogChannelPkt(self, pkt_hash):
        # search for the same packet
        return next((l for l in reversed(self.channels_log) if 'pkt_hash' in l and l['pkt_hash'] == pkt_hash), None)

    @staticmethod
    def _unknown_packet(log_data):
        """Fill in sentinel packet fields for a packet too short to read, so
        the caller's log_data['route_type'] etc. lookups don't KeyError."""
        log_data["route_type"] = -1
        log_data["route_typename"] = "UNK"
        log_data["payload_type"] = -1
        log_data["payload_typename"] = "UNK"
        log_data["payload_ver"] = 0
        log_data["path_len"] = 0
        log_data["path_hash_size"] = 1
        log_data["path"] = ""
        log_data["pkt_payload"] = b""
        log_data["pkt_hash"] = 0
        return log_data

    async def parsePacketPayload(self, payload, log_data={}):
        """ Parses the payload of a log_rx packet

            Parameters :
            log_data: already gathered log_data we'll expand
            payload: payload of the packet to analyze

            Returns :
            completed log_data
        """
        # Minimum viable payload is 2 bytes (1 header + 1 path_byte) for a
        # direct route. Anything shorter is provably broken — for example,
        # the LOG_DATA branch in reader.py only requires `len(data) > 3`,
        # which means a 4-byte LOG_DATA frame produces a 1-byte payload
        # here, and `path_byte = pbuf.read(1)[0]` further down would raise
        # IndexError on the empty buffer. Populate sentinel values so the
        # caller's downstream `log_data['route_type']` etc. lookups don't
        # KeyError, then return early.
        if len(payload) < 2:
            logger.debug(f"parsePacketPayload: payload too short ({len(payload)} bytes < 2), returning sentinel log_data")
            return self._unknown_packet(log_data)

        pbuf = io.BytesIO(payload)

        header = pbuf.read(1)[0]
        route_type = header & 0x03
        payload_type = (header & 0x3c) >> 2
        payload_ver = (header & 0xc0) >> 6

        transport_code = None
        if route_type == 0x00 or route_type == 0x03: # has transport code
            transport_code = pbuf.read(4)    # [0:2] carries the scope, [2:4] is reserved

        # A transport-route packet of 5 bytes or fewer ends before its path
        # byte, and any packet can end inside its path: treat both like the
        # too-short payload above rather than raising or reading a short path.
        path_byte = pbuf.read(1)
        if len(path_byte) < 1:
            logger.debug(f"parsePacketPayload: packet cut before its path byte ({len(payload)} bytes), returning sentinel log_data")
            return self._unknown_packet(log_data)
        path_byte = path_byte[0]
        path_hash_size = ((path_byte & 0xC0) >> 6) + 1
        path_len = (path_byte & 0x3F)
        # here path_len is number of hops, not number of bytes

        path_bytes = pbuf.read(path_len*path_hash_size) # Beware of traces where pathes are mixed
        if len(path_bytes) < path_len*path_hash_size:
            logger.debug(f"parsePacketPayload: packet cut inside its path ({len(payload)} bytes), returning sentinel log_data")
            return self._unknown_packet(log_data)
        path = path_bytes.hex()

        try :
            route_typename = ROUTE_TYPENAMES[route_type]
        except IndexError:
            logger.debug(f"Unknown route type {route_type}") 
            route_typename = "UNK"

        try :
            payload_typename = PAYLOAD_TYPENAMES[payload_type]
        except IndexError:
            logger.debug(f"Unknown payload type {payload_type}")
            payload_typename = "UNK"

        pkt_payload = pbuf.read()
        pkt_hash = int.from_bytes(SHA256.new(pkt_payload).digest()[0:4], "little", signed=False)

        log_data["header"] = header
        log_data["route_type"] = route_type
        log_data["route_typename"] = route_typename
        log_data["payload_type"] = payload_type
        log_data["payload_typename"]= payload_typename

        log_data["payload_ver"] = payload_ver

        if not transport_code is None:
            log_data["transport_code"] = transport_code.hex()
            # Only meaningful with a transport code; an unscoped packet has
            # neither field. scope is None when no known scope matches, or
            # when several do (a 16-bit code can collide).
            matches = self._match_scopes(transport_code, payload_type, pkt_payload)
            log_data["scope_matches"] = matches
            log_data["scope"] = matches[0] if len(matches) == 1 else None

        log_data["path_len"] = path_len 
        log_data["path_hash_size"] = path_hash_size
        log_data["path"] = path

        log_data["pkt_payload"] = pkt_payload
        log_data["pkt_hash"] = pkt_hash

        if not payload is None and payload_type == 0x05: # flood msg / channel
            pk_buf = io.BytesIO(pkt_payload)
            chan_hash = pk_buf.read(1).hex()
            cipher_mac = pk_buf.read(2)
            msg = pk_buf.read() # until the end of buffer

            channel = None
            for c in self.channels:
                if "channel_hash" in c and c["channel_hash"] == chan_hash : # validate against MAC
                    h = HMAC.new(c["channel_secret"], digestmod=SHA256)
                    h.update(msg)
                    if h.digest()[0:2] == cipher_mac:
                        channel = c
                        break

            log_data["chan_hash"] = chan_hash
            log_data["cipher_mac"] = cipher_mac.hex()
            log_data["crypted"] = msg.hex()

            chan_name = ""
            if not channel is None :
                chan_name = channel["channel_name"]
                log_data["chan_name"] = chan_name

            if not channel is None and self.decrypt_channels:

                logged = await self.findLogChannelPkt(pkt_hash)

                if logged is None:
                    # not found: decrypt the text and hash it
                    aes_key = channel["channel_secret"]
                    cipher = AES.new(aes_key, AES.MODE_ECB)
                    uncrypted = cipher.decrypt(msg)
                    timestamp = int.from_bytes(uncrypted[0:4], "little", signed=False)
                    attempt = uncrypted[4] & 3
                    txt_type = int.from_bytes(uncrypted[4:5], "little", signed=False) >> 2
                    message = uncrypted[5:].strip(b"\0")
                    msg_hash = int.from_bytes(SHA256.new(timestamp.to_bytes(4, "little", signed=False) + message).digest()[0:4], "little", signed=False)
                    log_data["message"] = message.decode("utf-8", "ignore")
                    log_data["msg_hash"] = msg_hash
                    log_data["sender_timestamp"] = timestamp
                    log_data["attempt"] = attempt
                    log_data["txt_type"] = txt_type
                else:
                    # found: copy
                    # A prior channels_log entry matched by pkt_hash may have been logged while the
                    # channel could not be decrypted, so it has no "message"/"msg_hash"/etc. Copy with
                    # .get() so a duplicate of an unreadable frame does not raise KeyError and abort
                    # handle_rx for the whole packet.
                    log_data["message"] = logged.get("message")
                    log_data["msg_hash"] = logged.get("msg_hash")
                    log_data["sender_timestamp"] = logged.get("sender_timestamp")
                    log_data["attempt"] = logged.get("attempt")
                    log_data["txt_type"] = logged.get("txt_type")

            self.channels_log.append(log_data)
            if len(self.channels_log) > 100:
                del self.channels_log[:25]

        elif not payload is None and payload_type == 0x04: # Advert
            try:
                pk_buf = io.BytesIO(pkt_payload)
                adv_key = pk_buf.read(32).hex()
                adv_timestamp = int.from_bytes(pk_buf.read(4), "little", signed=False)
                signature = pk_buf.read(64).hex()
                flags = pk_buf.read(1)[0]
                adv_type = flags & 0x0F
                adv_lat = None
                adv_lon = None
                adv_feat1 = None
                adv_feat2 = None
                if flags & 0x10 > 0: #has location
                    adv_lat = int.from_bytes(pk_buf.read(4), "little", signed=True)/1000000.0
                    adv_lon = int.from_bytes(pk_buf.read(4), "little", signed=True)/1000000.0
                if flags & 0x20 > 0: #has feature1
                    adv_feat1 = pk_buf.read(2).hex()
                if flags & 0x40 > 0: #has feature2
                    adv_feat2 = pk_buf.read(2).hex()
                if flags & 0x80 > 0: #has name
                    adv_name = pk_buf.read().decode("utf-8", "ignore").strip("\x00")
                    log_data["adv_name"] = adv_name

                log_data["adv_key"] = adv_key
                log_data["adv_timestamp"] = adv_timestamp
                log_data["signature"] = signature
                log_data["adv_flags"] = flags
                log_data["adv_type"] = adv_type
                if not adv_lat is None :
                    log_data["adv_lat"] = adv_lat
                if not adv_lon is None :
                    log_data["adv_lon"] = adv_lon
                if not adv_feat1 is None:
                    log_data["adv_feat1"] = adv_feat1
                if not adv_feat2 is None:
                    log_data["adv_feat2"] = adv_feat2
            except (IndexError, ValueError) as e:
                logger.debug(f"parsePacketPayload: malformed ADVERT payload ({type(e).__name__}: {e}), len={len(pkt_payload)}")

        return log_data
