#!/usr/bin/env python3
r"""Create a VMware Workstation VM from scratch, ready to drive unattended.

WHY THIS EXISTS
    A hand-written .vmx boots only when the details are right, and the wrong
    ones fail late and vaguely: an e1000e or vmxnet3 NIC without PCIe root
    ports has crashed vmware-vmx at power-on ("The operation was canceled"),
    a VM without a serial port has no text console, VNC added afterwards
    costs a power cycle, and an answer file on a CD loses to an install ISO
    that carries its own. This writes a VM folder with all of that handled.

A VM FOLDER HOLDS
    NAME.vmx            the VM
    disk.vmdk           a growable disk, new or converted from --disk-from
    guest-user.txt      the guest account an unattended install creates
    guest-password.txt  its password: generated, never printed
    vnc-password.txt    the VNC password: generated, never printed
    serial.log          COM1 / ttyS0 output, written by VMware while it runs
    unattend.flp        Windows: Autounattend.xml on a floppy, which Setup
                        reads before any CD
    payload.iso         Windows: bootstrap.ps1 + vmlab.json, run at first logon
    seed.iso, seed.flp  Linux with --cloud-init seed-iso or seed-floppy
    vmlab.json          what was built, without secrets

USAGE
    mkvm.py create C:\VMs\u24 --os ubuntu --disk-from noble-cloudimg.vmdk --disk-gb 30
    mkvm.py create C:\VMs\w10 --os windows10 --iso Win10_x64.iso
    mkvm.py create C:\VMs\scratch --os linux --iso distro.iso --nic none
    mkvm.py cloud-init VM.vmx --user-data user-data.yaml     # an existing VM
    mkvm.py answer-file Autounattend.xml --firmware efi --password-file pw.txt
    mkvm.py user-data user-data.yaml --password-file pw.txt

EXIT CODES
    0 ok, 2 usage or I/O error, 3 refused (target exists, or is protected).
"""

import argparse
import base64
import datetime
import glob
import gzip
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "vmware-vmx"))
sys.path.insert(0, HERE)

import mkmedia                                   # noqa: E402
import vmx as vmxlib                             # noqa: E402

__version__ = "2.0.0"

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3

# Windows 11 gets VMware's Windows 10 profile on purpose: Workstation adds a
# vTPM only to an encrypted VM, so the answer file's LabConfig keys skip
# Setup's TPM, Secure Boot, RAM and CPU checks instead.
PROFILES = {
    "ubuntu":    {"guestOS": "ubuntu-64", "family": "linux", "firmware": "efi",
                  "nic": "vmxnet3", "memory": 2048, "cpus": 2, "disk": 20},
    "linux":     {"guestOS": "other5xlinux-64", "family": "linux", "firmware": "efi",
                  "nic": "e1000", "memory": 2048, "cpus": 2, "disk": 20},
    "windows10": {"guestOS": "windows9-64", "family": "windows", "firmware": "bios",
                  "nic": "e1000e", "memory": 4096, "cpus": 2, "disk": 48},
    "windows11": {"guestOS": "windows9-64", "family": "windows", "firmware": "bios",
                  "nic": "e1000e", "memory": 4096, "cpus": 2, "disk": 64},
}

DONE_MARKER_LINUX = "VMLAB CLOUD-INIT DONE"
DONE_MARKER_WINDOWS = "VMLAB BOOTSTRAP DONE"


class Refused(Exception):
    pass


# ---------------------------------------------------------------- content

