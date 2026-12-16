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

T1_FAILOVER_TIMEOUT = 0.5   # T1: time to wait for DB1 before falling back to DB2
DB1_MAX_TIMEOUT = 3.0       # Total max time to wait for DB1 (for late comparison)
DB2_MAX_TIMEOUT = 3.0       # Total max time to wait for DB2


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
        val = struct.unpack_from(f"{self.endian}I", self.data, self.offset)[0]
        self.offset += 4
        return val

    def read_long(self) -> int:
        self.align(4)
        val = struct.unpack_from(f"{self.endian}i", self.data, self.offset)[0]
        self.offset += 4
        return val

    def read_string(self) -> str:
        length = self.read_ulong()
        if length == 0:
            return ""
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
    is_le = bool(giop_packet[6] & 0x01)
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

    if reader.offset >= len(giop_packet) or reply_status != 0:
        return (reply_status, giop_packet[reader.offset:])

    tc_kind = reader.read_ulong()
    if tc_kind in (0, 1):
        return (reply_status, None)

    if tc_kind in (15, 21):
        encap_len = reader.read_ulong()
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

    if version_minor in (0, 1):
        offset = 12
        seq_len = struct.unpack(endian_fmt, giop_packet[offset:offset+4])[0]
        offset += 4
        for _ in range(seq_len):
            offset += 4
            data_len = struct.unpack(endian_fmt, giop_packet[offset:offset+4])[0]
            offset += 4 + data_len
            if offset % 4 != 0:
                offset += 4 - (offset % 4)
        return struct.unpack(endian_fmt, giop_packet[offset:offset+4])[0]
    else:
        return struct.unpack(endian_fmt, giop_packet[12:16])[0]


