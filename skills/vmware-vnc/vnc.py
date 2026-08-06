#!/usr/bin/env python3
"""Minimal RFB (VNC) client: send keystrokes to a VM, and capture its screen.

WHY THIS EXISTS
    `vmrun`'s guest operations run INSIDE the guest -- they need open-vm-tools
    alive and usually guest credentials. That rules out everything before
    userspace, and every guest whose tools are missing or broken. Common
    symptoms: "Anonymous guest operations are not allowed", checkToolsState
    returning "unknown", runScriptInGuest failing silently.

    VNC operates at the hypervisor's virtual keyboard and framebuffer, BELOW
    the guest OS. So it works at a bootloader menu, at an initramfs passphrase
    prompt, at a login screen, and inside an OS installer.

    It also gives real screenshots. `vmrun captureScreen` is a guest operation
    with the same limits, and a host-side window grab captures whatever window
    happens to be on top -- usually not the VM.

NO DEPENDENCIES ON PURPOSE. The RFB handshake and the two messages needed are
a few dozen lines; adding a package for this is a worse trade. PNG output is
zlib + struct.

SCOPE
    Enough RFB to be useful, not a general client: protocol 3.3/3.7/3.8,
    security types None(1) and VNCAuth(2), Raw encoding only. Raw is the one
    encoding every server must support, and at these resolutions a frame is a
    few MB -- fine for a test harness, useless for interactive use.

ENABLING IT (VM powered off; see SKILL.md for the traps)
    RemoteDisplay.vnc.enabled = "TRUE"
    RemoteDisplay.vnc.port = "5951"
    RemoteDisplay.vnc.password = "secret12"     # DES: 8 bytes MAX

USAGE
    export VNC_PASSWORD=secret12
    vnc.py --port 5951 info
    vnc.py --port 5951 screenshot out.png
    vnc.py --port 5951 type 'a passphrase' --enter
    vnc.py --port 5951 key Down Down Return
    vnc.py --port 5951 wait-change --timeout 180 --out changed.png
"""

import argparse
import os
import socket
import struct
import sys
import time
import zlib

# ---------------------------------------------------------------- X11 keysyms

KEYSYMS = {
    "BackSpace": 0xFF08, "Tab": 0xFF09, "Return": 0xFF0D, "Enter": 0xFF0D,
    "Escape": 0xFF1B, "Esc": 0xFF1B, "Delete": 0xFFFF,
    "Home": 0xFF50, "Left": 0xFF51, "Up": 0xFF52, "Right": 0xFF53,
    "Down": 0xFF54, "PageUp": 0xFF55, "PageDown": 0xFF56, "End": 0xFF57,
    "Insert": 0xFF63, "Space": 0x0020,
    "F1": 0xFFBE, "F2": 0xFFBF, "F3": 0xFFC0, "F4": 0xFFC1, "F5": 0xFFC2,
    "F6": 0xFFC3, "F7": 0xFFC4, "F8": 0xFFC5, "F9": 0xFFC6, "F10": 0xFFC7,
    "F11": 0xFFC8, "F12": 0xFFC9,
    "Shift_L": 0xFFE1, "Control_L": 0xFFE3, "Alt_L": 0xFFE9, "Super_L": 0xFFEB,
}


def char_keysym(ch):
    """X11 keysym for a printable character.

    Latin-1 maps to its own code point; everything else uses the Unicode
    range. Passphrases here are ASCII, but getting this wrong silently types
    the wrong character, which at a passphrase prompt is indistinguishable
    from a wrong passphrase -- so handle it properly rather than assume.
    """
    o = ord(ch)
    if 0x20 <= o <= 0xFF:
        return o
    return 0x01000000 + o


# ---------------------------------------------------------------- VNC DES