def answer_file(firmware="bios", user="lab", password="", computer_name="VMLAB",
                locale="en-US", timezone="UTC", image_index=1, image_name=None,
                product_key=None, bypass_checks=True, first_logon=None):
    """Autounattend.xml text for a clean, unattended install on disk 0."""
    e = lambda text: escape(str(text))
    comp = ('processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" '
            'language="neutral" versionScope="nonSxS" '
            'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"')
    intl = ("<InputLocale>%s</InputLocale><SystemLocale>%s</SystemLocale>"
            "<UILanguage>%s</UILanguage><UserLocale>%s</UserLocale>") % ((e(locale),) * 4)
    run_sync = ""
    if bypass_checks:
        keys = ("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck", "BypassCPUCheck")
        run_sync = "<RunSynchronous>%s</RunSynchronous>" % "".join(
            '<RunSynchronousCommand wcm:action="add"><Order>%d</Order>'
            "<Path>reg add HKLM\\SYSTEM\\Setup\\LabConfig /v %s /t REG_DWORD /d 1 /f</Path>"
            "</RunSynchronousCommand>" % (n, key) for n, key in enumerate(keys, 1))
    if firmware == "efi":
        # Microsoft's UEFI layout: ESP (FAT32, at least 200 MB, 300 MB on 4K
        # disks), a 16 MB MSR that needs no ModifyPartition, then Windows.
        partitions = (
            '<CreatePartitions>'
            '<CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>300</Size></CreatePartition>'
            '<CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>'
            '<CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>'
            '</CreatePartitions><ModifyPartitions>'
            '<ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Label>System</Label><Format>FAT32</Format></ModifyPartition>'
            '<ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>3</PartitionID><Label>Windows</Label><Letter>C</Letter><Format>NTFS</Format></ModifyPartition>'
            '</ModifyPartitions>')
        install_partition = 3
    else:
        partitions = (
            '<CreatePartitions>'
            '<CreatePartition wcm:action="add"><Order>1</Order><Type>Primary</Type><Size>500</Size></CreatePartition>'
            '<CreatePartition wcm:action="add"><Order>2</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>'
            '</CreatePartitions><ModifyPartitions>'
            '<ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Label>System</Label><Format>NTFS</Format><Active>true</Active></ModifyPartition>'
            '<ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID><Label>Windows</Label><Letter>C</Letter><Format>NTFS</Format></ModifyPartition>'
            '</ModifyPartitions>')
        install_partition = 2
    if image_name:
        select = "<Key>/IMAGE/NAME</Key><Value>%s</Value>" % e(image_name)
    else:
        select = "<Key>/IMAGE/INDEX</Key><Value>%d</Value>" % int(image_index)
    key = "<Key>%s</Key>" % e(product_key) if product_key else ""
    logon = ""
    if first_logon:
        logon = ('<FirstLogonCommands><SynchronousCommand wcm:action="add"><Order>1</Order>'
                 "<CommandLine>%s</CommandLine><Description>vmlab bootstrap</Description>"
                 "</SynchronousCommand></FirstLogonCommands>" % e(first_logon))
    secret = "<Password><Value>%s</Value><PlainText>true</PlainText></Password>" % e(password)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<unattend xmlns="urn:schemas-microsoft-com:unattend">\n'
        '  <settings pass="windowsPE">\n'
        '    <component name="Microsoft-Windows-International-Core-WinPE" %s>'
        "<SetupUILanguage><UILanguage>%s</UILanguage></SetupUILanguage>%s</component>\n"
        '    <component name="Microsoft-Windows-Setup" %s>%s'
        "<DiskConfiguration><Disk wcm:action=\"add\"><DiskID>0</DiskID>"
        "<WillWipeDisk>true</WillWipeDisk>%s</Disk><WillShowUI>OnError</WillShowUI>"
        "</DiskConfiguration>"
        "<ImageInstall><OSImage><InstallFrom><MetaData wcm:action=\"add\">%s</MetaData>"
        "</InstallFrom><InstallTo><DiskID>0</DiskID><PartitionID>%d</PartitionID></InstallTo>"
        "<WillShowUI>OnError</WillShowUI></OSImage></ImageInstall>"
        "<UserData><AcceptEula>true</AcceptEula><ProductKey>%s<WillShowUI>OnError</WillShowUI>"
        "</ProductKey></UserData>"
        "<DynamicUpdate><Enable>false</Enable><WillShowUI>Never</WillShowUI></DynamicUpdate>"
        "</component>\n"
        "  </settings>\n"
        '  <settings pass="specialize">\n'
        '    <component name="Microsoft-Windows-Shell-Setup" %s>'
        "<ComputerName>%s</ComputerName><TimeZone>%s</TimeZone></component>\n"
        "  </settings>\n"
        '  <settings pass="oobeSystem">\n'
        '    <component name="Microsoft-Windows-International-Core" %s>%s</component>\n'
        '    <component name="Microsoft-Windows-Shell-Setup" %s>'
        "<OOBE><HideEULAPage>true</HideEULAPage><HideOEMRegistrationScreen>true"
        "</HideOEMRegistrationScreen><HideOnlineAccountScreens>true</HideOnlineAccountScreens>"
        "<HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><HideLocalAccountScreen>true"
        "</HideLocalAccountScreen><ProtectYourPC>3</ProtectYourPC></OOBE>"
        "<UserAccounts><LocalAccounts><LocalAccount wcm:action=\"add\"><Name>%s</Name>"
        "<DisplayName>%s</DisplayName><Group>Administrators</Group>%s</LocalAccount>"
        "</LocalAccounts></UserAccounts>"
        "<AutoLogon><Enabled>true</Enabled><LogonCount>9999</LogonCount><Username>%s</Username>"
        "%s</AutoLogon>%s<TimeZone>%s</TimeZone></component>\n"
        "  </settings>\n"
        "</unattend>\n"
    ) % (comp, e(locale), intl, comp, run_sync, partitions, select, install_partition, key,
         comp, e(computer_name[:15]), e(timezone), comp, intl, comp, e(user), e(user), secret,
         e(user), secret, logon, e(timezone))


