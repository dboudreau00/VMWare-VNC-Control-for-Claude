# Changelog

## [2.0.0] - 2026-11-29

### Added

- Nine skills beside `vmware-vnc`: `vmware-vm-lab` (start here),
  `vmware-vmrun`, `vmware-vmx`, `vmware-serial-console`, `vmware-create-vm`,
  `vmware-windows-guest`, `vmware-linux-guest`, `vmware-debug-forensics` and
  `vmware-networking`.
- `vmctl.py`: vmrun and vmcli with timeouts, guest credentials from files, guest
  commands with output and exit codes (PowerShell, cmd, bash, sudo, detached,
  interactive), file transfer with SHA-256, guestinfo variables, snapshots,
  clones, shared folders, vmcli screenshots, memory dumps through vmss2core,
  host networks.
- `vmx.py`: in-place `.vmx` editing that keeps encoding and line endings,
  drops duplicates, refuses running and protected VMs, lints for the mistakes
  that stop a VM booting, and has VNC, serial, CD-ROM, floppy and isolation
  presets.
- `vmserial.py`: marker waits that ignore earlier boots, tails without escape
  sequences, and scripted logins over a serial named pipe or socket.
- `mkvm.py`: VM folders that install themselves: Windows from an ISO with an
  answer floppy and a first-logon bootstrap, Linux cloud images through
  cloud-init guestinfo or a NoCloud seed.
- `mkmedia.py`: ISO 9660 + Joliet and FAT12 floppy images, standard library
  only.
- A protected-VM list every tool honours, failing closed.
- `vnc.py`: mouse (`move`, `click`, `drag`, `scroll`), key chords, `--repeat`,
  `type --file` and `--stdin`, `--vmx` discovery, `--password-file`,
  `--connect-wait`, cropped and shrunk screenshots, `wait-stable`,
  `wait-match`, `record`, `keynames`.
- Plugin manifest, marketplace entry, unit tests against fakes of VMware's VNC
  server and vmrun, `tools/check.py` gate, `tools/check_media.py`, CI on Linux,
  Windows and macOS, screenshots from live test VMs.

### Changed

- `vnc.py` asks for 32-bit pixels and converts frames with slice copies
  instead of a per-pixel loop, and follows guest resolution changes.
- Options may come before or after the command.

### Fixed

- `vnc.py wait-change` hung for the socket timeout and then failed on any
  screen that stayed still: VMware answers a second full-frame request on a
  connection only after the screen changes. Frames after the first are now
  incremental, and silence means no change.
- A failed handshake no longer leaks its socket.

## [1.0.0] - 2026-08-06

- First release: the `vmware-vnc` skill and `vnc.py` (`info`, `screenshot`,
  `type`, `key`, `wait-change`), keyboard and framebuffer over VNC with Raw
  encoding and VNCAuth.
