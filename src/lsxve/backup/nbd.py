# SPDX-License-Identifier: GPL-2.0-only
"""NBD client (fixed newstyle handshake, structured replies, base:allocation), standard library only.

Backups read the frozen state of a running VM's disk from QEMU, or a powered-off VM's disk from qemu-nbd; restores
write through qemu-nbd. So qcow2, raw files and LVM volumes are all just a row of bytes here.
"""
from __future__ import annotations

import socket
import struct
from collections import deque
from typing import Iterator, List, Optional, Tuple

NBDMAGIC, IHAVEOPT, OPT_REPLY = 0x4e42444d41474943, 0x49484156454F5054, 0x3e889045565a9
REQUEST, SIMPLE, STRUCTURED = 0x25609513, 0x67446698, 0x668e33ef
OPT_ABORT, OPT_GO, OPT_STRUCTURED, OPT_SET_META = 2, 7, 8, 10
REP_ACK, REP_INFO, REP_META = 1, 3, 4
F_READ_ONLY, F_FLUSH, F_ZEROES = 1 << 1, 1 << 2, 1 << 6
CMD_READ, CMD_WRITE, CMD_DISC, CMD_FLUSH, CMD_ZEROES, CMD_STATUS = 0, 1, 2, 3, 6, 7
CHUNK_DONE = 1
CHUNK_NONE, CHUNK_DATA, CHUNK_HOLE, CHUNK_STATUS = 0, 1, 2, 5
STATE_ZERO = 2
MAX_STATUS = 1 << 30                  # one block status question covers at most 1 GiB
WINDOW = 4                            # requests on their way at the same time


class NbdError(Exception):
    pass