FIRST_LOGON = ("cmd /c for %d in (D E F G H I J K L M N O P) do @if exist %d:\\VMLAB.TAG "
               "powershell -NoProfile -ExecutionPolicy Bypass -File %d:\\bootstrap.ps1")


def user_data(user="lab", password=None, hostname="vmlab", ssh_key=None, bootstrap=None,
              serial_marker=DONE_MARKER_LINUX):
    """#cloud-config text. The body is JSON, which every YAML parser reads."""
    account = {"name": user, "groups": ["sudo"], "sudo": "ALL=(ALL) NOPASSWD:ALL",
               "shell": "/bin/bash", "lock_passwd": password is None}
    if ssh_key:
        account["ssh_authorized_keys"] = [ssh_key.strip()]
    config = {"hostname": hostname, "users": [account], "ssh_pwauth": False}
    if password is not None:
        config["chpasswd"] = {"expire": False,
                              "users": [{"name": user, "password": password, "type": "text"}]}
    runcmd = []
    if bootstrap:
        config["write_files"] = [{"path": "/opt/vmlab/bootstrap.sh", "permissions": "0755",
                                  "encoding": "b64",
                                  "content": base64.b64encode(bootstrap.encode()).decode()}]
        runcmd.append(["sh", "-c", "/opt/vmlab/bootstrap.sh > /var/log/vmlab-bootstrap.log 2>&1;"
                                   " echo \"vmlab bootstrap exit $?\" > /dev/ttyS0"])
    runcmd.append(["sh", "-c", "echo \"%s $(hostname)\" > /dev/ttyS0" % serial_marker])
    config["runcmd"] = runcmd
    return "#cloud-config\n" + json.dumps(config, indent=2) + "\n"


def meta_data(hostname="vmlab", instance_id=None, cleanup=True):
    data = {"instance-id": instance_id or "iid-%s-%s" % (hostname, uuid.uuid4().hex[:8]),
            "local-hostname": hostname}
    if cleanup:
        # Ask cloud-init to blank the guestinfo copies after reading them, so a
        # guest user cannot read the password back through vmware-rpctool.
        data["cleanup-guestinfo"] = ["userdata", "vendordata"]
    return json.dumps(data, indent=2) + "\n"


def set_guestinfo(vmx_file, user_text, meta_text, compress=False):
    def encode(text):
        raw = text.encode("utf-8")
        if compress:
            raw = gzip.compress(raw, mtime=0)
        return base64.b64encode(raw).decode("ascii")
    encoding = "gzip+base64" if compress else "base64"
    vmx_file.set("guestinfo.metadata", encode(meta_text))
    vmx_file.set("guestinfo.metadata.encoding", encoding)
    vmx_file.set("guestinfo.userdata", encode(user_text))
    vmx_file.set("guestinfo.userdata.encoding", encoding)


# ---------------------------------------------------------------- helpers

