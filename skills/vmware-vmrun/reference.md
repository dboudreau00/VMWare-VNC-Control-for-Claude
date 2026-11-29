# vmctl.py reference

Global options (before or after the command): `--vmrun PATH`, `-T ws|player|fusion`,
`--guest-user`, `--guest-password-file`, `--vm-password-file` (encrypted VM),
`--os windows|linux` (override detection from `guestOS`), `--call-timeout S`.

| Command | Wraps | Notes |
|---|---|---|
| `doctor` | | tool paths and versions, running VM count, protected list |
| `list` | `vmrun list` | |
| `status VM [--json]` | `list`, `checkToolsState`, `getGuestIPAddress` | plus VNC and serial from the `.vmx` |
| `start VM [--gui] [--wait-tools S]` | `start ... nogui` | synchronous |
| `stop/reset/suspend VM [--hard]` | | soft needs Tools |
| `pause/unpause VM` | | |
| `wait-tools VM [--timeout] [--probe DIR] [--interval]` | `checkToolsState`, `directoryExistsInGuest` | ready = a guest op succeeded |
| `wait-ip VM [--timeout]` | `getGuestIPAddress` | |
| `run VM [--shell] [--script-file\|--stdin\|-- CMD]` | `runProgramInGuest` (Windows), `runScriptInGuest` (Linux) | `--detach --sudo --interactive --keep --evidence --timeout` |
| `push VM HOST GUEST`, `pull VM GUEST HOST` | `CopyFileFromHostToGuest`, `CopyFileFromGuestToHost` | prints SHA-256 |
| `ls/exists/mkdir/rm VM PATH`, `ps VM`, `kill VM PID` | guest file and process ops | |
| `snapshot/revert/delete-snapshot VM NAME`, `snapshots VM` | snapshot ops | |
| `clone VM DEST full\|linked [--snapshot] [--name]` | `clone` | source off; snapshot taken while off |
| `var get\|set VM NAME [VALUE] [--scope guestVar\|runtimeConfig\|guestEnv]` | `readVariable`, `writeVariable` | |
| `share enable\|disable\|add\|remove VM [NAME HOSTPATH] [--readonly]` | shared folder ops | guest path `\\vmware-host\Shared Folders\NAME`, `/mnt/hgfs` |
| `screenshot VM OUT` | `vmcli MKS captureScreenshot`, `vmrun captureScreen` | |
| `memdump VM --out DIR [--via suspend\|snapshot] [--format]` | `suspend`/`snapshot`, `vmss2core` | `--resume`, `--delete-snapshot` |
| `net list\|forwards\|forward-set\|forward-delete` | host network ops | setting a forward changes host config |
| `install-tools VM` | `installTools` | |

Exit codes: 0 ok, 1 timed out or not found, 2 usage or vmrun error,
3 refused (protected VM); `run` returns the guest's exit code or 125.

## vmrun facts (Workstation 26, vmrun 1.17.0)

- `vmrun -T ws|fusion|player [-vp VMPASS] [-gu USER -gp PASS] COMMAND ARGS`;
  the authentication flags go before the command.
- Errors: `Error: <text>` on stdout, exit status -1 (255 on POSIX).
- `runProgramInGuest VM [-noWait] [-activeWindow] [-interactive] PROGRAM ARGS`
  reports `Guest program exited with non-zero exit code: N`.
- `runScriptInGuest VM INTERPRETER "SCRIPT TEXT"` writes the text to a guest
  temp file and runs the interpreter on it. On Windows, PowerShell will not
  run a temp file without a `.ps1` extension, so vmctl uses runProgramInGuest
  with `-EncodedCommand` there.
- `typeKeystrokesInGuest` and `captureScreen` are guest operations too: they
  need Tools and credentials.

## vmcli (Workstation 17+)

`vmcli VM.vmx <Module> <Command>`; `vmcli <Module> --help` lists commands.
Modules: Chipset, ConfigParams, Disk, Ethernet, Guest, HGFS, MKS, Nvme, Power,
Sata, Serial, Snapshot, Tools, VM, VMTemplate, VProbes.

- `MKS captureScreenshot FILE`: no credentials; worked at the firmware menu.
- `MKS sendKeySequence TEXT`: typed plain text at a console.
- `MKS sendKeyEvent HIDCODE MODIFIER`: HID usage codes had no effect in testing.
- `Guest run -u USER -p PASS PROGRAM`: like runProgramInGuest (password on the
  command line again).
- `ConfigParams query`, `Power query`, `Tools Query` take `-f 0|1|2` for the
  output format.
- `VM Create -n NAME -d DIR -g GUESTTYPE` makes a VM skeleton; `mkvm.py` writes
  a more complete one.
