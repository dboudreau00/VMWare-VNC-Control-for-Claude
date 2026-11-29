#!/usr/bin/env python3
r"""Read a VM's serial port on the host: wait for markers, tail it, or log in.

WHY THIS EXISTS
    Pixels are a poor channel for structured status. A VMware serial port
    backed by a host file turns guest output (kernel messages, cloud-init,
    a bootstrap script writing to COM1 or /dev/ttyS0) into text the host can
    grep, with no network and no guest tools. A serial port backed by a named
    pipe goes both ways: a getty on ttyS0 becomes a login shell reachable from
    the host even when the guest's network and Tools are down.

TWO TRAPS THIS TOOL IS BUILT AROUND
    A marker from an EARLIER boot already sits in the file, so a wait that
    reads from the start passes before the guest did anything. `wait` reads
    only output that arrives after it starts unless told otherwise; `mark`
    prints an offset to wait from when the trigger comes first.

    Userspace prompts written to /dev/console go to the LAST console= on the
    kernel command line. Kernel printk reaches the serial file, but a prompt
    such as an initramfs passphrase request may not. Look at the screen
    (vnc.py screenshot) before deciding a guest is hung.

USAGE
    vmserial.py mark serial.log                     # prints the current offset
    vmserial.py wait serial.log --pattern 'login:' --timeout 600
    vmserial.py wait serial.log --pattern 'BOOTSTRAP DONE' --since 18234
    vmserial.py tail serial.log -n 40
    vmserial.py console vmlab-ttyS0 --line '' --expect 'login:' --line lab \
        --expect 'assword' --send-file guest-password.txt --expect '[$#] ' \
        --line 'uname -a' --expect '[$#] '

    A console TARGET is a pipe name (Windows: NAME or \\.\pipe\NAME) or a
    socket path (Linux and macOS hosts).

EXIT CODES
    0 matched, 1 timed out, 2 usage or I/O error.
"""

import argparse
import codecs
import os
import re
import socket
import sys
import time

__version__ = "2.0.0"

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
                  r"|\x1b[()][0-9A-Za-z]|\x1b[=>78DEHMNOZc]")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean(text):
    """Terminal output as plain lines: escapes and control bytes removed."""
    text = ANSI.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return CONTROL.sub("", text)


def size_of(path):
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def resolve_since(path, since):
    if since == "end":
        return size_of(path)
    if since == "start":
        return 0
    try:
        return int(since)
    except ValueError:
        raise ValueError("--since is end, start, or a byte offset from mark")


class Follower:
    """Reads what a file gains, surviving truncation when a VM restarts."""

    def __init__(self, path, offset):
        self.path, self.offset = path, offset
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.partial = ""

    def poll(self):
        size = size_of(self.path)
        if size < self.offset:
            self.offset, self.partial = 0, ""
            self.decoder.reset()
        if size == self.offset:
            return [], self.partial
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            data = fh.read(size - self.offset)
        self.offset += len(data)
        text = self.partial + clean(self.decoder.decode(data))
        lines = text.split("\n")
        self.partial = lines.pop()
        return lines, self.partial


def cmd_mark(a):
    print(size_of(a.file))
    return EXIT_OK


def cmd_wait(a):
    regex = re.compile(a.pattern)
    follower = Follower(a.file, resolve_since(a.file, a.since))
    seen = []
    deadline = time.monotonic() + a.timeout
    while True:
        lines, partial = follower.poll()
        for line in lines:
            seen.append(line)
            if regex.search(line):
                print(line)
                print("offset=%d" % follower.offset, file=sys.stderr)
                return EXIT_OK
        if partial and regex.search(partial):
            print(partial)
            print("offset=%d" % follower.offset, file=sys.stderr)
            return EXIT_OK
        if time.monotonic() >= deadline:
            break
        time.sleep(a.interval)
    tail = [l for l in seen if l.strip()][-10:]
    if follower.partial.strip():
        tail.append(follower.partial)
    print("no line matched /%s/ within %.0f s; last lines:" % (a.pattern, a.timeout))
    for line in tail:
        print("  " + line)
    print("offset=%d" % follower.offset, file=sys.stderr)
    return EXIT_FAIL