def _vnc_des(key8, block8):
    """DES-ECB with VNC's bit-reversed key, used only by VNCAuth.

    VNC reverses the bits of every key byte -- a documented quirk of the
    original implementation, not a variant of DES. Implemented here rather
    than pulling in a crypto package for eight bytes of challenge-response.
    This authenticates us to OUR OWN hypervisor on loopback; it is not
    protecting anything.
    """
    PC1 = [56,48,40,32,24,16,8,0,57,49,41,33,25,17,9,1,58,50,42,34,26,18,
           10,2,59,51,43,35,62,54,46,38,30,22,14,6,61,53,45,37,29,21,13,5,
           60,52,44,36,28,20,12,4,27,19,11,3]
    PC2 = [13,16,10,23,0,4,2,27,14,5,20,9,22,18,11,3,25,7,15,6,26,19,12,1,
           40,51,30,36,46,54,29,39,50,44,32,47,43,48,38,55,33,52,45,41,49,
           35,28,31]
    IP = [57,49,41,33,25,17,9,1,59,51,43,35,27,19,11,3,61,53,45,37,29,21,13,
          5,63,55,47,39,31,23,15,7,56,48,40,32,24,16,8,0,58,50,42,34,26,18,
          10,2,60,52,44,36,28,20,12,4,62,54,46,38,30,22,14,6]
    FP = [39,7,47,15,55,23,63,31,38,6,46,14,54,22,62,30,37,5,45,13,53,21,61,
          29,36,4,44,12,52,20,60,28,35,3,43,11,51,19,59,27,34,2,42,10,50,18,
          58,26,33,1,41,9,49,17,57,25,32,0,40,8,48,16,56,24]
    E = [31,0,1,2,3,4,3,4,5,6,7,8,7,8,9,10,11,12,11,12,13,14,15,16,15,16,17,
         18,19,20,19,20,21,22,23,24,23,24,25,26,27,28,27,28,29,30,31,0]
    P = [15,6,19,20,28,11,27,16,0,14,22,25,4,17,30,9,1,7,23,13,31,26,2,8,18,
         12,29,5,21,10,3,24]
    SBOX = [
     [14,4,13,1,2,15,11,8,3,10,6,12,5,9,0,7,0,15,7,4,14,2,13,1,10,6,12,11,9,5,3,8,
      4,1,14,8,13,6,2,11,15,12,9,7,3,10,5,0,15,12,8,2,4,9,1,7,5,11,3,14,10,0,6,13],
     [15,1,8,14,6,11,3,4,9,7,2,13,12,0,5,10,3,13,4,7,15,2,8,14,12,0,1,10,6,9,11,5,
      0,14,7,11,10,4,13,1,5,8,12,6,9,3,2,15,13,8,10,1,3,15,4,2,11,6,7,12,0,5,14,9],
     [10,0,9,14,6,3,15,5,1,13,12,7,11,4,2,8,13,7,0,9,3,4,6,10,2,8,5,14,12,11,15,1,
      13,6,4,9,8,15,3,0,11,1,2,12,5,10,14,7,1,10,13,0,6,9,8,7,4,15,14,3,11,5,2,12],
     [7,13,14,3,0,6,9,10,1,2,8,5,11,12,4,15,13,8,11,5,6,15,0,3,4,7,2,12,1,10,14,9,
      10,6,9,0,12,11,7,13,15,1,3,14,5,2,8,4,3,15,0,6,10,1,13,8,9,4,5,11,12,7,2,14],
     [2,12,4,1,7,10,11,6,8,5,3,15,13,0,14,9,14,11,2,12,4,7,13,1,5,0,15,10,3,9,8,6,
      4,2,1,11,10,13,7,8,15,9,12,5,6,3,0,14,11,8,12,7,1,14,2,13,6,15,0,9,10,4,5,3],
     [12,1,10,15,9,2,6,8,0,13,3,4,14,7,5,11,10,15,4,2,7,12,9,5,6,1,13,14,0,11,3,8,
      9,14,15,5,2,8,12,3,7,0,4,10,1,13,11,6,4,3,2,12,9,5,15,10,11,14,1,7,6,0,8,13],
     [4,11,2,14,15,0,8,13,3,12,9,7,5,10,6,1,13,0,11,7,4,9,1,10,14,3,5,12,2,15,8,6,
      1,4,11,13,12,3,7,14,10,15,6,8,0,5,9,2,6,11,13,8,1,4,10,7,9,5,0,15,14,2,3,12],
     [13,2,8,4,6,15,11,1,10,9,3,14,5,0,12,7,1,15,13,8,10,3,7,4,12,5,6,11,0,14,9,2,
      7,11,4,1,9,12,14,2,0,6,10,13,15,3,5,8,2,1,14,7,4,10,8,13,15,12,9,0,3,5,6,11]]
    ROT = [1,1,2,2,2,2,2,2,1,2,2,2,2,2,2,1]

    def bits(data):
        out = []
        for byte in data:
            for i in range(7, -1, -1):
                out.append((byte >> i) & 1)
        return out

    def unbits(b):
        return bytes(sum(b[i + j] << (7 - j) for j in range(8))
                     for i in range(0, len(b), 8))

    # VNC's bit reversal.
    key = bytes(int('{:08b}'.format(b)[::-1], 2) for b in key8)
    kb = bits(key)
    cd = [kb[i] for i in PC1]
    c, d = cd[:28], cd[28:]
    subkeys = []
    for r in ROT:
        c = c[r:] + c[:r]
        d = d[r:] + d[:r]
        subkeys.append([(c + d)[i] for i in PC2])

    b = bits(block8)
    b = [b[i] for i in IP]
    L, R = b[:32], b[32:]
    for k in subkeys:
        er = [R[i] for i in E]
        x = [er[i] ^ k[i] for i in range(48)]
        s_out = []
        for i in range(8):
            six = x[i * 6:(i + 1) * 6]
            row = (six[0] << 1) | six[5]
            col = (six[1] << 3) | (six[2] << 2) | (six[3] << 1) | six[4]
            val = SBOX[i][row * 16 + col]
            s_out += [(val >> 3) & 1, (val >> 2) & 1, (val >> 1) & 1, val & 1]
        f = [s_out[i] for i in P]
        L, R = R, [L[i] ^ f[i] for i in range(32)]
    out = R + L
    return unbits([out[i] for i in FP])