def vnc_ports_in_use(parent):
    used = set()
    for path in glob.glob(os.path.join(parent, "*", "*.vmx")):
        try:
            values = vmxlib.read_vmx_values(path)
        except OSError:
            continue
        if values.get("remotedisplay.vnc.enabled", "").upper() == "TRUE":
            try:
                used.add(int(values.get("remotedisplay.vnc.port", "5900")))
            except ValueError:
                pass
    return used


def pick_vnc_port(parent, start=5951):
    used = vnc_ports_in_use(parent) | vmxlib.protected_vnc_ports()
    for port in range(start, start + 200):
        if port in used:
            continue
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            probe.close()
        return port
    raise Refused("no free VNC port between %d and %d" % (start, start + 199))


def run_tool(name, env, args):
    tool = vmxlib.find_vmware_tool(name, env)
    if not tool:
        raise Refused("%s not found (it ships with VMware Workstation); set %s" % (name, env))
    proc = subprocess.run(vmxlib.tool_command(tool) + args, capture_output=True, text=True,
                          errors="replace", timeout=3600)
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, text.splitlines()[-1] if text else ""


def make_disk(folder, size_gb, source):
    disk = os.path.join(folder, "disk.vmdk")
    if source:
        with open(source, "rb") as fh:
            magic = fh.read(4)
        if magic == b"QFI\xfb":
            raise Refused("%s is a qcow2 image; convert it first, for example "
                          "qemu-img convert -O vmdk %s disk.vmdk (WSL has qemu-img)"
                          % (source, os.path.basename(source)))
        code, last = run_tool("vmware-vdiskmanager", "VDISKMANAGER",
                              ["-r", os.path.abspath(source), "-t", "0", disk])
        if code != 0:
            raise Refused("converting %s failed: %s" % (source, last))
        note = "converted from %s" % os.path.basename(source)
        if size_gb:
            code, last = run_tool("vmware-vdiskmanager", "VDISKMANAGER",
                                  ["-x", "%dGB" % size_gb, disk])
            note += ", grown to %d GB" % size_gb if code == 0 else (
                ", not grown (%s)" % last)
        return note
    code, last = run_tool("vmware-vdiskmanager", "VDISKMANAGER",
                          ["-c", "-s", "%dGB" % size_gb, "-a", "lsilogic", "-t", "0", disk])
    if code != 0:
        raise Refused("creating the disk failed: %s" % last)
    return "new %d GB growable disk" % size_gb


def tools_iso():
    for d in vmxlib.vmware_dirs():
        candidate = os.path.join(d, "windows.iso")
        if os.path.isfile(candidate):
            return candidate
    return None


