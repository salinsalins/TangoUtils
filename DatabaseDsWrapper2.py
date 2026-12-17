import asyncio
import logging
import struct

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("TangoDualProxy")

PROXY_HOST = "0.0.0.0"
PROXY_PORT = 10001

DB1_HOST = "127.0.0.1"
DB1_PORT = 10000

DB2_HOST = "127.0.0.1"
DB2_PORT = 10000

T1_FAILOVER_TIMEOUT = 1.0
DB1_MAX_TIMEOUT = 3.0
DB2_MAX_TIMEOUT = 3.0

GIOP_MSG_TYPES = {
    0: "Request",
    1: "Reply",
    2: "CancelRequest",
    3: "LocateRequest",
    4: "LocateReply",
    5: "CloseConnection",
    6: "MessageError",
    7: "Fragment",
}


class CDRReader:
    def __init__(self, data: bytes, is_little_endian: bool):
        self.data = data
        self.offset = 0
        self.endian = "<" if is_little_endian else ">"

    def align(self, boundary: int):
        rem = self.offset % boundary
        if rem != 0:
            self.offset += boundary - rem

    def read_ulong(self) -> int:
        self.align(4)
        if self.offset + 4 > len(self.data):
            raise ValueError(f"CDR buffer underflow at offset {self.offset} (len={len(self.data)})")
        val = struct.unpack_from(f"{self.endian}I", self.data, self.offset)[0]
        self.offset += 4
        return val

    def read_long(self) -> int:
        self.align(4)
        if self.offset + 4 > len(self.data):
            raise ValueError(f"CDR buffer underflow at offset {self.offset} (len={len(self.data)})")
        val = struct.unpack_from(f"{self.endian}i", self.data, self.offset)[0]
        self.offset += 4
        return val

    def read_string(self) -> str:
        length = self.read_ulong()
        if length == 0:
            return ""
        if self.offset + length > len(self.data):
            raise ValueError(f"CDR string underflow at offset {self.offset} (need {length}, len={len(self.data)})")
        raw = self.data[self.offset : self.offset + length - 1]
        self.offset += length
        return raw.decode("utf-8", errors="replace")

    def read_string_seq(self) -> list[str]:
        count = self.read_ulong()
        return [self.read_string() for _ in range(count)]

    def read_long_seq(self) -> list[int]:
        count = self.read_ulong()
        return [self.read_long() for _ in range(count)]


def _sanitize_strings(strings: list[str]) -> list[str]:
    return ["<IOR_MASKED>" if s.startswith("IOR:") else s for s in strings]


def extract_clean_tango_reply(giop_packet: bytes):
    msg_type = giop_packet[7]
    is_le = bool(giop_packet[6] & 0x01)
    endian = "<" if is_le else ">"

    if msg_type == 4:
        if len(giop_packet) >= 20:
            locate_status = struct.unpack_from(f"{endian}I", giop_packet, 16)[0]
            return ("LocateReply", locate_status)
        return ("LocateReply", giop_packet[12:])

    version_minor = giop_packet[5]
    reader = CDRReader(giop_packet, is_le)
    reader.offset = 12

    if version_minor in (0, 1):
        ctx_count = reader.read_ulong()
        for _ in range(ctx_count):
            _ctx_id = reader.read_ulong()
            data_len = reader.read_ulong()
            reader.offset += data_len
        _req_id = reader.read_ulong()
        reply_status = reader.read_ulong()
    else:
        _req_id = reader.read_ulong()
        reply_status = reader.read_ulong()
        ctx_count = reader.read_ulong()
        for _ in range(ctx_count):
            _ctx_id = reader.read_ulong()
            data_len = reader.read_ulong()
            reader.offset += data_len
        if reader.offset < len(giop_packet):
            reader.align(8)

    remaining_bytes = len(giop_packet) - reader.offset
    if remaining_bytes <= 0 or reply_status != 0:
        return (reply_status, giop_packet[reader.offset:])

    # 1-byte primitive reply (e.g. CORBA boolean from _is_a / _non_existent)
    if remaining_bytes == 1:
        return (reply_status, bool(giop_packet[reader.offset]))

    # Direct CORBA string reply (e.g. Tango::Database::name() -> "sys/database/2")
    if remaining_bytes >= 5:
        str_len = struct.unpack_from(f"{endian}I", giop_packet, reader.offset)[0]
        if 0 < str_len == (remaining_bytes - 4):
            return (reply_status, reader.read_string())

    # CORBA::Any reply (TypeCode + value)
    if remaining_bytes >= 4:
        peek_tc = struct.unpack_from(f"{endian}I", giop_packet, reader.offset)[0]
        if peek_tc in (0, 1):
            reader.read_ulong()
            return (reply_status, None)
        if peek_tc in (15, 21) and remaining_bytes >= 12:
            tc_kind = reader.read_ulong()
            encap_len = reader.read_ulong()
            if reader.offset + encap_len <= len(giop_packet):
                reader.offset += encap_len
                if tc_kind == 21:
                    return (reply_status, _sanitize_strings(reader.read_string_seq()))
                elif tc_kind == 15:
                    longs = reader.read_long_seq()
                    strings = _sanitize_strings(reader.read_string_seq())
                    return (reply_status, (longs, strings))

    return (reply_status, giop_packet[reader.offset:])


