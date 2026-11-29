# Security

## Reporting

Report a vulnerability privately through GitHub's "Report a vulnerability"
button on this repository's Security tab. Please do not open a public issue
for it.

## What these tools assume

They drive VMs on **your own hypervisor on your own machine**. Every network
connection they make is to a VNC port or a named pipe on the local host; they
make no outbound connections.

## Known weaknesses, by design

| Area | Weakness | Mitigation |
|---|---|---|
| VNC | No encryption; VNCAuth is DES with an 8-byte password | Listener bound to `127.0.0.1` by `vmx.py vnc` and `mkvm.py`; treat it as a local speed bump |
| vmrun | Takes the guest password on its command line (`-gp`), visible to local processes during each call | Lab accounts only; passwords come from files and are scrubbed from output |
| Lab credentials | `guest-password.txt`, `vnc-password.txt`, the `.vmx` (VNC password, guestinfo user-data) and a Windows answer file hold passwords in plain text | Keep VM folders private; files are created owner-only on POSIX; never commit them |
| guestinfo | Any guest user can read guestinfo values | cloud-init's `cleanup-guestinfo` blanks the user-data copy after reading; do not use guestinfo for other secrets |
| Answer files | Windows caches the answer file, password included, in `C:\Windows\Panther` | Lab VMs only |
| UAC | `mkvm.py`'s Windows bootstrap turns UAC off so guest operations get a full token | Lab VMs only; `--keep-uac` keeps it on |

## Guard rails

- **Protected VMs**: listed paths are refused by every tool, including
  screenshots and a bare VNC port that belongs to one. An unreadable list
  makes every tool refuse.
- **No deletes**: no tool deletes a VM or a disk.
- **No editing a running VM**: `vmx.py` refuses, since VMware would overwrite
  the change and a half-applied configuration can stop the VM booting.
- **No secrets in output**: passwords are read from files, never printed, and
  scrubbed from vmrun's messages and from serial transcripts.
