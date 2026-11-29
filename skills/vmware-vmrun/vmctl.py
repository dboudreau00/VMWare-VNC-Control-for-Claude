#!/usr/bin/env python3
r"""Drive VMware VMs through vmrun, with the known traps handled.

WHY THIS EXISTS
    vmrun is the hypervisor's own CLI and the one channel into a guest that
    needs no network. Used raw, it bites:
    - guest programs print nothing back: runProgramInGuest returns an exit
      code and no stdout, so output goes to a guest file that is copied out;
    - quoting does not survive host shell, vmrun and guest intact, so
      PowerShell goes in as -EncodedCommand and scripts go in as files;
    - runScriptInGuest kills the script's process tree when the script
      returns, so a job backgrounded with `&` or nohup dies; it needs setsid;
    - checkToolsState can say "running" before guest operations work, so
      readiness is a real guest operation that succeeds;
    - a hung guest operation blocks forever, so every call has a timeout;
    - -gp puts the guest password on vmrun's command line; this tool reads it
      from a file and scrubs it from everything it prints.

USAGE
    vmctl.py doctor
    vmctl.py list
    vmctl.py status VM.vmx [--json]
    vmctl.py start VM.vmx [--gui] [--wait-tools 900]
    vmctl.py stop VM.vmx [--hard]
    vmctl.py wait-tools VM.vmx --timeout 900
    vmctl.py run VM.vmx -- 'uname -a; id'                  # Linux guest: bash
    vmctl.py run VM.vmx --shell powershell -- 'Get-Service | Select -First 3'
    vmctl.py run VM.vmx --script-file setup.ps1 --timeout 1800
    vmctl.py push VM.vmx local.zip 'C:\lab\local.zip'
    vmctl.py pull VM.vmx /var/log/syslog ./syslog.txt
    vmctl.py snapshot VM.vmx clean        vmctl.py revert VM.vmx clean
    vmctl.py var set VM.vmx stage ready   vmctl.py var get VM.vmx stage
    vmctl.py screenshot VM.vmx shot.png
    vmctl.py memdump VM.vmx --out dumps/

GUEST CREDENTIALS
    --guest-user and --guest-password-file, or VMCTL_GUEST_USER and
    VMCTL_GUEST_PASSWORD_FILE, or guest-user.txt and guest-password.txt next
    to the .vmx (the layout mkvm.py writes). The password is never printed.

EXIT CODES
    0 ok, 1 timed out or not found, 2 usage or vmrun error,
    3 refused (protected VM). `run` exits with the guest program's exit
    code, or 125 when the run itself failed (credentials, Tools not running).
"""

import argparse
import base64
import codecs
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

__version__ = "2.0.0"

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3
EXIT_RUN_ERROR = 125

POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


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


class VmrunError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Vmrun:
    """vmrun with timeouts, credentials from files, and secrets scrubbed."""

    def __init__(self, path=None, host_type=None, timeout=300, user=None,
                 password=None, vm_password=None):
        self.path = path or find_vmware_tool("vmrun", "VMRUN")
        if not self.path:
            raise VmrunError("vmrun not found; install VMware Workstation, or set "
                             "VMRUN to its full path")
        self.host_type = host_type or default_host_type()
        self.timeout = timeout
        self.user, self.password, self.vm_password = user, password, vm_password

    def argv(self, cmd, args, guest=False):
        argv = tool_command(self.path) + ["-T", self.host_type]
        if self.vm_password:
            argv += ["-vp", self.vm_password]
        if guest:
            if not self.user or self.password is None:
                raise VmrunError(
                    "guest operations need credentials: --guest-user with "
                    "--guest-password-file, VMCTL_GUEST_USER with "
                    "VMCTL_GUEST_PASSWORD_FILE, or guest-user.txt and "
                    "guest-password.txt next to the .vmx")
            argv += ["-gu", self.user, "-gp", self.password]
        return argv + [cmd] + [str(a) for a in args]

    def scrub(self, text):
        for secret in (self.password, self.vm_password):
            if secret:
                text = text.replace(secret, "***")
        return text

    def call(self, cmd, *args, guest=False, timeout=None, check=True):
        """(exit status, combined output); raises VmrunError on failure."""
        argv = self.argv(cmd, args, guest)
        limit = timeout or self.timeout
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  errors="replace", timeout=limit)
        except subprocess.TimeoutExpired:
            raise VmrunError("vmrun %s did not answer within %.0f s (a hung guest "
                             "operation, a busy VM, or a modal dialog in "
                             "Workstation)" % (cmd, limit))
        except OSError as exc:
            raise VmrunError("cannot run vmrun (%s): %s" % (self.path, exc))
        out = self.scrub(((proc.stdout or "") + (proc.stderr or "")).strip())
        if check and proc.returncode != 0:
            raise VmrunError(out or "vmrun %s failed (exit status %d)"
                             % (cmd, proc.returncode), proc.returncode)
        return proc.returncode, out


