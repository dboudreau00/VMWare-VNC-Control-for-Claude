#!/usr/bin/env python3
"""A stand-in for vmrun, so the tools can be tested without VMware.

State lives in $FAKE_VMRUN_STATE: state.json (running VMs, tools state,
snapshots, variables, guest credentials, scripted exit codes), a guestfs/
folder that plays the guest file system, and calls.jsonl, one line per
invocation, which tests read to check the exact argv a tool sent.

Guest programs are not executed. A pushed script is "run" by reading its
lines: `echo TEXT` or `Write-Output TEXT` lines become output, and an
`exit N` line sets the exit code. That is enough to test the plumbing
(push, run, redirect, pull, exit code); real execution is proven against a
real VM.

Errors mimic vmrun: "Error: ..." on stdout and exit status 255.
"""

import json
import os
import re
import shutil
import sys
import time

STATE_DIR = os.environ.get("FAKE_VMRUN_STATE", ".")
STATE = os.path.join(STATE_DIR, "state.json")
GUESTFS = os.path.join(STATE_DIR, "guestfs")


def load():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save(state):
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1)


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def guest_local(path):
    """Map a guest path (C:\\x\\y or /x/y) into the fake guest file system."""
    p = path.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    if m:
        p = m.group(1).upper() + "/" + m.group(2)
    return os.path.join(GUESTFS, *[part for part in p.split("/") if part])


def fail(message):
    print("Error: " + message)
    sys.exit(255)


def fake_run(script_text):
    out, code = [], 0
    for line in script_text.splitlines():
        s = line.strip().lstrip("\ufeff")
        m = re.match(r"^(?:echo|Write-Output)\s+(.*)$", s)
        if m:
            out.append(m.group(1).strip("'\""))
        m = re.match(r"^exit\s+(-?\d+)$", s)
        if m:
            code = int(m.group(1))
            break
    return "\n".join(out) + ("\n" if out else ""), code


