# SPDX-License-Identifier: GPL-2.0-only
"""LBTP/1 - LSX Backup Transfer Protocol: wire format, chunk format and client.

This file is the same in LSX-BS (src/lsxbs/lbtp/protocol.py) and LSX-VE (src/lsxve/backup/protocol.py);
change both together. It uses the Python standard library only. docs/LBTP.md describes the protocol.

A connection is TCP + TLS 1.2 or later (port 8471). The client checks the server by the SHA-256 fingerprint of
its certificate. Both sides send the 10-byte preamble, then frames:

    type u8 | flags u8 | reserved u16 | request id u32 | payload length u32 | payload

Requests carry an id chosen by the client; the answer has the same id, so many requests can be on their way at
the same time and answers may arrive in any order. Data travels as chunks of up to 4 MiB named by the SHA-256 of
their content: the client asks which chunks the server already has and sends only the others.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import select
import socket
import ssl
import struct
import threading
import time
import zlib
from collections import deque
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

VERSION = 1
PREAMBLE = b"LBTP/1.0\r\n"
DEFAULT_PORT = 8471
HEADER = struct.Struct("!BBHII")
CHUNK_SIZE = 4 * 1024 * 1024
MAX_FRAME = 8 * 1024 * 1024

# frame types
HELLO, WELCOME, CALL, REPLY, ERROR = 0x01, 0x02, 0x03, 0x04, 0x05
QUERY, HAVE, CHUNK, ACK, INDEX, BLOB, GET_CHUNK = 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x20

# index entry: end offset of the chunk in the stream, SHA-256 of its content
ENTRY = struct.Struct("!Q32s")
INDEX_PAGE = 32768                 # entries in one INDEX frame (1.25 MiB)

# chunk container: magic, codec, reserved, size of the content, CRC-32 of the stored payload
CONTAINER = struct.Struct("!4sB3xII")
CONTAINER_MAGIC = b"LBC1"
RAW, ZLIB = 0, 1

RE_SNAPSHOT_TIME = re.compile(r"^\d{8}T\d{6}Z$")
RE_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class LbtpError(Exception):
    """code: auth | forbidden | not_found | conflict | invalid | corrupt | connection | protocol | internal"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- chunk container
def digest(data) -> bytes:
    return hashlib.sha256(data).digest()