# ---------------------------------------------------------------- helpers

def resolve_vmx(path):
    """A .vmx path, or the single .vmx inside a VM folder."""
    if os.path.isdir(path):
        found = sorted(glob.glob(os.path.join(path, "*.vmx")))
        if len(found) != 1:
            raise VmrunError("%s holds %d .vmx files; name one" % (path, len(found)))
        return found[0]
    return path


def read_secret(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8-sig").rstrip("\r\n")


def resolve_credentials(args, vmx):
    user = args.guest_user or os.environ.get("VMCTL_GUEST_USER")
    pw_file = args.guest_password_file or os.environ.get("VMCTL_GUEST_PASSWORD_FILE")
    password = None if pw_file else os.environ.get("VMCTL_GUEST_PASSWORD")
    if vmx:
        folder = os.path.dirname(os.path.abspath(vmx))
        if not user and os.path.isfile(os.path.join(folder, "guest-user.txt")):
            user = read_secret(os.path.join(folder, "guest-user.txt"))
        if not pw_file and password is None and os.path.isfile(
                os.path.join(folder, "guest-password.txt")):
            pw_file = os.path.join(folder, "guest-password.txt")
    if pw_file:
        password = read_secret(pw_file)
    return user, password


def guest_family(vmx, override=None):
    if override:
        return override
    try:
        guest = read_vmx_values(vmx).get("guestos", "")
    except OSError:
        guest = ""
    return "windows" if guest.lower().startswith("win") else "linux"


def is_running(vr, vmx):
    _code, out = vr.call("list", timeout=60)
    lines = [line.strip() for line in out.splitlines()[1:] if line.strip()]
    return _norm_path(vmx) in {_norm_path(line) for line in lines}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def decode_log(data):
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return data.decode("utf-16", "replace")
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def ps_quote(text):
    return "'" + text.replace("'", "''") + "'"


# ---------------------------------------------------------------- guest ops

def wait_tools(vr, vmx, timeout, family, probe=None, interval=5.0):
    """(ready, detail): ready once a real guest operation succeeds."""
    deadline = time.monotonic() + timeout
    probe = probe or ("C:\\Windows" if family == "windows" else "/")
    state = "no answer"
    while True:
        try:
            _code, state = vr.call("checkToolsState", vmx, timeout=60, check=False)
        except VmrunError as exc:
            state = str(exc)
        if state.strip() in ("running", "installed"):
            if vr.user and vr.password is not None:
                try:
                    _code, out = vr.call("directoryExistsInGuest", vmx, probe,
                                         guest=True, timeout=60, check=False)
                    if "exists" in out and "not exist" not in out:
                        return True, "guest operations work"
                    state = out or state
                except VmrunError as exc:
                    state = str(exc)
            else:
                return True, "Tools %s (no credentials, so no guest operation was tried)" % state.strip()
        if time.monotonic() >= deadline:
            return False, state.strip()
        time.sleep(interval)


def guest_run(vr, vmx, family, shell, script, timeout, detach=False, sudo=False,
              keep=False, interactive=False, out=None):
    """Run a script in the guest; returns (exit code, output text, paths)."""
    out = out or sys.stdout
    run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    if family == "windows":
        gdir = "C:\\Windows\\Temp\\vmctl"
        ext = ".cmd" if shell == "cmd" else ".ps1"
        join = "\\"
    else:
        gdir = "/tmp/vmctl"
        ext = ".sh"
        join = "/"
    gscript, glog, grc = (gdir + join + run_id + ext, gdir + join + run_id + ".log",
                          gdir + join + run_id + ".rc")

    if family == "windows" and shell == "cmd":
        body = ("@echo off\r\n" + script.replace("\r\n", "\n").replace("\n", "\r\n")).encode("utf-8")
    elif family == "windows":
        body = codecs.BOM_UTF8 + script.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    else:
        body = script.replace("\r\n", "\n").encode("utf-8")

    vr.call("createDirectoryInGuest", vmx, gdir, guest=True, timeout=120, check=False)
    fd, host_tmp = tempfile.mkstemp(prefix="vmctl-", suffix=ext)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        vr.call("CopyFileFromHostToGuest", vmx, host_tmp, gscript, guest=True, timeout=300)
    finally:
        os.remove(host_tmp)

    if family == "windows":
        inner = ("& $env:ComSpec /c %s" % ps_quote(gscript) if shell == "cmd"
                 else "& %s" % ps_quote(gscript))
        wrapper = ("$ProgressPreference = 'SilentlyContinue'; "
                   "$PSDefaultParameterValues['Out-File:Width'] = 4096; "
                   "$global:LASTEXITCODE = 0; "
                   "& { try { %s } catch { $_ | Out-String; $global:LASTEXITCODE = 1 } } *> %s; "
                   "$code = $global:LASTEXITCODE; if ($null -eq $code) { $code = 0 }; "
                   "Set-Content -LiteralPath %s -Value $code -Encoding ASCII; exit $code"
                   % (inner, ps_quote(glog), ps_quote(grc)))
        encoded = base64.b64encode(wrapper.encode("utf-16-le")).decode("ascii")
        flags = (["-noWait"] if detach else []) + (["-interactive"] if interactive else [])
        code, text = vr.call("runProgramInGuest", vmx, *flags, POWERSHELL, "-NoProfile",
                             "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-EncodedCommand", encoded, guest=True, timeout=timeout,
                             check=False)
    else:
        runner = "sudo -n bash" if sudo else "bash"
        if detach:
            line = ("setsid nohup bash -c '%s %s > %s 2>&1; echo $? > %s' "
                    "< /dev/null > /dev/null 2>&1 &" % (runner, gscript, glog, grc))
        else:
            line = "%s %s > %s 2>&1; rc=$?; echo $rc > %s; exit $rc" % (runner, gscript, glog, grc)
        code, text = vr.call("runScriptInGuest", vmx, "/bin/bash", line, guest=True,
                             timeout=timeout, check=False)

    if text.startswith("Error:"):
        raise VmrunError(text, code)
    if detach:
        return 0, "", (gscript, glog, grc)

    rc = None
    fd, host_rc = tempfile.mkstemp(prefix="vmctl-rc-")
    os.close(fd)
    try:
        c, _t = vr.call("CopyFileFromGuestToHost", vmx, grc, host_rc, guest=True,
                        timeout=120, check=False)
        if c == 0:
            with open(host_rc, "rb") as fh:
                m = re.search(rb"-?\d+", fh.read())
            rc = int(m.group(0)) if m else None
    finally:
        os.remove(host_rc)
    if rc is None:
        m = re.search(r"exit code: (-?\d+)", text)
        if m:
            rc = int(m.group(1))
        elif code == 0:
            rc = 0

    output = ""
    fd, host_log = tempfile.mkstemp(prefix="vmctl-log-")
    os.close(fd)
    try:
        c, _t = vr.call("CopyFileFromGuestToHost", vmx, glog, host_log, guest=True,
                        timeout=300, check=False)
        if c == 0:
            with open(host_log, "rb") as fh:
                output = decode_log(fh.read()).replace("\r\n", "\n")
    finally:
        os.remove(host_log)
    if not keep:
        for path in (gscript, glog, grc):
            vr.call("deleteFileInGuest", vmx, path, guest=True, timeout=60, check=False)
    if rc is None:
        raise VmrunError(text or "the guest program did not report an exit code", code)
    return rc, output, (gscript, glog, grc)


# ---------------------------------------------------------------- commands

def need_vm(args):
    vmx = resolve_vmx(args.vmx)
    ensure_not_protected(vmx)
    return vmx


def make_vmrun(args, vmx=None):
    user, password = resolve_credentials(args, vmx)
    vm_password = read_secret(args.vm_password_file) if args.vm_password_file else None
    return Vmrun(args.vmrun, args.host_type, args.call_timeout, user, password, vm_password)


def cmd_doctor(args):
    vmrun = args.vmrun or find_vmware_tool("vmrun", "VMRUN")
    print("python     : %s" % sys.version.split()[0])
    print("host type  : %s" % (args.host_type or default_host_type()))
    for name, env in (("vmrun", "VMRUN"), ("vmcli", "VMCLI"),
                      ("vmware-vdiskmanager", "VDISKMANAGER"), ("vmss2core", "VMSS2CORE"),
                      ("vnetsniffer", None), ("mkisofs", None)):
        print("%-11s: %s" % (name, find_vmware_tool(name, env) or "not found"))
    if vmrun:
        try:
            proc = subprocess.run(tool_command(vmrun), capture_output=True, text=True,
                                  errors="replace", timeout=60)
            m = re.search(r"vmrun version (\S+)", proc.stdout or "")
            print("vmrun ver  : %s" % (m.group(1) if m else "unknown"))
            running = running_vmx_paths()
            print("running VMs: %s" % ("unknown" if running is None else len(running)))
        except (OSError, subprocess.TimeoutExpired) as exc:
            print("vmrun ver  : cannot run (%s)" % exc)
    path = os.environ.get(PROTECT_ENV + "_FILE", PROTECT_FILE)
    try:
        count = len(protected_entries())
        print("protected  : %d entr%s (%s%s)" % (count, "y" if count == 1 else "ies", path,
                                                 "" if os.path.exists(path) else ", absent"))
    except Refused as exc:
        print("protected  : UNREADABLE, everything refused (%s)" % exc)
    return EXIT_OK


def cmd_list(args):
    vr = make_vmrun(args)
    _code, out = vr.call("list")
    print(out)
    return EXIT_OK


def cmd_status(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    values = read_vmx_values(vmx)
    info = {"vmx": vmx, "running": is_running(vr, vmx),
            "guestOS": values.get("guestos"), "lock": os.path.exists(vmx + ".lck")}
    if info["running"]:
        _c, tools = vr.call("checkToolsState", vmx, check=False)
        info["tools"] = tools.strip()
        c, ip = vr.call("getGuestIPAddress", vmx, check=False, timeout=60)
        info["ip"] = ip.strip() if c == 0 and not ip.startswith("Error") else None
    if values.get("remotedisplay.vnc.enabled", "").upper() == "TRUE":
        info["vnc"] = "%s:%s" % (values.get("remotedisplay.vnc.ip", "0.0.0.0"),
                                 values.get("remotedisplay.vnc.port", "5900"))
    serial = [values.get("serial%d.filename" % n) for n in range(4)
              if values.get("serial%d.present" % n, "").upper() == "TRUE"]
    if serial:
        info["serial"] = serial
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        for key, value in info.items():
            print("%-8s: %s" % (key, ", ".join(value) if isinstance(value, list) else value))
    return EXIT_OK


def cmd_power(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    op = args.cmd
    if op == "start":
        if is_running(vr, vmx):
            print("%s is already running" % vmx)
        else:
            # Synchronous on purpose: a detached start has made the VMX
            # process exit during power-on ("VMX idle exit").
            vr.call("start", vmx, "gui" if args.gui else "nogui", timeout=args.call_timeout)
            print("started %s" % vmx)
        if args.wait_tools:
            ok, detail = wait_tools(vr, vmx, args.wait_tools, guest_family(vmx, args.os))
            print("tools: %s" % detail)
            return EXIT_OK if ok else EXIT_FAIL
        return EXIT_OK
    mode = []
    if op in ("stop", "reset", "suspend"):
        mode = ["hard" if args.hard else "soft"]
    vr.call(op, vmx, *mode)
    print("%s %s%s" % (op, vmx, " (%s)" % mode[0] if mode else ""))
    return EXIT_OK


def cmd_wait_tools(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    ok, detail = wait_tools(vr, vmx, args.timeout, guest_family(vmx, args.os), args.probe,
                            args.interval)
    if ok:
        print("ready: %s" % detail)
        return EXIT_OK
    print("not ready after %.0f s: %s" % (args.timeout, detail))
    return EXIT_FAIL


def cmd_wait_ip(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    deadline = time.monotonic() + args.timeout
    while True:
        code, out = vr.call("getGuestIPAddress", vmx, check=False, timeout=120)
        if code == 0 and re.match(r"^[0-9a-fA-F.:]+$", out.strip()):
            print(out.strip())
            return EXIT_OK
        if time.monotonic() >= deadline:
            print("no IP address after %.0f s: %s" % (args.timeout, out), file=sys.stderr)
            return EXIT_FAIL
        time.sleep(5)


def cmd_run(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    family = guest_family(vmx, args.os)
    shell = args.shell or ("powershell" if family == "windows" else "bash")
    if family == "windows" and shell not in ("powershell", "cmd"):
        print("vmctl: a Windows guest runs --shell powershell or cmd", file=sys.stderr)
        return EXIT_USAGE
    if family != "windows" and shell != "bash":
        print("vmctl: a Linux guest runs --shell bash", file=sys.stderr)
        return EXIT_USAGE
    if args.script_file:
        with open(args.script_file, "rb") as fh:
            script = fh.read().decode("utf-8-sig")
    elif args.stdin:
        script = sys.stdin.read()
    else:
        command = list(args.command)
        if not command:
            print("vmctl: give a command after --, --script-file or --stdin", file=sys.stderr)
            return EXIT_USAGE
        script = " ".join(command)
    started = time.monotonic()
    rc, output, paths = guest_run(vr, vmx, family, shell, script, args.timeout,
                                  detach=args.detach, sudo=args.sudo, keep=args.keep,
                                  interactive=args.interactive)
    if args.detach:
        print("started in the background; output goes to %s and the exit code to %s "
              "(pull them later)" % (paths[1], paths[2]))
        return EXIT_OK
    if output:
        sys.stdout.write(output if output.endswith("\n") else output + "\n")
    print("[guest exit %d after %.0f s]" % (rc, time.monotonic() - started), file=sys.stderr)
    if args.evidence:
        os.makedirs(args.evidence, exist_ok=True)
        stem = os.path.join(args.evidence, os.path.basename(paths[0]).rsplit(".", 1)[0])
        with open(stem + ".script.txt", "w", encoding="utf-8") as fh:
            fh.write(script)
        with open(stem + ".output.txt", "w", encoding="utf-8") as fh:
            fh.write(output)
        with open(stem + ".exit.txt", "w", encoding="utf-8") as fh:
            fh.write("%d\n" % rc)
    return rc


def cmd_copy(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    if args.cmd == "push":
        vr.call("CopyFileFromHostToGuest", vmx, args.source, args.dest, guest=True,
                timeout=args.call_timeout)
        local = args.source
    else:
        dest = args.dest
        if os.path.isdir(dest):
            dest = os.path.join(dest, args.source.replace("\\", "/").rstrip("/").split("/")[-1])
        vr.call("CopyFileFromGuestToHost", vmx, args.source, dest, guest=True,
                timeout=args.call_timeout)
        local = args.dest = dest
    print("%s %s -> %s (%d bytes, sha256 %s)" % (
        "pushed" if args.cmd == "push" else "pulled", args.source, args.dest,
        os.path.getsize(local), sha256(local)))
    return EXIT_OK


def cmd_guest_fs(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    if args.cmd == "ls":
        _c, out = vr.call("listDirectoryInGuest", vmx, args.path, guest=True)
    elif args.cmd == "ps":
        _c, out = vr.call("listProcessesInGuest", vmx, guest=True)
    elif args.cmd == "kill":
        _c, out = vr.call("killProcessInGuest", vmx, args.pid, guest=True)
        out = out or "killed %s" % args.pid
    elif args.cmd == "exists":
        _c, f = vr.call("fileExistsInGuest", vmx, args.path, guest=True, check=False)
        _c, d = vr.call("directoryExistsInGuest", vmx, args.path, guest=True, check=False)
        is_file = "exists" in f and "not exist" not in f
        is_dir = "exists" in d and "not exist" not in d
        print("file" if is_file else ("directory" if is_dir else "absent"))
        return EXIT_OK if is_file or is_dir else EXIT_FAIL
    elif args.cmd == "mkdir":
        _c, out = vr.call("createDirectoryInGuest", vmx, args.path, guest=True)
        out = out or "created %s" % args.path
    else:
        _c, out = vr.call("deleteFileInGuest", vmx, args.path, guest=True)
        out = out or "deleted %s" % args.path
    print(out)
    return EXIT_OK


def cmd_snapshots(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    if args.cmd == "snapshot":
        if "/" in args.name:
            print("vmctl: a snapshot name must not contain '/'", file=sys.stderr)
            return EXIT_USAGE
        vr.call("snapshot", vmx, args.name, timeout=args.call_timeout)
        print("snapshot %r taken" % args.name)
    elif args.cmd == "snapshots":
        _c, out = vr.call("listSnapshots", vmx, *(["showTree"] if args.tree else []))
        print(out)
    elif args.cmd == "revert":
        vr.call("revertToSnapshot", vmx, args.name, timeout=args.call_timeout)
        print("reverted to %r; the VM is %s" % (
            args.name, "running" if is_running(vr, vmx) else
            "off or suspended (start it to continue)"))
    else:
        vr.call("deleteSnapshot", vmx, args.name,
                *(["andDeleteChildren"] if args.children else []), timeout=args.call_timeout)
        print("snapshot %r deleted%s" % (args.name, " with its children" if args.children else ""))
    return EXIT_OK


def cmd_var(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    if args.action == "set":
        if args.value is None:
            print("vmctl: var set needs a VALUE", file=sys.stderr)
            return EXIT_USAGE
        vr.call("writeVariable", vmx, args.scope, args.name, args.value)
        print("%s %s set" % (args.scope, args.name))
    else:
        _c, out = vr.call("readVariable", vmx, args.scope, args.name)
        print(out)
    return EXIT_OK


def cmd_share(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    if args.action in ("enable", "disable"):
        vr.call(args.action + "SharedFolders", vmx, *(["runtime"] if args.runtime else []))
    elif args.action == "add":
        vr.call("addSharedFolder", vmx, args.name, args.host_path)
        if args.readonly:
            vr.call("setSharedFolderState", vmx, args.name, args.host_path, "readonly")
    else:
        vr.call("removeSharedFolder", vmx, args.name)
    print("shared folders: %s done" % args.action)
    return EXIT_OK


def cmd_clone(args):
    src = need_vm(args)
    vr = make_vmrun(args, src)
    extra = []
    if args.snapshot:
        extra.append("-snapshot=%s" % args.snapshot)
    if args.name:
        extra.append("-cloneName=%s" % args.name)
    if args.kind == "linked" and not args.snapshot:
        print("vmctl: a linked clone needs --snapshot (it depends on that snapshot)",
              file=sys.stderr)
        return EXIT_USAGE
    if is_running(vr, src):
        print("vmctl: vmrun clones only a powered-off VM, even a linked clone from a "
              "snapshot; stop %s first" % src, file=sys.stderr)
        return EXIT_USAGE
    try:
        vr.call("clone", src, args.dest, args.kind, *extra, timeout=args.call_timeout)
    except VmrunError as exc:
        if args.snapshot and "should not be powered on" in str(exc):
            raise VmrunError("%s (snapshot %r was taken while the VM ran; vmrun clones "
                             "only from a snapshot taken with the VM off)"
                             % (exc, args.snapshot))
        raise
    print("cloned %s -> %s (%s)" % (src, args.dest, args.kind))
    return EXIT_OK


def cmd_screenshot(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    out = os.path.abspath(args.out)
    vmcli = find_vmware_tool("vmcli", "VMCLI")
    tried = []
    if vmcli and not args.vmrun_only:
        try:
            proc = subprocess.run(tool_command(vmcli) + [vmx, "MKS", "captureScreenshot", out],
                                  capture_output=True, text=True, errors="replace",
                                  timeout=args.call_timeout)
            if os.path.isfile(out) and os.path.getsize(out) > 0:
                print("%s (vmcli MKS captureScreenshot, %d bytes)" % (out, os.path.getsize(out)))
                return EXIT_OK
            tried.append("vmcli: %s" % ((proc.stdout or "") + (proc.stderr or "")).strip())
        except (OSError, subprocess.TimeoutExpired) as exc:
            tried.append("vmcli: %s" % exc)
    if vr.user and vr.password is not None:
        code, text = vr.call("captureScreen", vmx, out, guest=True, check=False)
        if code == 0 and os.path.isfile(out):
            print("%s (vmrun captureScreen, %d bytes)" % (out, os.path.getsize(out)))
            return EXIT_OK
        tried.append("vmrun captureScreen: %s" % text)
    print("vmctl: no screenshot (%s); vnc.py works below the guest OS"
          % ("; ".join(tried) or "no method available"), file=sys.stderr)
    return EXIT_FAIL


VMSS2CORE_FLAGS = {"windows": ["-W8"], "windows-legacy": ["-W"],
                   "windows-kernel": ["-WK"], "physical": ["-M"]}


def newest(pattern):
    found = glob.glob(pattern)
    return max(found, key=os.path.getmtime) if found else None


def cmd_memdump(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    tool = find_vmware_tool("vmss2core", "VMSS2CORE")
    if not tool:
        print("vmctl: vmss2core not found (it ships with Workstation and Fusion)",
              file=sys.stderr)
        return EXIT_USAGE
    folder = os.path.dirname(os.path.abspath(vmx))
    family = guest_family(vmx, args.os)
    fmt = args.format or ("windows" if family == "windows" else "physical")
    os.makedirs(args.out, exist_ok=True)
    was_running = is_running(vr, vmx)
    if args.via == "suspend":
        if was_running:
            vr.call("suspend", vmx, "hard", timeout=args.call_timeout)
        state = newest(os.path.join(folder, "*.vmss"))
    else:
        if not was_running:
            print("vmctl: --via snapshot needs a running VM", file=sys.stderr)
            return EXIT_USAGE
        name = "memdump-%s" % time.strftime("%Y%m%dT%H%M%S")
        vr.call("snapshot", vmx, name, timeout=args.call_timeout)
        state = newest(os.path.join(folder, "*.vmsn"))
    if not state:
        print("vmctl: no suspend or snapshot state file found in %s" % folder, file=sys.stderr)
        return EXIT_FAIL
    vmem = os.path.splitext(state)[0] + ".vmem"
    if not os.path.exists(vmem):
        vmem = newest(os.path.join(folder, "*.vmem")) or vmem
    argv = tool_command(tool) + VMSS2CORE_FLAGS[fmt] + [state] + (
        [vmem] if os.path.exists(vmem) else [])
    before = set(os.listdir(args.out))
    proc = subprocess.run(argv, cwd=args.out, capture_output=True, text=True,
                          errors="replace", timeout=args.dump_timeout)
    made = sorted(set(os.listdir(args.out)) - before)
    for line in ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-5:]:
        print("vmss2core: %s" % line)
    for name in made:
        path = os.path.join(args.out, name)
        print("%s (%d bytes, sha256 %s)" % (path, os.path.getsize(path), sha256(path)))
    if args.resume and args.via == "suspend" and was_running:
        vr.call("start", vmx, "nogui", timeout=args.call_timeout)
        print("resumed %s" % vmx)
    if args.via == "snapshot":
        if args.delete_snapshot and made:
            vr.call("deleteSnapshot", vmx, name, timeout=args.call_timeout)
            print("snapshot %r deleted" % name)
        else:
            print("snapshot %r kept (it holds the memory image; vmctl.py delete-snapshot "
                  "removes it)" % name)
    if proc.returncode != 0 or not made:
        print("vmctl: vmss2core exit %d, %d file(s) made" % (proc.returncode, len(made)),
              file=sys.stderr)
        return EXIT_FAIL
    return EXIT_OK


def cmd_net(args):
    vr = make_vmrun(args)
    if args.action == "list":
        _c, out = vr.call("listHostNetworks")
    elif args.action == "forwards":
        _c, out = vr.call("listPortForwardings", args.network)
    elif args.action in ("forward-set", "forward-delete") and not (
            args.protocol and args.host_port
            and (args.action == "forward-delete" or (args.guest_ip and args.guest_port))):
        print("vmctl: net %s NETWORK tcp|udp HOST_PORT%s" % (
            args.action, " GUEST_IP GUEST_PORT" if args.action == "forward-set" else ""),
            file=sys.stderr)
        return EXIT_USAGE
    elif args.action == "forward-set":
        _c, out = vr.call("setPortForwarding", args.network, args.protocol, args.host_port,
                          args.guest_ip, args.guest_port,
                          *([args.description] if args.description else []))
        out = out or "forwarding %s %s:%s -> %s:%s set" % (
            args.network, args.protocol, args.host_port, args.guest_ip, args.guest_port)
    else:
        _c, out = vr.call("deletePortForwarding", args.network, args.protocol, args.host_port)
        out = out or "forwarding %s %s:%s deleted" % (args.network, args.protocol, args.host_port)
    print(out)
    return EXIT_OK


def cmd_tools(args):
    vmx = need_vm(args)
    vr = make_vmrun(args, vmx)
    vr.call("installTools", vmx, timeout=args.call_timeout)
    print("VMware Tools installer started in %s (finish it in the guest)" % vmx)
    return EXIT_OK


def add_global_options(p, suppress=False):
    """Global options, accepted before or after the subcommand.

    The copies on each subcommand default to SUPPRESS, so they only set a
    value when given there and never overwrite one given before it.
    """
    def d(value):
        return argparse.SUPPRESS if suppress else value
    p.add_argument("--vmrun", default=d(None), help="path to vmrun (default: found, or $VMRUN)")
    p.add_argument("-T", "--host-type", choices=("ws", "player", "fusion"), default=d(None))
    p.add_argument("--guest-user", default=d(None))
    p.add_argument("--guest-password-file", default=d(None))
    p.add_argument("--vm-password-file", default=d(None), help="password of an encrypted VM")
    p.add_argument("--os", choices=("windows", "linux"), default=d(None),
                   help="override guestOS detection")
    p.add_argument("--call-timeout", type=float, default=d(300),
                   help="seconds before one vmrun call is abandoned")


def build_parser():
    ap = argparse.ArgumentParser(description="Drive VMware VMs through vmrun, safely")
    ap.add_argument("--version", action="version", version="vmctl.py " + __version__)
    add_global_options(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="find the tools and show what they report").set_defaults(func=cmd_doctor)
    sub.add_parser("list", help="running VMs").set_defaults(func=cmd_list)

    p = sub.add_parser("status", help="power, Tools, IP, VNC and serial of one VM")
    p.add_argument("vmx")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("start", help="power on and wait until it is on")
    p.add_argument("vmx")
    p.add_argument("--gui", action="store_true")
    p.add_argument("--wait-tools", type=float, metavar="SECONDS")
    p.set_defaults(func=cmd_power)
    for op in ("stop", "reset", "suspend"):
        p = sub.add_parser(op)
        p.add_argument("vmx")
        p.add_argument("--hard", action="store_true", help="no guest shutdown scripts")
        p.set_defaults(func=cmd_power)
    for op in ("pause", "unpause"):
        p = sub.add_parser(op)
        p.add_argument("vmx")
        p.set_defaults(func=cmd_power)

    p = sub.add_parser("wait-tools", help="wait until a guest operation succeeds")
    p.add_argument("vmx")
    p.add_argument("--timeout", type=float, default=900)
    p.add_argument("--probe", help="guest directory to probe (default C:\\Windows or /)")
    p.add_argument("--interval", type=float, default=5, help="seconds between attempts")
    p.set_defaults(func=cmd_wait_tools)

    p = sub.add_parser("wait-ip", help="wait for the guest's IP address")
    p.add_argument("vmx")
    p.add_argument("--timeout", type=float, default=600)
    p.set_defaults(func=cmd_wait_ip)

    p = sub.add_parser("run", help="run a script in the guest and print its output")
    p.add_argument("vmx")
    p.add_argument("command", nargs="*", help="the guest command, best given after --")
    p.add_argument("--shell", choices=("bash", "powershell", "cmd"))
    p.add_argument("--script-file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--timeout", type=float, default=3600)
    p.add_argument("--detach", action="store_true", help="return at once; the job survives")
    p.add_argument("--sudo", action="store_true", help="Linux: run under sudo -n")
    p.add_argument("--interactive", action="store_true",
                   help="Windows: run in the logged-on user's desktop session")
    p.add_argument("--keep", action="store_true", help="leave the script and log in the guest")
    p.add_argument("--evidence", metavar="DIR", help="save script, output and exit code")
    p.set_defaults(func=cmd_run)

    for op, a1, a2 in (("push", "source", "dest"), ("pull", "source", "dest")):
        p = sub.add_parser(op, help="copy one file %s the guest" % ("into" if op == "push" else "out of"))
        p.add_argument("vmx")
        p.add_argument(a1)
        p.add_argument(a2)
        p.set_defaults(func=cmd_copy)

    for op in ("ls", "exists", "mkdir", "rm"):
        p = sub.add_parser(op, help="guest file operation")
        p.add_argument("vmx")
        p.add_argument("path")
        p.set_defaults(func=cmd_guest_fs)
    p = sub.add_parser("ps", help="list guest processes")
    p.add_argument("vmx")
    p.set_defaults(func=cmd_guest_fs)
    p = sub.add_parser("kill", help="kill a guest process")
    p.add_argument("vmx")
    p.add_argument("pid")
    p.set_defaults(func=cmd_guest_fs)

    p = sub.add_parser("snapshot", help="take a snapshot")
    p.add_argument("vmx")
    p.add_argument("name")
    p.set_defaults(func=cmd_snapshots)
    p = sub.add_parser("snapshots", help="list snapshots")
    p.add_argument("vmx")
    p.add_argument("--tree", action="store_true")
    p.set_defaults(func=cmd_snapshots)
    p = sub.add_parser("revert", help="revert to a snapshot")
    p.add_argument("vmx")
    p.add_argument("name")
    p.set_defaults(func=cmd_snapshots)
    p = sub.add_parser("delete-snapshot", help="delete a snapshot (not the VM)")
    p.add_argument("vmx")
    p.add_argument("name")
    p.add_argument("--children", action="store_true")
    p.set_defaults(func=cmd_snapshots)

    p = sub.add_parser("var", help="read or write guestinfo and other VM variables")
    p.add_argument("action", choices=("get", "set"))
    p.add_argument("vmx")
    p.add_argument("name")
    p.add_argument("value", nargs="?")
    p.add_argument("--scope", choices=("guestVar", "runtimeConfig", "guestEnv"),
                   default="guestVar")
    p.set_defaults(func=cmd_var)

    p = sub.add_parser("share", help="host-guest shared folders")
    p.add_argument("action", choices=("enable", "disable", "add", "remove"))
    p.add_argument("vmx")
    p.add_argument("name", nargs="?")
    p.add_argument("host_path", nargs="?")
    p.add_argument("--readonly", action="store_true")
    p.add_argument("--runtime", action="store_true")
    p.set_defaults(func=cmd_share)

    p = sub.add_parser("clone", help="full or linked clone")
    p.add_argument("vmx")
    p.add_argument("dest", help="path of the new .vmx")
    p.add_argument("kind", choices=("full", "linked"))
    p.add_argument("--snapshot")
    p.add_argument("--name")
    p.set_defaults(func=cmd_clone)

    p = sub.add_parser("screenshot", help="screen via vmcli MKS, else vmrun captureScreen")
    p.add_argument("vmx")
    p.add_argument("out")
    p.add_argument("--vmrun-only", action="store_true")
    p.set_defaults(func=cmd_screenshot)

    p = sub.add_parser("memdump", help="memory image via suspend or snapshot + vmss2core")
    p.add_argument("vmx")
    p.add_argument("--out", required=True, help="folder for the dump files")
    p.add_argument("--via", choices=("suspend", "snapshot"), default="suspend")
    p.add_argument("--format", choices=sorted(VMSS2CORE_FLAGS))
    p.add_argument("--resume", action="store_true", help="power back on after a suspend")
    p.add_argument("--delete-snapshot", action="store_true",
                   help="with --via snapshot: delete the snapshot once the dump is written")
    p.add_argument("--dump-timeout", type=float, default=3600)
    p.set_defaults(func=cmd_memdump)

    p = sub.add_parser("net", help="host networks and NAT port forwarding")
    p.add_argument("action", choices=("list", "forwards", "forward-set", "forward-delete"))
    p.add_argument("network", nargs="?", default="vmnet8")
    p.add_argument("protocol", nargs="?", choices=("tcp", "udp"))
    p.add_argument("host_port", nargs="?")
    p.add_argument("guest_ip", nargs="?")
    p.add_argument("guest_port", nargs="?")
    p.add_argument("--description")
    p.set_defaults(func=cmd_net)

    p = sub.add_parser("install-tools", help="start the VMware Tools installer")
    p.add_argument("vmx")
    p.set_defaults(func=cmd_tools)
    for subparser in sub.choices.values():
        add_global_options(subparser, suppress=True)
    return ap


def safe_streams():
    """Guest output can hold characters the host console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    safe_streams()
    # Split off everything after "--" by hand: argparse's REMAINDER would also
    # swallow options written after the VM path (run VM.vmx --shell cmd -- ...).
    argv = list(sys.argv[1:] if argv is None else argv)
    command = None
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    if command is not None:
        if args.cmd != "run":
            print("vmctl: '--' introduces a guest command, which only run takes",
                  file=sys.stderr)
            return EXIT_USAGE
        args.command = list(args.command) + command
    try:
        return args.func(args)
    except Refused as exc:
        print("vmctl: refused: %s" % exc, file=sys.stderr)
        return EXIT_REFUSED
    except VmrunError as exc:
        print("vmctl: %s" % exc, file=sys.stderr)
        return EXIT_RUN_ERROR if args.cmd == "run" else EXIT_USAGE
    except (OSError, ValueError) as exc:
        print("vmctl: %s" % exc, file=sys.stderr)
        return EXIT_RUN_ERROR if args.cmd == "run" else EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
