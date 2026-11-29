#!/usr/bin/env python3
r"""Read and edit VMware .vmx files without breaking them.

WHY THIS EXISTS
    A .vmx is VMware's dictionary format: one `key = "value"` per line, keys
    case-insensitive. VMware refuses the whole file over one duplicate key
    ("Cannot read the virtual machine configuration file"), and Workstation
    often already wrote keys such as `RemoteDisplay.vnc.enabled = "FALSE"`,
    so appending lines is the classic way to break a VM. VMware also rewrites
    the file when the VM powers off, so an edit made while it runs is lost
    without any error.

    This tool edits in place: it replaces a key wherever it sits (any case),
    drops duplicates, keeps the file's encoding and line endings, refuses a
    running or protected VM, and prints what changed with secrets redacted.

FORMAT NOTES
    Values are double-quoted. VMware escapes special characters inside a value
    as `|XX` (two hex digits): `|22` is a double quote, `|7C` a pipe, `|0A` a
    newline. Backslashes are literal, so Windows paths and `\\.\pipe\name`
    need no escaping. `.encoding` names the file's character set.

USAGE
    vmx.py show VM.vmx [--prefix RemoteDisplay.] [--show-secrets]
    vmx.py get VM.vmx guestOS
    vmx.py set VM.vmx memsize=4096 numvcpus=2 [--dry-run]
    vmx.py unset VM.vmx 'RemoteDisplay.vnc.*'
    vmx.py check VM.vmx
    vmx.py vnc VM.vmx --port 5951 --generate-password vnc-password.txt
    vmx.py serial VM.vmx --file serial.log
    vmx.py serial VM.vmx --pipe vmlab-com1
    vmx.py cdrom VM.vmx --iso seed.iso
    vmx.py floppy VM.vmx --image unattend.flp
    vmx.py isolate VM.vmx [--no-network]

EXIT CODES
    0 ok, 1 check found errors or the key is missing, 2 usage or I/O error,
    3 refused (the VM is running or protected).
"""

import argparse
import codecs
import fnmatch
import os
import re
import secrets
import shutil
import subprocess
import sys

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


# ---- shared: VMware tools (keep identical in vmx.py and vmctl.py) ----
def vmware_dirs():
    """Folders that hold VMware's command-line tools on this host."""
    dirs = []
    if os.environ.get("VMWARE_HOME"):
        dirs.append(os.environ["VMWARE_HOME"])
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("ProgramFiles"),
                     r"C:\Program Files (x86)", r"C:\Program Files"):
            if base:
                dirs.append(os.path.join(base, "VMware", "VMware Workstation"))
                dirs.append(os.path.join(base, "VMware", "VMware Player"))
    elif sys.platform == "darwin":
        dirs.append("/Applications/VMware Fusion.app/Contents/Library")
    else:
        dirs += ["/usr/bin", "/usr/local/bin", "/usr/lib/vmware/bin"]
    seen, out = set(), []
    for d in dirs:
        if os.path.normcase(d) not in seen:
            seen.add(os.path.normcase(d))
            out.append(d)
    return out


def find_vmware_tool(name, env_var=None):
    """Path of a VMware tool such as vmrun, vmcli or vmware-vdiskmanager."""
    if env_var and os.environ.get(env_var):
        return os.environ[env_var]
    exe = name + (".exe" if os.name == "nt" else "")
    for d in vmware_dirs():
        candidate = os.path.join(d, exe)
        if os.path.isfile(candidate):
            return candidate
    return shutil.which(name)


def tool_command(path):
    """argv prefix for a tool; a .py path runs under this interpreter (tests)."""
    if path.lower().endswith(".py"):
        return [sys.executable, path]
    return [path]


def default_host_type():
    if os.environ.get("VMRUN_HOST_TYPE"):
        return os.environ["VMRUN_HOST_TYPE"]
    return "fusion" if sys.platform == "darwin" else "ws"


