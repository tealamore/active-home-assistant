"""Passes the port on your PC through to the assistant, in a container of its own.

Docker won't start a container whose port is taken. With the port on the assistant itself,
another program on it would keep Telegram and your timers off as well. This container has none
of the assistant's settings or keys. It doesn't look at what it passes on: the assistant checks
every call, and closes connections that go quiet.
"""
from __future__ import annotations

import asyncio
import os

ASSISTANT = "assistant"   # its name in docker-compose.yml


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Until one side has nothing more to say, or is gone."""
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.write_eof()
    except OSError:
        pass


async def serve(host: str, port: int, to_host: str, to_port: int) -> None:
    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            to_reader, to_writer = await asyncio.open_connection(to_host, to_port)
        except OSError:
            writer.close()   # the assistant is starting or restarting; callers try again
            return
        asking = asyncio.create_task(_copy(reader, to_writer))
        try:
            await _copy(to_reader, writer)   # the assistant decides when a connection is over
        finally:
            asking.cancel()
            to_writer.close()
            writer.close()

    async with await asyncio.start_server(connected, host, port) as listening:
        await listening.serve_forever()


if __name__ == "__main__":
    port = int(os.environ["API_PORT"])
    asyncio.run(serve("0.0.0.0", port, ASSISTANT, port))