def pack(data, level: int = 1) -> bytes:
    """Content -> container. Data that does not shrink is stored as it is."""
    n = len(data)
    # a sample decides quickly whether compressing is worth it (media, encrypted disks)
    if n > 65536:
        mid = (n // 2) & ~4095
        sample = bytes(data[mid:mid + 16384]) + bytes(data[:16384])
        if len(zlib.compress(sample, 1)) > len(sample) * 0.95:
            level = 0
    if level:
        z = zlib.compress(data, level)
        if len(z) < n:
            return CONTAINER.pack(CONTAINER_MAGIC, ZLIB, n, zlib.crc32(z)) + z
    return CONTAINER.pack(CONTAINER_MAGIC, RAW, n, zlib.crc32(data)) + bytes(data)


def unpack(blob, max_size: int = CHUNK_SIZE) -> bytes:
    """Container -> content; checks the CRC and the size."""
    if len(blob) < CONTAINER.size:
        raise LbtpError("corrupt", "chunk is truncated")
    magic, codec, size, crc = CONTAINER.unpack_from(blob)
    if magic != CONTAINER_MAGIC or size > max_size:
        raise LbtpError("corrupt", "not a chunk, or larger than allowed")
    payload = memoryview(blob)[CONTAINER.size:]
    if zlib.crc32(payload) != crc:
        raise LbtpError("corrupt", "chunk checksum (CRC-32) does not match")
    if codec == RAW:
        data = bytes(payload)
    elif codec == ZLIB:
        d = zlib.decompressobj()
        try:
            data = d.decompress(payload, size + 1)
        except zlib.error as e:
            raise LbtpError("corrupt", f"chunk cannot be decompressed: {e}")
    else:
        raise LbtpError("corrupt", f"unknown chunk codec {codec}")
    if len(data) != size:
        raise LbtpError("corrupt", "chunk has another size than its header says")
    return data


def unpack_checked(blob, dig: bytes, max_size: int = CHUNK_SIZE) -> bytes:
    data = unpack(blob, max_size)
    if digest(data) != dig:
        raise LbtpError("corrupt", f"chunk {dig.hex()[:16]} does not match its SHA-256")
    return data


_zero_lock = threading.Lock()
_zero: Dict[int, bytes] = {}


def zero_digest(length: int) -> bytes:
    with _zero_lock:
        d = _zero.get(length)
        if d is None:
            if len(_zero) > 64:
                _zero.clear()
            d = _zero[length] = digest(bytes(length))
        return d


# --------------------------------------------------------------------------- connection string
def make_uri(address: str, port: int, token: str, secret: str, datastore: str, fingerprint: str) -> str:
    """lbtp://TOKEN:SECRET@ADDRESS:PORT/DATASTORE#FINGERPRINT - everything a host needs to connect."""
    host = f"[{address}]" if ":" in address else address
    return (f"lbtp://{quote(token, safe='')}:{quote(secret, safe='')}@{host}:{port}/{quote(datastore, safe='')}"
            f"#{fingerprint.replace(':', '').lower()}")


def parse_uri(uri: str) -> dict:
    try:
        u = urlsplit(uri.strip())
        fp = u.fragment.replace(":", "").lower()
        out = {"address": u.hostname or "", "port": u.port or DEFAULT_PORT, "token": unquote(u.username or ""),
               "secret": unquote(u.password or ""), "datastore": unquote(u.path.strip("/")), "fingerprint": fp}
    except ValueError:
        raise LbtpError("invalid", "not an LBTP connection key")
    if u.scheme != "lbtp" or not all(out.values()) or not re.match(r"^[0-9a-f]{64}$", fp):
        raise LbtpError("invalid", "not an LBTP connection key (lbtp://token:secret@address:port/datastore#fingerprint)")
    return out


def fingerprint_text(fp: str) -> str:
    h = fp.replace(":", "").upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


# --------------------------------------------------------------------------- transport
def _wait(sock, write: bool, timeout: Optional[float]) -> bool:
    if hasattr(select, "poll"):
        p = select.poll()
        p.register(sock, select.POLLOUT if write else select.POLLIN)
        return bool(p.poll(None if timeout is None else max(0, int(timeout * 1000))))
    r, w, x = select.select([] if write else [sock], [sock] if write else [], [sock] if write else [], timeout)
    return bool(r or w or x)


class Channel:
    """Frames over a (TLS) socket. One thread may receive while others send: an OpenSSL connection must not be
    used by two threads at once, so the socket is non-blocking and every call into it is short and locked."""

    SLICE = 65536

    def __init__(self, sock, timeout: float = 120):
        self.sock = sock
        self.timeout = timeout           # a peer that accepts or sends nothing for this long is gone
        sock.setblocking(False)
        self._io = threading.Lock()
        self._send = threading.Lock()
        self.closed = False
        self.sent = self.received = 0

    def _write(self, data) -> None:
        view = memoryview(data)
        pos = 0
        while pos < len(view):
            part = view[pos:pos + self.SLICE]
            write = True
            try:
                with self._io:
                    n = self.sock.send(part)
                pos += n
                self.sent += n
                continue
            except (ssl.SSLWantWriteError, BlockingIOError):
                pass
            except ssl.SSLWantReadError:
                write = False
            except (OSError, ValueError) as e:
                raise LbtpError("connection", f"connection lost: {e}")
            try:
                if not _wait(self.sock, write, self.timeout):
                    raise LbtpError("connection", "the other side does not accept data (timeout)")
            except (OSError, ValueError) as e:
                raise LbtpError("connection", f"connection lost: {e}")

    def read_exact(self, n: int, idle: Optional[float] = None) -> Optional[bytearray]:
        """n bytes; None if the connection was closed before the first one. idle: how long to wait for the first
        one (None: the normal timeout, negative: for ever)."""
        buf = bytearray(n)
        view = memoryview(buf)
        pos = 0
        while pos < n:
            write = False
            try:
                with self._io:
                    got = self.sock.recv_into(view[pos:])
                if got == 0:
                    if pos == 0:
                        return None
                    raise LbtpError("connection", "connection closed in the middle of a message")
                pos += got
                self.received += got
                continue
            except (ssl.SSLWantReadError, BlockingIOError):
                pass
            except ssl.SSLWantWriteError:
                write = True
            except (OSError, ValueError) as e:
                if pos == 0 and (self.closed or isinstance(e, (ssl.SSLEOFError, ssl.SSLZeroReturnError, ConnectionError))):
                    return None
                raise LbtpError("connection", f"connection lost: {e}")
            try:
                limit = self.timeout if pos or idle is None else (None if idle < 0 else idle)
                if not _wait(self.sock, write, limit):
                    raise LbtpError("connection", "no data from the other side (timeout)")
            except (OSError, ValueError) as e:
                if self.closed:
                    return None
                raise LbtpError("connection", f"connection lost: {e}")
        return buf

    def send_raw(self, data: bytes) -> None:
        with self._send:
            self._write(data)

    def send(self, ftype: int, rid: int, *parts) -> None:
        length = sum(len(p) for p in parts)
        if length > MAX_FRAME:
            raise LbtpError("protocol", "message too large")
        head = HEADER.pack(ftype, 0, 0, rid, length)
        with self._send:
            if length <= 65536:
                self._write(head + b"".join(bytes(p) for p in parts))
            else:
                self._write(head)
                for p in parts:
                    self._write(p)

    def send_json(self, ftype: int, rid: int, obj) -> None:
        self.send(ftype, rid, json.dumps(obj, separators=(",", ":")).encode())

    def recv(self, idle: Optional[float] = None) -> Optional[Tuple[int, int, bytearray]]:
        head = self.read_exact(HEADER.size, idle)
        if head is None:
            return None
        ftype, _flags, _res, rid, length = HEADER.unpack(head)
        if length > MAX_FRAME:
            raise LbtpError("protocol", "message too large")
        body = self.read_exact(length) if length else bytearray()
        if body is None:
            raise LbtpError("connection", "connection closed in the middle of a message")
        return ftype, rid, body

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def keepalive(sock) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def server_fingerprint(address: str, port: int, timeout: float = 10) -> str:
    """SHA-256 fingerprint of the certificate the server shows (to let the user compare and accept it)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((address, port), timeout) as raw, ctx.wrap_socket(raw) as s:
            return hashlib.sha256(s.getpeercert(True)).hexdigest()
    except (OSError, ssl.SSLError) as e:
        raise LbtpError("connection", f"cannot connect to {address}:{port}: {e}")


# --------------------------------------------------------------------------- client
class Client:
    def __init__(self, address: str, port: int, fingerprint: str, token: str, secret: str, client: str = "",
                 timeout: float = 120, connect_timeout: float = 10):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False               # the certificate is pinned by its fingerprint instead
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        want = fingerprint.replace(":", "").lower()
        raw = None
        try:
            raw = socket.create_connection((address, port), connect_timeout)
            keepalive(raw)
            sock = ctx.wrap_socket(raw)
        except (OSError, ssl.SSLError) as e:
            if raw is not None:
                raw.close()
            raise LbtpError("connection", f"cannot connect to the backup server {address}:{port}: {e}")
        if hashlib.sha256(sock.getpeercert(True)).hexdigest() != want:
            sock.close()
            raise LbtpError("fingerprint", f"the certificate of {address}:{port} is not the accepted one. If it was "
                                           "replaced on purpose, enter the new fingerprint in the server's settings")
        self.ch = Channel(sock, timeout)
        self._lock = threading.Lock()
        self._next = 1
        self._waiting: Dict[int, concurrent.futures.Future] = {}
        self._dead: Optional[LbtpError] = None
        try:
            self.ch.send_raw(PREAMBLE)
            self.ch.send_json(HELLO, 0, {"version": VERSION, "token": token, "secret": secret, "client": client})
            if self.ch.read_exact(len(PREAMBLE), 20) != PREAMBLE:
                raise LbtpError("protocol", f"{address}:{port} is not an LBTP/1 server")
            ans = self.ch.recv(30)
            if ans is None:
                raise LbtpError("connection", "the backup server closed the connection")
            self._raise(ans[0], ans[2])
            self.info = json.loads(bytes(ans[2]))
        except BaseException:
            self.ch.close()
            raise
        self._thread = threading.Thread(target=self._receive, name="lbtp-recv", daemon=True)
        self._thread.start()

    @staticmethod
    def _raise(ftype: int, body) -> None:
        if ftype == ERROR:
            try:
                e = json.loads(bytes(body))
            except ValueError:
                e = {}
            raise LbtpError(str(e.get("code", "internal")), str(e.get("message", "the backup server reported an error")))

    def _receive(self) -> None:
        err = LbtpError("connection", "connection to the backup server closed")
        try:
            while True:
                f = self.ch.recv(idle=-1)          # requests have their own time limits (_result)
                if f is None:
                    break
                ftype, rid, body = f
                with self._lock:
                    fut = self._waiting.pop(rid, None)
                if fut is None:
                    continue
                try:
                    self._raise(ftype, body)
                    fut.set_result((ftype, body))
                except LbtpError as e:
                    fut.set_exception(e)
        except LbtpError as e:
            err = e
        except Exception as e:  # noqa: BLE001
            err = LbtpError("internal", str(e))
        with self._lock:
            self._dead = err
            left, self._waiting = list(self._waiting.values()), {}
        for fut in left:
            fut.set_exception(err)

    def submit(self, ftype: int, *parts) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            if self._dead:
                raise self._dead
            rid = self._next
            self._next = self._next % 0xFFFFFFFE + 1
            self._waiting[rid] = fut
        try:
            self.ch.send(ftype, rid, *parts)
        except LbtpError:
            with self._lock:
                self._waiting.pop(rid, None)
            raise
        return fut

    def _result(self, fut, timeout: Optional[float]) -> Tuple[int, bytearray]:
        try:
            return fut.result(timeout or self.ch.timeout)
        except concurrent.futures.TimeoutError:
            raise LbtpError("connection", "the backup server did not answer in time")

    def call(self, op: str, timeout: Optional[float] = None, **args) -> dict:
        fut = self.submit(CALL, json.dumps({"op": op, **args}, separators=(",", ":")).encode())
        return json.loads(bytes(self._result(fut, timeout)[1]))

    # -- chunks
    def have(self, digests: List[bytes]) -> List[bool]:
        _, bits = self._result(self.submit(QUERY, b"".join(digests)), None)
        return [bool(bits[i // 8] >> (i % 8) & 1) for i in range(len(digests))]

    def put_chunk(self, dig: bytes, blob: bytes) -> None:
        self._result(self.submit(CHUNK, dig, blob), 600)

    def get_chunk(self, dig: bytes) -> bytearray:
        return self._result(self.submit(GET_CHUNK, dig), 600)[1]

    # -- blobs, indexes
    def put_blob(self, name: str, data: bytes) -> None:
        n = name.encode()
        self._result(self.submit(BLOB, struct.pack("!H", len(n)), n, pack(data)), 300)

    def get_blob(self, name: str) -> bytes:
        fut = self.submit(CALL, json.dumps({"op": "blob_read", "name": name}).encode())
        return unpack(self._result(fut, None)[1], MAX_FRAME)

    def put_index(self, name: str, kind: str, size: int, entries: List[Tuple[int, bytes]]) -> dict:
        no = self.call("index_open", name=name, kind=kind, size=size)["file"]
        for i in range(0, len(entries), INDEX_PAGE):
            page = b"".join(ENTRY.pack(end, d) for end, d in entries[i:i + INDEX_PAGE])
            self._result(self.submit(INDEX, struct.pack("!H", no), page), 300)
        return self.call("index_close", file=no, count=len(entries), timeout=300)

    def get_index(self, name: str) -> List[Tuple[int, bytes]]:
        out: List[Tuple[int, bytes]] = []
        while True:
            fut = self.submit(CALL, json.dumps({"op": "index_read", "name": name, "start": len(out),
                                                "count": INDEX_PAGE}).encode())
            page = list(ENTRY.iter_unpack(bytes(self._result(fut, 300)[1])))
            out += page
            if len(page) < INDEX_PAGE:
                return out

    def close(self) -> None:
        self.ch.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class BackupWriter:
    """Writes one snapshot. Hashing, asking, compressing and sending run in a few threads."""

    def __init__(self, client: Client, datastore: str, btype: str, bid: str, when: str, meta: dict,
                 workers: int = 6, cancelled: Optional[Callable[[], bool]] = None):
        self.c = client
        self.cancelled = cancelled or (lambda: False)
        self.started = time.time()
        self.stats = {"size": 0, "chunks": 0, "new_chunks": 0, "sent": 0, "zero": 0}
        self._lock = threading.Lock()
        self._done: set = set()                       # digests the server has in this session
        self._busy: Dict[bytes, concurrent.futures.Future] = {}
        self.workers = workers
        self.pool = concurrent.futures.ThreadPoolExecutor(workers, thread_name_prefix="lbtp")
        self.session = client.call("begin", datastore=datastore, type=btype, id=bid, time=when, meta=meta)

    def _chunk(self, data) -> bytes:
        if isinstance(data, int):                     # that many zero bytes
            dig, zero = zero_digest(data), True
        else:
            dig, zero = digest(data), False
        with self._lock:
            self.stats["chunks"] += 1
            n = data if zero else len(data)
            self.stats["size"] += n
            if zero:
                self.stats["zero"] += n
            if dig in self._done:
                return dig
            fut = self._busy.get(dig)
            first = fut is None
            if first:
                fut = self._busy[dig] = concurrent.futures.Future()
        if not first:                                 # the same content twice: wait until the first one is stored
            fut.result(900)
            return dig
        try:
            if not self.c.have([dig])[0]:
                blob = pack(bytes(data) if zero else data)
                self.c.put_chunk(dig, blob)
                with self._lock:
                    self.stats["new_chunks"] += 1
                    self.stats["sent"] += len(blob)
            with self._lock:
                self._done.add(dig)
                del self._busy[dig]
            fut.set_result(None)
        except BaseException as e:
            fut.set_exception(e)
            raise
        return dig

    def stream(self, name: str, kind: str, chunks: Iterable, on_progress: Optional[Callable[[int], None]] = None) -> dict:
        """chunks: bytes-like objects of at most CHUNK_SIZE, or an int for that many zero bytes, in order."""
        entries: List[Tuple[int, bytes]] = []
        ends: deque = deque()
        end = 0

        def take():
            e, fut = ends.popleft()
            entries.append((e, fut.result()))
            if on_progress:
                on_progress(e)
        try:
            for data in chunks:
                if self.cancelled():
                    raise LbtpError("cancelled", "cancelled")
                n = data if isinstance(data, int) else len(data)
                if n == 0:
                    continue
                if n > CHUNK_SIZE:
                    raise ValueError("chunk too large")
                end += n
                ends.append((end, self.pool.submit(self._chunk, data)))
                while len(ends) >= self.workers * 2 or (ends and ends[0][1].done()):
                    take()
            while ends:
                take()
        except BaseException:
            for _, f in ends:
                f.cancel()
            raise
        return self.c.put_index(name, kind, end, entries)

    def blob(self, name: str, data: bytes) -> None:
        self.c.put_blob(name, data)

    def finish(self) -> dict:
        self.pool.shutdown(wait=True)
        st = {**self.stats, "duration": round(time.time() - self.started, 1)}
        return self.c.call("finish", timeout=900, stats=st)

    def abort(self) -> None:
        self.pool.shutdown(wait=False)
        try:
            self.c.call("abort", timeout=30)
        except LbtpError:
            pass


class BackupReader:
    """Reads one snapshot."""

    def __init__(self, client: Client, datastore: str, btype: str, bid: str, when: str, workers: int = 6):
        self.c = client
        self.workers = workers
        self.manifest = client.call("open", datastore=datastore, type=btype, id=bid, time=when)

    def blob(self, name: str) -> bytes:
        return self.c.get_blob(name)

    def has(self, name: str) -> bool:
        return any(f["name"] == name for f in self.manifest["files"])

    def _get(self, dig: bytes, length: int) -> bytes:
        data = unpack_checked(self.c.get_chunk(dig), dig)
        if len(data) != length:
            raise LbtpError("corrupt", "a chunk has another length than the index says")
        return data

    def chunks(self, name: str) -> Iterator[Tuple[int, int, Optional[bytes]]]:
        """(offset, length, data) in order; data is None for zeros."""
        entries = self.c.get_index(name)
        pool = concurrent.futures.ThreadPoolExecutor(self.workers, thread_name_prefix="lbtp-get")
        todo: deque = deque()
        try:
            pos = 0
            for end, dig in entries:
                n = end - pos
                if n <= 0 or n > CHUNK_SIZE:
                    raise LbtpError("corrupt", "the index of the backup is invalid")
                todo.append((pos, n, None if dig == zero_digest(n) else pool.submit(self._get, dig, n)))
                pos = end
                while len(todo) >= self.workers * 2:
                    o, ln, f = todo.popleft()
                    yield o, ln, f.result() if f else None
            while todo:
                o, ln, f = todo.popleft()
                yield o, ln, f.result() if f else None
        finally:
            for _, _, f in todo:
                if f:
                    f.cancel()
            pool.shutdown(wait=False)