class RequestContext:
    def __init__(self, req_id: int):
        self.req_id = req_id
        self.db1_reply: bytes | None = None
        self.db2_reply: bytes | None = None
        self.sent_to_client: bool = False
        self.t1_expired: bool = False
        self.db1_event = asyncio.Event()
        self.db2_event = asyncio.Event()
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
        clean_p1 = extract_clean_tango_reply(ctx.db1_reply)
        clean_p2 = extract_clean_tango_reply(ctx.db2_reply)

        if clean_p1 != clean_p2:
            logger.error(
                f"[{self.client_addr}] REPLY MISMATCH [req_id={ctx.req_id}]!\n"
                f"  DB1: {clean_p1}\n"
                f"  DB2: {clean_p2}"
            )
        else:
            logger.info(f"[{self.client_addr}] OK [req_id={ctx.req_id}] - replies match")

    async def manage_request_lifecycle(self, ctx: RequestContext):
        # Stage 1: Wait up to T1_FAILOVER_TIMEOUT for DB1
        try:
            await asyncio.wait_for(ctx.db1_event.wait(), timeout=T1_FAILOVER_TIMEOUT)
        except asyncio.TimeoutError:
            async with self.lock:
                ctx.t1_expired = True
                if not ctx.sent_to_client:
                    if ctx.db2_reply is not None:
                        ctx.sent_to_client = True
                        logger.warning(
                            f"[{self.client_addr}] DB1 slow (> {T1_FAILOVER_TIMEOUT}s) for [req_id={ctx.req_id}]. "
                            f"Forwarding ready DB2 reply to client; still waiting for DB1 up to {DB1_MAX_TIMEOUT}s."
                        )
                        await self._send_to_client(ctx.db2_reply)
                    else:
                        logger.warning(
                            f"[{self.client_addr}] DB1 slow (> {T1_FAILOVER_TIMEOUT}s) for [req_id={ctx.req_id}] "
                            f"and DB2 not ready yet. Will forward whichever responds first."
                        )

        # Stage 2: Wait up to remaining max timeout for both servers to finish
        max_wait = max(DB1_MAX_TIMEOUT, DB2_MAX_TIMEOUT)
        remaining_timeout = max(0.0, max_wait - T1_FAILOVER_TIMEOUT)

        try:
            await asyncio.wait_for(ctx.both_done.wait(), timeout=remaining_timeout)
            return
        except asyncio.TimeoutError:
            pass

        # Stage 3: Final timeout cleanup and error reporting
        async with self.lock:
            self.pending.pop(ctx.req_id, None)

            has_db1 = ctx.db1_reply is not None
            has_db2 = ctx.db2_reply is not None

            if not has_db1 and not has_db2:
                logger.critical(
                    f"[{self.client_addr}] [MEGA-ERROR] BOTH SERVERS TIMEOUT (DB1 and DB2) "
                    f"for [req_id={ctx.req_id}] (> {max_wait}s)! No reply sent to client."
                )
            elif not has_db1 and has_db2:
                logger.error(
                    f"[{self.client_addr}] DB1 HARD TIMEOUT for [req_id={ctx.req_id}] "
                    f"(> {DB1_MAX_TIMEOUT}s)! DB2 reply was used, comparison skipped."
                )
                if not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    await self._send_to_client(ctx.db2_reply)
            elif has_db1 and not has_db2:
                logger.error(
                    f"[{self.client_addr}] DB2 HARD TIMEOUT for [req_id={ctx.req_id}] "
                    f"(> {DB2_MAX_TIMEOUT}s)! DB1 reply was used, comparison skipped."
                )

    async def handle_reply(self, source: str, packet: bytes):
        msg_type = packet[7]
        if msg_type != 1:
            if source == "db1":
                await self._send_to_client(packet)
            return

        req_id = extract_request_id(packet)

        async with self.lock:
            ctx = self.pending.get(req_id)
            if ctx is None:
                logger.warning(
                    f"[{self.client_addr}] Late reply from {source.upper()} "
                    f"for [req_id={req_id}] after hard timeout."
                )
                return

            if source == "db1":
                ctx.db1_reply = packet
                ctx.db1_event.set()
                if not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    await self._send_to_client(packet)
                elif ctx.t1_expired:
                    logger.info(
                        f"[{self.client_addr}] DB1 finally replied for [req_id={req_id}] "
                        f"(after T1 failover). Running comparison with DB2."
                    )

            elif source == "db2":
                ctx.db2_reply = packet
                ctx.db2_event.set()
                # If T1 already expired and client still has no reply, forward DB2 immediately
                if ctx.t1_expired and not ctx.sent_to_client:
                    ctx.sent_to_client = True
                    logger.warning(
                        f"[{self.client_addr}] DB2 replied after T1 for [req_id={req_id}]. "
                        f"Forwarding DB2 reply to client; still waiting for DB1."
                    )
                    await self._send_to_client(packet)

            # Both replies arrived within hard timeouts -> compare and close context
            if ctx.db1_reply is not None and ctx.db2_reply is not None:
                self.pending.pop(req_id, None)
                ctx.both_done.set()
                self._compare_replies(ctx)

    async def pipe_client_to_dbs(self, db1_writer: asyncio.StreamWriter | None, db2_writer: asyncio.StreamWriter | None):
        try:
            while True:
                packet = await read_giop_message(self.client_reader)
                msg_type = packet[7]

                if msg_type == 0:
                    req_id = extract_request_id(packet)
                    ctx = RequestContext(req_id)

                    async with self.lock:
                        self.pending[req_id] = ctx

                    task = asyncio.create_task(self.manage_request_lifecycle(ctx))
                    self.bg_tasks.add(task)
                    task.add_done_callback(self.bg_tasks.discard)

                writers = []
                if db1_writer and not db1_writer.is_closing():
                    db1_writer.write(packet)
                    writers.append(db1_writer.drain())
                if db2_writer and not db2_writer.is_closing():
                    db2_writer.write(packet)
                    writers.append(db2_writer.drain())

                if writers:
                    await asyncio.gather(*writers, return_exceptions=True)

        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass

    async def pipe_db_to_proxy(self, source: str, db_reader: asyncio.StreamReader | None):
        if db_reader is None:
            return
        try:
            while True:
                packet = await read_giop_message(db_reader)
                await self.handle_reply(source, packet)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            logger.error(f"[{self.client_addr}] Connection to {source.upper()} lost!")

    async def run(self):
        logger.info(f"New connection from {self.client_addr}")
        db1_reader = db1_writer = None
        db2_reader = db2_writer = None

        try:
            db1_reader, db1_writer = await asyncio.wait_for(
                asyncio.open_connection(DB1_HOST, DB1_PORT), timeout=DB1_MAX_TIMEOUT
            )
        except Exception as e:
            logger.error(f"[{self.client_addr}] Failed to connect to DB1 ({DB1_HOST}:{DB1_PORT}): {e}")

        try:
            db2_reader, db2_writer = await asyncio.wait_for(
                asyncio.open_connection(DB2_HOST, DB2_PORT), timeout=DB2_MAX_TIMEOUT
            )
        except Exception as e:
            logger.error(f"[{self.client_addr}] Failed to connect to DB2 ({DB2_HOST}:{DB2_PORT}): {e}")

        if db1_writer is None and db2_writer is None:
            logger.critical(f"[{self.client_addr}] [MEGA-ERROR] Both DB servers unreachable on connect!")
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
        PROXY_PORT
    )
    logger.info(
        f"Dual proxy started on {PROXY_HOST}:{PROXY_PORT} "
        f"(T1 failover: {T1_FAILOVER_TIMEOUT}s, DB1 max: {DB1_MAX_TIMEOUT}s, DB2 max: {DB2_MAX_TIMEOUT}s)"
    )
    logger.info(f"DB1 (primary): {DB1_HOST}:{DB1_PORT} | DB2 (backup/verify): {DB2_HOST}:{DB2_PORT}")

    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Proxy stopped.")
