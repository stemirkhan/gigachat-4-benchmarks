"""Pass the local Superset socket to the private network without exposing its host port."""

import argparse
import asyncio
import json
from pathlib import Path


async def copy_stream(source, sink, probe=None):
    tail = b""
    while chunk := await source.read(128 * 1024):
        if probe:
            token, receipt = probe
            data = tail + chunk
            if token in data:
                receipt.write_bytes(token)
                probe = None
            tail = data[-(len(token) - 1):]
        sink.write(chunk)
        await sink.drain()
    if sink.can_write_eof():
        sink.write_eof()


async def relay(reader, writer, connect, probe=None):
    try:
        other_reader, other_writer = await connect()
    except OSError:
        writer.close()
        return
    tasks = [asyncio.create_task(copy_stream(reader, other_writer)),
             asyncio.create_task(copy_stream(other_reader, writer, probe))]
    try:
        await asyncio.gather(*tasks)
    except (ConnectionError, OSError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        other_writer.close()
        writer.close()


async def serve(unix_path, port, mode, probe_file=None):
    if mode == "host":
        async def handler(reader, writer):
            probe = None
            if probe_file is not None:
                try:
                    record = json.loads(probe_file.read_text())
                    probe = (record["token"].encode("ascii"), Path(record["receipt"]))
                except FileNotFoundError:
                    pass
            await relay(reader, writer, lambda: asyncio.open_connection("127.0.0.1", port), probe)

        server = await asyncio.start_unix_server(handler, path=unix_path)
        unix_path.chmod(0o600)
    else:
        async def handler(reader, writer):
            await relay(reader, writer, lambda: asyncio.open_unix_connection(unix_path))

        server = await asyncio.start_server(handler, "0.0.0.0", port)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("host", "sandbox"))
    parser.add_argument("socket", type=Path)
    parser.add_argument("port", type=int)
    parser.add_argument("--probe-file", type=Path)
    args = parser.parse_args()
    asyncio.run(serve(args.socket, args.port, args.mode, args.probe_file))


if __name__ == "__main__":
    main()