def running_vmx_paths(timeout=60):
    """Normalized .vmx paths of running VMs, or None when vmrun is missing."""
    vmrun = find_vmware_tool("vmrun", "VMRUN")
    if not vmrun:
        return None
    try:
        out = subprocess.run(tool_command(vmrun) + ["-T", default_host_type(), "list"],
                             capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = [line.strip() for line in out.splitlines()]
    return {_norm_path(line) for line in lines[1:] if line}
# ---- end shared: VMware tools ----


# ---------------------------------------------------------------- values

def decode_value(text):
    return re.sub(r"\|([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), text)


def encode_value(value):
    out = []
    for ch in value:
        if ch in '"|' or ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("|%02X" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


SECRET_PATTERNS = (
    "remotedisplay.vnc.password", "remotedisplay.vnc.key", "*.password",
    "*passwd*", "guestinfo.userdata", "guestinfo.vendordata", "encryption.*",
    "*.keysafe",
)


def is_secret_key(key):
    k = key.lower()
    return any(fnmatch.fnmatchcase(k, p) for p in SECRET_PATTERNS)


def shown(key, value, show_secrets=False):
    if value is None:
        return None
    if is_secret_key(key) and not show_secrets:
        return "<redacted>"
    return value


# ---------------------------------------------------------------- file

class VmxFile:
    """A .vmx held as lines, so untouched lines are written back verbatim."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as fh:
            raw = fh.read()
        self.encoding = self._detect_encoding(raw)
        text = raw.decode(self.encoding)
        crlf = text.count("\r\n")
        lf = text.count("\n") - crlf
        self.newline = "\r\n" if crlf > lf else "\n"
        self.mixed_newlines = crlf > 0 and lf > 0
        self.trailing_newline = text.endswith("\n")
        lines = re.split(r"\r?\n", text)
        if self.trailing_newline:
            lines.pop()
        self.lines = lines
        self.changes = []

    @staticmethod
    def _detect_encoding(raw):
        if raw.startswith(codecs.BOM_UTF8):
            return "utf-8-sig"
        m = re.search(rb'^[ \t]*\.encoding[ \t]*=[ \t]*"([^"\r\n]+)"', raw, re.M)
        if m:
            name = m.group(1).decode("ascii", "replace")
            try:
                codecs.lookup(name)
                return name
            except LookupError:
                pass
        try:
            raw.decode("utf-8")
            return "utf-8"
        except UnicodeDecodeError:
            return "cp1252"

    @staticmethod
    def parse_line(line):
        """(key, value) for a setting, None for a blank or comment line.

        A line with no '=' comes back as (None, line) so check can report it.
        """
        s = line.strip()
        if not s or s.startswith("#"):
            return None
        if "=" not in s:
            return (None, s)
        key, _, rest = s.partition("=")
        key, rest = key.strip(), rest.strip()
        if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
            return (key, decode_value(rest[1:-1]))
        return (key, rest)

    def entries(self):
        for i, line in enumerate(self.lines):
            parsed = self.parse_line(line)
            if parsed and parsed[0]:
                yield i, parsed[0], parsed[1]

    def values(self):
        return {k.lower(): v for _i, k, v in self.entries()}

    def items(self):
        return [(k, v) for _i, k, v in self.entries()]

    def get(self, key):
        found = None
        for _i, k, v in self.entries():
            if k.lower() == key.lower():
                found = v
        return found

    def _indexes(self, key):
        return [(i, k, v) for i, k, v in self.entries() if k.lower() == key.lower()]

    def set(self, key, value):
        value = str(value)
        hits = self._indexes(key)
        if hits:
            first, spelling, old = hits[0]
            self.lines[first] = '%s = "%s"' % (spelling, encode_value(value))
            if old != value:
                self.changes.append(("set", spelling, old, value))
            for i, k, v in reversed(hits[1:]):
                del self.lines[i]
                self.changes.append(("dedupe", k, v, None))
        else:
            self.lines.append('%s = "%s"' % (key, encode_value(value)))
            self.changes.append(("add", key, None, value))

    def unset(self, pattern):
        """Remove every key matching pattern (case-insensitive, * allowed)."""
        pat = pattern.lower()
        doomed = [(i, k, v) for i, k, v in self.entries()
                  if fnmatch.fnmatchcase(k.lower(), pat)]
        for i, k, v in reversed(doomed):
            del self.lines[i]
        for _i, k, v in doomed:
            self.changes.append(("remove", k, v, None))
        return len(doomed)

    def render(self):
        text = self.newline.join(self.lines)
        if self.trailing_newline or not self.lines:
            text += self.newline
        return text.encode(self.encoding)

    def save(self):
        if self.mixed_newlines:
            self.changes.append(("newlines", None, None,
                                 "CRLF" if self.newline == "\r\n" else "LF"))
            self.mixed_newlines = False
        data = self.render()
        tmp = self.path + ".vmxpy-tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        try:
            shutil.copymode(self.path, tmp)
        except OSError:
            pass
        os.replace(tmp, self.path)


# ---------------------------------------------------------------- guards

def lock_paths(vmx_path):
    lock = os.path.abspath(vmx_path) + ".lck"
    return [lock] if os.path.exists(lock) else []


def guard_edit(vmx_path, force=False):
    """Refuse to edit a protected VM, a running VM, or one with a lock."""
    ensure_not_protected(vmx_path)
    running = running_vmx_paths()
    if running is not None and _norm_path(vmx_path) in running:
        raise Refused("%s is running. VMware rewrites the .vmx at power-off and "
                      "would undo this edit; power the VM off first." % vmx_path)
    locks = lock_paths(vmx_path)
    if locks and not force:
        raise Refused("%s exists, so the VM is running or crashed while running. "
                      "Power it off; if the lock is stale after a crash, rerun "
                      "with --force." % locks[0])


def print_changes(changes, show_secrets=False, out=None):
    out = out or sys.stdout
    if not changes:
        print("no change", file=out)
        return
    for op, key, old, new in changes:
        if op == "set":
            print('  %s: "%s" -> "%s"' % (key, shown(key, old, show_secrets),
                                          shown(key, new, show_secrets)), file=out)
        elif op == "add":
            print('  + %s = "%s"' % (key, shown(key, new, show_secrets)), file=out)
        elif op == "remove":
            print('  - %s = "%s"' % (key, shown(key, old, show_secrets)), file=out)
        elif op == "dedupe":
            print('  - %s = "%s" (duplicate)' % (key, shown(key, old, show_secrets)),
                  file=out)
        elif op == "newlines":
            print("  line endings normalized to %s" % new, file=out)


# ---------------------------------------------------------------- secrets

PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def new_password(length):
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def write_secret(path, value):
    """Create path holding value, readable by the owner only; never overwrite."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(value.encode("utf-8"))


def read_secret(path):
    with open(path, "rb") as fh:
        data = fh.read().decode("utf-8-sig")
    return data.rstrip("\r\n")


# ---------------------------------------------------------------- check

LOOPBACK = ("127.0.0.1", "localhost", "::1")


def check_vmx(vmx):
    """Lint a parsed .vmx; returns [(level, message)], level ERROR/WARN/INFO."""
    findings = []
    first_seen = {}
    for n, line in enumerate(vmx.lines, 1):
        parsed = vmx.parse_line(line)
        if not parsed:
            continue
        key, rest = parsed
        if key is None:
            findings.append(("ERROR", "line %d is not a key = value line: %s"
                             % (n, rest[:60])))
            continue
        raw_rest = line.partition("=")[2].strip()
        if raw_rest.startswith('"') and (len(raw_rest) < 2 or not raw_rest.endswith('"')
                                         or '"' in raw_rest[1:-1]):
            findings.append(("ERROR", "line %d: unbalanced or unescaped quote in %s "
                             "(VMware escapes a quote as |22)" % (n, key)))
        k = key.lower()
        if k in first_seen:
            findings.append(("ERROR", "line %d: duplicate key %s (first on line %d); "
                             "VMware rejects the whole file" % (n, key, first_seen[k])))
        else:
            first_seen[k] = n

    if vmx.mixed_newlines:
        findings.append(("WARN", "mixed CRLF and LF line endings; VMware can fail "
                         "to parse the file (any edit by this tool normalizes them)"))
    values = vmx.values()
    if ".encoding" not in values:
        findings.append(("WARN", "no .encoding line; VMware writes one, and "
                         "non-ASCII paths depend on it"))
    if "guestos" not in values:
        findings.append(("WARN", "no guestOS; VMware picks defaults that may not "
                         "suit the guest"))

    if values.get("remotedisplay.vnc.enabled", "").upper() == "TRUE":
        if "remotedisplay.vnc.port" not in values:
            findings.append(("WARN", "VNC is enabled without a port; VMware "
                             "listens on 5900"))
        password = values.get("remotedisplay.vnc.password")
        if password is None and "remotedisplay.vnc.key" not in values:
            findings.append(("WARN", "VNC is enabled with no password: anything "
                             "that reaches the port controls the VM"))
        if password and len(password.encode("utf-8")) > 8:
            findings.append(("WARN", "the VNC password is %d bytes; VNC "
                             "authentication uses only the first 8"
                             % len(password.encode("utf-8"))))
        ip = values.get("remotedisplay.vnc.ip")
        if ip not in LOOPBACK:
            findings.append(("WARN", "VNC listens on %s; VNC is unencrypted, so set "
                             "RemoteDisplay.vnc.ip = \"127.0.0.1\""
                             % (ip or "every interface")))

    has_pcie = (values.get("pcibridge4.present", "").upper() == "TRUE"
                and values.get("pcibridge4.virtualdev", "").lower() == "pcierootport")
    for key, value in values.items():
        m = re.match(r"ethernet(\d+)\.virtualdev$", key)
        if (m and value.lower() in ("e1000e", "vmxnet3") and not has_pcie
                and values.get("ethernet%s.present" % m.group(1), "").upper() == "TRUE"):
            findings.append(("ERROR", "ethernet%s is %s but the VM has no PCIe root "
                             "ports (pciBridge4-7 as pcieRootPort); a hand-written "
                             ".vmx like this has crashed vmware-vmx at power-on"
                             % (m.group(1), value)))

    base = os.path.dirname(os.path.abspath(vmx.path))
    for key, value in values.items():
        if not key.endswith(".filename") or not value:
            continue
        dev = key[:-len(".filename")]
        if values.get(dev + ".present", "TRUE").upper() != "TRUE":
            continue
        dtype = values.get(dev + ".devicetype", "").lower()
        ftype = values.get(dev + ".filetype", "").lower()
        path = value if os.path.isabs(value) else os.path.join(base, value)
        is_media = (dtype == "cdrom-image" or value.lower().endswith(".vmdk")
                    or (dev.startswith("floppy") and ftype == "file"))
        if is_media and not os.path.exists(path):
            findings.append(("WARN", "%s points at %s, which does not exist"
                             % (dev, value)))
        if dev.startswith("serial") and ftype == "file":
            parent = os.path.dirname(path)
            if parent and not os.path.isdir(parent):
                findings.append(("WARN", "%s writes to %s, whose folder does not "
                                 "exist" % (dev, value)))

    for lock in lock_paths(vmx.path):
        findings.append(("INFO", "%s exists: the VM is running or crashed while "
                         "running" % lock))
    return findings


# ---------------------------------------------------------------- commands

def _load_for_edit(args):
    guard_edit(args.vmx, force=getattr(args, "force", False))
    return VmxFile(args.vmx)


def _finish(vmx, args):
    if getattr(args, "dry_run", False):
        print("dry run, %s not written:" % vmx.path)
        print_changes(vmx.changes)
        return EXIT_OK
    if vmx.changes or vmx.mixed_newlines:
        vmx.save()
    print("%s:" % vmx.path)
    print_changes(vmx.changes)
    return EXIT_OK


def cmd_show(args):
    vmx = VmxFile(args.vmx)
    prefix = (args.prefix or "").lower()
    for key, value in vmx.items():
        if key.lower().startswith(prefix):
            print('%s = "%s"' % (key, shown(key, value, args.show_secrets)))
    return EXIT_OK


def cmd_get(args):
    value = VmxFile(args.vmx).get(args.key)
    if value is None:
        print("vmx: %s is not set" % args.key, file=sys.stderr)
        return EXIT_FAIL
    print(shown(args.key, value, args.show_secrets))
    return EXIT_OK


def cmd_set(args):
    pairs = []
    for item in args.pairs:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            print("vmx: expected KEY=VALUE, got %r" % item, file=sys.stderr)
            return EXIT_USAGE
        pairs.append((key.strip(), value))
    vmx = _load_for_edit(args)
    for key, value in pairs:
        vmx.set(key, value)
    return _finish(vmx, args)


def cmd_unset(args):
    vmx = _load_for_edit(args)
    for pattern in args.keys:
        vmx.unset(pattern)
    return _finish(vmx, args)


def cmd_check(args):
    vmx = VmxFile(args.vmx)
    findings = check_vmx(vmx)
    for level, message in findings:
        print("%-5s %s" % (level, message))
    errors = sum(1 for level, _ in findings if level == "ERROR")
    print("%s: %d error(s), %d warning(s)" % (
        args.vmx, errors, sum(1 for level, _ in findings if level == "WARN")))
    return EXIT_FAIL if errors else EXIT_OK


def cmd_vnc(args):
    vmx = _load_for_edit(args)
    vmx.unset("RemoteDisplay.vnc.key")
    if args.off:
        vmx.unset("RemoteDisplay.vnc.password")
        vmx.set("RemoteDisplay.vnc.enabled", "FALSE")
        return _finish(vmx, args)
    if args.port is None:
        print("vmx: --port is required to enable VNC", file=sys.stderr)
        return EXIT_USAGE
    password = None
    if args.generate_password:
        if os.path.exists(args.generate_password):
            print("vmx: %s exists; pass it with --password-file instead"
                  % args.generate_password, file=sys.stderr)
            return EXIT_USAGE
        password = new_password(8)
    elif args.password_file:
        password = read_secret(args.password_file)
    elif not args.no_password:
        print("vmx: give --generate-password FILE or --password-file FILE "
              "(or --no-password to leave VNC open)", file=sys.stderr)
        return EXIT_USAGE
    if password is not None and not 1 <= len(password.encode("utf-8")) <= 8:
        print("vmx: VNC authentication uses at most 8 bytes of the password; "
              "use one of 1 to 8 ASCII characters", file=sys.stderr)
        return EXIT_USAGE
    vmx.set("RemoteDisplay.vnc.enabled", "TRUE")
    vmx.set("RemoteDisplay.vnc.port", str(args.port))
    vmx.set("RemoteDisplay.vnc.ip", args.ip)
    if password is None:
        vmx.unset("RemoteDisplay.vnc.password")
    else:
        vmx.set("RemoteDisplay.vnc.password", password)
    if args.generate_password and not args.dry_run:
        write_secret(args.generate_password, password)
        print("VNC password written to %s (not shown)" % args.generate_password)
    return _finish(vmx, args)


def _serial_index(vmx, args):
    if args.index is not None:
        return args.index
    values = vmx.values()
    if args.off:
        used = [n for n in range(4)
                if values.get("serial%d.present" % n, "").upper() == "TRUE"]
        if len(used) != 1:
            raise Refused("pass --index; serial ports in use: %s"
                          % (", ".join("serial%d" % n for n in used) or "none"))
        return used[0]
    target = args.file or args.pipe
    for n in range(4):
        if target and values.get("serial%d.filename" % n, "").lower().endswith(
                target.lower()):
            return n
    for n in range(4):
        if values.get("serial%d.present" % n, "").upper() != "TRUE":
            return n
    raise Refused("all four serial ports are in use; pass --index")


def pipe_name(name):
    if os.name == "nt":
        return name if name.startswith("\\\\.\\pipe\\") else "\\\\.\\pipe\\" + name
    return name if name.startswith("/") else "/tmp/" + name


def cmd_serial(args):
    vmx = _load_for_edit(args)
    if not (args.off or args.file or args.pipe):
        print("vmx: give --file PATH, --pipe NAME or --off", file=sys.stderr)
        return EXIT_USAGE
    n = _serial_index(vmx, args)
    p = "serial%d." % n
    if args.off:
        vmx.set(p + "present", "FALSE")
        return _finish(vmx, args)
    vmx.set(p + "present", "TRUE")
    if args.file:
        vmx.set(p + "fileType", "file")
        vmx.set(p + "fileName", args.file)
        vmx.set(p + "tryNoRxLoss", "FALSE")
        vmx.unset(p + "pipe.endPoint")
    else:
        vmx.set(p + "fileType", "pipe")
        vmx.set(p + "fileName", pipe_name(args.pipe))
        vmx.set(p + "pipe.endPoint", args.pipe_end)
        vmx.set(p + "tryNoRxLoss", "TRUE")
    vmx.set(p + "yieldOnMsrRead", "TRUE")
    print("serial%d (COM%d in a Windows guest, ttyS%d in Linux)" % (n, n + 1, n))
    return _finish(vmx, args)


def _free_slot(values, prefer):
    if prefer:
        return prefer
    if values.get("sata0.present", "").upper() == "TRUE":
        for n in range(1, 30):
            if values.get("sata0:%d.present" % n, "").upper() != "TRUE":
                return "sata0:%d" % n
    for slot in ("ide1:0", "ide1:1", "ide0:1"):
        bus = slot.split(":")[0]
        if (values.get(bus + ".present", "").upper() == "TRUE"
                and values.get(slot + ".present", "").upper() != "TRUE"):
            return slot
    return None


def cmd_cdrom(args):
    vmx = _load_for_edit(args)
    values = vmx.values()
    if args.eject:
        slot = args.slot
        if not slot:
            hits = [k[:-len(".devicetype")] for k, v in values.items()
                    if k.endswith(".devicetype") and v.lower() == "cdrom-image"]
            if len(hits) != 1:
                print("vmx: pass --slot; CD-ROM images are on: %s"
                      % (", ".join(hits) or "none"), file=sys.stderr)
                return EXIT_USAGE
            slot = hits[0]
        vmx.set(slot + ".present", "FALSE")
        return _finish(vmx, args)
    if not args.iso:
        print("vmx: give --iso PATH or --eject", file=sys.stderr)
        return EXIT_USAGE
    slot = args.slot
    if not slot:
        for key, value in values.items():
            if (key.endswith(".filename") and value.lower() == args.iso.lower()
                    and values.get(key[:-len(".filename")] + ".devicetype") == "cdrom-image"):
                slot = key[:-len(".filename")]
        slot = slot or _free_slot(values, None)
    if not slot:
        vmx.set("sata0.present", "TRUE")
        slot = "sata0:1"
    vmx.set(slot + ".present", "TRUE")
    vmx.set(slot + ".deviceType", "cdrom-image")
    vmx.set(slot + ".fileName", args.iso)
    vmx.set(slot + ".startConnected", "TRUE")
    print("CD-ROM %s -> %s" % (slot, args.iso))
    return _finish(vmx, args)


def cmd_floppy(args):
    vmx = _load_for_edit(args)
    if args.eject:
        vmx.set("floppy0.present", "FALSE")
        return _finish(vmx, args)
    if not args.image:
        print("vmx: give --image PATH or --eject", file=sys.stderr)
        return EXIT_USAGE
    vmx.set("floppy0.present", "TRUE")
    vmx.set("floppy0.fileType", "file")
    vmx.set("floppy0.fileName", args.image)
    vmx.set("floppy0.startConnected", "TRUE")
    return _finish(vmx, args)


ISOLATION = (
    ("isolation.tools.copy.disable", "TRUE"),
    ("isolation.tools.paste.disable", "TRUE"),
    ("isolation.tools.dnd.disable", "TRUE"),
    ("isolation.tools.hgfs.disable", "TRUE"),
    ("hgfs.mapRootShare", "FALSE"),
    ("hgfs.linkRootShare", "FALSE"),
)


def cmd_isolate(args):
    vmx = _load_for_edit(args)
    for key, value in ISOLATION:
        vmx.set(key, value)
    values = vmx.values()
    if values.get("remotedisplay.vnc.enabled", "").upper() == "TRUE":
        vmx.set("RemoteDisplay.vnc.ip", "127.0.0.1")
    if args.no_network:
        for key, value in list(values.items()):
            m = re.match(r"(ethernet\d+)\.present$", key)
            if m and value.upper() == "TRUE":
                vmx.set(m.group(1) + ".present", "FALSE")
    return _finish(vmx, args)


def build_parser():
    ap = argparse.ArgumentParser(
        description="Read and safely edit VMware .vmx files")
    ap.add_argument("--version", action="version", version="vmx.py " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def edit_flags(p):
        p.add_argument("--dry-run", action="store_true",
                       help="print the change without writing the file")
        p.add_argument("--force", action="store_true",
                       help="edit despite a stale .lck folder (never a running VM)")

    p = sub.add_parser("show", help="print settings, secrets redacted")
    p.add_argument("vmx")
    p.add_argument("--prefix")
    p.add_argument("--show-secrets", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("get", help="print one value")
    p.add_argument("vmx")
    p.add_argument("key")
    p.add_argument("--show-secrets", action="store_true")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("set", help="set KEY=VALUE pairs in place")
    p.add_argument("vmx")
    p.add_argument("pairs", nargs="+", metavar="KEY=VALUE")
    edit_flags(p)
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("unset", help="remove keys (a trailing * matches a prefix)")
    p.add_argument("vmx")
    p.add_argument("keys", nargs="+")
    edit_flags(p)
    p.set_defaults(func=cmd_unset)

    p = sub.add_parser("check", help="lint for the mistakes that stop a VM booting")
    p.add_argument("vmx")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("vnc", help="enable or disable VNC on loopback")
    p.add_argument("vmx")
    p.add_argument("--port", type=int)
    p.add_argument("--ip", default="127.0.0.1")
    p.add_argument("--password-file")
    p.add_argument("--generate-password", metavar="FILE",
                   help="create an 8-character password in FILE (never printed)")
    p.add_argument("--no-password", action="store_true")
    p.add_argument("--off", action="store_true")
    edit_flags(p)
    p.set_defaults(func=cmd_vnc)

    p = sub.add_parser("serial", help="add a serial port backed by a file or pipe")
    p.add_argument("vmx")
    p.add_argument("--file", help="host file the guest's output is written to")
    p.add_argument("--pipe", help="named pipe (Windows) or socket path (Linux)")
    p.add_argument("--pipe-end", choices=("server", "client"), default="server")
    p.add_argument("--index", type=int, choices=range(4))
    p.add_argument("--off", action="store_true")
    edit_flags(p)
    p.set_defaults(func=cmd_serial)

    p = sub.add_parser("cdrom", help="attach or eject an ISO")
    p.add_argument("vmx")
    p.add_argument("--iso")
    p.add_argument("--slot", help="device such as sata0:1 or ide1:0")
    p.add_argument("--eject", action="store_true")
    edit_flags(p)
    p.set_defaults(func=cmd_cdrom)

    p = sub.add_parser("floppy", help="attach or eject a floppy image")
    p.add_argument("vmx")
    p.add_argument("--image")
    p.add_argument("--eject", action="store_true")
    edit_flags(p)
    p.set_defaults(func=cmd_floppy)

    p = sub.add_parser("isolate", help="cut clipboard, drag and drop, shared "
                                       "folders; keep VNC on loopback")
    p.add_argument("vmx")
    p.add_argument("--no-network", action="store_true",
                   help="also disconnect every network adapter")
    edit_flags(p)
    p.set_defaults(func=cmd_isolate)
    return ap


def safe_streams():
    """.vmx values can hold characters the host console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    safe_streams()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Refused as exc:
        print("vmx: refused: %s" % exc, file=sys.stderr)
        return EXIT_REFUSED
    except (OSError, UnicodeError, ValueError) as exc:
        print("vmx: %s" % exc, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
