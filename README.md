# vmware-vnc-control

A Claude Code plugin for working with VMware virtual machines: ten skills and
six standard-library Python tools that let Claude build a VM, install an OS
into it unattended, drive its keyboard, mouse and screen below the guest OS,
run commands inside it with their output and exit codes, read its serial
console, debug its kernel, and capture its memory.

Nothing to install beyond Python 3: no packages, no agents in the guest beyond
VMware Tools, no network between host and guest.

![Windows Setup installing unattended from an answer floppy built by mkmedia.py](docs/screenshots/windows-setup-unattended.png)

*Windows Setup installing with no one at the keyboard: `mkvm.py` built the VM,
the answer floppy and the first-logon bootstrap. The VM went from power-on to
"VMLAB BOOTSTRAP DONE" on its serial port in about ten minutes.*

---

## The skills

| Skill | Use it for | Tool |
|---|---|---|
| **vmware-vm-lab** | Start here: which channel works at which boot stage, the lab loop, evidence, safety | |
| **vmware-vnc** | Keys, chords, typing, mouse, screenshots and screen waits over VNC, below the guest OS | `vnc.py` |
| **vmware-vmrun** | Power, snapshots, clones, guest commands with output, files, guestinfo, vmcli, memory dumps | `vmctl.py` |
| **vmware-vmx** | Read, lint and edit `.vmx` files without breaking them; VNC, serial, media, isolation presets | `vmx.py` |
| **vmware-serial-console** | Wait for serial markers, tail the log, log in over a serial pipe | `vmserial.py` |
| **vmware-create-vm** | New VMs that install themselves: Windows from an ISO, Linux from a cloud image; ISO and floppy images | `mkvm.py`, `mkmedia.py` |
| **vmware-windows-guest** | PowerShell and cmd in the guest, admin tokens, GUI programs, Tools, answer files, driver work | |
| **vmware-linux-guest** | bash, sudo, background jobs, cloud-init, guestinfo, consoles, GRUB and LUKS prompts | |
| **vmware-debug-forensics** | kd over a serial pipe, memory images, crash dumps, offline disks, packet capture, evidence | |
| **vmware-networking** | NAT, host-only, IP addresses, port forwarding, isolation, and when to avoid the network | |

Claude loads a skill when the task matches its description, or on request
(`/vmware-vnc-control:vmware-create-vm`).

---

## Install

In Claude Code 2.1.275 or later, one step:

```
/plugin install vmware-vnc-control --marketplace dboudreau00/VMWare-VNC-Control-for-Claude
```

Or add the marketplace, then install:

```
/plugin marketplace add dboudreau00/VMWare-VNC-Control-for-Claude
/plugin install vmware-vnc-control@vmware-vnc-control
```

Or copy the `skills/` folders into a project's `.claude/skills/`. Keep them
together: the skills call each other's scripts by relative path. `vnc.py` and
`vmx.py` also run on their own.

Requirements: VMware Workstation 17 or later (measured on 26.0), Player, or
Fusion; Python 3.10 or later; `vmware-vdiskmanager` (ships with Workstation)
for `mkvm.py`.

---

## Quick start

**Drive an existing VM over VNC** (VM off while enabling VNC):

```bash
python skills/vmware-vmx/vmx.py vnc VM.vmx --port 5951 --generate-password vnc-password.txt
python skills/vmware-vmrun/vmctl.py start VM.vmx
python skills/vmware-vnc/vnc.py --vmx VM.vmx screenshot shot.png
python skills/vmware-vnc/vnc.py --vmx VM.vmx type --file passphrase.txt --enter
python skills/vmware-vnc/vnc.py --vmx VM.vmx wait-change --timeout 300
```

**A Linux lab VM from a cloud image:**

```bash
python skills/vmware-create-vm/mkvm.py create C:\VMs\u24 --os ubuntu --disk-from noble-server-cloudimg-amd64.vmdk --disk-gb 30
python skills/vmware-vmrun/vmctl.py start C:\VMs\u24
python skills/vmware-serial-console/vmserial.py wait C:\VMs\u24\serial.log --pattern "VMLAB CLOUD-INIT DONE" --since start --timeout 900
python skills/vmware-vmrun/vmctl.py run C:\VMs\u24 -- 'uname -a; df -h /'
```

**A Windows lab VM from an install ISO:**

```bash
python skills/vmware-create-vm/mkvm.py create C:\VMs\w10 --os windows10 --iso Win10_x64.iso --nic none
python skills/vmware-vmrun/vmctl.py start C:\VMs\w10
python skills/vmware-serial-console/vmserial.py wait C:\VMs\w10\serial.log --pattern "VMLAB BOOTSTRAP DONE" --since start --timeout 3600
python skills/vmware-vmrun/vmctl.py run C:\VMs\w10 -- 'Get-Service VMTools'
```

`mkvm.py` generates the guest password and the VNC password into files next
to the VM, and every tool reads them from there; neither is ever printed.

---

## Screenshots

All of these come from throwaway test VMs that these tools built: a Windows 10
LTSC guest and an Ubuntu 24.04 cloud image, under Workstation 26.0. Each was
captured with `vnc.py screenshot`.

