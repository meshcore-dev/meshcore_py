import logging
import struct
import time
import io
import traceback
from typing import Any, Dict
from .events import Event, EventType, EventDispatcher, ErrorMessages
from .meshcore_parser import MeshcorePacketParser
from .packets import BinaryReqType, PacketType, ControlType
from .parsing import lpp_parse_mma, lpp_parse_readings, parse_acl, parse_status
from Crypto.Hash import SHA256

logger = logging.getLogger("meshcore")


def _read_path(dbuf):
    """Read a path-length byte and the path after it.

    Returns (hop count, bytes per hop, path as hex). 0xFF means no path
    known (flood), returned as -1 hops and -1 bytes per hop, as a CONTACT's
    out_path_len is. Raises ValueError if the frame ends first.
    """
    plen = dbuf.read(1)
    if len(plen) < 1:
        raise ValueError("frame ends before its path length")
    if plen[0] == 0xFF:
        return -1, -1, ""
    hash_len = ((plen[0] & 0xC0) >> 6) + 1
    hops = plen[0] & 0x3F
    path = dbuf.read(hops * hash_len)
    if len(path) < hops * hash_len:
        raise ValueError(f"frame ends inside a path of {hops} hops of {hash_len} bytes")
    return hops, hash_len, path.hex()


class MessageReader:
    def __init__(self, dispatcher: EventDispatcher):
        self.dispatcher = dispatcher
        # We're only keeping state here that's needed for processing
        # before events are dispatched
        self.contacts = {}  # Temporary storage during contact list building
        self.contact_nb = 0  # Used for contact processing

        # Track pending binary requests by tag for proper response parsing
        self.pending_binary_requests: Dict[str, Dict[str, Any]] = {}  # tag -> {request_type, expires_at}

        self.packet_parser = MeshcorePacketParser()

    @property
    def decrypt_channels(self):
        return self.packet_parser.decrypt_channels

    @decrypt_channels.setter
    def decrypt_channels(self, value):
        self.packet_parser.decrypt_channels = value

    @property
    def keep_channel_secrets(self):
        return self.packet_parser.keep_channel_secrets

    @keep_channel_secrets.setter
    def keep_channel_secrets(self, value):
        self.packet_parser.keep_channel_secrets = value
        if not value:
            self.packet_parser.forget_channels()

    def register_binary_request(self, prefix: str, tag: str, request_type: BinaryReqType, timeout_seconds: float, context={}, is_anon=False, is_persistent=False):
        """Register a pending binary request for proper response parsing"""
        # Clean up expired requests before adding new one
        self.cleanup_expired_requests()

        expires_at = time.time() + timeout_seconds
        self.pending_binary_requests[tag] = {
            "request_type": request_type,
            "pubkey_prefix": prefix,
            "expires_at": expires_at,
            "is_anon": is_anon,
            "is_persistent": is_persistent,
            "context": context # optional info we want to keep from req to resp
        }
        logger.debug(f"Registered binary request: tag={tag}, type={request_type}, expires in {timeout_seconds}s")

    def cleanup_expired_requests(self):
        """Remove expired binary requests"""
        current_time = time.time()
        expired_tags = [
            tag for tag, info in self.pending_binary_requests.items()
            if current_time > info["expires_at"]
        ]

        for tag in expired_tags:
            logger.debug(f"Cleaning up expired binary request: tag={tag}")
            del self.pending_binary_requests[tag]

    async def _report_unreadable(self, packet_type: int, reason: str):
        """Dispatch an ERROR for a reply that couldn't be read.

        A reply code (below 0x80) answers the command in flight, so its
        caller is told the reply couldn't be read instead of waiting out its
        timeout. A push (0x80 and up) comes unasked: an ERROR for it would end
        whatever unrelated command is waiting, so it is only logged.
        """
        if packet_type < 0x80:
            await self.dispatcher.dispatch(
                Event(EventType.ERROR, {"reason": reason, "packet_type": packet_type})
            )

    async def handle_rx(self, data: bytearray):
        dbuf = io.BytesIO(data)
        try:
            packet_type_value = dbuf.read(1)[0]
        except IndexError as e:
            logger.warning(f"Received empty packet: {e}")
            return
        try:
            logger.debug(f"Received data: {data.hex()}")

            # Handle command responses
            if packet_type_value == PacketType.OK.value:
                result: Dict[str, Any] = {}
                if len(data) == 5:
                    result["value"] = int.from_bytes(data[1:5], byteorder="little")

                # Dispatch event for the OK response
                await self.dispatcher.dispatch(Event(EventType.OK, result))

            elif packet_type_value == PacketType.ERROR.value:
                if len(data) > 1:
                    result = { "error_code": data[1], }
                    if data[1] in ErrorMessages:
                        result["code_string"] = ErrorMessages[data[1]]
                else:
                    result = {}

                # Dispatch event for the ERROR response
                await self.dispatcher.dispatch(Event(EventType.ERROR, result))

            elif packet_type_value == PacketType.CONTACT_START.value:
                self.contact_nb = int.from_bytes(data[1:5], byteorder="little")
                self.contacts = {}

            elif (
                packet_type_value == PacketType.CONTACT.value
                or packet_type_value == PacketType.PUSH_CODE_NEW_ADVERT.value
            ):
                c = {}
                c["public_key"] = dbuf.read(32).hex()
                c["type"] = dbuf.read(1)[0]
                c["flags"] = dbuf.read(1)[0]
                plen = int.from_bytes(dbuf.read(1), signed=False, byteorder="little")
                if plen == 255: # flood
                    c["out_path_hash_mode"] = -1
                    c["out_path_len"] = -1 # 6 LSB
                else:
                    c["out_path_hash_mode"] = plen >> 6 
                    c["out_path_len"] = plen & 0x3F # 6 LSB
                # The field is a fixed 64 bytes, NUL-padded past the real path.
                # Take exactly the bytes the path occupies rather than stripping
                # NULs: a hop hash may legitimately contain 0x00, and dropping
                # those shortens the path and shifts every hop after it.
                # (PATH_DISCOVERY_RESPONSE below already reads opl*opl_hlen.)
                path_bytes = dbuf.read(64)
                if c["out_path_len"] > 0:
                    used = c["out_path_len"] * (c["out_path_hash_mode"] + 1)
                    c["out_path"] = path_bytes[:used].hex()
                else:
                    c["out_path"] = ""
                name_bytes = dbuf.read(32)
                c["adv_name"] = name_bytes.decode("utf-8", "ignore").replace("\0", "")
                # The field as read, for update_contact to write back: the
                # decode above drops bytes of a name cut mid-character.
                c["adv_name_raw"] = name_bytes.hex()
                c["last_advert"] = int.from_bytes(dbuf.read(4), byteorder="little")
                c["adv_lat"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little", signed=True) / 1e6
                )
                c["adv_lon"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little", signed=True) / 1e6
                )
                c["lastmod"] = int.from_bytes(dbuf.read(4), byteorder="little")

                if packet_type_value == PacketType.PUSH_CODE_NEW_ADVERT.value:
                    await self.dispatcher.dispatch(Event(EventType.NEW_CONTACT, c))
                else:
                    await self.dispatcher.dispatch(Event(EventType.NEXT_CONTACT, c))
                    self.contacts[c["public_key"]] = c

            elif packet_type_value == PacketType.ADVERT_PATH.value :
                r = {}
                r["timestamp"] = int.from_bytes(dbuf.read(4), "little", signed=False)
                plen = int.from_bytes(dbuf.read(1), "little", signed=False)
                if plen == 255: # flood, should not happen
                    r["path_hash_mode"] = -1
                    r["path_len"] = -1
                else:
                    r["path_hash_mode"] = plen >> 6 # 2 upper bytes
                    r["path_len"] = plen & 0x3F
                path_byte_count = r["path_len"] * (r["path_hash_mode"] + 1)
                r["path"] = dbuf.read(path_byte_count).hex()

                await self.dispatcher.dispatch(Event(EventType.ADVERT_PATH, r))

            elif packet_type_value == PacketType.CONTACT_END.value:
                lastmod = int.from_bytes(dbuf.read(4), byteorder="little")
                attributes = {
                    "lastmod": lastmod,
                }
                await self.dispatcher.dispatch(
                    Event(EventType.CONTACTS, self.contacts, attributes)
                )

            elif packet_type_value == PacketType.SELF_INFO.value:
                self_info = {}
                self_info["adv_type"] = dbuf.read(1)[0]
                self_info["tx_power"] = dbuf.read(1)[0]
                self_info["max_tx_power"] = dbuf.read(1)[0]
                self_info["public_key"] = dbuf.read(32).hex()
                self_info["adv_lat"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little", signed=True) / 1e6
                )
                self_info["adv_lon"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little", signed=True) / 1e6
                )
                self_info["multi_acks"] = dbuf.read(1)[0]
                self_info["adv_loc_policy"] = dbuf.read(1)[0]
                telemetry_mode = dbuf.read(1)[0]
                self_info["telemetry_mode_env"] = (telemetry_mode >> 4) & 0b11
                self_info["telemetry_mode_loc"] = (telemetry_mode >> 2) & 0b11
                self_info["telemetry_mode_base"] = (telemetry_mode) & 0b11
                self_info["manual_add_contacts"] = dbuf.read(1)[0] > 0
                self_info["radio_freq"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little") / 1000
                )
                self_info["radio_bw"] = (
                    int.from_bytes(dbuf.read(4), byteorder="little") / 1000
                )
                self_info["radio_sf"] = dbuf.read(1)[0]
                self_info["radio_cr"] = dbuf.read(1)[0]
                self_info["name"] = dbuf.read().decode("utf-8", "ignore")
                await self.dispatcher.dispatch(Event(EventType.SELF_INFO, self_info))

            elif packet_type_value == PacketType.DEFAULT_FLOOD_SCOPE.value:
                res = {}
                # Firmware emits a 48-byte frame when a scope is configured,
                # or a 1-byte sentinel frame (just the response code) when no
                # scope is set. Gate the 31+16 byte read so the sentinel
                # dispatches an empty payload instead of empty-string fields.
                if len(data) >= 48:
                    # The name ends at its first NUL. The firmware strcpy's a
                    # new name over the old one, so after a shorter name the
                    # field still holds the old name's tail past the NUL.
                    res["scope_name"] = dbuf.read(31).split(b"\0", 1)[0].decode("utf-8", "ignore")
                    res["scope_key"] = dbuf.read(16).hex()
                await self.dispatcher.dispatch(Event(EventType.DEFAULT_FLOOD_SCOPE, res))

            elif packet_type_value == PacketType.MSG_SENT.value:
                # type(1) + expected_ack(4) + suggested_timeout(4) after the code.
                # A shorter frame would give an ack no ACK can match and a
                # timeout of 0, so report it rather than dispatch MSG_SENT.
                if len(data) < 10:
                    logger.debug(f"MSG_SENT frame too short ({len(data)} bytes < 10), skipping parse")
                    await self.dispatcher.dispatch(
                        Event(EventType.ERROR, {"reason": "invalid_frame_length"})
                    )
                    return
                res = {}
                res["type"] = dbuf.read(1)[0]
                res["expected_ack"] = dbuf.read(4)
                res["suggested_timeout"] = int.from_bytes(dbuf.read(4), byteorder="little")

                attributes = {
                    "type": res["type"],
                    "expected_ack": res["expected_ack"].hex(),
                }

                await self.dispatcher.dispatch(Event(EventType.MSG_SENT, res, attributes))

            elif packet_type_value == PacketType.CONTACT_MSG_RECV.value:
                res = {}
                res["type"] = "PRIV"
                res["pubkey_prefix"] = dbuf.read(6).hex()
                plen = dbuf.read(1)[0]
                if plen == 255 : # direct message
                    res["path_hash_mode"] = -1
                    res["path_len"] = plen
                else:
                    res["path_hash_mode"] = plen >> 6
                    res["path_len"] = plen & 0x3F
                txt_type = dbuf.read(1)[0]
                res["txt_type"] = txt_type
                res["sender_timestamp"] = int.from_bytes(dbuf.read(4), byteorder="little")
                if txt_type == 2:
                    res["signature"] = dbuf.read(4).hex()
                res["text"] = dbuf.read().decode("utf-8", "ignore")

                attributes = {
                    "pubkey_prefix": res["pubkey_prefix"],
                    "txt_type": res["txt_type"],
                }

                evt_type = EventType.CONTACT_MSG_RECV

                await self.dispatcher.dispatch(Event(evt_type, res, attributes))

            elif packet_type_value == PacketType.CONTACT_MSG_RECV_V3.value:  # A reply to CMD_SYNC_NEXT_MESSAGE (ver >= 3)
                res = {}
                res["type"] = "PRIV"
                res["SNR"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4
                dbuf.read(2) # reserved
                res["pubkey_prefix"] = dbuf.read(6).hex()
                plen = dbuf.read(1)[0]
                if plen == 255 : # direct message
                    res["path_hash_mode"] = -1
                    res["path_len"] = plen
                else:
                    res["path_hash_mode"] = plen >> 6
                    res["path_len"] = plen & 0x3F
                txt_type = dbuf.read(1)[0]
                res["txt_type"] = txt_type
                res["sender_timestamp"] = int.from_bytes(dbuf.read(4), byteorder="little")
                if txt_type == 2:
                    res["signature"] = dbuf.read(4).hex()
                res["text"] = dbuf.read().decode("utf-8", "ignore")

                attributes = {
                    "pubkey_prefix": res["pubkey_prefix"],
                    "txt_type": res["txt_type"],
                }

                await self.dispatcher.dispatch(
                    Event(EventType.CONTACT_MSG_RECV, res, attributes)
                )

            elif packet_type_value == PacketType.CHANNEL_MSG_RECV.value:
                res = {}
                res["type"] = "CHAN"
                res["channel_idx"] = dbuf.read(1)[0]
                plen = dbuf.read(1)[0]
                if plen == 255 : # direct message
                    res["path_hash_mode"] = -1
                    res["path_len"] = plen
                else:
                    res["path_hash_mode"] = plen >> 6
                    res["path_len"] = plen & 0x3F
                res["txt_type"] = dbuf.read(1)[0]
                res["sender_timestamp"] = int.from_bytes(dbuf.read(4), byteorder="little", signed=False)
                text = dbuf.read().strip(b"\0")
                res["text"] = text.decode("utf-8", "ignore")

                # search for text in log_channels
                txt_hash = int.from_bytes(SHA256.new(res["sender_timestamp"].to_bytes(4, "little", signed=False)+text).digest()[0:4], "little", signed=False)
                if self.decrypt_channels:
                    logged = await self.packet_parser.findLogChannelMsg(txt_hash)
                    if not logged is None:
                        res["path"] = logged["path"]
                        res["RSSI"] = logged["rssi"]    
                        res["SNR"] = logged["snr"]
                        res["recv_time"] = logged["recv_time"]
                        res["attempt"] = logged["attempt"]
                        # present only when correlated, so absence != unscoped
                        res["transport_code"] = logged.get("transport_code")
                        res["scope"] = logged.get("scope")
                        res["scope_matches"] = logged.get("scope_matches")

                attributes = {
                    "channel_idx": res["channel_idx"],
                    "txt_type": res["txt_type"],
                }
                if res.get("scope") is not None:
                    attributes["scope"] = res["scope"]

                await self.dispatcher.dispatch(
                    Event(EventType.CHANNEL_MSG_RECV, res, attributes)
                )

            elif packet_type_value == PacketType.CHANNEL_MSG_RECV_V3.value:  # A reply to CMD_SYNC_NEXT_MESSAGE (ver >= 3)
                res = {}
                res["type"] = "CHAN"
                res["SNR"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4
                dbuf.read(2) # reserved
                res["channel_idx"] = dbuf.read(1)[0]
                plen = dbuf.read(1)[0]
                if plen == 255 : # direct message
                    res["path_hash_mode"] = -1
                    res["path_len"] = plen
                else:
                    res["path_hash_mode"] = plen >> 6
                    res["path_len"] = plen & 0x3F
                res["txt_type"] = dbuf.read(1)[0]
                res["sender_timestamp"] = int.from_bytes(dbuf.read(4), byteorder="little", signed=False)
                text = dbuf.read()
                res["text"] = text.decode("utf-8", "ignore")

                # search for text in log_channels
                if self.decrypt_channels:
                    txt_hash = int.from_bytes(SHA256.new(res["sender_timestamp"].to_bytes(4, "little", signed=False)+text).digest()[0:4], "little", signed=False)
                    res["txt_hash"] = txt_hash
                    logged = await self.packet_parser.findLogChannelMsg(txt_hash)

                    if not logged is None:
                        res["path"] = logged["path"]
                        res["RSSI"] = logged["rssi"]    
                        res["recv_time"] = logged["recv_time"]
                        res["attempt"] = logged["attempt"]
                        # present only when correlated, so absence != unscoped
                        res["transport_code"] = logged.get("transport_code")
                        res["scope"] = logged.get("scope")
                        res["scope_matches"] = logged.get("scope_matches")

                attributes = {
                    "channel_idx": res["channel_idx"],
                    "txt_type": res["txt_type"],
                }
                if res.get("scope") is not None:
                    attributes["scope"] = res["scope"]

                await self.dispatcher.dispatch(
                    Event(EventType.CHANNEL_MSG_RECV, res, attributes)
                )

            elif packet_type_value == PacketType.CHANNEL_DATA_RECV.value:
                # Group-channel binary data (PAYLOAD_TYPE_GRP_DATA), companion-v1.15.0+.
                # Fixed 9-byte header (including the code byte) + variable payload:
                #   code(1) + snr(1) + reserved(2) + channel_idx(1)
                #   + path_len(1) + data_type(2) + data_len(1) = 9 bytes
                # The first six post-code bytes share CHANNEL_MSG_RECV_V3's framing;
                # data_type is a 16-bit little-endian field (widened from uint8 in
                # firmware, so the high byte may be non-zero).
                if len(data) < 9:
                    logger.debug(f"CHANNEL_DATA_RECV frame too short ({len(data)} bytes < 9), skipping parse")
                    await self._report_unreadable(packet_type_value, "invalid_frame_length")
                    return
                res = {}
                res["type"] = "DATA"
                res["SNR"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4
                dbuf.read(2)  # reserved
                res["channel_idx"] = dbuf.read(1)[0]
                plen = dbuf.read(1)[0]
                if plen == 255:  # direct message
                    res["path_hash_mode"] = -1
                    res["path_len"] = plen
                else:
                    res["path_hash_mode"] = plen >> 6
                    res["path_len"] = plen & 0x3F
                res["data_type"] = int.from_bytes(dbuf.read(2), byteorder="little")
                res["data_len"] = dbuf.read(1)[0]
                res["payload"] = dbuf.read(res["data_len"]).hex()

                attributes = {
                    "channel_idx": res["channel_idx"],
                    "data_type": res["data_type"],
                }

                await self.dispatcher.dispatch(
                    Event(EventType.CHANNEL_DATA_RECV, res, attributes)
                )

            elif packet_type_value == PacketType.CURRENT_TIME.value:
                time_value = int.from_bytes(dbuf.read(4), byteorder="little")
                result = {"time": time_value}
                await self.dispatcher.dispatch(Event(EventType.CURRENT_TIME, result))

            elif packet_type_value == PacketType.NO_MORE_MSGS.value:
                result = {"messages_available": False}
                await self.dispatcher.dispatch(Event(EventType.NO_MORE_MSGS, result))

            elif packet_type_value == PacketType.CONTACT_URI.value:
                contact_uri = "meshcore://" + dbuf.read().hex()
                result = {"uri": contact_uri}
                await self.dispatcher.dispatch(Event(EventType.CONTACT_URI, result))

            elif packet_type_value == PacketType.BATTERY.value:
                # Full RESP_CODE_BATT_AND_STORAGE: 1 type + 2 level + 4 used_kb + 4 total_kb = 11 bytes.
                # Minimum viable frame is 3 bytes (type + level).  Shorter frames are
                # malformed — dbuf.read(2) would return short bytes and
                # int.from_bytes(b"", ...) silently yields 0 (same class as N07).
                if len(data) < 3:
                    logger.debug(
                        "BATTERY frame too short for level field "
                        f"({len(data)} bytes < 3), skipping"
                    )
                    return
                battery_level = int.from_bytes(dbuf.read(2), byteorder="little")
                result = {"level": battery_level}
                # The previous `len(data) > 3` guard let 4-10 byte truncated frames
                # through, producing silent zero values for used_kb/total_kb because
                # io.BytesIO.read() returns short data without raising.
                if len(data) >= 11:  # has storage info as well
                    result["used_kb"] = int.from_bytes(dbuf.read(4), byteorder="little")
                    result["total_kb"] = int.from_bytes(dbuf.read(4), byteorder="little")
                await self.dispatcher.dispatch(Event(EventType.BATTERY, result))

            elif packet_type_value == PacketType.DEVICE_INFO.value:
                res = {}
                fw_ver = dbuf.read(1)[0]
                res["fw ver"] = fw_ver
                if fw_ver >= 3:
                    res["max_contacts"] = dbuf.read(1)[0] * 2
                    res["max_channels"] = dbuf.read(1)[0]
                    res["ble_pin"] = int.from_bytes(dbuf.read(4), byteorder="little")
                    res["fw_build"] = dbuf.read(12).decode("utf-8", "ignore").replace("\0", "")
                    res["model"] = dbuf.read(40).decode("utf-8", "ignore").replace("\0", "")
                    res["ver"] = dbuf.read(20).decode("utf-8", "ignore").replace("\0", "")
                if fw_ver >= 9: # has repeater mode
                    rpt = dbuf.read(1)
                    if len(rpt) > 0:
                        res["repeat"] = (rpt[0] != 0)
                if fw_ver >= 10: # has path_hash_mode
                    path_hash_mode = dbuf.read(1)[0]
                    res["path_hash_mode"] = path_hash_mode
                await self.dispatcher.dispatch(Event(EventType.DEVICE_INFO, res))

            elif packet_type_value == PacketType.CUSTOM_VARS.value:
                logger.debug(f"received custom vars response: {data.hex()}")
                res = {}
                rawdata = dbuf.read().decode("utf-8", "ignore")
                if not rawdata == "":
                    pairs = rawdata.split(",")
                    for p in pairs:
                        # skip a pair with no ':' (or the empty one after a
                        # trailing ','); a value may itself contain ':'
                        key, sep, value = p.partition(":")
                        if sep:
                            res[key] = value
                logger.debug(f"got custom vars : {res}")
                await self.dispatcher.dispatch(Event(EventType.CUSTOM_VARS, res))

            elif packet_type_value == PacketType.STATS.value:  # RESP_CODE_STATS (24)
                logger.debug(f"received stats response: {data.hex()}")
                # RESP_CODE_STATS: All stats responses use code 24 with sub-type byte
                # Byte 0: response_code (24), Byte 1: stats_type (0=core, 1=radio, 2=packets)
                if len(data) < 2:
                    logger.error(f"Stats response too short: {len(data)} bytes, need at least 2 for header")
                    await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": "invalid_frame_length"}))
                    return
                
                stats_type = data[1]
                
                if stats_type == 0:  # STATS_TYPE_CORE
                    # RESP_CODE_STATS + STATS_TYPE_CORE: 11 bytes total
                    # Format: <B B H I H B (response_code, stats_type, battery_mv, uptime_secs, errors, queue_len)
                    if len(data) < 11:
                        logger.error(f"Stats core response too short: {len(data)} bytes, expected 11")
                        await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": "invalid_frame_length"}))
                    else:
                        try:
                            battery_mv, uptime_secs, errors, queue_len = struct.unpack('<H I H B', data[2:11])
                            res = {
                                'battery_mv': battery_mv,
                                'uptime_secs': uptime_secs,
                                'errors': errors,
                                'queue_len': queue_len
                            }
                            logger.debug(f"parsed stats core: {res}")
                            await self.dispatcher.dispatch(Event(EventType.STATS_CORE, res))
                        except struct.error as e:
                            logger.error(f"Error parsing stats core binary frame: {e}, data: {data.hex()}")
                            await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": f"binary_parse_error: {e}"}))
                
                elif stats_type == 1:  # STATS_TYPE_RADIO
                    # RESP_CODE_STATS + STATS_TYPE_RADIO: 14 bytes total
                    # Format: <B B h b b I I (response_code, stats_type, noise_floor, last_rssi, last_snr, tx_air_secs, rx_air_secs)
                    if len(data) < 14:
                        logger.error(f"Stats radio response too short: {len(data)} bytes, expected 14")
                        await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": "invalid_frame_length"}))
                    else:
                        try:
                            noise_floor, last_rssi, last_snr_scaled, tx_air_secs, rx_air_secs = struct.unpack('<h b b I I', data[2:14])
                            res = {
                                'noise_floor': noise_floor,
                                'last_rssi': last_rssi,
                                'last_snr': last_snr_scaled / 4.0,  # Unscale SNR (was multiplied by 4)
                                'tx_air_secs': tx_air_secs,
                                'rx_air_secs': rx_air_secs
                            }
                            logger.debug(f"parsed stats radio: {res}")
                            await self.dispatcher.dispatch(Event(EventType.STATS_RADIO, res))
                        except struct.error as e:
                            logger.error(f"Error parsing stats radio binary frame: {e}, data: {data.hex()}")
                            await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": f"binary_parse_error: {e}"}))
                
                elif stats_type == 2:  # STATS_TYPE_PACKETS
                    # RESP_CODE_STATS + STATS_TYPE_PACKETS: 26 bytes (legacy) or 30 bytes (includes recv_errors)
                    # Format: <B B I I I I I I [I] (response_code, stats_type, recv, sent, flood_tx, direct_tx, flood_rx, direct_rx [, recv_errors])
                    logger.debug(f"stats packets payload len={len(data)} (expected 26 or 30)")
                    if len(data) < 26:
                        logger.error(f"Stats packets response too short: {len(data)} bytes, expected 26 or 30")
                        await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": "invalid_frame_length"}))
                    else:
                        try:
                            recv, sent, flood_tx, direct_tx, flood_rx, direct_rx = struct.unpack('<I I I I I I', data[2:26])
                            res = {
                                'recv': recv,
                                'sent': sent,
                                'flood_tx': flood_tx,
                                'direct_tx': direct_tx,
                                'flood_rx': flood_rx,
                                'direct_rx': direct_rx
                            }
                            if len(data) >= 30:
                                (recv_errors,) = struct.unpack('<I', data[26:30])
                                res['recv_errors'] = recv_errors
                            else:
                                res['recv_errors'] = None  # legacy 26-byte frame
                            logger.debug(f"parsed stats packets: {res}")
                            await self.dispatcher.dispatch(Event(EventType.STATS_PACKETS, res))
                        except struct.error as e:
                            logger.error(f"Error parsing stats packets binary frame: {e}, data: {data.hex()}")
                            await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": f"binary_parse_error: {e}"}))
                
                else:
                    logger.error(f"Unknown stats type: {stats_type}, data: {data.hex()}")
                    await self.dispatcher.dispatch(Event(EventType.ERROR, {"reason": f"unknown_stats_type: {stats_type}"}))

            elif packet_type_value == PacketType.AUTOADD_CONFIG.value:
                logger.debug(f"received autoadd config response: {data.hex()}")

                res = {}
                res["config"] = dbuf.read(1)[0]
                # `max_hops` trailing byte added in companion-v1.14.0
                # (firmware commit 00566741). Pre-v1.14.0 firmware emits a
                # 1-byte response; read defensively to remain compatible.
                if len(data) >= 3:
                    res["max_hops"] = dbuf.read(1)[0]
                await self.dispatcher.dispatch(Event(EventType.AUTOADD_CONFIG, res, res))

            elif packet_type_value == PacketType.CHANNEL_INFO.value:
                logger.debug(f"received channel info response: {data.hex()}")
                res = {}
                idx = dbuf.read(1)[0]
                res["channel_idx"] = idx

                # Channel name is null-terminated, so find the first null byte
                name_bytes = dbuf.read(32)
                null_pos = name_bytes.find(0)
                if null_pos >= 0:
                    res["channel_name"] = name_bytes[:null_pos].decode("utf-8", "ignore")
                else:
                    res["channel_name"] = name_bytes.decode("utf-8", "ignore")

                res["channel_secret"] = dbuf.read(16)
                res["channel_hash"] = SHA256.new(res["channel_secret"]).hexdigest()[0:2]

                await self.packet_parser.newChannel(res)

                await self.dispatcher.dispatch(Event(EventType.CHANNEL_INFO, res, res))

            # Push notifications
            elif packet_type_value == PacketType.ADVERTISEMENT.value:
                logger.debug("Advertisement received")
                res = {}
                res["public_key"] = dbuf.read(32).hex()
                await self.dispatcher.dispatch(Event(EventType.ADVERTISEMENT, res, res))

            elif packet_type_value == PacketType.PATH_UPDATE.value:
                logger.debug("Code path update")
                res = {}
                res["public_key"] = dbuf.read(32).hex()
                await self.dispatcher.dispatch(Event(EventType.PATH_UPDATE, res, res))

            elif packet_type_value == PacketType.ACK.value:
                logger.debug("Received ACK")
                ack_data = {}

                if len(data) >= 5:
                    ack_data["code"] = dbuf.read(4).hex()
                # `trip_time` (round-trip latency in ms) has been on the wire
                # since companion-v1.0.0a (firmware commit d9dc76f1, Jan 2025).
                # Read defensively so legacy frames without this field still
                # dispatch correctly.
                if len(data) >= 9:
                    ack_data["trip_time"] = int.from_bytes(dbuf.read(4), "little")

                attributes = {"code": ack_data.get("code", "")}

                await self.dispatcher.dispatch(Event(EventType.ACK, ack_data, attributes))

            elif packet_type_value == PacketType.MESSAGES_WAITING.value:
                logger.debug("Msgs are waiting")
                await self.dispatcher.dispatch(Event(EventType.MESSAGES_WAITING, {}))

            elif packet_type_value == PacketType.RAW_DATA.value:
                res = {}
                res["SNR"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4
                res["RSSI"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True)
                dbuf.read(1)  # skip reserved byte (0xFF, possibly path_len in future)
                res["payload"] = dbuf.read().hex()  # read all remaining payload bytes
                logger.debug("Received raw data")
                logger.debug(res)
                await self.dispatcher.dispatch(Event(EventType.RAW_DATA, res))

            elif packet_type_value == PacketType.LOGIN_SUCCESS.value:
                res = {}
                attributes = {}
                if len(data) > 1:
                    perms = dbuf.read(1)[0]
                    res["permissions"] = perms
                    res["is_admin"] = (perms & 1) == 1  # Check if admin bit is set
                if len(data) > 7:
                    res["pubkey_prefix"] = dbuf.read(6).hex()

                    attributes = {"pubkey_prefix": res.get("pubkey_prefix")}
                # The following trailing fields are emitted only by the new-
                # style RESP_SERVER_LOGIN_OK path. server_timestamp landed in
                # firmware commit 0e90b731 (companion-v1.10.0); acl_permissions
                # in 7947e8a2; fw_ver_level in 418ae08b (also companion-v1.10.0).
                # Per-field length gates handle every firmware-version tier.
                if len(data) >= 12:
                    res["server_timestamp"] = int.from_bytes(dbuf.read(4), "little")
                if len(data) >= 13:
                    res["acl_permissions"] = dbuf.read(1)[0]
                if len(data) >= 14:
                    res["fw_ver_level"] = dbuf.read(1)[0]

                await self.dispatcher.dispatch(
                    Event(EventType.LOGIN_SUCCESS, res, attributes)
                )

            elif packet_type_value == PacketType.LOGIN_FAILED.value:
                res = {}
                attributes = {}

                dbuf.read(1)

                if len(data) > 7:
                    res["pubkey_prefix"] = dbuf.read(6).hex()

                    attributes = {"pubkey_prefix": res.get("pubkey_prefix")}

                await self.dispatcher.dispatch(
                    Event(EventType.LOGIN_FAILED, res, attributes)
                )

            elif packet_type_value == PacketType.STATUS_RESPONSE.value:
                # parse_status with offset=8 reads up through data[56:60]
                # (rx_airtime field), so the full payload is 60 bytes:
                # 1 type + 1 reserved + 6 pubkey + 52 status fields. The
                # BINARY_RESPONSE STATUS path below gates with `>= 52` on
                # the offset-stripped buffer; this gate is the equivalent
                # for the push path with the 8-byte header included.
                if len(data) < 60:
                    logger.debug(f"STATUS_RESPONSE push frame too short ({len(data)} bytes < 60), skipping parse")
                    return
                res = parse_status(data, offset=8)
                data_hex = data[8:].hex()
                logger.debug(f"Status response: {data_hex}")

                attributes = {
                    "pubkey_prefix": res["pubkey_pre"],
                }

                await self.dispatcher.dispatch(
                    Event(EventType.STATUS_RESPONSE, res, attributes)
                )

            elif packet_type_value == PacketType.LOG_DATA.value:
                logger.debug(f"Received RF log data: {data.hex()}")

                # Parse as raw RX data
                log_data: Dict[str, Any] = {"raw_hex": data[1:].hex()}
                attributes = {}

                recv_time = int(time.time())
                log_data["recv_time"] = recv_time
                attributes["recv_time"] = recv_time

                # First byte is SNR (signed byte, multiplied by 4)
                if len(data) > 1:
                    snr_byte = dbuf.read(1)[0]
                    # Convert to signed value
                    snr = (snr_byte if snr_byte < 128 else snr_byte - 256) / 4.0
                    log_data["snr"] = snr

                # Second byte is RSSI (signed byte)
                if len(data) > 2:
                    rssi_byte = dbuf.read(1)[0]
                    # Convert to signed value
                    rssi = rssi_byte if rssi_byte < 128 else rssi_byte - 256
                    log_data["rssi"] = rssi

                # Remaining bytes are the raw data payload
                payload = None
                if len(data) > 3:
                    payload=dbuf.read()
                    log_data["payload"] = payload.hex()
                    log_data["payload_length"] = len(payload)

                    # Parse payload and get some info from it
                    log_data = await self.packet_parser.parsePacketPayload(payload, log_data)
                    attributes['route_type'] = log_data['route_type']
                    attributes['payload_type'] = log_data['payload_type']
                    attributes['path_len'] = log_data['path_len']
                    attributes['path'] = log_data['path']

                # Dispatch as RF log data
                await self.dispatcher.dispatch(
                    Event(EventType.RX_LOG_DATA, log_data, attributes)
                )

            elif packet_type_value == PacketType.TRACE_DATA.value:
                logger.debug(f"Received trace data: {data.hex()}")
                res = {}

                # According to the source, format is:
                # 0x89, reserved(0), path_len, flags, tag(4), auth(4), path_hashes[], path_snrs[], final_snr

                reserved = dbuf.read(1)[0]
                path_len = dbuf.read(1)[0]
                flags = dbuf.read(1)[0]
                tag = int.from_bytes(dbuf.read(4), byteorder="little")
                auth_code = int.from_bytes(dbuf.read(4), byteorder="little")

                path_hash_len = 1 << (flags&3)
                path_len = int(path_len / path_hash_len)

                # Initialize result
                res["tag"] = tag
                res["auth"] = auth_code
                res["flags"] = flags
                res["path_len"] = path_len

                # Process path as array of objects with hash and SNR
                path_nodes = []

                if path_len > 0 and len(data) >= 12 + path_len + (path_len * path_hash_len) + 1:
                    # Extract path with hash and SNR pairs
                    for i in range(path_len):
                        node = {
                            "hash": dbuf.read(path_hash_len).hex(),
                        }
                        path_nodes.append(node)

                    for n in path_nodes:
                        node_snr = int.from_bytes(dbuf.read(1), byteorder="little", signed=True)
                        n["snr"] = node_snr / 4.0
                        
                    # Add the final node (our device) with its SNR
                    final_snr = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4.0
                    path_nodes.append({"snr": final_snr})

                    res["path"] = path_nodes

                logger.debug(f"Parsed trace data: {res}")

                attributes = {
                    "tag": res["tag"],
                    "auth_code": res["auth"],
                }

                await self.dispatcher.dispatch(Event(EventType.TRACE_DATA, res, attributes))

            elif packet_type_value == PacketType.TELEMETRY_RESPONSE.value:
                logger.debug(f"Received telemetry data: {data.hex()}")
                res = {}

                dbuf.read(1)

                res["pubkey_pre"] = dbuf.read(6).hex()
                buf = dbuf.read()

                res["lpp"], undecoded = lpp_parse_readings(buf)
                if undecoded:
                    logger.debug(f"Telemetry from {res['pubkey_pre']}: {len(undecoded)} bytes not decoded")
                    res["lpp_undecoded"] = undecoded.hex()

                attributes = {
                    "raw": buf.hex(),
                    "pubkey_prefix": res["pubkey_pre"],
                }

                await self.dispatcher.dispatch(
                    Event(EventType.TELEMETRY_RESPONSE, res, attributes)
                )

            elif packet_type_value == PacketType.ALLOWED_REPEAT_FREQ.value:
                res = {}
                freqs = []

                cont = True
                try:
                    while cont:
                        min = int.from_bytes(dbuf.read(4), "little", signed=False)
                        max = int.from_bytes(dbuf.read(4), "little", signed=False)
                        if min == 0 or max == 0:
                            cont = False
                        else:
                            freqs.append({"min" : min, "max": max})
                except Exception as e:
                    logger.warning(f"Error parsing ALLOWED_REPEAT_FREQ payload: {e}")

                res["freqs"] = freqs

                await self.dispatcher.dispatch(
                    Event(EventType.ALLOWED_REPEAT_FREQ, res)
                )

            elif packet_type_value == PacketType.BINARY_RESPONSE.value:
                dbuf.read(1)
                tag = dbuf.read(4).hex()
                response_data = dbuf.read()
                logger.debug(f"Received binary data: {data.hex()}, tag {tag}, data {response_data.hex()}")

                # Always dispatch generic BINARY_RESPONSE
                binary_res = {"tag": tag, "data": response_data.hex()}
                await self.dispatcher.dispatch(
                    Event(EventType.BINARY_RESPONSE, binary_res, {"tag": tag})
                )

                # Check for tracked request type and dispatch specific response
                if tag in self.pending_binary_requests:
                    request_type = self.pending_binary_requests[tag]["request_type"]
                    is_anon = self.pending_binary_requests[tag]["is_anon"]
                    pubkey_prefix = self.pending_binary_requests[tag]["pubkey_prefix"]
                    context = self.pending_binary_requests[tag]["context"]
                    if not self.pending_binary_requests[tag]["is_persistent"]:
                        del self.pending_binary_requests[tag]
                    logger.debug(f"Processing binary response for tag {tag}, type {request_type}, pubkey_prefix {pubkey_prefix}")

                    if not is_anon:

                        if request_type == BinaryReqType.STATUS and len(response_data) >= 52:
                            res = {}
                            res = parse_status(response_data, pubkey_prefix=pubkey_prefix)
                            await self.dispatcher.dispatch(
                                Event(EventType.STATUS_RESPONSE, res, {"pubkey_prefix": res["pubkey_pre"], "tag": tag})
                            )

                        elif request_type == BinaryReqType.TELEMETRY :
                            lpp, undecoded = lpp_parse_readings(response_data)
                            telem_res = {"tag": tag, "lpp": lpp, "pubkey_prefix": pubkey_prefix}
                            if undecoded:
                                logger.debug(f"Binary telemetry response {tag}: {len(undecoded)} bytes not decoded")
                                telem_res["lpp_undecoded"] = undecoded.hex()
                            await self.dispatcher.dispatch(
                                Event(EventType.TELEMETRY_RESPONSE, telem_res, telem_res)
                            )

                        elif request_type == BinaryReqType.PUSHED_TELEMETRY :
                            bbuf = io.BytesIO(response_data)
                            timestamp = int.from_bytes(bbuf.read(4), "little", signed=False)
                            lpp, undecoded = lpp_parse_readings(bbuf.read())
                            telem_res = {"tag": tag, "timestamp": timestamp, "lpp": lpp, "pubkey_prefix": pubkey_prefix}
                            telem_att = {"tag": tag, "pubkey_prefix": pubkey_prefix,}
                            logger.debug(f"Binary pushed telemetry {tag} {lpp} {f' {len(undecoded)} bytes not decoded' if undecoded else ''}")
                            if undecoded:
                                telem_res["lpp_undecoded"] = undecoded.hex()
                            await self.dispatcher.dispatch(
                                Event(EventType.PUSHED_TELEMETRY, telem_res, telem_att)
                            )
        
                        elif request_type == BinaryReqType.MMA:
                            try:
                                mma_result = lpp_parse_mma(response_data[4:])  # Skip 4-byte header
                                mma_res = {"tag": tag, "mma_data": mma_result, "pubkey_prefix": pubkey_prefix}
                                await self.dispatcher.dispatch(
                                    Event(EventType.MMA_RESPONSE, mma_res, mma_res)
                                )
                            except Exception as e:
                                logger.error(f"Error parsing binary MMA response: {e}")

                        elif request_type == BinaryReqType.ACL:
                            try:
                                acl_result = parse_acl(response_data)
                                acl_res = {"tag": tag, "acl_data": acl_result, "pubkey_prefix": pubkey_prefix}
                                await self.dispatcher.dispatch(
                                    Event(EventType.ACL_RESPONSE, acl_res, {"tag": tag, "pubkey_prefix": pubkey_prefix})
                                )
                            except Exception as e:
                                logger.error(f"Error parsing binary ACL response: {e}")

                        elif request_type == BinaryReqType.NEIGHBOURS:
                            try:
                                pk_plen = context["pubkey_prefix_length"]
                                bbuf = io.BytesIO(response_data)

                                res = {
                                    "pubkey_prefix": pubkey_prefix,
                                    "tag": tag
                                }
                                res.update(context) # add context in result

                                res["neighbours_count"] = int.from_bytes(bbuf.read(2), "little", signed=True)
                                results_count = int.from_bytes(bbuf.read(2), "little", signed=True)
                                res["results_count"] = results_count

                                neighbours_list = []

                                for _ in range (results_count):
                                    neighb = {}
                                    neighb["pubkey"] = bbuf.read(pk_plen).hex()
                                    neighb["secs_ago"] = int.from_bytes(bbuf.read(4), "little", signed=True)
                                    neighb["snr"] = int.from_bytes(bbuf.read(1), "little", signed=True) / 4
                                    neighbours_list.append(neighb)

                                res["neighbours"] = neighbours_list

                                await self.dispatcher.dispatch(
                                    Event(EventType.NEIGHBOURS_RESPONSE, res, {"tag": tag, "pubkey_prefix": pubkey_prefix})
                                )

                            except Exception as e:
                                logger.error(f"Error parsing binary NEIGHBOURS response: {e}")

                else:
                    logger.debug(f"No tracked request found for binary response tag {tag}")

            elif packet_type_value == PacketType.PATH_DISCOVERY_RESPONSE.value:
                logger.debug(f"Received path discovery response: {data.hex()}")
                res = {}
                dbuf.read(1)
                res["pubkey_pre"] = dbuf.read(6).hex()
                (res["out_path_len"], res["out_path_hash_len"],
                    res["out_path"]) = _read_path(dbuf)
                (res["in_path_len"], res["in_path_hash_len"],
                    res["in_path"]) = _read_path(dbuf)

                attributes = {"pubkey_pre": res["pubkey_pre"]}

                await self.dispatcher.dispatch(
                    Event(EventType.PATH_RESPONSE, res, attributes)
                )

            elif packet_type_value == PacketType.PRIVATE_KEY.value:
                logger.debug(f"Received private key response: {data.hex()}")
                if len(data) >= 65:  # 1 byte response code + 64 bytes private key
                    private_key = dbuf.read(64)  # Extract 64-byte private key
                    res = {"private_key": private_key}
                    await self.dispatcher.dispatch(Event(EventType.PRIVATE_KEY, res))
                else:
                    logger.error(f"Invalid private key response length: {len(data)}")

            elif packet_type_value == PacketType.SIGN_START.value:
                logger.debug(f"Received sign start response: {data.hex()}")
                # Payload: 1 reserved byte, 4-byte max length
                dbuf.read(1)
                max_len = int.from_bytes(dbuf.read(4), "little")
                res = {"max_length": max_len}
                await self.dispatcher.dispatch(Event(EventType.SIGN_START, res))

            elif packet_type_value == PacketType.SIGNATURE.value:
                logger.debug(f"Received signature: {data.hex()}")
                signature = dbuf.read()
                res = {"signature": signature}
                await self.dispatcher.dispatch(Event(EventType.SIGNATURE, res))

            elif packet_type_value == PacketType.DISABLED.value:
                logger.debug("Received disabled response")
                res = {"reason": "private_key_export_disabled"}
                await self.dispatcher.dispatch(Event(EventType.DISABLED, res))

            elif packet_type_value == PacketType.CONTROL_DATA.value:
                logger.debug("Received control data packet")
                res={}
                res["SNR"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True) / 4
                res["RSSI"] = int.from_bytes(dbuf.read(1), byteorder="little", signed=True)
                res["path_len"] = dbuf.read(1)[0]
                payload = dbuf.read()
                if len(payload) == 0:
                    logger.debug("CONTROL_DATA frame has empty payload, skipping")
                    return
                payload_type = payload[0]
                res["payload_type"] = payload_type
                res["payload"] = payload

                attributes = {"payload_type": payload_type}
                await self.dispatcher.dispatch(
                    Event(EventType.CONTROL_DATA, res, attributes)
                )

                # decode NODE_DISCOVER_RESP
                if payload_type & 0xF0 == ControlType.NODE_DISCOVER_RESP.value:
                    pbuf = io.BytesIO(payload[1:])
                    ndr = dict(res)
                    del ndr["payload_type"]
                    del ndr["payload"]
                    ndr["node_type"] = payload_type & 0x0F
                    ndr["SNR_in"] = int.from_bytes(pbuf.read(1), byteorder="little", signed=True)/4
                    ndr["tag"] = pbuf.read(4).hex()

                    pubkey = pbuf.read()
                    if len(pubkey) < 32:
                        pubkey = pubkey[0:8]
                    else:
                        pubkey = pubkey[0:32]

                    ndr["pubkey"] = pubkey.hex()

                    attributes = {
                        "node_type" : ndr["node_type"],
                        "tag" : ndr["tag"],
                        "pubkey" : ndr["pubkey"],
                    }

                    await self.dispatcher.dispatch(
                        Event(EventType.DISCOVER_RESPONSE, ndr, attributes)
                    )
            elif packet_type_value == PacketType.CONTACT_DELETED.value:
                # N01: PUSH_CODE_CONTACT_DELETED (0x8F) — 1-byte code + 32-byte pubkey
                # Emitted by MyMesh::onContactOverwrite() (MyMesh.cpp:325-334)
                if len(data) < 33:
                    logger.debug("CONTACT_DELETED frame too short (%d bytes, need 33)", len(data))
                    return
                pubkey = data[1:33].hex()
                await self.dispatcher.dispatch(
                    Event(EventType.CONTACT_DELETED, {"pubkey": pubkey}, {"pubkey": pubkey})
                )

            elif packet_type_value == PacketType.CONTACTS_FULL.value:
                # N02: PUSH_CODE_CONTACTS_FULL (0x90) — 1-byte push, no payload
                # Emitted by MyMesh::onContactsFull() (MyMesh.cpp:336)
                await self.dispatcher.dispatch(Event(EventType.CONTACTS_FULL, {}))

            elif packet_type_value == PacketType.TUNING_PARAMS.value:
                # N03: RESP_CODE_TUNING_PARAMS (23) — response to CMD_GET_TUNING_PARAMS (43)
                # Format: 1-byte code + 4-byte rx_delay (LE) + 4-byte airtime_factor (LE) = 9 bytes
                # Emitted by MyMesh.cpp:1307-1313
                if len(data) < 9:
                    logger.debug("TUNING_PARAMS frame too short (%d bytes, need 9)", len(data))
                    await self.dispatcher.dispatch(
                        Event(EventType.ERROR, {"reason": "invalid_frame_length"})
                    )
                    return
                rx_delay = int.from_bytes(data[1:5], byteorder="little")
                airtime_factor = int.from_bytes(data[5:9], byteorder="little")
                res = {"rx_delay": rx_delay, "airtime_factor": airtime_factor}
                await self.dispatcher.dispatch(Event(EventType.TUNING_PARAMS, res))

            elif packet_type_value == PacketType.CLI_REPLY.value:
                res = {}
                res["text"] = data[1:].decode("utf-8", "ignore")
                await self.dispatcher.dispatch(Event(EventType.CLI_REPLY, res))

            else:
                logger.debug(f"Unhandled data received {data}")
                logger.debug(f"Unhandled packet type: {packet_type_value}")
        except Exception as e:
            # Not the frame itself: a message frame carries the decrypted
            # text, and this is logged at the default level.
            logger.error(
                "handle_rx parse error: packet type 0x%02x, %d bytes: %s: %s\n%s",
                packet_type_value,
                len(data),
                type(e).__name__,
                e,
                traceback.format_exc(),
            )
            await self._report_unreadable(packet_type_value, "parse_error")
