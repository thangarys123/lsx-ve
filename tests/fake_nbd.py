# SPDX-License-Identifier: GPL-2.0-only
"""A small NBD server for the tests, in the place of QEMU and qemu-nbd: exports kept in memory."""
import socket
import struct
import threading

BLOCK = 65536


class FakeNbd:
    def __init__(self, exports, structured=True, read_only=False, zeroes=True, ports=()):
        """exports: {name: bytearray}, or one bytearray for the export without a name"""
        self.exports = exports if isinstance(exports, dict) else {"": exports}
        self.structured, self.read_only, self.zeroes = structured, read_only, zeroes
        self.read_bytes = 0                 # bytes that were really read
        self.flushed = 0
        self.fail_at = None                 # offset at which a read reports an I/O error
        self.on_read = None
        self.s = socket.socket()
        for port in ports or (0,):
            try:
                self.s.bind(("127.0.0.1", port))
                break
            except OSError:
                continue
        self.s.listen(8)
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.s.close()

    def _accept(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            with c:
                self._client(c)
        except (OSError, EOFError):
            pass

    def _client(self, c):
        def rx(n):
            b = b""
            while len(b) < n:
                d = c.recv(n - len(b))
                if not d:
                    raise EOFError
                b += d
            return b

        def opt(o, rep, body=b""):
            c.sendall(struct.pack("!QIII", 0x3e889045565a9, o, rep, len(body)) + body)
        c.sendall(struct.pack("!QQH", 0x4e42444d41474943, 0x49484156454F5054, 3))
        rx(4)
        structured = meta = False
        while True:
            _, o, n = struct.unpack("!QII", rx(16))
            body = rx(n)
            if o == 8 and self.structured:
                structured = True
                opt(o, 1)
            elif o == 10 and structured:
                meta = True
                opt(o, 4, struct.pack("!I", 7) + b"base:allocation")
                opt(o, 1)
            elif o == 7:
                k = struct.unpack_from("!I", body)[0]
                data = self.exports.get(body[4:4 + k].decode())
                if data is None:
                    opt(o, 0x80000006, b"no such export")
                    continue
                flags = 1 | 4 | (2 if self.read_only else 0) | (64 if self.zeroes else 0)
                opt(o, 3, struct.pack("!HQH", 0, len(data), flags))
                opt(o, 1)
                break
            else:
                opt(o, 0x80000001)
        while True:
            _, _, cmd, cookie, off, n = struct.unpack("!IHHQQI", rx(28))
            done = struct.pack("!IIQ", 0x67446698, 0, cookie)
            if cmd == 0:
                if self.on_read:
                    self.on_read(off)
                if self.fail_at is not None and off <= self.fail_at < off + n:
                    msg = b"bad sector"
                    c.sendall(struct.pack("!IHHQI", 0x668e33ef, 1, 0x8001, cookie, 6 + len(msg)) + struct.pack("!IH", 5, len(msg)) + msg
                              if structured else struct.pack("!IIQ", 0x67446698, 5, cookie))
                    continue
                self.read_bytes += n
                d = data[off:off + n]
                if not structured:
                    c.sendall(done + d)
                    continue
                # like QEMU: the answer comes in parts, holes are only named
                pos = 0
                while pos < n:
                    k = min(BLOCK * 3, n - pos)
                    last = 1 if pos + k == n else 0
                    part = bytes(d[pos:pos + k])
                    if part.strip(b"\0"):
                        c.sendall(struct.pack("!IHHQI", 0x668e33ef, last, 1, cookie, 8 + k) + struct.pack("!Q", off + pos) + part)
                    else:
                        c.sendall(struct.pack("!IHHQI", 0x668e33ef, last, 2, cookie, 12) + struct.pack("!QI", off + pos, k))
                    pos += k
            elif cmd == 1:
                data[off:off + n] = rx(n)
                c.sendall(done)
            elif cmd == 6:
                data[off:off + n] = bytes(n)
                c.sendall(done)
            elif cmd == 3:
                self.flushed += 1
                c.sendall(done)
            elif cmd == 7 and meta:
                ext, pos = [], off
                while pos < off + n and len(ext) < 5:       # a server may describe less than it was asked for
                    z = not bytes(data[pos:pos + BLOCK]).strip(b"\0")
                    e = pos
                    while e < off + n and (not bytes(data[e:e + BLOCK]).strip(b"\0")) == z:
                        e += BLOCK
                    ext.append((min(e, off + n) - pos, 3 if z else 0))
                    pos = e
                body = struct.pack("!I", 7) + b"".join(struct.pack("!II", *x) for x in ext)
                c.sendall(struct.pack("!IHHQI", 0x668e33ef, 1, 5, cookie, len(body)) + body)
            elif cmd == 2:
                return
