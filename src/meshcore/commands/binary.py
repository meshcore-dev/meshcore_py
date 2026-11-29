import asyncio
import logging
import random
import io

from .base import CommandHandlerBase, _validate_destination
from ..events import EventType
from ..packets import BinaryReqType
from ..packets import AnonReqType

from ..lpp_json_encoder import lpp_type_from_name
from cayennelpp import LppData

logger = logging.getLogger("meshcore")


class BinaryCommandHandler(CommandHandlerBase):
    """Helper functions to handle binary requests through binary commands"""

    async def req_status(self, contact, timeout=0, min_timeout=0):
        logger.error("*** please consider using req_status_sync instead of req_status") 
        return await self.req_status_sync(contact, timeout, min_timeout)

    async def req_status_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            res = await self.send_binary_req(
                contact,
                BinaryReqType.STATUS,
                timeout=timeout,
                min_timeout=min_timeout
            )
            if res.type == EventType.ERROR:
                return None

            exp_tag = res.payload["expected_ack"].hex()
            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if min_timeout < timeout else min_timeout

            if self.dispatcher is None:
                return None

            status_event = await self.dispatcher.wait_for_event(
                EventType.STATUS_RESPONSE,
                attribute_filters={"tag": exp_tag},
                timeout=timeout,
            )

            return status_event.payload if status_event else None

    async def req_telemetry(self, contact, timeout=0, min_timeout=0):
        logger.error("*** please consider using req_telemetry_sync instead of req_telemetry") 
        return await self.req_telemetry_sync(contact, timeout, min_timeout)

    async def req_telemetry_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            res = await self.send_binary_req(
                contact,
                BinaryReqType.TELEMETRY,
                timeout=timeout,
                min_timeout=min_timeout
            )
            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if min_timeout < timeout else min_timeout

            if self.dispatcher is None:
                return None

            telem_event = await self.dispatcher.wait_for_event(
                EventType.TELEMETRY_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            return telem_event.payload["lpp"] if telem_event else None

    async def req_mma_sync(self, contact, start, end, timeout=0,min_timeout=0):
        async with self._mesh_request_lock:
            req = (
                start.to_bytes(4, "little", signed=False)
                + end.to_bytes(4, "little", signed=False)
                + b"\0\0"
            )
            res = await self.send_binary_req(
                contact,
                BinaryReqType.MMA,
                data=req,
                timeout=timeout
            )
            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if min_timeout < timeout else min_timeout

            if self.dispatcher is None:
                return None

            mma_event = await self.dispatcher.wait_for_event(
                EventType.MMA_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            return mma_event.payload["mma_data"] if mma_event else None

    async def req_acl(self, contact, timeout=0, min_timeout=0):
        logger.error("*** please consider using req_acl_sync instead of req_acl") 
        return await self.req_acl_sync(contact, timeout, min_timeout)

    async def req_acl_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            req = b"\0\0"
            res = await self.send_binary_req(
                contact,
                BinaryReqType.ACL,
                data=req,
                timeout=timeout
            )
            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if timeout > min_timeout else min_timeout

            if self.dispatcher is None:
                return None

            acl_event = await self.dispatcher.wait_for_event(
                EventType.ACL_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            return acl_event.payload["acl_data"] if acl_event else None

    async def req_neighbours_async(self,
        contact,
        count=255,
        offset=0,
        order_by=0,
        pubkey_prefix_length=4,
        timeout=0,
        min_timeout=0
    ):
        req = (b"\x00" # version : 0
            + count.to_bytes(1, "little", signed=False)
            + offset.to_bytes(2, "little", signed=False)
            + order_by.to_bytes(1, "little", signed=False)
            + pubkey_prefix_length.to_bytes(1, "little", signed=False)
            + random.randint(1, 0xFFFFFFFF).to_bytes(4, "little", signed=False)
        )

        logger.debug(f"Sending binary neighbours req, count: {count}, offset: {offset} {req.hex()}")

        return await self.send_binary_req (
            contact,
            BinaryReqType.NEIGHBOURS,
            data=req,
            timeout=timeout,
            context={"pubkey_prefix_length": pubkey_prefix_length}
        )

    async def req_neighbours_sync(self,
        contact,
        count=255,
        offset=0,
        order_by=0,
        pubkey_prefix_length=4,
        timeout=0,
        min_timeout=0
    ):
        async with self._mesh_request_lock:
            res = await self.req_neighbours_async(contact,
                    count=count,
                    offset=offset,
                    order_by=order_by,
                    pubkey_prefix_length=pubkey_prefix_length,
                    timeout=timeout,
                    min_timeout=min_timeout)

            if res is None or res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if min_timeout < timeout else min_timeout

            if self.dispatcher is None:
                return None

            neighbours_event = await self.dispatcher.wait_for_event(
                EventType.NEIGHBOURS_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            return neighbours_event.payload if neighbours_event else None

    # do several queries if not all neighbours have been obtained
    async def fetch_all_neighbours(self,
        contact,
        order_by=0,
        pubkey_prefix_length=4,
        timeout=0,
        min_timeout=0
    ):

        # Initial request
        res = await self.req_neighbours_sync(contact,
            count=255,
            offset=0,
            order_by=order_by,
            pubkey_prefix_length=pubkey_prefix_length,
            timeout=timeout,
            min_timeout=min_timeout)

        if res is None:
            return None

        neighbours_count = res["neighbours_count"] # total neighbours 
        results_count = res["results_count"]       # obtained neighbours

        del res["tag"]

        tries = 0
        while results_count < neighbours_count:
            #await asyncio.sleep(2) # wait 2s before next fetch
            next_res = await self.req_neighbours_sync(contact,
                count=255,
                offset=results_count,
                order_by=order_by,
                pubkey_prefix_length=pubkey_prefix_length,
                timeout=timeout,
                min_timeout=min_timeout+25) # requests are close and responses big, 
                                            #so let's have some more timeout for duty cycle
            if next_res is None :
                if tries > 0:
                    return res # caller should check it has everything
                else:
                    tries += 1
            else:
                tries = 0
                results_count += next_res["results_count"]
                res["results_count"] = results_count
                res["neighbours"] += next_res["neighbours"]

        return res

    async def _binary_req_response(self, contact, request_type, data=None, timeout=0, min_timeout=0):
        """Send a binary request and wait for its BINARY_RESPONSE.

        Returns the response's data (after the tag), or None when the request
        couldn't be sent or no answer came in time.
        """
        res = await self.send_binary_req(
            contact,
            request_type,
            data=data,
            timeout=timeout,
            min_timeout=min_timeout,
        )
        if res.type == EventType.ERROR:
            return None

        timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
        timeout = timeout if timeout > min_timeout else min_timeout

        if self.dispatcher is None:
            return None

        event = await self.dispatcher.wait_for_event(
            EventType.BINARY_RESPONSE,
            attribute_filters={"tag": res.payload["expected_ack"].hex()},
            timeout=timeout,
        )
        return bytes.fromhex(event.payload["data"]) if event else None

    async def req_owner_info_sync(self, contact, timeout=0, min_timeout=0):
        """Ask a repeater for its firmware version, name and owner info
        (REQ_TYPE_GET_OWNER_INFO, repeater firmware at FIRMWARE_VER_LEVEL 2
        and later). Needs a login to the repeater.

        Returns a dict with "firmware_version", "name" and "owner", or None
        with no answer.
        """
        async with self._mesh_request_lock:
            data = await self._binary_req_response(
                contact, BinaryReqType.OWNER_INFO, timeout=timeout, min_timeout=min_timeout
            )
        if data is None:
            return None
        # "<version>\n<name>\n<owner info>", the owner info may itself hold
        # newlines; the reply is padded with NULs to the cipher's block size
        fields = data.decode("utf-8", "ignore").rstrip("\x00").split("\n", 2)
        fields += [""] * (3 - len(fields))
        return dict(firmware_version=fields[0], name=fields[1], owner=fields[2])

    async def req_subscribe_sync(self, contact, push_tag: bytes, duration: int, min_deltas: bytes | dict | list[dict], timeout=0, min_timeout=0):
        """Subscribe to a sensor's telemetry pushes (REQ_TYPE_SUBSCRIBE,
        simple_sensor firmware). Needs a login with at least read access.

        Args:
            push_tag: 4 bytes. Each push arrives as a BINARY_RESPONSE event
                whose tag is this tag's hex, its data a 4-byte timestamp then
                LPP readings.
            duration: How long the subscription lasts, in seconds (16 bits).
            min_deltas: The changes that trigger a push, LPP-encoded: for each
                reading its channel, its LPP type and the least change, in that
                type's encoding. 3 to 14 bytes.
                can also be a list of dicts that will be encoded

        Returns a dict with "expiry_secs" (0 when the sensor refused) and
        "scope" (the region the pushes will be scoped to), or None with no
        answer.
        """
        if len(push_tag) != 4:
            raise ValueError("push_tag must be 4 bytes")

        if isinstance (min_deltas, dict):
            if "lpp" in min_deltas:
                min_deltas = min_deltas["lpp"]
            else:
                raise ValueError("min_deltas as a dict should have an lpp key")

        if isinstance (min_deltas, list): # encode the array of dict as min_deltas
            buf = bytearray()
            for d in min_deltas:
                channel = d["channel"]
                datatype = d["type"]
                value = d["value"]
                if isinstance(datatype, str):
                    lpptype = lpp_type_from_name(datatype)
                    if lpptype is None:
                        raise ValueError(f"Unknown lpp type {datatype}")
                    datatype = lpptype
                if datatype == 136: # LPP_GPS: value is the min movement radius (m)
                    buf.extend(bytes([channel, datatype]))
                    buf.extend(int(round(value * 1000)).to_bytes(4, "big")) # metres -> mm
                    buf.extend(bytes(5)) # unused rest of the 9-byte slot
                else:
                    data = LppData(channel, datatype, (value))
                    buf.extend(data.to_bytes())
            min_deltas = bytes(buf)

        if not 3 <= len(min_deltas) <= 14:
            raise ValueError("min_deltas must be 3 to 14 bytes")

        req = (
            bytes(push_tag)
            + duration.to_bytes(2, "little", signed=False)
            + b"\0"  # reserved
            + len(min_deltas).to_bytes(1, "little")
            + bytes(min_deltas)
        )
        async with self._mesh_request_lock:
            data = await self._binary_req_response(
                contact, BinaryReqType.TELEM_SUBSCRIBE, data=req, timeout=timeout, min_timeout=min_timeout
            )
        if data is None:
            return None
        return dict(
            expiry_secs=int.from_bytes(data[0:2], "little"),
            scope=data[4:].decode("utf-8", "ignore").rstrip("\x00"),
        )

    async def telemetry_subscribe(self, contact, duration: int, min_deltas: bytes | dict | list[dict], 
                                  push_tag: bytes | None = None, timeout=0, min_timeout=0):
        """ subscribes to telemetry push and registers the tag for binary responses
        """
        pubkey_prefix = _validate_destination(contact)
        res = await self.req_subscribe_sync(contact, push_tag, duration, min_deltas, timeout, min_timeout)

        if push_tag is None:
            push_tag = random.randbytes(4)
            while reader and push_tag.hex() in reader.pending_binary_requests:
                push_tag = random.randbytes(4)
        elif len(push_tag) != 4:
            raise ValueError("push_tag must be 4 bytes")
        tag = push_tag.hex()

        # register before sending, so a push that overtakes the reply
        # is still attributed to its sender
        if reader:
            reader.register_binary_request(
                pubkey_prefix, tag, BinaryReqType.PUSHED_TELEMETRY,
                duration, is_persistent=True,
            )

        try:
            res = await self.req_subscribe_sync(
                contact, push_tag, duration, min_deltas, timeout, min_timeout
            )
        except BaseException:
            if reader:
                reader.pending_binary_requests.pop(tag, None)
            raise

        if res is None or res["expiry_secs"] == 0:
            if reader:
                reader.pending_binary_requests.pop(tag, None)
            return res

        if reader:  # the sensor may have granted less than asked for
            reader.register_binary_request(
                pubkey_prefix, tag, BinaryReqType.PUSHED_TELEMETRY,
                res["expiry_secs"], is_persistent=True,
            )

        res["push_tag"] = push_tag
        return res

    async def req_unsubscribe_sync(self, contact, timeout=0, min_timeout=0):
        """End a subscription to a sensor's telemetry pushes
        (REQ_TYPE_UNSUBSCRIBE, simple_sensor firmware).

        Returns True when the sensor answered, None with no answer.
        """
        async with self._mesh_request_lock:
            data = await self._binary_req_response(
                contact, BinaryReqType.TELEM_UNSUBSCRIBE, timeout=timeout, min_timeout=min_timeout
            )

        # Unsubscribe any telemetry subscription in the reader
        if self._reader:
            p = _validate_destination(contact).hex()
            for t, i in list(self._reader.pending_binary_requests.items()):
                if i["request_type"] == BinaryReqType.PUSHED_TELEMETRY and i["pubkey_prefix"] == p:
                    del self._reader.pending_binary_requests[t]

        return None if data is None else True

    async def req_regions_async(self, contact, timeout=0, min_timeout=0):
        req = b"\0" # The return path, I currently do nothing with, so direct only
        return await self.send_anon_req(
            contact,
            AnonReqType.REGIONS,
            data=req,
            timeout=timeout
        )
        
    async def req_regions_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            res = await self.req_regions_async(contact, timeout, min_timeout)

            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if timeout > min_timeout else min_timeout

            if self.dispatcher is None:
                return None

            region_event = await self.dispatcher.wait_for_event(
                EventType.BINARY_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            if region_event is None:
                return None

            pkt = bytes().fromhex(region_event.payload["data"])
            pbuf = io.BytesIO(pkt)
            tag_again = pbuf.read(4)
            return pbuf.read().decode("utf-8", "ignore").strip("\x00")

    async def req_owner_async(self, contact, timeout=0, min_timeout=0):
        req = b"\0"
        return await self.send_anon_req(
            contact,
            AnonReqType.OWNER,
            data=req,
            timeout=timeout
        )

    async def req_owner_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            res = await self.req_owner_async(contact, timeout, min_timeout)

            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if timeout > min_timeout else min_timeout

            if self.dispatcher is None:
                return None

            owner_event = await self.dispatcher.wait_for_event(
                EventType.BINARY_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            if owner_event is None:
                return None

            pkt = bytes().fromhex(owner_event.payload["data"])
            pbuf = io.BytesIO(pkt)
            tag_again = pbuf.read(4)
            strings = pbuf.read().decode("utf-8", "ignore").split("\n", 1)

            return dict(name=strings[0], owner=strings[1].strip("\x00"))

    async def req_basic_async(self, contact, timeout=0, min_timeout=0):
        req = b"\0"
        return await self.send_anon_req(
            contact,
            AnonReqType.BASIC,
            data=req,
            timeout=timeout
        )

    async def req_basic_sync(self, contact, timeout=0, min_timeout=0):
        async with self._mesh_request_lock:
            res = await self.req_basic_async(contact, timeout, min_timeout)

            if res.type == EventType.ERROR:
                return None

            timeout = res.payload["suggested_timeout"] / 800 if timeout == 0 else timeout
            timeout = timeout if timeout > min_timeout else min_timeout

            if self.dispatcher is None:
                return None

            basic_event = await self.dispatcher.wait_for_event(
                EventType.BINARY_RESPONSE,
                attribute_filters={"tag": res.payload["expected_ack"].hex()},
                timeout=timeout,
            )

            if basic_event is None:
                return None

            return basic_event.payload
