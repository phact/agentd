# A Flipper Zero

`agentd.devices.flipper` gives an agent a Flipper Zero that's plugged into the
host, over its USB serial command line. The tools run on the host, behind
agentd's bridge: the sandbox never sees the device.

```python
from agentd.devices.flipper import Flipper, enable_flipper_skills

flipper = Flipper(approvals=approvals)   # the one plugged in; port="/dev/cu.usbmodemflip_Name1" names one
enable_flipper_skills(flipper, tools=tools)
```

| Tool | What it does |
|---|---|
| `request_flipper(minutes, reason)` | asks a human for the Flipper, and waits for the answer |
| `flipper_cli(command, seconds)` | one command on its command line; `said` is what it printed, as it printed it. One still going after `seconds` (a listen: `subghz rx 433920000 0`) is stopped with Ctrl+C |
| `flipper_pull(path, to)` | copies a file of the Flipper's into the workspace (`flipper/<name>` by default) |
| `flipper_push(file, path)` | copies a workspace file onto the Flipper, in place of what's at `path`; checked by md5 |

## Permission

One: **the lease** (approval kind `flipper`, details `device`, `minutes`), like
the phone's. Revoking the approval ends it. While it lasts **the whole command
line is there, with nothing in between**: it transmits (`subghz tx_from_file`,
`ir tx`), writes and removes files, opens apps (`loader open`), and so can do
whatever the Flipper can, including typing on the computer it's plugged into
(BadUSB). Whoever approves the lease approves that.

Nothing is parsed either: each protocol and each firmware prints things its own
way, and the agent reads them. A command is one line (no control characters);
its output is cut at 20 000 characters, a run at 120 seconds. A file is up to
8 MB, under `/ext` or `/int`, its path made of letters, digits, spaces and
`_ . ( ) + -`.

The Flipper refuses most radio commands while an app is open on its screen
("this command cannot be run while an application is open"). Since firmware 1.0
`subghz`, `ir`, `nfc` and `rfid` are command-line plugins on the SD card, put
there with the firmware's resources (an update with a working card in it).

## A narrow session

For a [device skill](device-skills.md): `flipper.scoped(scope)` with a
`flipper_scope.Scope`.

```toml
[flipper]
send = [{ file = "/ext/subghz/Sauna_button.sub", sha256 = "9f2c…" }]   # of the file as flipper_pull copies it
listen = [433.92]    # MHz
sends = 3
minutes = 2
```

It has `flipper_cli` alone, and that runs two commands: `subghz tx_from_file`
of one of those captures, while its content is what the scope says, at most
`sends` times in all (and 10 in one go); `subghz rx <Hz> 0` at one of those
frequencies. It needs no lease and asks nobody. `scope_report()`: its sends and
listens, and what it was refused.

Or `cli = true` (with `minutes`): its whole command line, as under a lease (an
app it opens with `loader open`, a file it writes), and `flipper_push` of the
skill's own files (`skill/<file>`, the approved copy). The approved script is
what keeps it to its task, so the reviewer reads each command.

## Tests

`test/test_flipper.py`: a fake Flipper on a pty that answers like the command
line; with `AGENTD_LIVE=1` and one plugged in, a read of what it is (nothing is
sent, nothing written).