# ---------------------------------------------------------------- PNG

def write_png(path, width, height, rgb_rows):
    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6))
           + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


# ---------------------------------------------------------------- client

class Vnc:
    def __init__(self, host="127.0.0.1", port=5901, password=None, timeout=20):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.password = password
        self._handshake()

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            part = self.sock.recv(n - len(buf))
            if not part:
                raise IOError("connection closed after %d of %d bytes" % (len(buf), n))
            buf += part
        return buf

    def _handshake(self):
        ver = self._recv(12)
        if not ver.startswith(b"RFB "):
            raise IOError("not an RFB server: %r" % ver)
        major, minor = int(ver[4:7]), int(ver[8:11])
        use = b"RFB 003.008\n" if (major, minor) >= (3, 8) else (
            b"RFB 003.007\n" if (major, minor) >= (3, 7) else b"RFB 003.003\n")
        self.sock.sendall(use)
        self.version = (major, minor)

        if use == b"RFB 003.003\n":
            sectype = struct.unpack(">I", self._recv(4))[0]
        else:
            n = self._recv(1)[0]
            if n == 0:
                reason = self._recv(struct.unpack(">I", self._recv(4))[0])
                raise IOError("server refused: %s" % reason.decode("utf-8", "replace"))
            types = self._recv(n)
            sectype = 1 if 1 in types else (2 if 2 in types else types[0])
            self.sock.sendall(bytes([sectype]))

        if sectype == 2:
            if not self.password:
                raise IOError("server requires VNC auth but no password was given "
                              "(set RemoteDisplay.vnc.password in the .vmx and VNC_PASSWORD here)")
            challenge = self._recv(16)
            key = (self.password.encode()[:8]).ljust(8, b"\x00")
            resp = _vnc_des(key, challenge[:8]) + _vnc_des(key, challenge[8:])
            self.sock.sendall(resp)
        elif sectype != 1:
            raise IOError("unsupported security type %d" % sectype)

        if sectype == 2 or self.version >= (3, 8):
            res = struct.unpack(">I", self._recv(4))[0]
            if res != 0:
                raise IOError("authentication failed (SecurityResult=%d)" % res)

        self.sock.sendall(b"\x01")           # ClientInit, shared
        # ServerInit is exactly 24 bytes: width(2) height(2) PIXEL_FORMAT(16)
        # name-length(4). The PIXEL_FORMAT trailer is 3 bytes of padding, and
        # the name length is ALREADY in this buffer -- reading it again off the
        # socket eats the first four bytes of the desktop name and desynchs
        # every message after it.
        init = self._recv(24)
        self.width, self.height = struct.unpack(">HH", init[:4])
        (self.bpp, self.depth, self.big_endian, self.true_colour,
         self.rmax, self.gmax, self.bmax,
         self.rshift, self.gshift, self.bshift) = struct.unpack(">BBBBHHHBBB3x", init[4:20])
        namelen = struct.unpack(">I", init[20:24])[0]
        self.name = self._recv(namelen).decode("utf-8", "replace") if namelen else ""

    # -- input ---------------------------------------------------------
    def key(self, keysym, down):
        self.sock.sendall(struct.pack(">BBHI", 4, 1 if down else 0, 0, keysym))

    def tap(self, keysym, delay=0.02):
        self.key(keysym, True)
        time.sleep(delay)
        self.key(keysym, False)
        time.sleep(delay)

    def type_text(self, text, delay=0.03):
        """Type a string. Shift is pressed explicitly for upper-case symbols.

        Not instantaneous on purpose: a bootloader or an initramfs prompt is a
        polling reader, and blasting a passphrase at wire speed drops
        characters. A dropped character at a passphrase prompt is
        indistinguishable from a wrong passphrase.
        """
        for ch in text:
            need_shift = ch.isupper() or ch in '~!@#$%^&*()_+{}|:"<>?'
            if need_shift:
                self.key(KEYSYMS["Shift_L"], True)
            self.tap(char_keysym(ch), delay=delay / 2)
            if need_shift:
                self.key(KEYSYMS["Shift_L"], False)
            time.sleep(delay)

    # -- output --------------------------------------------------------
    def framebuffer(self):
        """One full-screen Raw update as (width, height, [rgb rows])."""
        self.sock.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        while True:
            msg = self._recv(1)[0]
            if msg == 0:
                break
            elif msg == 1:                                  # SetColourMapEntries
                # padding(1) first-colour(2) number-of-colours(2), then 6
                # bytes per colour.
                hdr = self._recv(5)
                n = struct.unpack(">H", hdr[3:5])[0]
                self._recv(n * 6)
            elif msg == 2:                                  # bell
                pass
            elif msg == 3:                                  # cut text
                self._recv(3)
                n = struct.unpack(">I", self._recv(4))[0]
                self._recv(n)
            else:
                raise IOError("unexpected server message %d" % msg)

        self._recv(1)
        nrect = struct.unpack(">H", self._recv(2))[0]
        bypp = self.bpp // 8
        rows = [bytearray(self.width * 3) for _ in range(self.height)]
        for _ in range(nrect):
            x, y, w, h, enc = struct.unpack(">HHHHi", self._recv(12))
            if enc != 0:
                raise IOError("server used encoding %d; only Raw(0) is implemented" % enc)
            data = self._recv(w * h * bypp)
            for row in range(h):
                base = row * w * bypp
                out = rows[y + row]
                for col in range(w):
                    px = data[base + col * bypp: base + (col + 1) * bypp]
                    v = int.from_bytes(px, "big" if self.big_endian else "little")
                    r = ((v >> self.rshift) & self.rmax) * 255 // self.rmax
                    g = ((v >> self.gshift) & self.gmax) * 255 // self.gmax
                    b = ((v >> self.bshift) & self.bmax) * 255 // self.bmax
                    o = (x + col) * 3
                    out[o], out[o + 1], out[o + 2] = r, g, b
        return self.width, self.height, [bytes(r) for r in rows]

    def screenshot(self, path):
        w, h, rows = self.framebuffer()
        write_png(path, w, h, rows)
        return w, h, sum(zlib.crc32(r) for r in rows) & 0xFFFFFFFF

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="Send keys to / capture a VMware VM over VNC")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5901)
    ap.add_argument("--password",
                    default=os.environ.get("VNC_PASSWORD")
                    or os.environ.get("VEILMINT_VNC_PASSWORD"))
    ap.add_argument("--timeout", type=float, default=20)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("screenshot"); p.add_argument("out")
    p = sub.add_parser("type")
    p.add_argument("text"); p.add_argument("--enter", action="store_true")
    p.add_argument("--delay", type=float, default=0.03)
    p = sub.add_parser("key"); p.add_argument("names", nargs="+")
    p = sub.add_parser("info")
    p = sub.add_parser("wait-change")
    p.add_argument("--timeout", dest="wtimeout", type=float, default=120)
    p.add_argument("--interval", type=float, default=3)
    p.add_argument("--out")

    a = ap.parse_args()
    try:
        v = Vnc(a.host, a.port, a.password, a.timeout)
    except Exception as exc:
        print("vnc: cannot connect to %s:%d: %s" % (a.host, a.port, exc), file=sys.stderr)
        return 2

    try:
        if a.cmd == "info":
            print("rfb        : %d.%d" % v.version)
            print("framebuffer: %dx%d" % (v.width, v.height))
            print("pixel      : %d bpp, depth %d, truecolour=%d" % (v.bpp, v.depth, v.true_colour))
        elif a.cmd == "screenshot":
            w, h, digest = v.screenshot(a.out)
            print("%s %dx%d digest=%08x" % (a.out, w, h, digest))
        elif a.cmd == "type":
            v.type_text(a.text, delay=a.delay)
            if a.enter:
                time.sleep(0.15)
                v.tap(KEYSYMS["Return"])
            print("typed %d char(s)%s" % (len(a.text), " + Return" if a.enter else ""))
        elif a.cmd == "key":
            for name in a.names:
                ks = KEYSYMS.get(name)
                if ks is None and len(name) == 1:
                    ks = char_keysym(name)
                if ks is None:
                    print("vnc: unknown key %r" % name, file=sys.stderr)
                    return 2
                v.tap(ks)
            print("sent %d key(s)" % len(a.names))
        elif a.cmd == "wait-change":
            _, _, base = v.screenshot(os.devnull if not a.out else a.out + ".before.png")
            deadline = time.time() + a.wtimeout
            while time.time() < deadline:
                time.sleep(a.interval)
                w, h, cur = v.screenshot(a.out or os.devnull)
                if cur != base:
                    print("changed after %.0fs (digest %08x -> %08x)"
                          % (a.wtimeout - (deadline - time.time()), base, cur))
                    return 0
            print("no change within %.0fs (digest %08x)" % (a.wtimeout, base))
            return 1
    finally:
        v.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
