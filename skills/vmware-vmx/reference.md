# .vmx keys these tools use

All values are quoted strings. Keys are case-insensitive.

## Machine

| Key | Example | Notes |
|---|---|---|
| `.encoding` | `UTF-8` | character set of the file |
| `config.version` | `8` | |
| `virtualHW.version` | `21` | hardware version; newer Workstation reads older |
| `displayName` | `vmlab-ubuntu` | name in the library |
| `guestOS` | `ubuntu-64`, `windows9-64`, `windows11-64`, `other5xlinux-64` | VMware's guest profile; `windows9-64` is Windows 10 |
| `firmware` | `efi` or `bios` | |
| `bios.bootOrder` | `hdd,cdrom` | BIOS boot order |
| `memsize`, `numvcpus`, `cpuid.coresPerSocket` | `4096`, `2`, `2` | |

## Devices

| Key | Example | Notes |
|---|---|---|
| `pciBridge0.present` | `TRUE` | PCI bridge |
| `pciBridge4.present` .. `pciBridge7.present` | `TRUE` | with `.virtualDev = "pcieRootPort"` and `.functions = "8"`: PCIe root ports for `e1000e` and `vmxnet3` |
| `sata0.present` | `TRUE` | SATA controller |
| `sata0:0.fileName` | `disk.vmdk` | disk on port 0 |
| `sata0:1.deviceType` | `cdrom-image` | with `.fileName` (ISO) and `.startConnected` |
| `floppy0.fileType` | `file` | with `.fileName` (image) and `.present` |
| `ethernet0.connectionType` | `nat`, `hostonly`, `bridged` | |
| `ethernet0.virtualDev` | `e1000`, `e1000e`, `vmxnet3` | |
| `usb.present`, `svga.present`, `vmci0.present` | `TRUE` | |

## Serial ports (`serialN` is COM(N+1) and ttySN)

| Key | File-backed | Pipe-backed |
|---|---|---|
| `serial0.present` | `TRUE` | `TRUE` |
| `serial0.fileType` | `file` | `pipe` |
| `serial0.fileName` | `serial.log` | `\\.\pipe\NAME` (Windows), a socket path (Linux) |
| `serial0.pipe.endPoint` | | `server` |
| `serial0.tryNoRxLoss` | `FALSE` | `TRUE` |
| `serial0.yieldOnMsrRead` | `TRUE` | `TRUE` |

## VNC

| Key | Example | Notes |
|---|---|---|
| `RemoteDisplay.vnc.enabled` | `TRUE` | |
| `RemoteDisplay.vnc.port` | `5951` | one per VM |
| `RemoteDisplay.vnc.ip` | `127.0.0.1` | listener address; loopback verified with netstat |
| `RemoteDisplay.vnc.password` | 8 bytes at most | plain text |
| `RemoteDisplay.vnc.key` | | encrypted form the GUI writes; `vmx.py vnc` removes it |

## Isolation (`vmx.py isolate`)

| Key | Value |
|---|---|
| `isolation.tools.copy.disable` | `TRUE` |
| `isolation.tools.paste.disable` | `TRUE` |
| `isolation.tools.dnd.disable` | `TRUE` |
| `isolation.tools.hgfs.disable` | `TRUE` |
| `hgfs.mapRootShare`, `hgfs.linkRootShare` | `FALSE` |

## cloud-init (`mkvm.py`)

| Key | Notes |
|---|---|
| `guestinfo.userdata` | base64 (or gzip+base64) `#cloud-config` |
| `guestinfo.userdata.encoding` | `base64` or `gzip+base64` |
| `guestinfo.metadata` | base64 JSON or YAML with `instance-id`, `local-hostname` |
| `guestinfo.metadata.encoding` | `base64` or `gzip+base64` |
