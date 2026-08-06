# vmware-vnc-control

A Claude Code plugin for driving a VMware virtual machine's **keyboard** and reading its **screen**
over VNC — with no guest tools, no guest credentials, and no networking inside the guest.

It works at the bootloader, in the initramfs, at a login screen, and inside an OS installer.
`vmrun` cannot reach any of those.

---

## The problem it solves

`vmrun`'s guest operations run *inside* the guest. They need `open-vm-tools` alive and usually
credentials, so they fail wherever the guest OS is not up yet — and they fail confusingly:

```
vmrun captureScreen          -> "Anonymous guest operations are not allowed"
vmrun runScriptInGuest       -> silent failure
vmrun checkToolsState        -> "unknown", exit -2
vmrun directoryExistsInGuest -> non-zero even when the guest is up
```

Those messages read like the VM is broken. It usually is not.

VNC operates at the hypervisor's virtual keyboard and framebuffer, **below the guest OS entirely**.
So you can type a disk-encryption passphrase at an initramfs prompt, drive a GRUB menu, log in at a
display manager, or screenshot a kernel panic.

---

## Install

Drop the plugin directory into your Claude Code plugins, or copy `skills/vmware-vnc/` into
`.claude/skills/` in a project. `vnc.py` is standalone — **Python 3, no packages** — so you can also
just run it.

---

## Quick start

With the VM **powered off**, put this in the `.vmx`:

```
RemoteDisplay.vnc.enabled = "TRUE"
RemoteDisplay.vnc.port = "5951"
RemoteDisplay.vnc.password = "secret12"
```

Then:

```bash
export VNC_PASSWORD=secret12

python vnc.py --port 5951 info
python vnc.py --port 5951 screenshot shot.png          # -> "1280x800 digest=bab2d962"
python vnc.py --port 5951 key Down Down Return
python vnc.py --port 5951 type 'my disk passphrase' --enter
python vnc.py --port 5951 wait-change --timeout 300 --out booted.png
```

---

## Three traps that will cost you an hour

**1. Do not append the VNC lines.** VMware Workstation frequently already writes
`RemoteDisplay.vnc.enabled = "FALSE"`. A duplicate key makes it reject the whole file:

```
Error: Cannot open VM: ...vmx, Cannot read the virtual machine configuration file
```

Filter out existing `RemoteDisplay.vnc.*` lines and rewrite the file. Keep line endings consistent
while you are there — appending CRLF into an LF `.vmx` can break it the same way.

**2. The password is DES and truncated to 8 bytes.** A longer one silently uses the first eight,
and then authentication "mysteriously" fails when you type the full string elsewhere.

**3. Start the VM synchronously.** Launching `vmrun` detached (PowerShell `Start-Process -PassThru
-NoNewWindow`) has been observed to make the VMX exit during power-on with *"no more client
connections / VMX idle exit"*. Use `& vmrun -T ws start ...` and wait.

---

## Use the digest

`screenshot` prints a CRC of the frame:

```
shot.png 1280x800 digest=bab2d962
```

Comparing digests is the honest way to know whether the guest *reacted*. A fixed `sleep` proves
nothing, and on a guest without hardware acceleration timings vary wildly.

```bash
before=$(python vnc.py --port 5951 screenshot a.png | grep -o 'digest=.*')
python vnc.py --port 5951 key Super_L
after=$(python vnc.py --port 5951 screenshot b.png | grep -o 'digest=.*')
[ "$before" != "$after" ] && echo "the guest reacted"
```

**Before trusting a check built on this, send a key you know does nothing and confirm the digest
stays put.** A check that cannot fail is worse than no check — it reports success forever and stops
anyone looking.

---

## Patterns

**Always screenshot before typing at a prompt.** A passphrase typed before the prompt is ready goes
nowhere, and the boot then continues into a state indistinguishable from a wrong passphrase.

**Reaching a shell in a desktop guest** with no direct binding — verified on Cinnamon:

```bash
python vnc.py --port 5951 key Super_L
python vnc.py --port 5951 type 'terminal'
python vnc.py --port 5951 key Return
```

**Getting structured status *out* of a guest** is not this tool's job. Pixels are a poor channel for
that. Use a VMware serial port backed by a host file and have the guest write to `/dev/ttyS0`:

```
serial0.present = "TRUE"
serial0.fileType = "file"
serial0.fileName = "C:\path\to\guest-status.log"
serial0.tryNoRxLoss = "TRUE"
```

Then `Get-Content -Wait` it on the host. Use VNC for input and eyes; use the serial file for
machine-readable output.

---

## Limits

| | |
|---|---|
| Encoding | Raw only. Universally supported, but a frame is `w × h × 4` bytes. |
| Input | Keyboard only. Add `PointerEvent` (message type 5) for mouse. |
| Security | None(1) and VNCAuth(2). No TLS. Intended for loopback to your own hypervisor. |
| Output | Pixels. No OCR, no text extraction. |
| Support | Present in Workstation 17; VMware could remove it. |

---

## Licence

MIT.
