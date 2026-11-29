# vnc.py reference

## Commands

| Command | Arguments | Prints | Exit |
|---|---|---|---|
| `info` | | RFB version, desktop name, size, pixel formats | 0 |
| `keynames` | | every key name and alias (no connection) | 0 |
| `screenshot OUT` | `--region X,Y,W,H`, `--max-width N` | `OUT WxH digest=XXXXXXXX` | 0 |
| `type [TEXT]` | `--file F`, `--stdin`, `--enter`, `--delay S` | `typed N char(s)` | 0 |
| `key NAME...` | `--hold S`, `--gap S`, `--repeat N` | `sent N key(s)` | 0, 2 on an unknown key |
| `move X Y` | | | 0 |
| `click X Y` | `--button left\|middle\|right`, `--double` | | 0 |
| `drag X1 Y1 X2 Y2` | `--button` | | 0 |
| `scroll X Y` | `--clicks N`, `--down` | | 0 |
| `wait-change` | `--timeout`, `--interval`, `--region`, `--out`, `--max-width` | `changed after Ns (digest A -> B)` | 0, 1 |
| `wait-stable` | `--quiet S` plus the above | `stable for Ns after Ns` | 0, 1 |
| `wait-match REF` | `--at X,Y` or `--region`, `--tolerance`, `--channel-tolerance`, `--absent` | `matched after Ns (P% of pixels differ)` | 0, 1 |
| `record DIR` | `--interval`, `--duration`, `--region`, `--max-width`, `--all-frames` | `N frame(s) in DIR` | 0 |

Connection options (before or after the command): `--vmx`, `--host`, `--port`,
`--password-file`, `--password`, `--timeout` (socket, seconds),
`--connect-wait` (seconds to retry a refused connection). For the `wait-*`
commands, `--timeout` after the command is the wait's own length.

Exit codes: 0 ok, 1 timed out or no match, 2 usage or connection error,
3 refused (protected VM).

## Keys

Names: `BackSpace Tab Return Enter Escape Esc Delete Insert Home End Left Up
Right Down Page_Up Page_Down PageUp PageDown Prior Next Menu Print Pause
Scroll_Lock Sys_Req Caps_Lock Num_Lock space Space Shift_L Shift_R Control_L
Control_R Alt_L Alt_R Meta_L Meta_R Super_L Super_R ISO_Level3_Shift F1-F24
KP_0-KP_9 KP_Enter KP_Add KP_Subtract KP_Multiply KP_Divide KP_Decimal`.

Aliases (any case): `enter return esc escape tab backspace del delete ins insert
home end pgup pageup pgdn pagedown up down left right space ctrl control shift
alt altgr win super meta cmd menu print prtsc printscreen pause capslock numlock
scrolllock plus`.

Common chords: `Control_L+Alt_L+Delete` (Windows logon, or a reboot at a Linux
console), `Super_L+r` (Run dialog), `Alt_L+F4` (close window),
`Control_L+Alt_L+F2` (Linux virtual console 2), `Control_L+c`.

## Using it from Python

```python
import sys
sys.path.insert(0, SKILL_DIR)          # the folder holding vnc.py
import vnc

v = vnc.Vnc("127.0.0.1", 5951, password, timeout=20)
v.tap(vnc.KEYSYMS["Return"])            # one key
v.chord([vnc.keysym("ctrl"), vnc.keysym("Alt_L"), vnc.keysym("Delete")])
v.type_text("hello\n")
v.click(400, 300)
w, h, digest = v.screenshot("shot.png", region=None, max_width=1024)
v.refresh(wait=2)                       # True if an update arrived
rows = v.rows((0, 0, 200, 50))           # RGB rows of a region
v.close()
```

`Vnc(host, port, password, timeout)`, `tap`, `key(keysym, down)` and
`screenshot(path)` returning `(width, height, digest)` are unchanged from 1.x,
so scripts written against the first version keep working.
