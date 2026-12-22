# SPDX-License-Identifier: GPL-2.0-only
"""xterm.js <-> WebSocket <-> file descriptor of a terminal (container consoles)."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Callable

from ..common import validate as v
from .httpd import WebSocket


async def bridge(ws: WebSocket, fd: int, on_resize: Callable[[int, int], None]) -> None:
    """Pump bytes both ways until one side closes; closes fd and the WebSocket. Binary frames are keyboard input
    and terminal output, a text frame {"type": "resize", "cols": n, "rows": n} reports the window size."""
    os.set_blocking(fd, False)
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def readable():
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(fd)
        q.put_nowait(data)
    loop.add_reader(fd, readable)

    async def term_to_ws():
        while True:
            data = await q.get()
            if not data:
                break
            await ws.send_bytes(data)

    async def ws_to_term():
        while True:
            opcode, data = await ws.receive()
            if opcode == 0x1:  # text frame: control message
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "resize":
                    try:
                        cols = v.integer(msg.get("cols"), "cols", 10, 1000)
                        rows = v.integer(msg.get("rows"), "rows", 5, 500)
                    except v.ValidationError:
                        continue
                    on_resize(cols, rows)
                continue
            view = memoryview(data)
            while view:
                try:
                    n = os.write(fd, view)
                    view = view[n:]
                except BlockingIOError:
                    await asyncio.sleep(0.01)

    tasks = [asyncio.ensure_future(term_to_ws()), asyncio.ensure_future(ws_to_term())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for tk in tasks:
            tk.cancel()
        try:
            loop.remove_reader(fd)
        except (ValueError, OSError):
            pass
        os.close(fd)  # the other end sees the hang-up
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