def main(argv):
    state = load()
    with open(os.path.join(STATE_DIR, "calls.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")
    if os.environ.get("FAKE_VMRUN_SLEEP"):
        time.sleep(float(os.environ["FAKE_VMRUN_SLEEP"]))
    if os.environ.get("FAKE_VMRUN_LEAK"):
        print("args: " + " ".join(argv))
    if len(argv) >= 4 and argv[1] == "MKS" and argv[2] == "captureScreenshot":
        if state.get("vmcli_screenshot", True):
            with open(argv[3], "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nvmcli")
            return 0
        print("Error: The operation is not supported")
        return 255

    user = password = None
    while argv and argv[0] in ("-T", "-gu", "-gp", "-vp"):
        flag, value = argv[0], argv[1]
        argv = argv[2:]
        if flag == "-gu":
            user = value
        elif flag == "-gp":
            password = value
    if not argv:
        print("vmrun version 1.17.0 (fake)")
        return 255
    cmd, args = argv[0], argv[1:]
    running = state.setdefault("running", [])
    lower = cmd.lower()

    if lower == "list":
        print("Total running VMs: %d" % len(running))
        for vm in running:
            print(vm)
        return 0

    vmx = args[0] if args else ""
    guest_cmds = {
        "runprograminguest", "runscriptinguest", "fileexistsinguest",
        "directoryexistsinguest", "copyfilefromhosttoguest",
        "copyfilefromguesttohost", "deletefileinguest", "createdirectoryinguest",
        "deletedirectoryinguest", "listprocessesinguest", "killprocessinguest",
        "listdirectoryinguest", "capturescreen", "renamefileinguest",
    }
    if lower in guest_cmds:
        if norm(vmx) not in [norm(v) for v in running]:
            fail("The virtual machine is not powered on: %s" % vmx)
        expected = state.get("credentials")
        if expected and (user != expected[0] or password != expected[1]):
            fail("Invalid user name or password for the guest OS")
        if state.get("tools", "running") not in ("running", "installed"):
            fail("The VMware Tools are not running in the virtual machine: %s" % vmx)

    if lower == "start":
        if norm(vmx) not in [norm(v) for v in running]:
            running.append(vmx)
        save(state)
        return 0
    if lower in ("stop", "suspend"):
        state["running"] = [v for v in running if norm(v) != norm(vmx)]
        if lower == "suspend":
            base = os.path.splitext(vmx)[0]
            with open(base + ".vmss", "wb") as fh:
                fh.write(b"fake-vmss")
            with open(base + ".vmem", "wb") as fh:
                fh.write(b"fake-vmem")
        save(state)
        return 0
    if lower in ("reset", "pause", "unpause"):
        if norm(vmx) not in [norm(v) for v in running]:
            fail("The virtual machine is not powered on: %s" % vmx)
        return 0
    if lower == "checktoolsstate":
        print(state.get("tools", "running") if norm(vmx) in [norm(v) for v in running]
              else "unknown")
        return 0
    if lower == "getguestipaddress":
        if state.get("ip"):
            print(state["ip"])
            return 0
        fail("Unable to get the IP address")

    snaps = state.setdefault("snapshots", {}).setdefault(norm(vmx), [])
    if lower == "snapshot":
        snaps.append(args[1])
        save(state)
        return 0
    if lower == "listsnapshots":
        print("Total snapshots: %d" % len(snaps))
        for s in snaps:
            print(s)
        return 0
    if lower in ("reverttosnapshot", "deletesnapshot"):
        if args[1] not in snaps:
            fail("A snapshot with the name does not exist")
        if lower == "deletesnapshot":
            snaps.remove(args[1])
            save(state)
        return 0

    variables = state.setdefault("vars", {})
    if lower == "writevariable":
        variables["%s/%s" % (args[1], args[2])] = args[3]
        save(state)
        return 0
    if lower == "readvariable":
        print(variables.get("%s/%s" % (args[1], args[2]), ""))
        return 0

    if lower == "fileexistsinguest":
        print("The file exists." if os.path.isfile(guest_local(args[1]))
              else "The file does not exist.")
        return 0
    if lower == "directoryexistsinguest":
        print("The directory exists." if os.path.isdir(guest_local(args[1]))
              else "The directory does not exist.")
        return 0
    if lower == "createdirectoryinguest":
        target = guest_local(args[1])
        if os.path.isdir(target):
            fail("The file already exists")
        os.makedirs(target)
        return 0
    if lower == "copyfilefromhosttoguest":
        target = guest_local(args[2])
        if not os.path.isdir(os.path.dirname(target)):
            fail("A file was not found")
        shutil.copyfile(args[1], target)
        return 0
    if lower == "copyfilefromguesttohost":
        source = guest_local(args[1])
        if not os.path.isfile(source):
            fail("A file was not found")
        shutil.copyfile(source, args[2])
        return 0
    if lower == "deletefileinguest":
        source = guest_local(args[1])
        if not os.path.isfile(source):
            fail("A file was not found")
        os.remove(source)
        return 0
    if lower == "listdirectoryinguest":
        target = guest_local(args[1])
        names = sorted(os.listdir(target)) if os.path.isdir(target) else []
        print("Directory list: %d" % len(names))
        for name in names:
            print(name)
        return 0
    if lower == "listprocessesinguest":
        print("Process list: 2")
        print("pid=1, owner=root, cmd=/sbin/init")
        print("pid=42, owner=lab, cmd=/usr/bin/fake")
        return 0
    if lower == "killprocessinguest":
        return 0
    if lower == "capturescreen":
        with open(args[1], "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nfake")
        return 0

    if lower in ("runprograminguest", "runscriptinguest"):
        rest = args[1:]
        no_wait = False
        while rest and rest[0] in ("-noWait", "-activeWindow", "-interactive"):
            no_wait = no_wait or rest[0] == "-noWait"
            rest = rest[1:]
        state.setdefault("runs", []).append(rest)
        save(state)
        joined = " ".join(rest)
        if lower == "runprograminguest" and "-EncodedCommand" in rest:
            import base64
            wrapper = base64.b64decode(rest[rest.index("-EncodedCommand") + 1]).decode("utf-16-le")
            script = re.search(r"'([^']+\.(?:ps1|cmd))'", wrapper).group(1)
            log = re.search(r"\*> '([^']+)'", wrapper).group(1)
            rc = re.search(r"Set-Content -LiteralPath '([^']+)'", wrapper).group(1)
        else:
            script = re.search(r"(/\S+\.sh)", joined).group(1)
            log = re.search(r"> (/\S+\.log)", joined).group(1)
            rc_m = re.search(r"> (/\S+\.rc)", joined)
            rc = rc_m.group(1) if rc_m else None
        with open(guest_local(script), encoding="utf-8-sig") as fh:
            output, code = fake_run(fh.read())
        if "FAKE_GUEST_EXIT" in os.environ:
            code = int(os.environ["FAKE_GUEST_EXIT"])
        with open(guest_local(log), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(output)
        if rc:
            with open(guest_local(rc), "w", encoding="utf-8") as fh:
                fh.write("%d\n" % code)
        if no_wait or code == 0:
            return 0
        print("Guest program exited with non-zero exit code: %d" % code)
        return 255

    if lower == "clone":
        os.makedirs(os.path.dirname(os.path.abspath(args[1])), exist_ok=True)
        shutil.copyfile(vmx, args[1])
        return 0
    if lower in ("enablesharedfolders", "disablesharedfolders", "addsharedfolder",
                 "removesharedfolder", "setsharedfolderstate", "listhostnetworks",
                 "listportforwardings", "setportforwarding", "deleteportforwarding",
                 "installtools", "upgradevm", "typekeystrokesinguest"):
        if lower == "listhostnetworks":
            print("Total host networks: 1")
            print("INDEX  NAME         TYPE         DHCP         SUBNET           MASK")
            print("8      vmnet8       nat          true         192.168.102.0    255.255.255.0")
        return 0
    fail("Unrecognized command: %s" % cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
