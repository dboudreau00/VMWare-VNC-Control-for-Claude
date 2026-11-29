#!/usr/bin/env python3
"""Minimal RFB (VNC) client: drive a VM's keyboard and mouse, capture its screen.

WHY THIS EXISTS
    `vmrun`'s guest operations run INSIDE the guest -- they need open-vm-tools
    alive and usually guest credentials. That rules out everything before
    userspace, and every guest whose tools are missing or broken. Common
    symptoms: "Anonymous guest operations are not allowed", checkToolsState
    returning "unknown", runScriptInGuest failing silently.

    VNC operates at the hypervisor's virtual keyboard, mouse and framebuffer,
    BELOW the guest OS. So it works at a firmware menu, at a bootloader, at an
    initramfs passphrase prompt, at a login screen, and inside an OS installer.

    It also gives real screenshots. `vmrun captureScreen` is a guest operation
    with the same limits, and a host-side window grab captures whatever window
    happens to be on top -- usually not the VM.

NO DEPENDENCIES ON PURPOSE. The RFB handshake and the handful of messages
needed are a few dozen lines; adding a package for this is a worse trade. PNG
output and input are zlib + struct.

SCOPE
    Enough RFB to be useful, not a general client: protocol 3.3/3.7/3.8,
    security types None(1) and VNCAuth(2), Raw encoding plus the DesktopSize
    pseudo-encoding, so a guest that changes resolution mid-session is
    followed. The client asks for 32-bit little-endian pixels, which convert
    to RGB with slice copies instead of a per-pixel Python loop.

ENABLING IT (VM powered off; see SKILL.md for the traps)
    vmx.py vnc VM.vmx --port 5951 --generate-password vnc-password.txt
    or by hand, never by appending blindly:
    RemoteDisplay.vnc.enabled = "TRUE"
    RemoteDisplay.vnc.port = "5951"
    RemoteDisplay.vnc.password = "secret12"     # DES: 8 bytes MAX
    RemoteDisplay.vnc.ip = "127.0.0.1"

USAGE
    vnc.py --vmx VM.vmx info                  # port, address, password from the .vmx
    vnc.py --port 5951 --password-file pw.txt screenshot out.png
    vnc.py --port 5951 screenshot out.png --max-width 1024 --region 0,0,800,600
    vnc.py --port 5951 type 'a passphrase' --enter
    vnc.py --port 5951 type --file passphrase.txt --enter      # never echoed
    vnc.py --port 5951 key Down Down Return
    vnc.py --port 5951 key Control_L+Alt_L+Delete Super_L+r
    vnc.py --port 5951 click 640 400 [--button right] [--double]
    vnc.py --port 5951 wait-change --timeout 180 --out changed.png
    vnc.py --port 5951 wait-stable --quiet 10 --timeout 900
    vnc.py --port 5951 wait-match login.png --at 412,300 --timeout 900
    vnc.py --port 5951 record frames/ --interval 5 --duration 1800

EXIT CODES
    0 ok, 1 timed out or no match, 2 usage or connection error,
    3 refused (the VM is protected).
"""

import argparse
import datetime
import os
import re
import select
import socket
import struct
import sys
import time
import zlib

__version__ = "2.0.0"

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3


# ---- shared: protected VMs (keep identical in vnc.py, vmx.py, vmctl.py) ----
PROTECT_ENV = "VMWARE_PROTECTED_VMS"
PROTECT_FILE = os.path.join(os.path.expanduser("~"), ".config",
                            "vmware-vnc-control", "protected-vms.txt")


class Refused(Exception):
    """The VM is protected, running, or otherwise off limits for this call."""


def _norm_path(path):
    return os.path.normcase(os.path.abspath(os.path.expanduser(path)))


def protected_entries():
    """Paths (a .vmx file or a folder of VMs) the owner marked off limits.

    Fails closed: a protect file that exists but cannot be read raises
    Refused, because treating it as empty would unprotect everything on it.
    """
    entries = [p for p in os.environ.get(PROTECT_ENV, "").split(os.pathsep)
               if p.strip()]
    path = os.environ.get(PROTECT_ENV + "_FILE", PROTECT_FILE)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8-sig") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        entries.append(line)
        except OSError as exc:
            raise Refused("cannot read the protected-VM list %s (%s); "
                          "refusing to act" % (path, exc))
    return [_norm_path(e.strip().strip('"')) for e in entries]


def is_protected(vmx_path):
    target = _norm_path(vmx_path)
    for entry in protected_entries():
        if target == entry or target.startswith(entry.rstrip("\\/") + os.sep):
            return True
    return False


def ensure_not_protected(vmx_path):
    if is_protected(vmx_path):
        raise Refused("%s is on the protected-VM list (%s, %s); this tool "
                      "will not touch it" % (vmx_path, PROTECT_ENV, PROTECT_FILE))