def cmd_tail(a):
    if a.since is not None:
        start = resolve_since(a.file, a.since)
    else:
        start = max(0, size_of(a.file) - 256 * 1024)
    with open(a.file, "rb") as fh:
        fh.seek(start)
        data = fh.read()
    text = data.decode("utf-8", "replace")
    lines = (text if a.raw else clean(text)).split("\n")
    if a.since is None:
        lines = lines[-a.lines:]
    for line in lines:
        print(line)
    return EXIT_OK


# ---------------------------------------------------------------- console

def pipe_path(target):
    if os.name == "nt":
        return target if target.startswith("\\\\.\\pipe\\") else "\\\\.\\pipe\\" + target
    return target if target.startswith("/") else "/tmp/" + target


class Console:
    """A client end of a VMware serial pipe (Windows) or socket (POSIX)."""

    def __init__(self, target, timeout):
        self.path = pipe_path(target)
        deadline = time.monotonic() + timeout
        last = None
        while True:
            try:
                self._open()
                return
            except OSError as exc:
                last = exc
            if time.monotonic() >= deadline:
                raise OSError("cannot open %s: %s (is the VM on, the serial port a pipe "
                              "with endPoint server, and no debugger attached?)"
                              % (self.path, last))
            time.sleep(0.5)

    def _open(self):
        if os.name == "nt":
            import ctypes
            import msvcrt
            self.fh = open(self.path, "r+b", buffering=0)
            self.handle = msvcrt.get_osfhandle(self.fh.fileno())
            self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self.ctypes = ctypes
        else:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.sock.connect(self.path)
            except OSError:
                self.sock.close()
                raise
            self.sock.setblocking(False)

    def read_available(self):
        if os.name == "nt":
            avail = self.ctypes.c_ulong(0)
            ok = self.kernel32.PeekNamedPipe(self.ctypes.c_void_p(self.handle), None, 0,
                                             None, self.ctypes.byref(avail), None)
            if not ok:
                raise OSError("the pipe closed (error %d)" % self.ctypes.get_last_error())
            return os.read(self.fh.fileno(), avail.value) if avail.value else b""
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:
            return b""
        if not data:
            raise OSError("the socket closed")
        return data

    def write(self, data):
        if os.name == "nt":
            os.write(self.fh.fileno(), data)
        else:
            self.sock.setblocking(True)
            try:
                self.sock.sendall(data)
            finally:
                self.sock.setblocking(False)

    def close(self):
        try:
            (self.fh if os.name == "nt" else self.sock).close()
        except (OSError, AttributeError):
            pass


ESCAPES = {"r": "\r", "n": "\n", "t": "\t", "\\": "\\", "e": "\x1b"}


def unescape(text):
    r"""\r \n \t \\ \e and \xHH; everything else is literal."""
    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in ESCAPES:
                out.append(ESCAPES[nxt])
                i += 2
                continue
            if nxt == "x" and re.match(r"[0-9A-Fa-f]{2}", text[i + 2:i + 4]):
                out.append(chr(int(text[i + 2:i + 4], 16)))
                i += 4
                continue
        out.append(ch)
        i += 1
    return "".join(out)


class StepAction(argparse.Action):
    """Keep --send/--line/--expect/--send-file/--sleep in command-line order."""

    def __call__(self, parser, namespace, values, option_string=None):
        steps = getattr(namespace, "steps", None) or []
        steps.append((self.dest, values))
        namespace.steps = steps


