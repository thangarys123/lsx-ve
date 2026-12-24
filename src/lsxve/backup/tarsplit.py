# SPDX-License-Identifier: GPL-2.0-only
"""Cuts a tar stream into chunks at the borders of its files.

With fixed cuts every added byte would shift all following chunks and nothing after it could be shared with the last
backup. Here a chunk ends where a file begins: which files is decided by their name only, so the cuts of two backups
of the same files are the same.
"""
from __future__ import annotations

import re
import zlib
from typing import Callable, Iterator, Tuple

BLOCK = 512
MIN_CHUNK, MAX_CHUNK = 1024 * 1024, 4 * 1024 * 1024
BIG_FILE = 1024 * 1024
RE_PID = re.compile(rb"GNUSparseFile\.\d+")


class TarError(Exception):
    pass


def _number(f: bytes) -> int:
    if f[0] & 0x80:                                 # GNU base-256
        return int.from_bytes(bytes([f[0] & 0x7F]) + f[1:], "big")
    s = f.split(b"\0", 1)[0].strip()
    try:
        return int(s, 8) if s else 0
    except ValueError:
        raise TarError("damaged tar stream (invalid header)")


def parse_header(h: bytes) -> Tuple[bytes, int, bytes]:
    """(name, size of the content, type) of a header block."""
    want = _number(h[148:156])
    if sum(h[:148]) + 256 + sum(h[156:]) != want:
        raise TarError("damaged tar stream (header checksum)")
    name = h[0:100].split(b"\0", 1)[0]
    if h[257:262] == b"ustar" and h[345]:
        name = h[345:500].split(b"\0", 1)[0] + b"/" + name
    return name, _number(h[124:136]), h[156:157]


def steady(h: bytes) -> bytes:
    """tar puts its process id into the header of sparse files (GNUSparseFile.<pid>; the real name is in the extended
    header). A fixed number instead: an unchanged file must give the same bytes in every backup."""
    if b"GNUSparseFile." not in h[:100] + h[345:500]:
        return h
    b = bytearray(h)
    for lo, hi in ((0, 100), (345, 500)):
        b[lo:hi] = RE_PID.sub(b"GNUSparseFile.0", h[lo:hi].split(b"\0", 1)[0]).ljust(hi - lo, b"\0")
    b[148:156] = b"%06o\0 " % (sum(b[:148]) + 256 + sum(b[156:]))
    return bytes(b)


def split(read: Callable[[int], bytes]) -> Iterator[bytes]:
    """read(n) returns up to n bytes, b"" at the end of the stream."""
    buf = bytearray()                               # not yet given out
    pending = b""                                   # read, not yet looked at

    def take(n: int) -> bytes:
        nonlocal pending
        parts, got = [pending[:n]], len(pending[:n])
        pending = pending[n:]
        while got < n:
            d = read(max(65536, n - got))
            if not d:
                break
            parts.append(d[:n - got])
            pending = d[n - got:]
            got += len(parts[-1])
        return b"".join(parts)

    extended = False                                # the header before was an extension of this one
    while True:
        h = take(BLOCK)
        if len(h) < BLOCK:
            if h.strip(b"\0"):
                raise TarError("the tar stream ended early")
            buf += h
            break
        if not h.strip(b"\0"):                      # end marker and padding: the rest is only zeros
            buf += h
            while True:
                d = take(65536)
                if not d:
                    break
                buf += d
                while len(buf) > MAX_CHUNK:
                    yield bytes(buf[:MAX_CHUNK])
                    del buf[:MAX_CHUNK]
            break
        parse_header(h)
        h = steady(h)
        name, size, typ = parse_header(h)
        if not extended and buf:
            big = typ in (b"0", b"\0") and size >= BIG_FILE
            if (big and len(buf) >= 65536) or (len(buf) >= MIN_CHUNK and zlib.crc32(name) & 3 == 0):
                yield bytes(buf)
                buf.clear()
        # x, g: pax headers; L, K: long names; they belong to the entry that follows
        extended = typ in (b"x", b"g", b"L", b"K")
        buf += h
        left = (size + BLOCK - 1) // BLOCK * BLOCK
        while True:
            while len(buf) >= MAX_CHUNK:
                yield bytes(buf[:MAX_CHUNK])
                del buf[:MAX_CHUNK]
            if not left:
                break
            d = take(min(left, MAX_CHUNK - len(buf)))
            if not d:
                raise TarError("the tar stream ended early")
            buf += d
            left -= len(d)
    while buf:
        yield bytes(buf[:MAX_CHUNK])
        del buf[:MAX_CHUNK]
