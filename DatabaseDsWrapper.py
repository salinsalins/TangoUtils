import argparse
import asyncio
import logging
import struct
from typing import Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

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


def align4(offset: int) -> int:
    """Выравнивание смещения по 4-байтовой границе (стандарт CDR)."""
    return (offset + 3) & ~3


def parse_giop_packet(packet: bytes) -> Optional[str]:
    """
    Разбирает один полный GIOP-пакет и возвращает человекочитаемое описание.
    Не изменяет исходные данные.
    """
    if len(packet) < 12 or packet[:4] != b"GIOP":
        return None

    major, minor, flags, msg_type = packet[4], packet[5], packet[6], packet[7]
    endian = "<" if (flags & 0x01) else ">"
    msg_name = GIOP_MSG_TYPES.get(msg_type, f"Unknown({msg_type})")

    body = packet[12:]

    # Если это Request (0) — извлекаем request_id и имя команды Tango
    if msg_type == 0 and len(body) >= 12:
        try:
            req_id = struct.unpack_from(f"{endian}I", body, 0)[0]

            if (major, minor) >= (1, 2):
                # GIOP 1.2+: req_id(4) + resp_flags(1) + reserved(3) = 8 байт
                offset = 8
                # TargetAddress: addressing_disposition (2 байта)
                disp = struct.unpack_from(f"{endian}H", body, offset)[0]
                offset += 2

                if disp == 0:  # KeyAddr (самый частый случай в Tango)
                    offset = align4(offset)
                    key_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                    offset = align4(offset + 4 + key_len)
                elif disp == 1:  # ProfileAddr (TaggedProfile)
                    offset = align4(offset + 4)  # tag
                    prof_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                    offset = align4(offset + 4 + prof_len)
                elif disp == 2:  # ReferenceAddr (IOR)
                    offset = align4(offset + 4)  # selected_profile_index
                    type_id_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                    offset = align4(offset + 4 + type_id_len)
                    prof_count = struct.unpack_from(f"{endian}I", body, offset)[0]
                    offset += 4
                    for _ in range(prof_count):
                        offset = align4(offset + 4)  # tag
                        p_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                        offset = align4(offset + 4 + p_len)
            else:
                # GIOP 1.0 / 1.1: service_context_list -> req_id -> response_expected -> reserved -> object_key
                sc_count = struct.unpack_from(f"{endian}I", body, 0)[0]
                offset = 4
                for _ in range(sc_count):
                    offset = align4(offset + 4)  # context_id
                    sc_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                    offset = align4(offset + 4 + sc_len)
                req_id = struct.unpack_from(f"{endian}I", body, offset)[0]
                offset += 4 + 1 + 3  # req_id + response_expected + reserved[3]
                key_len = struct.unpack_from(f"{endian}I", body, offset)[0]
                offset = align4(offset + 4 + key_len)

            # Читаем имя операции (команды Tango)
            op_len = struct.unpack_from(f"{endian}I", body, offset)[0]
            offset += 4
            if 0 < op_len <= 256 and offset + op_len <= len(body):
                operation = (
                    body[offset : offset + op_len]
                    .rstrip(b"\x00")
                    .decode("ascii", errors="replace")
                )
                return f"GIOP {major}.{minor} {msg_name} [id={req_id}] -> {operation}()"

        except struct.error:
            pass

    # Для Reply (1) выводим request_id и статус ответа
    elif msg_type == 1 and len(body) >= 8:
        try:
            if (major, minor) >= (1, 2):
                req_id, reply_status = struct.unpack_from(f"{endian}II", body, 0)
                status_map = {
                    0: "NO_EXCEPTION",
                    1: "USER_EXCEPTION",
                    2: "SYSTEM_EXCEPTION",
                    3: "LOCATION_FORWARD",
                }
                st_str = status_map.get(reply_status, str(reply_status))
                return f"GIOP {major}.{minor} {msg_name} [id={req_id}] status={st_str}"
        except struct.error:
            pass

    return f"GIOP {major}.{minor} {msg_name} (size={len(packet)}B)"


async def pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    direction: str,
    peer_str: str,
    inspect: bool = True,
):
    """
    Пересылает байты между сокетами и параллельно собирает GIOP-фреймы для анализа.
    """
    giop_buffer = bytearray()

    try:
        while chunk := await reader.read(65536):
            # 1. Сразу отправляем оригинальные байты дальше без задержек и изменений
            writer.write(chunk)
            await writer.drain()

            # 2. Инспектируем копию потока в буфере
            if inspect:
                giop_buffer.extend(chunk)
                while len(giop_buffer) >= 12:
                    if giop_buffer[:4] != b"GIOP":
                        # Если поток рассинхронизирован, сбрасываем буфер
                        giop_buffer.clear()
                        break

                    endian = "<" if (giop_buffer[6] & 0x01) else ">"
                    msg_size = struct.unpack_from(f"{endian}I", giop_buffer, 8)[0]
                    total_len = 12 + msg_size

                    # Ждем, пока придут все фрагменты текущего GIOP-пакета
                    if len(giop_buffer) < total_len:
                        break

                    packet = bytes(giop_buffer[:total_len])
                    del giop_buffer[:total_len]

                    info = parse_giop_packet(packet)
                    if info:
                        logging.info(f"[{peer_str}] {direction} | {info}")

    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass


async def close_writer(writer: asyncio.StreamWriter):
    if not writer.is_closing():
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    target_host: str,
    target_port: int,
    inspect: bool,
):
    peer = client_writer.get_extra_info("peername")
    peer_str = f"{peer[0]}:{peer[1]}" if peer else "unknown"
    logging.info(f"Подключение: {peer_str}")

    try:
        target_reader, target_writer = await asyncio.wait_for(
            asyncio.open_connection(target_host, target_port),
            timeout=5.0,
        )
    except Exception as e:
        logging.error(f"Databaseds недоступен ({target_host}:{target_port}): {e}")
        await close_writer(client_writer)
        return

    task1 = asyncio.create_task(
        pipe(client_reader, target_writer, "C -> DB", peer_str, inspect)
    )
    task2 = asyncio.create_task(
        pipe(target_reader, client_writer, "DB -> C", peer_str, inspect)
    )

    done, pending = await asyncio.wait(
        [task1, task2], return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()

    await asyncio.gather(
        close_writer(client_writer),
        close_writer(target_writer),
    )
    logging.info(f"Отключение: {peer_str}")


async def main(
    listen_ip: str,
    listen_port: int,
    target_host: str,
    target_port: int,
    inspect: bool,
):
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, target_host, target_port, inspect),
        listen_ip,
        listen_port,
    )
    logging.info(
        f"Прокси слушает {listen_ip}:{listen_port} -> {target_host}:{target_port} (GIOP-инспекция: {'ВКЛ' if inspect else 'ВЫКЛ'})"
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TCP-прокси для Tango Databaseds с GIOP-инспекцией")
    parser.add_argument("--ip", default="0.0.0.0", help="IP для прослушивания")
    parser.add_argument("--port", type=int, required=True, help="Порт для прослушивания")
    parser.add_argument("--target-ip", default="127.0.0.1", help="IP сервера Databaseds")
    parser.add_argument("--target-port", type=int, default=10000, help="Порт сервера Databaseds")
    parser.add_argument("--no-inspect", action="store_true", help="Отключить логирование GIOP-пакетов")

    args = parser.parse_args()

    try:
        asyncio.run(
            main(args.ip, args.port, args.target_ip, args.target_port, not args.no_inspect)
        )
    except KeyboardInterrupt:
        logging.info("Остановка прокси.")
