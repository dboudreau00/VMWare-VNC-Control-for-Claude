"""A small RFB server for tests: a real handshake, real Raw updates, recorded input.

It speaks protocol 3.3, 3.7 or 3.8, security None or VNCAuth, honours
SetPixelFormat, splits each update into two rectangles, and by default
prefixes every update with a bell and a SetColourMapEntries message, so the
client's skipping of unrelated messages is exercised on every frame.

With vmware_quirk (the default) it behaves like VMware's server, measured on
Workstation 26: the first request on a connection is answered at once, and
every later request, full or incremental, only once the picture changed.
"""

import os
import select
import socket
import struct
import threading
import zlib

import vnc

STANDARD = (32, 24, 0, 1, 255, 255, 255, 16, 8, 0)


def encode_pixels(image, x, y, w, h, fmt):
    bpp, _depth, big, _true, rmax, gmax, bmax, rs, gs, bs = fmt
    bypp = bpp // 8
    order = "big" if big else "little"
    out = bytearray()
    for row in range(y, y + h):
        line = image[row]
        for col in range(x, x + w):
            r, g, b = line[col * 3], line[col * 3 + 1], line[col * 3 + 2]
            v = (((r * rmax // 255) << rs) | ((g * gmax // 255) << gs)
                 | ((b * bmax // 255) << bs))
            out += v.to_bytes(bypp, order)
    return bytes(out)


class FakeRfbServer:
    def __init__(self, width=64, height=48, version=b"RFB 003.008\n", password=None,
                 security=None, native_format=STANDARD, split_rects=True, noise=True,
                 port=0, vmware_quirk=True):
        self.vmware_quirk = vmware_quirk
        self.width, self.height = width, height
        self.version = version
        self.password = password
        self.security = security or ([2] if password else [1])
        self.native_format = native_format
        self.split_rects = split_rects
        self.noise = noise
        self.lock = threading.Lock()
        self.image = [bytearray(width * 3) for _ in range(height)]
        self.events = []
        self.pixel_formats = []
        self.encodings = []
        self.pending_resize = None
        self.connections = 0
        self.auth_failures = 0
        self.updates = 0
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", port))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self._stopped = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    # -- drawing ---------------------------------------------------------
    def fill(self, rgb):
        with self.lock:
            for row in self.image:
                row[:] = bytes(rgb) * self.width

    def rect(self, x, y, w, h, rgb):
        with self.lock:
            for row in self.image[y:y + h]:
                row[x * 3:(x + w) * 3] = bytes(rgb) * w

    def pattern(self):
        with self.lock:
            for y, row in enumerate(self.image):
                for x in range(self.width):
                    row[x * 3:x * 3 + 3] = bytes(((x * 7 + y) % 256, (y * 5) % 256,
                                                  (x * y) % 256))

    def rows(self):
        with self.lock:
            return [bytes(r) for r in self.image]

    def resize(self, w, h):
        with self.lock:
            self.width, self.height = w, h
            self.image = [bytearray(w * 3) for _ in range(h)]
            self.pending_resize = (w, h)

    def keys(self):
        return [e for e in self.events if e[0] == "key"]

    def pointers(self):
        return [e for e in self.events if e[0] == "pointer"]

    def close(self):
        self._stopped = True
        try:
            self.listener.close()
        except OSError:
            pass

    # -- protocol --------------------------------------------------------
    def _accept_loop(self):
        while not self._stopped:
            try:
                conn, _addr = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_safely, args=(conn,), daemon=True).start()

    def _serve_safely(self, conn):
        try:
            self._serve(conn)
        except (OSError, struct.error, ValueError):
            pass
        finally:
            conn.close()

    @staticmethod
    def _recv(conn, n):
        buf = b""
        while len(buf) < n:
            part = conn.recv(n - len(buf))
            if not part:
                raise ConnectionError("client closed")
            buf += part
        return buf

    def _serve(self, conn):
        self.connections += 1
        conn.sendall(self.version)
        minor = int(self._recv(conn, 12)[8:11])
        if minor == 3:
            sectype = self.security[0]
            conn.sendall(struct.pack(">I", sectype))
        else:
            conn.sendall(bytes([len(self.security)]) + bytes(self.security))
            sectype = self._recv(conn, 1)[0]
        if sectype == 2:
            challenge = os.urandom(16)
            conn.sendall(challenge)
            response = self._recv(conn, 16)
            key = (self.password or "").encode()[:8].ljust(8, b"\x00")
            expected = vnc._vnc_des(key, challenge[:8]) + vnc._vnc_des(key, challenge[8:])
            if response != expected:
                self.auth_failures += 1
                conn.sendall(struct.pack(">I", 1))
                if minor >= 8:
                    reason = b"authentication failure"
                    conn.sendall(struct.pack(">I", len(reason)) + reason)
                return
            conn.sendall(struct.pack(">I", 0))
        elif minor >= 8:
            conn.sendall(struct.pack(">I", 0))
        self._recv(conn, 1)                                   # ClientInit
        name = b"fake vmware"
        with self.lock:
            w, h = self.width, self.height
        conn.sendall(struct.pack(">HH", w, h)
                     + struct.pack(">BBBBHHHBBB3x", *self.native_format)
                     + struct.pack(">I", len(name)) + name)
        fmt = self.native_format
        first, pending, last_sent = True, False, None
        while True:
            if pending and self._changed_since(last_sent):
                last_sent = self._send_update(conn, fmt)
                pending = False
            if not select.select([conn], [], [], 0.02)[0]:
                continue
            msg = self._recv(conn, 1)[0]
            if msg == 0:
                self._recv(conn, 3)
                fmt = struct.unpack(">BBBBHHHBBB3x", self._recv(conn, 16))
                self.pixel_formats.append(fmt)
            elif msg == 2:
                self._recv(conn, 1)
                n = struct.unpack(">H", self._recv(conn, 2))[0]
                self.encodings = list(struct.unpack(">%di" % n, self._recv(conn, 4 * n)))
            elif msg == 3:
                incremental = self._recv(conn, 9)[0]
                answer_now = first or (not self.vmware_quirk and not incremental)
                if answer_now or self._changed_since(last_sent):
                    last_sent = self._send_update(conn, fmt)
                    first, pending = False, False
                else:
                    pending = True
            elif msg == 4:
                down, sym = struct.unpack(">B2xI", self._recv(conn, 7))
                self.events.append(("key", bool(down), sym))
            elif msg == 5:
                mask, x, y = struct.unpack(">BHH", self._recv(conn, 5))
                self.events.append(("pointer", mask, x, y))
            elif msg == 6:
                self._recv(conn, 3)
                self._recv(conn, struct.unpack(">I", self._recv(conn, 4))[0])
            else:
                return

    def _digest(self):
        return sum(zlib.crc32(r) for r in self.image) & 0xFFFFFFFF, self.width, self.height

    def _changed_since(self, last_sent):
        with self.lock:
            return self.pending_resize is not None or self._digest() != last_sent

    def _send_update(self, conn, fmt):
        """Send one update; returns the digest of what the client now has."""
        with self.lock:
            resize, self.pending_resize = self.pending_resize, None
            w, h = self.width, self.height
            image = [bytes(r) for r in self.image]
            sent = self._digest()
        self.updates += 1
        if resize and -223 in self.encodings:
            conn.sendall(struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, w, h, -223))
            return None
        prefix = b""
        if self.noise:
            prefix += b"\x02" + struct.pack(">BxHH", 1, 0, 1) + b"\x00" * 6
        rects = [(0, 0, w, h)]
        if self.split_rects and h >= 2:
            rects = [(0, 0, w, h // 2), (0, h // 2, w, h - h // 2)]
        body = b"".join(struct.pack(">HHHHi", x, y, rw, rh, 0)
                        + encode_pixels(image, x, y, rw, rh, fmt)
                        for x, y, rw, rh in rects)
        conn.sendall(prefix + struct.pack(">BxH", 0, len(rects)) + body)
        return sent