def vmx_lines(name, profile, a, vnc_port, vnc_password, media):
    newline_keys = []

    def add(key, value):
        newline_keys.append('%s = "%s"' % (key, vmxlib.encode_value(str(value))))
    add(".encoding", "UTF-8")
    add("config.version", "8")
    add("virtualHW.version", a.hw_version)
    add("displayName", name)
    add("guestOS", a.guest_os or profile["guestOS"])
    add("firmware", a.firmware or profile["firmware"])
    add("memsize", a.memory or profile["memory"])
    add("numvcpus", a.cpus or profile["cpus"])
    add("cpuid.coresPerSocket", a.cpus or profile["cpus"])
    # PCIe root ports: e1000e and vmxnet3 sit on them, and a .vmx without them
    # has crashed vmware-vmx at power-on.
    add("pciBridge0.present", "TRUE")
    for n in range(4, 8):
        add("pciBridge%d.present" % n, "TRUE")
        add("pciBridge%d.virtualDev" % n, "pcieRootPort")
        add("pciBridge%d.functions" % n, "8")
    add("vmci0.present", "TRUE")
    add("svga.present", "TRUE")
    add("usb.present", "TRUE")
    add("sound.present", "FALSE")
    add("sata0.present", "TRUE")
    add("sata0:0.present", "TRUE")
    add("sata0:0.fileName", "disk.vmdk")
    for slot, iso in enumerate(media.get("cdroms", []), 1):
        add("sata0:%d.present" % slot, "TRUE")
        add("sata0:%d.deviceType" % slot, "cdrom-image")
        add("sata0:%d.fileName" % slot, iso)
        add("sata0:%d.startConnected" % slot, "TRUE")
    if media.get("floppy"):
        add("floppy0.present", "TRUE")
        add("floppy0.fileType", "file")
        add("floppy0.fileName", media["floppy"])
    else:
        add("floppy0.present", "FALSE")
    if (a.firmware or profile["firmware"]) == "bios":
        add("bios.bootOrder", "hdd,cdrom")
    nic = a.nic
    if nic == "none":
        add("ethernet0.present", "FALSE")
    else:
        add("ethernet0.present", "TRUE")
        add("ethernet0.connectionType", nic)
        add("ethernet0.virtualDev", a.nic_type or profile["nic"])
        add("ethernet0.addressType", "generated")
    if not a.no_serial:
        add("serial0.present", "TRUE")
        add("serial0.fileType", "file")
        add("serial0.fileName", "serial.log")
        add("serial0.tryNoRxLoss", "FALSE")
        add("serial0.yieldOnMsrRead", "TRUE")
    if vnc_port:
        add("RemoteDisplay.vnc.enabled", "TRUE")
        add("RemoteDisplay.vnc.port", vnc_port)
        add("RemoteDisplay.vnc.ip", "127.0.0.1")
        add("RemoteDisplay.vnc.password", vnc_password)
    add("tools.syncTime", "FALSE")
    add("tools.upgrade.policy", "manual")
    for item in a.extra or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise Refused("--extra wants KEY=VALUE, got %r" % item)
        newline_keys = [l for l in newline_keys
                        if l.split(" = ", 1)[0].lower() != key.strip().lower()]
        add(key.strip(), value)
    return newline_keys


# ---------------------------------------------------------------- commands