def read_vmx_values(path):
    """Minimal .vmx reader: {lower-cased key: decoded value}; the last key wins."""
    with open(path, "rb") as fh:
        raw = fh.read()
    enc = "utf-8-sig"
    m = re.search(rb'^[ \t]*\.encoding[ \t]*=[ \t]*"([^"\r\n]+)"', raw, re.M)
    if m:
        enc = m.group(1).decode("ascii", "replace")
    try:
        text = raw.decode(enc)
    except (LookupError, UnicodeDecodeError):
        text = raw.decode("latin-1")
    values = {}
    for line in re.split(r"\r?\n", text):
        m = re.match(r'\s*([^#=\s][^=]*?)\s*=\s*"(.*)"\s*$', line)
        if m:
            values[m.group(1).lower()] = re.sub(
                r"\|([0-9A-Fa-f]{2})", lambda h: chr(int(h.group(1), 16)),
                m.group(2))
    return values


def protected_vnc_ports():
    """VNC ports of protected VMs, so a bare --port cannot reach one."""
    ports = set()
    for entry in protected_entries():
        candidates = []
        if os.path.isdir(entry):
            for root, _dirs, files in os.walk(entry):
                candidates += [os.path.join(root, f) for f in files
                               if f.lower().endswith(".vmx")]
        elif os.path.isfile(entry):
            candidates.append(entry)
        for vmx in candidates:
            try:
                values = read_vmx_values(vmx)
            except OSError:
                continue
            if values.get("remotedisplay.vnc.enabled", "").upper() == "TRUE":
                try:
                    ports.add(int(values.get("remotedisplay.vnc.port", "5900")))
                except ValueError:
                    pass
    return ports
# ---- end shared: protected VMs ----


class VncError(IOError):
    """A protocol-level failure: not RFB, authentication refused, and so on.

    A subclass of IOError (OSError), so callers that already catch OSError
    keep working, but distinct from a refused connection, which is retried.
    """


# ---------------------------------------------------------------- X11 keysyms

KEYSYMS = {
    "BackSpace": 0xFF08, "Tab": 0xFF09, "Return": 0xFF0D, "Enter": 0xFF0D,
    "Escape": 0xFF1B, "Esc": 0xFF1B, "Delete": 0xFFFF,
    "Home": 0xFF50, "Left": 0xFF51, "Up": 0xFF52, "Right": 0xFF53,
    "Down": 0xFF54, "PageUp": 0xFF55, "PageDown": 0xFF56, "End": 0xFF57,
    "Page_Up": 0xFF55, "Page_Down": 0xFF56, "Prior": 0xFF55, "Next": 0xFF56,
    "Insert": 0xFF63, "Space": 0x0020, "space": 0x0020,
    "Menu": 0xFF67, "Print": 0xFF61, "Pause": 0xFF13, "Scroll_Lock": 0xFF14,
    "Sys_Req": 0xFF15, "Caps_Lock": 0xFFE5, "Num_Lock": 0xFF7F,
    "Shift_L": 0xFFE1, "Shift_R": 0xFFE2, "Control_L": 0xFFE3, "Control_R": 0xFFE4,
    "Meta_L": 0xFFE7, "Meta_R": 0xFFE8, "Alt_L": 0xFFE9, "Alt_R": 0xFFEA,
    "Super_L": 0xFFEB, "Super_R": 0xFFEC, "ISO_Level3_Shift": 0xFE03,
    "KP_Enter": 0xFF8D, "KP_Multiply": 0xFFAA, "KP_Add": 0xFFAB,
    "KP_Subtract": 0xFFAD, "KP_Decimal": 0xFFAE, "KP_Divide": 0xFFAF,
}
KEYSYMS.update({"F%d" % n: 0xFFBE + n - 1 for n in range(1, 25)})
KEYSYMS.update({"KP_%d" % n: 0xFFB0 + n for n in range(10)})

ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "del": "Delete", "delete": "Delete",
    "ins": "Insert", "insert": "Insert", "home": "Home", "end": "End",
    "pgup": "Page_Up", "pageup": "Page_Up", "pgdn": "Page_Down",
    "pagedown": "Page_Down", "up": "Up", "down": "Down", "left": "Left",
    "right": "Right", "space": "space", "ctrl": "Control_L", "control": "Control_L",
    "shift": "Shift_L", "alt": "Alt_L", "altgr": "ISO_Level3_Shift",
    "win": "Super_L", "super": "Super_L", "meta": "Super_L", "cmd": "Super_L",
    "menu": "Menu", "print": "Print", "prtsc": "Print", "printscreen": "Print",
    "pause": "Pause", "capslock": "Caps_Lock", "numlock": "Num_Lock",
    "scrolllock": "Scroll_Lock", "plus": "+",
}

SHIFTED = '~!@#$%^&*()_+{}|:"<>?'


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


def keysym(name):
    """Keysym for a key name, an alias such as 'ctrl', a character, or 0xNNNN."""
    if name in KEYSYMS:
        return KEYSYMS[name]
    if len(name) == 1:
        return char_keysym(name)
    low = name.lower()
    if low in ALIASES:
        return keysym(ALIASES[low])
    for key, value in KEYSYMS.items():
        if key.lower() == low:
            return value
    if re.match(r"^0x[0-9a-fA-F]{1,8}$", name):
        return int(name, 16)
    raise KeyError(name)


def parse_chord(chord):
    """'Control_L+Alt_L+Delete' -> keysyms; a lone '+' is the plus key."""
    if chord == "+":
        return [keysym("+")]
    parts = chord.split("+")
    if any(not p for p in parts):
        raise KeyError("%s (write the plus key as 'plus' inside a chord)" % chord)
    return [keysym(p) for p in parts]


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