def cmd_console(a):
    steps = getattr(a, "steps", None) or []
    if not steps:
        print("vmserial: give steps such as --line '' --expect 'login:'", file=sys.stderr)
        return EXIT_USAGE
    secrets_sent = []
    console = Console(a.target, a.connect_timeout)
    transcript = ""
    closed = False
    log = open(a.log, "a", encoding="utf-8") if a.log else None
    code = EXIT_OK

    def read():
        nonlocal closed
        if closed:
            return ""
        try:
            return console.read_available().decode("utf-8", "replace")
        except OSError:
            closed = True
            return ""

    try:
        for kind, value in steps:
            if kind in ("send", "line", "send_file"):
                if closed:
                    print("vmserial: the other end closed the connection", file=sys.stderr)
                    code = EXIT_FAIL
                    break
                if kind == "send_file":
                    with open(value, "rb") as fh:
                        secret = fh.read().decode("utf-8-sig").rstrip("\r\n")
                    secrets_sent.append(secret)
                    payload = secret + "\r"
                elif kind == "line":
                    payload = unescape(value) + "\r"
                else:
                    payload = unescape(value)
                console.write(payload.encode("utf-8"))
                time.sleep(a.char_delay)
            elif kind == "sleep":
                end = time.monotonic() + float(value)
                while time.monotonic() < end and not closed:
                    transcript += read()
                    time.sleep(0.05)
            else:
                regex = re.compile(value)
                deadline = time.monotonic() + a.timeout
                start = len(transcript)
                while True:
                    transcript += read()
                    if regex.search(clean(transcript[start:])):
                        break
                    if closed:
                        print("vmserial: the other end closed the connection before /%s/ "
                              "appeared" % value, file=sys.stderr)
                        code = EXIT_FAIL
                        break
                    if time.monotonic() >= deadline:
                        print("vmserial: timed out after %.0f s waiting for /%s/"
                              % (a.timeout, value), file=sys.stderr)
                        code = EXIT_FAIL
                        break
                    time.sleep(0.05)
                if code != EXIT_OK:
                    break
        transcript += read()
    finally:
        console.close()
        text = clean(transcript)
        for secret in secrets_sent:
            if secret:
                text = text.replace(secret, "***")
        if log:
            log.write(text)
            log.close()
        sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
    return code


def build_parser():
    ap = argparse.ArgumentParser(description="Serial-port tools for VMware VMs")
    ap.add_argument("--version", action="version", version="vmserial.py " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("mark", help="print the file's current size, to wait from")
    p.add_argument("file")
    p.set_defaults(func=cmd_mark)

    p = sub.add_parser("wait", help="wait for a line matching a regular expression")
    p.add_argument("file")
    p.add_argument("--pattern", required=True)
    p.add_argument("--since", default="end", help="end (default), start, or an offset")
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--interval", type=float, default=0.5)
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("tail", help="print the end of the log, escapes removed")
    p.add_argument("file")
    p.add_argument("-n", "--lines", type=int, default=40)
    p.add_argument("--since", help="print everything after this offset instead")
    p.add_argument("--raw", action="store_true", help="keep escape sequences")
    p.set_defaults(func=cmd_tail)

    p = sub.add_parser("console", help="scripted session over a serial pipe or socket")
    p.add_argument("target", help="pipe name, \\\\.\\pipe\\NAME, or socket path")
    p.add_argument("--send", action=StepAction, help="send text (\\r \\n \\t \\xHH escapes)")
    p.add_argument("--line", action=StepAction, help="send text then Enter (CR)")
    p.add_argument("--send-file", action=StepAction,
                   help="send a file's content then Enter; never shown")
    p.add_argument("--expect", action=StepAction, help="wait for a regular expression")
    p.add_argument("--sleep", action=StepAction, help="collect output for N seconds")
    p.add_argument("--timeout", type=float, default=30, help="per --expect, seconds")
    p.add_argument("--connect-timeout", type=float, default=30)
    p.add_argument("--char-delay", type=float, default=0.05)
    p.add_argument("--log", help="append the transcript to this file")
    p.set_defaults(func=cmd_console)
    return ap


def safe_streams():
    """Serial output can hold characters the host console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    safe_streams()
    a = build_parser().parse_args(argv)
    try:
        return a.func(a)
    except (OSError, ValueError, re.error) as exc:
        print("vmserial: %s" % exc, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