async def read_giop_message(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(12)
    if header[:4] != b"GIOP":
        raise ValueError(f"Invalid GIOP header: {header[:4]}")

    flags = header[6]
    endian_fmt = "<I" if (flags & 0x01) else ">I"
    body_len = struct.unpack(endian_fmt, header[8:12])[0]
    body = await reader.readexactly(body_len)
    return header + body


def extract_request_id(giop_packet: bytes) -> int:
    flags = giop_packet[6]
    endian_fmt = "<I" if (flags & 0x01) else ">I"
    version_minor = giop_packet[5]
    msg_type = giop_packet[7]

    if msg_type in (2, 3, 4) or version_minor >= 2:
        if len(giop_packet) < 16:
            raise ValueError(f"Packet too short for request_id: len={len(giop_packet)}")
        return struct.unpack_from(endian_fmt, giop_packet, 12)[0]

    offset = 12
    if offset + 4 > len(giop_packet):
        raise ValueError(f"Packet too short for ServiceContextList: len={len(giop_packet)}")
    seq_len = struct.unpack_from(endian_fmt, giop_packet, offset)[0]
    offset += 4
    for _ in range(seq_len):
        if offset + 8 > len(giop_packet):
            raise ValueError(f"Packet truncated inside ServiceContextList: len={len(giop_packet)}, offset={offset}")
        offset += 4
        data_len = struct.unpack_from(endian_fmt, giop_packet, offset)[0]
        offset += 4 + data_len
        if offset % 4 != 0:
            offset += 4 - (offset % 4)
    if offset + 4 > len(giop_packet):
        raise ValueError(f"Packet truncated before request_id: len={len(giop_packet)}, offset={offset}")
    return struct.unpack_from(endian_fmt, giop_packet, offset)[0]


class RequestContext:
    def __init__(self, req_id: int):
        self.req_id = req_id
        self.db1_reply: bytes | None = None
        self.db2_reply: bytes | None = None
        self.sent_to_client: bool = False
        self.t1_expired: bool = False
        self.db1_event = asyncio.Event()
        self.both_done = asyncio.Event()


class ClientSession:
    def __init__(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter):
        self.client_reader = client_reader
        self.client_writer = client_writer
        self.client_addr = client_writer.get_extra_info("peername")
        self.pending: dict[int, RequestContext] = {}
        self.lock = asyncio.Lock()
        self.bg_tasks: set[asyncio.Task] = set()

    async def _send_to_client(self, packet: bytes):
        if not self.client_writer.is_closing():
            self.client_writer.write(packet)
            await self.client_writer.drain()

    def _compare_replies(self, ctx: RequestContext):
        try:
            clean_p1 = extract_clean_tango_reply(ctx.db1_reply)
            clean_p2 = extract_clean_tango_reply(ctx.db2_reply)
        except Exception as e:
            logger.error(
                f"[{self.client_addr}] Parse error during compare [req_id={ctx.req_id}]: {e}\n"
                f"  DB1 hex: {ctx.db1_reply.hex()}\n"
                f"  DB2 hex: {ctx.db2_reply.hex()}"
            )
            return

        if clean_p1 != clean_p2:
            logger.error(
                f"[{self.client_addr}] REPLY MISMATCH [req_id={ctx.req_id}]!\n"
                f"  DB1: {clean_p1}\n"
                f"  DB2: {clean_p2}"
            )
        else:
            logger.info(f"[{self.client_addr}] OK [req_id={ctx.req_id}] - replies match")

    async def manage_request_lifecycle(self, ctx: RequestContext):
        try:
            await asyncio.wait_for(ctx.db1_event.wait(), timeout=T1_FAILOVER_TIMEOUT)
        except asyncio.TimeoutError:
            async with self.lock:
                ctx.t1_expired = True
                if not ctx.sent_to_client and ctx.db2_reply is not None:
                    ctx.sent_to_client = True
                    logger.warning(
                        f"[{self.client_addr}] DB1 slow (> {T1_FAILOVER_TIMEOUT}s) for [req_id={ctx.req_id}]. "
                        f"Forwarding DB2 reply; still waiting for DB1."
                    )
                    await self._send_to_client(ctx.db2_reply)

        max_wait = max(DB1_MAX_TIMEOUT, DB2_MAX_TIMEOUT)
        remaining = max(0.0, max_wait - T1_FAILOVER_TIMEOUT)

        try:
            await asyncio.wait_for(ctx.both_done.wait(), timeout=remaining)
            return
        except asyncio.TimeoutError:
            pass

        async with self.lock:
            self.pending.pop(ctx.req_id, None)
            has_db1 = ctx.db1_reply is not None
            has_db2 = ctx.db2_reply is not None

            if not has_db1 and not has_db2:
                logger.critical(
                    f"[{self.client_addr}] [MEGA-ERROR] BOTH SERVERS TIMEOUT for [req_id={ctx.req_id}]!"
                )
            elif not has_db1 and has_db2:
                logger.error(
                    f"[{self.client_addr}] DB1 HARD TIMEOUT for [req_id={ctx.req_id}]! DB2 reply used."
                )
                if not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    await self._send_to_client(ctx.db2_reply)
            elif has_db1 and not has_db2:
                logger.error(
                    f"[{self.client_addr}] DB2 HARD TIMEOUT for [req_id={ctx.req_id}]! DB1 reply used."
                )

    async def handle_reply(self, source: str, packet: bytes):
        msg_type = packet[7]
        msg_name = GIOP_MSG_TYPES.get(msg_type, f"Unknown({msg_type})")

        if msg_type not in (1, 4):
            logger.info(f"[{self.client_addr}] {source.upper()} -> CLIENT control msg: {msg_name}")
            if source == "db1":
                await self._send_to_client(packet)
            return

        try:
            req_id = extract_request_id(packet)
        except Exception as e:
            logger.error(
                f"[{self.client_addr}] Failed to extract req_id from {source.upper()} ({msg_name}, len={len(packet)}): {e} | hex={packet.hex()}"
            )
            if source == "db1":
                await self._send_to_client(packet)
            return

        async with self.lock:
            ctx = self.pending.get(req_id)
            if ctx is None:
                logger.warning(
                    f"[{self.client_addr}] Late {msg_name} from {source.upper()} for [req_id={req_id}]"
                )
                return

            if source == "db1":
                ctx.db1_reply = packet
                ctx.db1_event.set()
                if not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    await self._send_to_client(packet)
                elif ctx.t1_expired:
                    logger.info(f"[{self.client_addr}] DB1 late reply arrived for [req_id={req_id}], comparing.")

            elif source == "db2":
                ctx.db2_reply = packet
                if ctx.t1_expired and not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    logger.warning(f"[{self.client_addr}] Forwarding DB2 reply after T1 for [req_id={req_id}].")
                    await self._send_to_client(packet)

            if ctx.db1_reply is not None and ctx.db2_reply is not None:
                self.pending.pop(req_id, None)
                ctx.both_done.set()
                self._compare_replies(ctx)

    async def pipe_client_to_dbs(self, db1_writer: asyncio.StreamWriter | None, db2_writer: asyncio.StreamWriter | None):
        try:
            while True:
                packet = await read_giop_message(self.client_reader)
                msg_type = packet[7]
                msg_name = GIOP_MSG_TYPES.get(msg_type, f"Unknown({msg_type})")

                if msg_type in (0, 3):
                    try:
                        req_id = extract_request_id(packet)
                        ctx = RequestContext(req_id)

                        async with self.lock:
                            self.pending[req_id] = ctx

                        task = asyncio.create_task(self.manage_request_lifecycle(ctx))
                        self.bg_tasks.add(task)
                        task.add_done_callback(self.bg_tasks.discard)
                    except Exception as e:
                        logger.error(
                            f"[{self.client_addr}] Client {msg_name} req_id parse error (len={len(packet)}): {e} | hex={packet.hex()}"
                        )
                else:
                    logger.info(f"[{self.client_addr}] CLIENT -> DBs control msg: {msg_name}")

                if db1_writer and not db1_writer.is_closing():
                    db1_writer.write(packet)
                    await db1_writer.drain()

                if DB1_HOST == DB2_HOST and DB1_PORT == DB2_PORT:
                    await asyncio.sleep(0.01)

                if db2_writer and not db2_writer.is_closing():
                    db2_writer.write(packet)
                    await db2_writer.drain()

        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass

    async def pipe_db_to_proxy(self, source: str, db_reader: asyncio.StreamReader | None):
        if db_reader is None:
            return
        try:
            while True:
                packet = await read_giop_message(db_reader)
                try:
                    await self.handle_reply(source, packet)
                except Exception as e:
                    logger.error(
                        f"[{self.client_addr}] Non-fatal error handling packet from {source.upper()} (len={len(packet)}): {e} | hex={packet.hex()}"
                    )
        except asyncio.IncompleteReadError:
            logger.error(f"[{self.client_addr}] {source.upper()} closed connection (EOF)!")
        except Exception as e:
            logger.error(f"[{self.client_addr}] Reader {source.upper()} fatal error: {type(e).__name__}: {e}")

    async def run(self):
        logger.info(f"New connection from {self.client_addr}")
        db1_reader = db1_writer = None
        db2_reader = db2_writer = None

        try:
            db1_reader, db1_writer = await asyncio.wait_for(
                asyncio.open_connection(DB1_HOST, DB1_PORT), timeout=DB1_MAX_TIMEOUT
            )
            logger.info(f"[{self.client_addr}] Connected to DB1 ({DB1_HOST}:{DB1_PORT})")
        except Exception as e:
            logger.error(f"[{self.client_addr}] Failed to connect to DB1: {e}")

        try:
            db2_reader, db2_writer = await asyncio.wait_for(
                asyncio.open_connection(DB2_HOST, DB2_PORT), timeout=DB2_MAX_TIMEOUT
            )
            logger.info(f"[{self.client_addr}] Connected to DB2 ({DB2_HOST}:{DB2_PORT})")
        except Exception as e:
            logger.error(f"[{self.client_addr}] Failed to connect to DB2: {e}")

        if db1_writer is None and db2_writer is None:
            logger.critical(f"[{self.client_addr}] [MEGA-ERROR] Both DB servers unreachable!")
            self.client_writer.close()
            return

        client_task = asyncio.create_task(self.pipe_client_to_dbs(db1_writer, db2_writer))
        db1_task = asyncio.create_task(self.pipe_db_to_proxy("db1", db1_reader))
        db2_task = asyncio.create_task(self.pipe_db_to_proxy("db2", db2_reader))

        await client_task

        for task in (db1_task, db2_task, *self.bg_tasks):
            task.cancel()

        for w in (db1_writer, db2_writer, self.client_writer):
            if w and not w.is_closing():
                w.close()

        logger.info(f"Connection from {self.client_addr} closed")


async def main():
    server = await asyncio.start_server(
        lambda r, w: ClientSession(r, w).run(),
        PROXY_HOST,
        PROXY_PORT,
        reuse_address=True
    )
    logger.info(f"Dual proxy started on {PROXY_HOST}:{PROXY_PORT}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Proxy stopped.")