# ---------------------------------------------------------------- images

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


def _unfilter(ftype, line, prev, bpp):
    if ftype == 0:
        return
    n = len(line)
    if ftype == 1:
        for i in range(bpp, n):
            line[i] = (line[i] + line[i - bpp]) & 0xFF
    elif ftype == 2:
        for i in range(n):
            line[i] = (line[i] + prev[i]) & 0xFF
    elif ftype == 3:
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:
        for i in range(n):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
            line[i] = (line[i] + pred) & 0xFF
    else:
        raise ValueError("bad PNG filter type %d" % ftype)


def read_png(path):
    """(width, height, [rgb rows]) for an 8-bit non-interlaced PNG."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("%s is not a PNG" % path)
    pos, idat, header = 8, [], None
    while pos + 8 <= len(data):
        length, tag = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if not header:
        raise ValueError("%s has no IHDR chunk" % path)
    width, height, depth, ctype, _comp, _filt, interlace = header
    if depth != 8 or ctype not in (0, 2, 4, 6) or interlace:
        raise ValueError("%s: only 8-bit, non-interlaced grey, RGB or RGBA PNGs "
                         "are supported" % path)
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride = width * channels
    rows, prev, pos = [], bytearray(stride), 0
    for _ in range(height):
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        _unfilter(raw[pos], line, prev, channels)
        pos += 1 + stride
        prev = line
        if ctype == 2:
            rows.append(bytes(line))
            continue
        rgb = bytearray(width * 3)
        if ctype == 6:
            rgb[0::3], rgb[1::3], rgb[2::3] = line[0::4], line[1::4], line[2::4]
        else:
            grey = line[0::channels]
            rgb[0::3], rgb[1::3], rgb[2::3] = grey, grey, grey
        rows.append(bytes(rgb))
    return width, height, rows


def digest_rows(rows):
    """The frame digest the CLI prints: changes when any pixel changes."""
    return sum(zlib.crc32(r) for r in rows) & 0xFFFFFFFF


def crop_rows(rows, region):
    x, y, w, h = region
    return [row[x * 3:(x + w) * 3] for row in rows[y:y + h]]


def downscale(rows, step):
    """Nearest-neighbour shrink by an integer step, with slice copies."""
    if step <= 1:
        return rows
    out = []
    for row in rows[::step]:
        r, g, b = row[0::3][::step], row[1::3][::step], row[2::3][::step]
        small = bytearray(len(r) * 3)
        small[0::3], small[1::3], small[2::3] = r, g, b
        out.append(bytes(small))
    return out


def diff_fraction(rows, ref_rows, channel_tolerance=24):
    """Share of pixels where any channel differs by more than the tolerance."""
    total = differing = 0
    for row, ref in zip(rows, ref_rows):
        total += len(ref) // 3
        if row == ref:
            continue
        for i in range(0, min(len(row), len(ref)), 3):
            if (abs(row[i] - ref[i]) > channel_tolerance
                    or abs(row[i + 1] - ref[i + 1]) > channel_tolerance
                    or abs(row[i + 2] - ref[i + 2]) > channel_tolerance):
                differing += 1
    return differing / total if total else 1.0


# ---------------------------------------------------------------- client

class Vnc:
    """One RFB session.

    VMware's server answers the FIRST full-frame request on a connection,
    then answers later requests only when the screen has changed, full or
    not. So after the first frame this client keeps one incremental request
    outstanding, treats silence as "nothing changed", and patches its own
    copy of the framebuffer from whatever arrives. Asking twice for a full
    frame on one connection would otherwise hang on a static screen.
    """

    def __init__(self, host="127.0.0.1", port=5901, password=None, timeout=20,
                 shared=True):
        self.host, self.port, self.timeout = host, port, timeout
        self.password = password
        self.shared = shared
        self._connect()

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self.resized = False
        self._have_frame = False
        self._pending = False
        try:
            self._handshake()
            self._set_pixel_format()
            self._set_encodings()
        except BaseException:
            self.close()
            raise
        self._new_framebuffer()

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
            raise VncError("not an RFB server: %r" % ver)
        major, minor = int(ver[4:7]), int(ver[8:11])
        use = b"RFB 003.008\n" if (major, minor) >= (3, 8) else (
            b"RFB 003.007\n" if (major, minor) >= (3, 7) else b"RFB 003.003\n")
        self.sock.sendall(use)
        self.version = (major, minor)

        if use == b"RFB 003.003\n":
            sectype = struct.unpack(">I", self._recv(4))[0]
            if sectype == 0:
                reason = self._recv(struct.unpack(">I", self._recv(4))[0])
                raise VncError("server refused: %s" % reason.decode("utf-8", "replace"))
        else:
            n = self._recv(1)[0]
            if n == 0:
                reason = self._recv(struct.unpack(">I", self._recv(4))[0])
                raise VncError("server refused: %s" % reason.decode("utf-8", "replace"))
            types = self._recv(n)
            sectype = 1 if 1 in types else (2 if 2 in types else types[0])
            self.sock.sendall(bytes([sectype]))

        if sectype == 2:
            if not self.password:
                raise VncError("server requires VNC auth but no password was given "
                               "(use --vmx, --password-file, or VNC_PASSWORD)")
            challenge = self._recv(16)
            key = (self.password.encode()[:8]).ljust(8, b"\x00")
            resp = _vnc_des(key, challenge[:8]) + _vnc_des(key, challenge[8:])
            self.sock.sendall(resp)
        elif sectype != 1:
            raise VncError("unsupported security type %d" % sectype)

        if sectype == 2 or self.version >= (3, 8):
            res = struct.unpack(">I", self._recv(4))[0]
            if res != 0:
                raise VncError("authentication failed (SecurityResult=%d)" % res)

        self.sock.sendall(b"\x01" if self.shared else b"\x00")   # ClientInit
        # ServerInit is exactly 24 bytes: width(2) height(2) PIXEL_FORMAT(16)
        # name-length(4). The PIXEL_FORMAT trailer is 3 bytes of padding, and
        # the name length is ALREADY in this buffer -- reading it again off the
        # socket eats the first four bytes of the desktop name and desynchs
        # every message after it.
        init = self._recv(24)
        self.width, self.height = struct.unpack(">HH", init[:4])
        self.server_format = struct.unpack(">BBBBHHHBBB3x", init[4:20])
        (self.bpp, self.depth, self.big_endian, self.true_colour,
         self.rmax, self.gmax, self.bmax,
         self.rshift, self.gshift, self.bshift) = self.server_format
        namelen = struct.unpack(">I", init[20:24])[0]
        self.name = self._recv(namelen).decode("utf-8", "replace") if namelen else ""

    def _set_pixel_format(self):
        """Ask for 32bpp little-endian true colour, R at bit 16, G 8, B 0.

        The server must honour SetPixelFormat, and in this layout each pixel
        is the bytes B, G, R, pad, so a whole row converts with slice copies.
        """
        fmt = (32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        self.sock.sendall(b"\x00\x00\x00\x00" + struct.pack(">BBBBHHHBBB3x", *fmt))
        (self.bpp, self.depth, self.big_endian, self.true_colour,
         self.rmax, self.gmax, self.bmax,
         self.rshift, self.gshift, self.bshift) = fmt

    def _set_encodings(self):
        encodings = (0, -223)   # Raw, then the DesktopSize pseudo-encoding
        self.sock.sendall(struct.pack(">BxH", 2, len(encodings))
                          + b"".join(struct.pack(">i", e) for e in encodings))

    def _new_framebuffer(self):
        self.fb = [bytearray(self.width * 3) for _ in range(self.height)]

    # -- input ---------------------------------------------------------
    def key(self, keysym, down):
        self.sock.sendall(struct.pack(">BBHI", 4, 1 if down else 0, 0, keysym))

    def tap(self, keysym, delay=0.02):
        self.key(keysym, True)
        time.sleep(delay)
        self.key(keysym, False)
        time.sleep(delay)

    def chord(self, keysyms, hold=0.05):
        """Press keys in order, then release them in reverse (Ctrl+Alt+Del)."""
        for ks in keysyms:
            self.key(ks, True)
            time.sleep(hold)
        for ks in reversed(keysyms):
            self.key(ks, False)
            time.sleep(hold)

    def type_text(self, text, delay=0.03):
        """Type a string. Shift is pressed explicitly for upper-case symbols.

        Not instantaneous on purpose: a bootloader or an initramfs prompt is a
        polling reader, and blasting a passphrase at wire speed drops
        characters. A dropped character at a passphrase prompt is
        indistinguishable from a wrong passphrase.
        """
        for ch in text:
            if ch in "\r\n":
                self.tap(KEYSYMS["Return"], delay=delay / 2)
                time.sleep(delay)
                continue
            if ch == "\t":
                self.tap(KEYSYMS["Tab"], delay=delay / 2)
                time.sleep(delay)
                continue
            need_shift = ch.isupper() or ch in SHIFTED
            if need_shift:
                self.key(KEYSYMS["Shift_L"], True)
            self.tap(char_keysym(ch), delay=delay / 2)
            if need_shift:
                self.key(KEYSYMS["Shift_L"], False)
            time.sleep(delay)

    def pointer(self, x, y, buttons=0):
        """PointerEvent: absolute position plus a button mask (bit 0 = left)."""
        x = max(0, min(int(x), self.width - 1))
        y = max(0, min(int(y), self.height - 1))
        self.sock.sendall(struct.pack(">BBHH", 5, buttons & 0xFF, x, y))

    BUTTONS = {"left": 1, "middle": 2, "right": 4}

    # Measured on Workstation 26 with a Windows 10 guest: VMware's server drops
    # a button press that arrives without pointer motion soon after the last
    # move (60 ms after reaching a button, or with the cursor already there).
    # A press that itself moves the pointer always counts. So every press
    # below lands one pixel away from the previous event, after a settle.
    SETTLE = 0.15

    def _approach(self, x, y):
        self.pointer(x + 1, y, 0)
        time.sleep(self.SETTLE)

    def click(self, x, y, button="left", double=False, delay=0.08):
        mask = self.BUTTONS[button]
        self._approach(x, y)
        for n in range(2 if double else 1):
            px = x if n % 2 == 0 else x + 1   # within the double-click tolerance
            self.pointer(px, y, mask)
            time.sleep(delay)
            self.pointer(px, y, 0)
            time.sleep(delay)

    def drag(self, x1, y1, x2, y2, button="left", steps=12, delay=0.03):
        mask = self.BUTTONS[button]
        self._approach(x1, y1)
        self.pointer(x1, y1, mask)
        time.sleep(self.SETTLE)
        for i in range(1, steps + 1):
            self.pointer(x1 + (x2 - x1) * i // steps, y1 + (y2 - y1) * i // steps, mask)
            time.sleep(delay)
        self.pointer(x2, y2, 0)
        time.sleep(delay)

    def scroll(self, x, y, clicks=3, down=False, delay=0.06):
        mask = 16 if down else 8   # buttons 5 and 4 are the wheel
        self._approach(x, y)
        for n in range(clicks):
            px = x if n % 2 == 0 else x + 1
            self.pointer(px, y, mask)
            time.sleep(delay)
            self.pointer(px, y, 0)
            time.sleep(delay)

    # -- output --------------------------------------------------------
    def request(self, incremental=False):
        self.sock.sendall(struct.pack(">BBHHHH", 3, 1 if incremental else 0,
                                      0, 0, self.width, self.height))

    def read_update(self):
        """Read server messages until one FramebufferUpdate has been applied."""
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
                raise VncError("unexpected server message %d" % msg)

        self._recv(1)
        nrect = struct.unpack(">H", self._recv(2))[0]
        for _ in range(nrect):
            x, y, w, h, enc = struct.unpack(">HHHHi", self._recv(12))
            if enc == 0:
                self._apply_raw(x, y, w, h, self._recv(w * h * (self.bpp // 8)))
            elif enc == -223:                               # DesktopSize
                self.width, self.height = w, h
                self._new_framebuffer()
                self.resized = True
            else:
                raise VncError("server used encoding %d; only Raw(0) is implemented" % enc)

    def _apply_raw(self, x, y, w, h, data):
        bypp = self.bpp // 8
        stride = w * bypp
        w_clip = max(0, min(w, self.width - x))
        fast = (bypp == 4 and self.true_colour
                and self.rmax == self.gmax == self.bmax == 255
                and {self.rshift, self.gshift, self.bshift} == {0, 8, 16})
        if fast:
            def byte_index(shift):
                return 3 - shift // 8 if self.big_endian else shift // 8
            ri, gi, bi = (byte_index(self.rshift), byte_index(self.gshift),
                          byte_index(self.bshift))
        for row in range(h):
            if y + row >= self.height:
                break
            seg = data[row * stride:(row + 1) * stride]
            out = self.fb[y + row]
            if fast:
                rgb = bytearray(w * 3)
                rgb[0::3], rgb[1::3], rgb[2::3] = seg[ri::4], seg[gi::4], seg[bi::4]
                out[x * 3:(x + w_clip) * 3] = rgb[:w_clip * 3]
                continue
            for col in range(w_clip):
                px = seg[col * bypp:(col + 1) * bypp]
                v = int.from_bytes(px, "big" if self.big_endian else "little")
                r = ((v >> self.rshift) & self.rmax) * 255 // (self.rmax or 1)
                g = ((v >> self.gshift) & self.gmax) * 255 // (self.gmax or 1)
                b = ((v >> self.bshift) & self.bmax) * 255 // (self.bmax or 1)
                o = (x + col) * 3
                out[o], out[o + 1], out[o + 2] = r, g, b

    def refresh(self, wait=0.25):
        """Bring the local framebuffer up to date; True if it may have changed.

        The first call fetches a full frame. Later calls wait up to `wait`
        seconds for the outstanding incremental request to be answered; no
        answer means no change. A resize reconnects, because a new session
        is the one sure way to get a full frame of the new size.
        """
        for _attempt in range(3):
            if not self._have_frame:
                self.request(incremental=False)
                self.read_update()
                self._have_frame = True
                changed = True
            else:
                if not self._pending:
                    self.request(incremental=True)
                    self._pending = True
                if not select.select([self.sock], [], [], max(0.0, wait))[0]:
                    return False
                self.read_update()
                self._pending = False
                changed = True
            if not self.resized:
                return changed
            self.close()
            self._connect()
        return True

    def framebuffer(self, wait=0.25):
        """The current screen as (width, height, [rgb rows])."""
        self.refresh(wait)
        return self.width, self.height, [bytes(r) for r in self.fb]

    def rows(self, region=None):
        """The local framebuffer copy, whole or region (x, y, w, h), clipped."""
        rows = [bytes(r) for r in self.fb]
        if region:
            rows = crop_rows(rows, clip_region(region, self.width, self.height))
        return rows

    def capture(self, region=None, wait=0.25):
        """Rows of the whole screen, or of region (x, y, w, h), clipped."""
        self.refresh(wait)
        return self.rows(region)

    def screenshot(self, path, region=None, max_width=None):
        """Save a PNG; returns (saved width, saved height, digest of full-res rows)."""
        rows = self.capture(region)
        w, h = save_rows(path, rows, max_width)
        return w, h, digest_rows(rows)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def clip_region(region, width, height):
    x, y, w, h = region
    x, y = max(0, min(x, width)), max(0, min(y, height))
    return x, y, max(0, min(w, width - x)), max(0, min(h, height - y))


def save_rows(path, rows, max_width=None):
    """Write rows as a PNG, shrunk to max_width; returns the saved size."""
    width = len(rows[0]) // 3 if rows else 0
    step = -(-width // max_width) if max_width and width > max_width else 1
    small = downscale(rows, step)
    w = len(small[0]) // 3 if small else 0
    write_png(path, w, len(small), small)
    return w, len(small)


# ---------------------------------------------------------------- CLI

class UsageError(Exception):
    pass


LOOPBACK = ("127.0.0.1", "localhost", "::1")


def resolve_target(args):
    """(host, port, password): flags first, then the .vmx, then environment."""
    host, port, password = args.host, args.port, None
    if args.vmx:
        ensure_not_protected(args.vmx)
        values = read_vmx_values(args.vmx)
        if values.get("remotedisplay.vnc.enabled", "").upper() != "TRUE":
            raise UsageError("VNC is not enabled in %s (vmx.py vnc VM.vmx --port N "
                             "--generate-password FILE, with the VM off)" % args.vmx)
        if port is None:
            port = int(values.get("remotedisplay.vnc.port", "5900"))
        ip = values.get("remotedisplay.vnc.ip")
        if host is None and ip and ip not in ("0.0.0.0", "::"):
            host = ip
        password = values.get("remotedisplay.vnc.password")
    host = host or "127.0.0.1"
    port = 5901 if port is None else port
    if args.password:
        password = args.password
    elif args.password_file:
        with open(args.password_file, "rb") as fh:
            password = fh.read().decode("utf-8-sig").rstrip("\r\n")
    elif password is None:
        if os.environ.get("VNC_PASSWORD_FILE"):
            with open(os.environ["VNC_PASSWORD_FILE"], "rb") as fh:
                password = fh.read().decode("utf-8-sig").rstrip("\r\n")
        else:
            password = (os.environ.get("VNC_PASSWORD")
                        or os.environ.get("VEILMINT_VNC_PASSWORD"))
    if not args.vmx and host.lower() in LOOPBACK and port in protected_vnc_ports():
        raise Refused("port %d belongs to a VM on the protected-VM list" % port)
    return host, port, password


def connect(host, port, password, timeout, wait=0.0):
    """Connect, retrying a refused connection for up to `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return Vnc(host, port, password, timeout)
        except VncError:
            raise
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def parse_region(text):
    parts = [int(p) for p in text.split(",")]
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise argparse.ArgumentTypeError("region is X,Y,WIDTH,HEIGHT")
    return tuple(parts)


def parse_point(text):
    parts = [int(p) for p in text.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("point is X,Y")
    return tuple(parts)


def read_text_arg(a):
    if a.file:
        with open(a.file, "rb") as fh:
            return fh.read().decode("utf-8-sig").rstrip("\r\n"), True
    if a.stdin:
        return sys.stdin.read().rstrip("\r\n"), True
    if a.text is None:
        raise UsageError("give TEXT, --file FILE or --stdin")
    return a.text, False


def remaining(deadline):
    return max(0.0, deadline - time.time())


def cmd_wait_change(v, a):
    v.refresh(0)
    base = digest_rows(v.rows(a.region))
    if a.out:
        save_rows(a.out + ".before.png", v.rows(a.region), a.max_width)
    start = time.time()
    deadline = start + a.wtimeout
    while remaining(deadline) > 0:
        if not v.refresh(min(a.interval, remaining(deadline))):
            continue
        cur = digest_rows(v.rows(a.region))
        if cur != base:
            if a.out:
                save_rows(a.out, v.rows(a.region), a.max_width)
            print("changed after %.0fs (digest %08x -> %08x)" % (time.time() - start, base, cur))
            return EXIT_OK
    print("no change within %.0fs (digest %08x)" % (a.wtimeout, base))
    return EXIT_FAIL


def cmd_wait_stable(v, a):
    start = time.time()
    deadline = start + a.wtimeout
    v.refresh(0)
    last = digest_rows(v.rows(a.region))
    since = time.time()
    while True:
        if time.time() - since >= a.quiet:
            if a.out:
                save_rows(a.out, v.rows(a.region), a.max_width)
            print("stable for %.0fs after %.0fs (digest %08x)"
                  % (time.time() - since, time.time() - start, last))
            return EXIT_OK
        if remaining(deadline) <= 0:
            break
        wait = min(a.interval, remaining(deadline), max(0.05, a.quiet - (time.time() - since)))
        if v.refresh(wait):
            cur = digest_rows(v.rows(a.region))
            if cur != last:
                last, since = cur, time.time()
    print("not quiet for %.0fs within %.0fs (digest %08x)" % (a.quiet, a.wtimeout, last))
    return EXIT_FAIL


def cmd_wait_match(v, a):
    rw, rh, ref = read_png(a.reference)
    if a.region:
        x, y, w, h = a.region
        if (w, h) != (rw, rh):
            raise UsageError("--region is %dx%d but %s is %dx%d" % (w, h, a.reference, rw, rh))
    elif a.at:
        x, y = a.at
    else:
        x, y = 0, 0
    region = (x, y, rw, rh)
    start = time.time()
    deadline = start + a.wtimeout
    frac = 1.0
    changed = v.refresh(0)
    while True:
        if changed:
            rows = v.rows(region)
            if len(rows) == rh and rows and len(rows[0]) == rw * 3:
                frac = diff_fraction(rows, ref, a.channel_tolerance)
            else:
                frac = 1.0
            if (frac <= a.tolerance) != a.absent:
                if a.out:
                    save_rows(a.out, v.rows(), a.max_width)
                print("%s after %.0fs (%.1f%% of pixels differ)"
                      % ("gone" if a.absent else "matched", time.time() - start, frac * 100))
                return EXIT_OK
        if remaining(deadline) <= 0:
            break
        changed = v.refresh(min(a.interval, remaining(deadline)))
    print("%s within %.0fs (%.1f%% of pixels differ)"
          % ("still present" if a.absent else "no match", a.wtimeout, frac * 100))
    return EXIT_FAIL


def cmd_record(v, a):
    os.makedirs(a.dir, exist_ok=True)
    index_path = os.path.join(a.dir, "index.tsv")
    saved = 0
    if os.path.exists(index_path):
        with open(index_path, encoding="utf-8") as fh:
            saved = sum(1 for _ in fh)
    last = None
    deadline = time.time() + a.duration
    v.refresh(0)
    with open(index_path, "a", encoding="utf-8") as index:
        while True:
            rows = v.rows(a.region)
            d = digest_rows(rows)
            if d != last or not a.changes_only:
                name = "frame-%05d.png" % saved
                save_rows(os.path.join(a.dir, name), rows, a.max_width)
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
                index.write("%s\t%s\t%08x\n" % (stamp, name, d))
                index.flush()
                saved += 1
                last = d
            if remaining(deadline) <= 0:
                break
            wait_until = time.time() + min(a.interval, remaining(deadline))
            # Wait out the whole interval, collecting whatever updates arrive.
            while time.time() < wait_until:
                v.refresh(wait_until - time.time())
    print("%d frame(s) in %s (index.tsv lists time, file, digest)" % (saved, a.dir))
    return EXIT_OK


def add_global_options(p, suppress=False):
    """Connection options, accepted before or after the subcommand.

    The copies on each subcommand default to SUPPRESS, so they only set a
    value when given there and never overwrite one given before it.
    """
    def d(value):
        return argparse.SUPPRESS if suppress else value

    def add(flag, **kw):
        # A subcommand's own option of the same name (wait-*'s --timeout) wins.
        if suppress and flag in getattr(p, "_option_string_actions", {}):
            return
        p.add_argument(flag, **kw)
    add("--host", default=d(None), help="default 127.0.0.1, or the .vmx's address")
    add("--port", type=int, default=d(None), help="default 5901, or the .vmx's port")
    add("--vmx", default=d(None), help="read port, address and password from this .vmx")
    add("--password", default=d(None),
        help="visible to other processes; prefer --password-file or --vmx")
    add("--password-file", default=d(None))
    add("--timeout", type=float, default=d(20), help="socket timeout, seconds")
    add("--connect-wait", type=float, default=d(0),
        help="retry a refused connection this long (a VM still powering on)")


def build_parser():
    ap = argparse.ArgumentParser(description="Send keys and mouse input to, and "
                                             "capture, a VMware VM over VNC")
    ap.add_argument("--version", action="version", version="vnc.py " + __version__)
    add_global_options(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def capture_flags(p, out=True):
        p.add_argument("--region", type=parse_region, metavar="X,Y,W,H")
        p.add_argument("--max-width", type=int, help="shrink saved images to this width")
        if out:
            p.add_argument("--out", help="save the final frame here")

    p = sub.add_parser("info", help="handshake and framebuffer geometry")
    p = sub.add_parser("keynames", help="list key names (no connection)")
    p = sub.add_parser("screenshot", help="save a PNG; prints WxH digest=XXXXXXXX")
    p.add_argument("out")
    capture_flags(p, out=False)
    p = sub.add_parser("type", help="type text (paced; Shift handled)")
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="type this file's content; it is never echoed")
    p.add_argument("--stdin", action="store_true", help="type standard input")
    p.add_argument("--enter", action="store_true")
    p.add_argument("--delay", type=float, default=0.03)
    p = sub.add_parser("key", help="tap keys or chords such as Control_L+Alt_L+Delete")
    p.add_argument("names", nargs="+")
    p.add_argument("--hold", type=float, default=0.05, help="seconds between chord keys")
    p.add_argument("--gap", type=float, default=0.0, help="seconds between names")
    p.add_argument("--repeat", type=int, default=1,
                   help="send the whole list this many times (a 'press any key' prompt)")
    p = sub.add_parser("move", help="move the pointer")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p = sub.add_parser("click", help="click at a framebuffer position")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--button", choices=("left", "middle", "right"), default="left")
    p.add_argument("--double", action="store_true")
    p = sub.add_parser("drag", help="press, move and release")
    for name in ("x1", "y1", "x2", "y2"):
        p.add_argument(name, type=int)
    p.add_argument("--button", choices=("left", "middle", "right"), default="left")
    p = sub.add_parser("scroll", help="turn the wheel at a position")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--clicks", type=int, default=3)
    p.add_argument("--down", action="store_true")
    p = sub.add_parser("wait-change", help="wait until the screen changes")
    p.add_argument("--timeout", dest="wtimeout", type=float, default=120)
    p.add_argument("--interval", type=float, default=3)
    capture_flags(p)
    p = sub.add_parser("wait-stable", help="wait until the screen stops changing")
    p.add_argument("--quiet", type=float, default=10, help="seconds without change")
    p.add_argument("--timeout", dest="wtimeout", type=float, default=600)
    p.add_argument("--interval", type=float, default=2)
    capture_flags(p)
    p = sub.add_parser("wait-match", help="wait until a region looks like a reference PNG")
    p.add_argument("reference", help="a crop saved earlier with screenshot --region")
    p.add_argument("--at", type=parse_point, metavar="X,Y", help="where the crop sits")
    p.add_argument("--tolerance", type=float, default=0.02,
                   help="share of pixels allowed to differ")
    p.add_argument("--channel-tolerance", type=int, default=24)
    p.add_argument("--absent", action="store_true", help="wait until it no longer matches")
    p.add_argument("--timeout", dest="wtimeout", type=float, default=600)
    p.add_argument("--interval", type=float, default=2)
    capture_flags(p)
    p = sub.add_parser("record", help="save a frame whenever the screen changes")
    p.add_argument("dir")
    p.add_argument("--interval", type=float, default=5)
    p.add_argument("--duration", type=float, default=600)
    p.add_argument("--all-frames", dest="changes_only", action="store_false")
    p.add_argument("--region", type=parse_region, metavar="X,Y,W,H")
    p.add_argument("--max-width", type=int, default=1024)
    for subparser in sub.choices.values():
        add_global_options(subparser, suppress=True)
    return ap


def run(v, a):
    if a.cmd == "info":
        print("rfb        : %d.%d" % v.version)
        print("name       : %s" % (v.name or "(none)"))
        print("framebuffer: %dx%d" % (v.width, v.height))
        sf = v.server_format
        print("server     : %d bpp, depth %d, truecolour=%d, big_endian=%d" % (
            sf[0], sf[1], sf[3], sf[2]))
        print("pixel      : %d bpp, depth %d, truecolour=%d (requested)" % (
            v.bpp, v.depth, v.true_colour))
    elif a.cmd == "screenshot":
        w, h, digest = v.screenshot(a.out, a.region, a.max_width)
        print("%s %dx%d digest=%08x" % (a.out, w, h, digest))
    elif a.cmd == "type":
        text, secret = read_text_arg(a)
        v.type_text(text, delay=a.delay)
        if a.enter:
            time.sleep(0.15)
            v.tap(KEYSYMS["Return"])
        print("typed %d char(s)%s%s" % (len(text), " + Return" if a.enter else "",
                                         " (from %s, not shown)" % (a.file or "stdin")
                                         if secret else ""))
    elif a.cmd == "key":
        for _round in range(a.repeat):
            for name in a.names:
                syms = parse_chord(name)
                if len(syms) == 1:
                    v.tap(syms[0])
                else:
                    v.chord(syms, hold=a.hold)
                if a.gap:
                    time.sleep(a.gap)
        print("sent %d key(s)" % (len(a.names) * a.repeat))
    elif a.cmd == "move":
        v.pointer(a.x, a.y, 0)
        print("pointer at %d,%d" % (a.x, a.y))
    elif a.cmd == "click":
        v.click(a.x, a.y, a.button, a.double)
        print("%s%s click at %d,%d" % ("double " if a.double else "", a.button, a.x, a.y))
    elif a.cmd == "drag":
        v.drag(a.x1, a.y1, a.x2, a.y2, a.button)
        print("dragged %d,%d -> %d,%d" % (a.x1, a.y1, a.x2, a.y2))
    elif a.cmd == "scroll":
        v.scroll(a.x, a.y, a.clicks, a.down)
        print("scrolled %s %d at %d,%d" % ("down" if a.down else "up", a.clicks, a.x, a.y))
    elif a.cmd == "wait-change":
        return cmd_wait_change(v, a)
    elif a.cmd == "wait-stable":
        return cmd_wait_stable(v, a)
    elif a.cmd == "wait-match":
        return cmd_wait_match(v, a)
    elif a.cmd == "record":
        return cmd_record(v, a)
    return EXIT_OK


def safe_streams():
    """A desktop name or path can hold characters the console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    safe_streams()
    a = build_parser().parse_args(argv)
    if a.cmd == "keynames":
        print(" ".join(sorted(KEYSYMS)))
        print("aliases: " + " ".join(sorted(ALIASES)))
        print("any single character also works; chords join names with +")
        return EXIT_OK
    if a.cmd == "key":
        try:
            for name in a.names:
                parse_chord(name)
        except KeyError as exc:
            print("vnc: unknown key %s" % exc, file=sys.stderr)
            return EXIT_USAGE
    try:
        host, port, password = resolve_target(a)
    except Refused as exc:
        print("vnc: refused: %s" % exc, file=sys.stderr)
        return EXIT_REFUSED
    except (UsageError, OSError, ValueError) as exc:
        print("vnc: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    try:
        v = connect(host, port, password, a.timeout, a.connect_wait)
    except Exception as exc:
        print("vnc: cannot connect to %s:%d: %s" % (host, port, exc), file=sys.stderr)
        return EXIT_USAGE

    try:
        return run(v, a)
    except UsageError as exc:
        print("vnc: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    except (OSError, ValueError) as exc:
        print("vnc: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    finally:
        v.close()


if __name__ == "__main__":
    sys.exit(main())