def cmd_create(a):
    profile = PROFILES[a.os]
    folder = os.path.abspath(a.dir)
    name = a.name or os.path.basename(folder.rstrip("\\/"))
    if not re.match(r"^[A-Za-z0-9._-]+$", name):
        raise Refused("the VM name %r should be letters, digits, . _ -" % name)
    vmx_path = os.path.join(folder, name + ".vmx")
    vmxlib.ensure_not_protected(vmx_path)
    if os.path.exists(folder) and os.listdir(folder):
        raise Refused("%s exists and is not empty; mkvm never writes into an existing VM"
                      % folder)
    family = profile["family"]
    unattended_windows = family == "windows" and a.iso and a.windows_answer == "floppy"
    cloud = a.cloud_init or ("guestinfo" if family == "linux" and a.disk_from else "none")
    if family == "windows" and cloud != "none":
        raise Refused("--cloud-init is for Linux guests")
    if not a.iso and not a.disk_from:
        raise Refused("give --iso (an installer) or --disk-from (a ready disk image)")
    for path in filter(None, [a.iso, a.disk_from, a.bootstrap, a.user_data, a.ssh_key]):
        if not os.path.isfile(path):
            raise Refused("%s does not exist" % path)
    parent = os.path.dirname(folder)
    vnc_port = None if a.no_vnc else (a.vnc_port or pick_vnc_port(parent))
    hostname = a.hostname or re.sub(r"[^A-Za-z0-9-]", "-", name)[:15]

    if a.dry_run:
        media = {"cdroms": [a.iso] if a.iso else [], "floppy": "unattend.flp"
                 if unattended_windows else None}
        print("dry run; would write %s:" % vmx_path)
        for line in vmx_lines(name, profile, a, vnc_port, "********", media):
            print("  " + line)
        return EXIT_OK

    os.makedirs(folder, exist_ok=True)
    made = []
    guest_password = None
    if unattended_windows or (cloud != "none" and not a.user_data):
        guest_password = vmxlib.new_password(16)
        vmxlib.write_secret(os.path.join(folder, "guest-password.txt"), guest_password)
        with open(os.path.join(folder, "guest-user.txt"), "w", encoding="ascii") as fh:
            fh.write(a.guest_user + "\n")
        made += ["guest-user.txt", "guest-password.txt"]
    vnc_password = None
    if vnc_port:
        vnc_password = vmxlib.new_password(8)
        vmxlib.write_secret(os.path.join(folder, "vnc-password.txt"), vnc_password)
        made.append("vnc-password.txt")

    disk_note = make_disk(folder, a.disk_gb or (None if a.disk_from else profile["disk"]),
                          a.disk_from)
    made.append("disk.vmdk")

    media = {"cdroms": [], "floppy": None}
    if a.iso:
        media["cdroms"].append(os.path.abspath(a.iso))
    if unattended_windows:
        xml = answer_file(a.firmware or profile["firmware"], a.guest_user, guest_password,
                          hostname, a.locale, a.timezone, a.image_index, a.image_name,
                          a.product_key, not a.no_bypass_checks, FIRST_LOGON)
        mkmedia.build_floppy([("Autounattend.xml", xml.encode("utf-8"))], "UNATTEND",
                             os.path.join(folder, "unattend.flp"))
        media["floppy"] = "unattend.flp"
        with open(os.path.join(HERE, "templates", "bootstrap.ps1"), "rb") as fh:
            bootstrap_ps1 = fh.read()
        config = {"uac_off": not a.keep_uac, "crash_dumps": True,
                  "test_signing": a.test_signing,
                  "extra": "extra.ps1" if a.bootstrap else None,
                  "serial_marker": DONE_MARKER_WINDOWS}
        items = [("VMLAB.TAG", b"vmlab payload\r\n"), ("bootstrap.ps1", bootstrap_ps1),
                 ("vmlab.json", json.dumps(config, indent=2).encode())]
        if a.bootstrap:
            with open(a.bootstrap, "rb") as fh:
                items.append(("extra.ps1", fh.read()))
        mkmedia.build_iso(items, "VMLAB", os.path.join(folder, "payload.iso"))
        media["cdroms"].append("payload.iso")
        tools = tools_iso()
        if tools:
            media["cdroms"].append(tools)
        made += ["unattend.flp", "payload.iso"]

    user_text = meta_text = None
    if cloud != "none":
        if a.user_data:
            with open(a.user_data, encoding="utf-8") as fh:
                user_text = fh.read()
        else:
            ssh_key = None
            if a.ssh_key:
                with open(a.ssh_key, encoding="utf-8") as fh:
                    ssh_key = fh.read()
            bootstrap = None
            if a.bootstrap:
                with open(a.bootstrap, encoding="utf-8") as fh:
                    bootstrap = fh.read()
            user_text = user_data(a.guest_user, guest_password, hostname, ssh_key, bootstrap)
        meta_text = meta_data(hostname, cleanup=cloud == "guestinfo")
        if cloud in ("seed-iso", "seed-floppy"):
            seed = "seed.iso" if cloud == "seed-iso" else "seed.flp"
            items = [("user-data", user_text.encode()), ("meta-data", meta_text.encode())]
            if cloud == "seed-iso":
                mkmedia.build_iso(items, "cidata", os.path.join(folder, seed))
                media["cdroms"].append(seed)
            else:
                mkmedia.build_floppy(items, "cidata", os.path.join(folder, seed))
                media["floppy"] = seed
            made.append(seed)

    lines = vmx_lines(name, profile, a, vnc_port, vnc_password, media)
    newline = "\r\n" if os.name == "nt" else "\n"
    with open(vmx_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(newline.join(lines) + newline)
    if cloud == "guestinfo":
        vmx_file = vmxlib.VmxFile(vmx_path)
        set_guestinfo(vmx_file, user_text, meta_text, a.gzip)
        vmx_file.save()
    made.insert(0, os.path.basename(vmx_path))

    findings = vmxlib.check_vmx(vmxlib.VmxFile(vmx_path))
    errors = [m for level, m in findings if level == "ERROR"]
    summary = {
        "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": "mkvm.py " + __version__, "os": a.os, "family": family,
        "guestOS": a.guest_os or profile["guestOS"], "firmware": a.firmware or profile["firmware"],
        "memory_mb": int(a.memory or profile["memory"]), "cpus": int(a.cpus or profile["cpus"]),
        "disk": disk_note, "nic": a.nic, "vnc": "127.0.0.1:%d" % vnc_port if vnc_port else None,
        "serial": None if a.no_serial else "serial.log", "guest_user": a.guest_user
        if guest_password else None, "provisioning": "autounattend floppy" if unattended_windows
        else cloud, "done_marker": DONE_MARKER_WINDOWS if unattended_windows else (
            DONE_MARKER_LINUX if cloud != "none" else None)}
    with open(os.path.join(folder, "vmlab.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    made.append("vmlab.json")

    print("created %s" % vmx_path)
    print("  %s (%s, %s), %s vCPU, %s MB, %s" % (a.os, summary["guestOS"], summary["firmware"],
                                                summary["cpus"], summary["memory_mb"], disk_note))
    print("  network %s; VNC %s; serial %s" % (a.nic, summary["vnc"] or "off",
                                               summary["serial"] or "off"))
    if guest_password:
        print("  guest account %s (password in guest-password.txt, not shown); %s"
              % (a.guest_user, summary["provisioning"]))
    print("  files: " + ", ".join(made))
    for level, message in findings:
        if level != "INFO":
            print("  check %s: %s" % (level, message))
    here = os.path.dirname(HERE)
    print("next:")
    print('  python "%s" start "%s"' % (os.path.join(here, "vmware-vmrun", "vmctl.py"), vmx_path))
    if summary["done_marker"] and not a.no_serial:
        print('  python "%s" wait "%s" --pattern "%s" --since start --timeout 3600' % (
            os.path.join(here, "vmware-serial-console", "vmserial.py"),
            os.path.join(folder, "serial.log"), summary["done_marker"]))
    if vnc_port:
        print('  python "%s" --vmx "%s" screenshot shot.png' % (
            os.path.join(here, "vmware-vnc", "vnc.py"), vmx_path))
    return EXIT_FAIL if errors else EXIT_OK


def cmd_cloud_init(a):
    vmxlib.guard_edit(a.vmx, force=a.force)
    with open(a.user_data, encoding="utf-8") as fh:
        user_text = fh.read()
    if a.meta_data:
        with open(a.meta_data, encoding="utf-8") as fh:
            meta_text = fh.read()
    else:
        meta_text = meta_data(a.hostname or "vmlab", a.instance_id)
    if not user_text.startswith(("#cloud-config", "#!", "Content-Type")):
        raise Refused("user-data should start with #cloud-config (or a script #!)")
    vmx_file = vmxlib.VmxFile(a.vmx)
    set_guestinfo(vmx_file, user_text, meta_text, a.gzip)
    vmx_file.save()
    print("%s: guestinfo.userdata and guestinfo.metadata set (%s); cloud-init reads them at "
          "the next boot if the instance-id is new" % (a.vmx, "gzip+base64" if a.gzip
                                                       else "base64"))
    return EXIT_OK


def cmd_answer_file(a):
    password = vmxlib.read_secret(a.password_file)
    xml = answer_file(a.firmware, a.user, password, a.computer_name, a.locale, a.timezone,
                      a.image_index, a.image_name, a.product_key, not a.no_bypass_checks,
                      FIRST_LOGON if a.bootstrap_logon else None)
    if os.path.exists(a.out) and not a.force:
        raise Refused("%s exists; pass --force" % a.out)
    with open(a.out, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(xml)
    print("%s written (%s layout; the password inside is plain text)" % (a.out, a.firmware))
    return EXIT_OK


def cmd_user_data(a):
    password = vmxlib.read_secret(a.password_file) if a.password_file else None
    ssh_key = None
    if a.ssh_key:
        with open(a.ssh_key, encoding="utf-8") as fh:
            ssh_key = fh.read()
    if os.path.exists(a.out) and not a.force:
        raise Refused("%s exists; pass --force" % a.out)
    with open(a.out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(user_data(a.user, password, a.hostname, ssh_key))
    print("%s written" % a.out)
    return EXIT_OK


def build_parser():
    ap = argparse.ArgumentParser(description="Create VMware Workstation VMs for unattended use")
    ap.add_argument("--version", action="version", version="mkvm.py " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="build a new VM folder")
    p.add_argument("dir", help="new VM folder (must not exist, or be empty)")
    p.add_argument("--os", required=True, choices=sorted(PROFILES))
    p.add_argument("--name", help="VM name and .vmx file name (default: folder name)")
    p.add_argument("--iso", help="installer ISO")
    p.add_argument("--disk-from", help="ready VMware disk (.vmdk, any type) to convert")
    p.add_argument("--disk-gb", type=int, help="new disk size, or grow --disk-from to this")
    p.add_argument("--memory", type=int, help="MB")
    p.add_argument("--cpus", type=int)
    p.add_argument("--firmware", choices=("bios", "efi"))
    p.add_argument("--guest-os", help="override VMware's guestOS identifier")
    p.add_argument("--hw-version", default="21", help="virtualHW.version (default 21)")
    p.add_argument("--nic", choices=("nat", "hostonly", "bridged", "none"), default="nat")
    p.add_argument("--nic-type", choices=("e1000", "e1000e", "vmxnet3"))
    p.add_argument("--vnc-port", type=int)
    p.add_argument("--no-vnc", action="store_true")
    p.add_argument("--no-serial", action="store_true")
    p.add_argument("--guest-user", default="lab")
    p.add_argument("--hostname")
    p.add_argument("--cloud-init", choices=("guestinfo", "seed-iso", "seed-floppy", "none"),
                   help="Linux; default guestinfo with --disk-from, else none")
    p.add_argument("--user-data", help="your own #cloud-config instead of the generated one")
    p.add_argument("--ssh-key", help="public key file for the guest account")
    p.add_argument("--gzip", action="store_true", help="guestinfo as gzip+base64")
    p.add_argument("--windows-answer", choices=("floppy", "none"), default="floppy")
    p.add_argument("--image-index", type=int, default=1)
    p.add_argument("--image-name", help="install.wim image name, such as 'Windows 11 Pro'")
    p.add_argument("--product-key")
    p.add_argument("--locale", default="en-US")
    p.add_argument("--timezone", default="UTC", help="Windows time zone ID")
    p.add_argument("--no-bypass-checks", action="store_true",
                   help="drop the LabConfig TPM/Secure Boot/RAM/CPU bypass")
    p.add_argument("--keep-uac", action="store_true",
                   help="leave UAC on (guest operations then get a filtered token)")
    p.add_argument("--test-signing", action="store_true", help="bcdedit testsigning on")
    p.add_argument("--bootstrap", help="extra script run at the end of the first boot "
                                       "(.ps1 on Windows, sh on Linux)")
    p.add_argument("--extra", action="append", metavar="KEY=VALUE", help="any extra .vmx key")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("cloud-init", help="set guestinfo user-data on an existing VM")
    p.add_argument("vmx")
    p.add_argument("--user-data", required=True)
    p.add_argument("--meta-data")
    p.add_argument("--hostname")
    p.add_argument("--instance-id")
    p.add_argument("--gzip", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_cloud_init)

    p = sub.add_parser("answer-file", help="write an Autounattend.xml")
    p.add_argument("out")
    p.add_argument("--password-file", required=True)
    p.add_argument("--firmware", choices=("bios", "efi"), default="bios")
    p.add_argument("--user", default="lab")
    p.add_argument("--computer-name", default="VMLAB")
    p.add_argument("--locale", default="en-US")
    p.add_argument("--timezone", default="UTC")
    p.add_argument("--image-index", type=int, default=1)
    p.add_argument("--image-name")
    p.add_argument("--product-key")
    p.add_argument("--no-bypass-checks", action="store_true")
    p.add_argument("--bootstrap-logon", action="store_true",
                   help="run bootstrap.ps1 from a CD tagged VMLAB.TAG at first logon")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_answer_file)

    p = sub.add_parser("user-data", help="write a #cloud-config for a lab account")
    p.add_argument("out")
    p.add_argument("--user", default="lab")
    p.add_argument("--password-file")
    p.add_argument("--hostname", default="vmlab")
    p.add_argument("--ssh-key")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_user_data)
    return ap


def main(argv=None):
    mkmedia.safe_streams()
    a = build_parser().parse_args(argv)
    try:
        return a.func(a)
    except (Refused, vmxlib.Refused) as exc:
        print("mkvm: refused: %s" % exc, file=sys.stderr)
        return EXIT_REFUSED
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("mkvm: %s" % exc, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