class NbdClient:
    def __init__(self, sock: socket.socket, export: str = "", timeout: float = 300):
        self.s = sock
        sock.settimeout(timeout)
        self.cookie = 0
        self.size = 0
        self.flags = 0
        self.status_id: Optional[int] = None       # context id of base:allocation
        self.structured = False
        try:
            self._handshake(export)
        except (OSError, struct.error) as e:
            sock.close()
            raise NbdError(f"NBD handshake failed: {e}")
        except NbdError:
            sock.close()
            raise

    # -- transport
    def _recv(self, n: int) -> bytearray:
        buf = bytearray(n)
        view, got = memoryview(buf), 0
        while got < n:
            try:
                k = self.s.recv_into(view[got:])
            except OSError as e:
                raise NbdError(f"reading the disk failed: {e}")
            if not k:
                raise NbdError("the disk server closed the connection")
            got += k
        return buf

    def _send(self, *parts) -> None:
        try:
            for p in parts:
                self.s.sendall(p)
        except OSError as e:
            raise NbdError(f"the connection to the disk was lost: {e}")

    # -- handshake
    def _option(self, opt: int, data: bytes = b"") -> List[Tuple[int, bytes]]:
        self._send(struct.pack("!QII", IHAVEOPT, opt, len(data)), data)
        out = []
        while True:
            magic, o, rep, n = struct.unpack("!QIII", self._recv(20))
            if magic != OPT_REPLY or o != opt or n > 1 << 20:
                raise NbdError("invalid NBD option reply")
            body = bytes(self._recv(n))
            if rep & 0x80000000:
                raise _OptionError(rep, body.decode("utf-8", "replace"))
            if rep == REP_ACK:
                return out
            out.append((rep, body))

    def _handshake(self, export: str) -> None:
        magic, opt, flags = struct.unpack("!QQH", self._recv(18))
        if magic != NBDMAGIC or opt != IHAVEOPT or not flags & 1:
            raise NbdError("not an NBD server")
        self._send(struct.pack("!I", flags & 3))
        name = export.encode()
        try:
            self._option(OPT_STRUCTURED)
            self.structured = True
            ctx = b"base:allocation"
            for rep, body in self._option(OPT_SET_META, struct.pack("!I", len(name)) + name + struct.pack("!II", 1, len(ctx)) + ctx):
                if rep == REP_META and body[4:] == ctx:
                    self.status_id = struct.unpack_from("!I", body)[0]
        except _OptionError:
            pass                                    # an old server: everything is read
        try:
            info = self._option(OPT_GO, struct.pack("!I", len(name)) + name + struct.pack("!H", 0))
        except _OptionError as e:
            raise NbdError(f"the disk export {export!r} is not available: {e.text or hex(e.code)}")
        for rep, body in info:
            if rep == REP_INFO and struct.unpack_from("!H", body)[0] == 0:
                self.size, self.flags = struct.unpack_from("!QH", body, 2)

    # -- requests
    def _request(self, cmd: int, offset: int, length: int, data=None) -> int:
        self.cookie += 1
        head = struct.pack("!IHHQQI", REQUEST, 0, cmd, self.cookie, offset, length)
        self._send(head, *(() if data is None else (data,)))
        return self.cookie

    def _reply(self, bufs: dict) -> Optional[int]:
        """Read one reply message; returns the cookie of a request that is complete with it.
        bufs: cookie -> (offset, bytearray) for reads, (offset, list) for block status, None for the others."""
        magic = struct.unpack("!I", self._recv(4))[0]
        if magic == SIMPLE:
            err, cookie = struct.unpack("!IQ", self._recv(12))
            if cookie not in bufs:
                raise NbdError("unexpected NBD reply")
            if err:
                raise NbdError(f"disk I/O error {err}")
            want = bufs[cookie]
            if want and isinstance(want[1], bytearray):
                want[1][:] = self._recv(len(want[1]))
            return cookie
        if magic != STRUCTURED:
            raise NbdError("invalid NBD reply")
        flags, typ, cookie, n = struct.unpack("!HHQI", self._recv(16))
        if cookie not in bufs or n > 64 * 1024 * 1024:
            raise NbdError("unexpected NBD reply")
        want = bufs[cookie]
        if typ == CHUNK_DATA:
            off = struct.unpack("!Q", self._recv(8))[0] - want[0]
            if off < 0 or off + n - 8 > len(want[1]):
                raise NbdError("invalid NBD data")
            want[1][off:off + n - 8] = self._recv(n - 8)
        elif typ == CHUNK_HOLE:
            self._recv(n)                           # the buffer is already zero
        elif typ == CHUNK_STATUS:
            body = self._recv(n)
            want[1].extend(struct.iter_unpack("!II", bytes(body[4:])))
        elif typ & 0x8000:
            body = bytes(self._recv(n))
            err, k = struct.unpack_from("!IH", body)
            raise NbdError(f"disk I/O error {err}: {body[6:6 + k].decode('utf-8', 'replace')}")
        else:
            self._recv(n)
        return cookie if flags & CHUNK_DONE else None

    def _wait(self, cookie: int, bufs: dict, done: set) -> None:
        while cookie not in done:
            c = self._reply(bufs)
            if c is not None:
                done.add(c)

    def zero_map(self, offset: int, length: int) -> List[Tuple[int, bool]]:
        """[(length, reads as zeros)] from ``offset`` on; may end earlier than asked."""
        if self.status_id is None:
            return [(length, False)]
        length = min(length, MAX_STATUS)
        bufs = {}
        c = self._request(CMD_STATUS, offset, length)
        bufs[c] = (offset, [])
        self._wait(c, bufs, set())
        out, left = [], length
        for n, state in bufs[c][1]:
            n = min(n, left)
            if n:
                out.append((n, bool(state & STATE_ZERO)))
            left -= n
        if not out:
            raise NbdError("empty block status")
        return out

    def chunks(self, chunk: int, throttle=None) -> Iterator[object]:
        """The whole disk in pieces of ``chunk`` bytes: bytes, or an int for that many zeros."""
        # which pieces are only zeros (the extents of up to 1 GiB are asked ahead of the reads)
        def pieces():
            pos, ext, ext_end = 0, deque(), 0
            while pos < self.size:
                n = min(chunk, self.size - pos)
                while ext_end < pos + n:
                    for ln, z in self.zero_map(ext_end, self.size - ext_end):
                        ext_end += ln
                        ext.append((ext_end, z))
                zero = True
                for end, z in ext:
                    zero = zero and z
                    if end >= pos + n:
                        break
                pos += n
                while ext and ext[0][0] <= pos:
                    ext.popleft()
                yield pos - n, n, zero
        todo: deque = deque()                       # (cookie or None, length)
        bufs: dict = {}
        done: set = set()
        plan: List[Tuple[int, int, bool]] = []
        gen = pieces()
        while True:
            # block status questions and reads never mix on the wire: plan a batch first, then read it
            if not plan and not todo:
                for _ in range(256):
                    x = next(gen, None)
                    if x is None:
                        break
                    plan.append(x)
                if not plan:
                    return
                plan.reverse()
            while plan and len(todo) < WINDOW:
                off, n, zero = plan.pop()
                if zero:
                    todo.append((None, n))
                    continue
                if throttle:
                    throttle(n)
                c = self._request(CMD_READ, off, n)
                bufs[c] = (off, bytearray(n))
                todo.append((c, n))
            c, n = todo.popleft()
            if c is None:
                yield n
                continue
            self._wait(c, bufs, done)
            done.discard(c)
            yield bufs.pop(c)[1]

    # -- writing (restore)
    def writer(self) -> "Writer":
        return Writer(self)

    def close(self) -> None:
        try:
            self._request(CMD_DISC, 0, 0)
        except NbdError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


class _OptionError(Exception):
    def __init__(self, code: int, text: str):
        super().__init__(text)
        self.code, self.text = code, text


class Writer:
    """Writes with a few requests on their way; flush() makes sure that everything is on the disk."""

    def __init__(self, c: NbdClient):
        if c.flags & F_READ_ONLY:
            raise NbdError("the disk is read-only")
        self.c = c
        self.bufs: dict = {}
        self.done: set = set()

    def _put(self, cmd: int, offset: int, length: int, data=None) -> None:
        while len(self.bufs) >= WINDOW:
            self._one()
        self.bufs[self.c._request(cmd, offset, length, data)] = None

    def _one(self) -> None:
        c = self.c._reply(self.bufs)
        if c is not None:
            del self.bufs[c]

    def write(self, offset: int, data) -> None:
        self._put(CMD_WRITE, offset, len(data), data)

    def zeroes(self, offset: int, length: int) -> None:
        if self.c.flags & F_ZEROES:
            self._put(CMD_ZEROES, offset, length)
        else:
            self.write(offset, bytes(length))

    def flush(self) -> None:
        while self.bufs:
            self._one()
        if self.c.flags & F_FLUSH:
            self._put(CMD_FLUSH, 0, 0)
            while self.bufs:
                self._one()