![VMware's EFI boot menu, reached over VNC](docs/screenshots/efi-boot-manager.png)

*Below the guest OS: `vnc.py key Escape --repeat 40` right after a reset
stopped the VM in VMware's EFI Boot Manager. `vmcli MKS captureScreenshot`
captured the same screen with no credentials.*

![Ubuntu console after logging in over VNC](docs/screenshots/ubuntu-console-login.png)

*A console login over VNC: `type lab --enter`, then `type --file
guest-password.txt --enter`, which prints only the character count.*

![The Windows Start menu opened by a VNC click](docs/screenshots/windows-start-menu-click.png)

*`vnc.py click 24 748` on a fresh connection. VMware drops a button press that
arrives without pointer motion right after a move, so `click` approaches from
one pixel away and presses while moving onto the target.*

![The Run dialog opened with a key chord](docs/screenshots/windows-run-dialog-chord.png)

*`key Super_L+r`. The dialog's title bar, saved with `screenshot --region`,
became the reference for `wait-match`, which then reported the dialog
reopening at 0.0% pixel difference.*

![Notepad with text typed over VNC](docs/screenshots/windows-notepad-typed.png)

*`type` with every shifted symbol: Shift is pressed for capitals and
`!@#$%^&*(){}|:"<>?`, and characters are paced so slow readers drop none.*

---

## What was measured, not assumed

Every behaviour the skills describe was exercised against real VMware
Workstation 26.0 on a Windows 11 host. The ones that change how a tool must
work:

| Finding | What the tools do about it |
|---|---|
| VMware's VNC server answers the first full-frame request on a connection, then answers later requests only when the screen changed | `vnc.py` keeps one incremental request outstanding and treats silence as "no change"; the 1.x client hung on a static screen |
| A mouse-button press without pointer motion soon after a move is dropped | `click`, `drag` and `scroll` press while moving |
| `checkToolsState` said `running` while the VM sat in its firmware menu | `vmctl.py wait-tools` waits for a guest operation to succeed |
| `RemoteDisplay.vnc.ip = "127.0.0.1"` binds the VNC listener to loopback only | `vmx.py vnc` and `mkvm.py` always set it |
| Windows Setup reads a floppy's `Autounattend.xml` before any CD's | `mkvm.py` puts the answer file on a FAT12 floppy that `mkmedia.py` writes |
| cloud-init read guestinfo user-data from the `.vmx` (`DataSourceVMware`) and a `mkmedia.py` seed ISO (`DataSourceNoCloud`) | both delivery paths are supported; guestinfo copies are blanked after reading |
| With UAC on, guest operations get a filtered admin token | the Windows bootstrap turns UAC off in lab VMs; `whoami /groups` then showed High Mandatory Level |
| `kd` attached to a VMware serial pipe without elevation | documented in vmware-debug-forensics |
| A snapshot taken while the VM ran cannot be cloned; vmrun says "already running" | `vmctl.py clone` checks and explains |
| Suspend plus `vmss2core -W8` gave a dump `kd -z` opened as a complete kernel dump in 28 s for 4 GB | `vmctl.py memdump` |
| A plain `nohup ... &` in runScriptInGuest survived in this test, where it had died in an earlier one | `vmctl.py run --detach` uses setsid either way |

---

## Safety

- **Protected VMs.** Put the paths of VMs that must never be touched, one
  `.vmx` or folder per line, in `~/.config/vmware-vnc-control/protected-vms.txt`
  (or `VMWARE_PROTECTED_VMS`). Every tool refuses them, screenshots and bare
  VNC ports included. An unreadable list refuses everything.
- **Nothing deletes a VM.** Snapshots can be deleted on request; VMs and disks
  are the owner's to delete.
- **Secrets live in files** and are read from there: `--password-file`,
  `type --file`, `--send-file`, `guest-password.txt`. Output is scrubbed.
  vmrun itself takes the guest password on its command line, visible to other
  processes on the host while a call runs.
- **VNC listens on loopback** and has no encryption; treat its password as a
  speed bump, not a lock.
- **No network calls.** The tools talk to the local hypervisor, local VNC
  ports and local pipes only.

See [SECURITY.md](SECURITY.md).

---

## The tools at a glance

| Tool | Commands |
|---|---|
| `vnc.py` | `info screenshot type key move click drag scroll wait-change wait-stable wait-match record keynames` |
| `vmctl.py` | `doctor list status start stop reset suspend pause unpause wait-tools wait-ip run push pull ls exists mkdir rm ps kill snapshot snapshots revert delete-snapshot clone var share screenshot memdump net install-tools` |
| `vmx.py` | `show get set unset check vnc serial cdrom floppy isolate` |
| `vmserial.py` | `mark wait tail console` |
| `mkvm.py` | `create cloud-init answer-file user-data` |
| `mkmedia.py` | `iso floppy seed list extract` |

Exit codes everywhere: 0 ok, 1 timed out or a negative answer, 2 usage or tool
error, 3 refused. `vmctl.py run` exits with the guest program's code, or 125
when the run could not happen. Each tool's `--help` and the skills have the
details.

---

## Development

```bash
python tools/check.py           # the gate: tests, static checks, plugin validation
python3 tools/check_media.py    # Linux: checks the ISO and floppy writers with isoinfo, blkid, fsck.fat, mtools
```

The unit tests run against a fake RFB server that reproduces VMware's update
behaviour, a fake `vmrun` with a guest file system, and fake disk tools, so
they need no VMware. CI runs the gate on Linux, Windows and macOS. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Limits

- VNC: Raw encoding, security types None and VNCAuth, no TLS. Loopback use.
- Typing assumes a US keyboard layout in the guest.
- vmrun copies single files; zip a tree to move it.
- Guest operations need VMware Tools or open-vm-tools; everything below the
  OS needs VNC or vmcli.
- Port forwarding and packet capture change or touch host network state and
  need administrator rights.

## Licence

MIT. See [LICENSE](LICENSE).
