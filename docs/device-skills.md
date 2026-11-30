# Device skills

A workflow an agent did by hand on a device (a search on a site, a cart in an
app), turned into a skill: a script a person approved once, run in a sandbox
of its own that has nothing but narrow sessions of the devices it names
(`agentd/devices/skill.py`).

```
elempleo_search/
  skill.toml    # what it's called, its parameters, what it may do on which device
  run.py       # def run(**parameters) -> something JSON can hold
```

```toml
name = "elempleo_search"
description = "Search elempleo.com for jobs; returns title, company, city and link of each."

[parameters.query]
type = "string"                    # string | integer | number | boolean
description = "What to search for"

[browser]                          # browser_scope.Scope
login = "www.elempleo.com"
pages = 30
minutes = 5
allow = [{ host = "www.elempleo.com" }]
```

```python
skill = DeviceSkill.load("elempleo_search")
skill.schema()                     # its parameters, as a tool an agent calls
skill.describe()                   # what a run may do, a line each, for the person approving
approved = skill.digest()          # every file of it, by name and content
out = await run_skill(skill, {"query": "data engineer"}, {"browser": browser, "phone": phone},
                      digest=approved)
out["result"], out["report"]       # what run() returned; per device, what its session did and was refused
```

- **The script decides nothing.** Each run boots a sandbox and throws it
  away: no network, no model endpoints, no files but a copy of the skill. On
  its bridge are only the tools of its narrow sessions, by the names an agent
  calls them (`from lib.tools import browser_open, phone_tap_text`), without
  the ones that ask for more. What it does on a device is held to the scope by
  the device's gate, so a wrong script still can't do more.
- **Parameters are checked on the host** before anything starts (types,
  `enum`, `minimum`/`maximum`, `max_length`; nothing undeclared).
- **`digest=`** pins the skill to what was approved: one that changed since
  raises `SkillChanged` and isn't run. Keep approved skills where the agent that
  proposed them can't write.
- **The report** is what makes a scope fixable: what each session did and
  what it was refused, without query strings or typed text.

## Devices

A skill names a device by a table in `skill.toml`; one that names two gets a
session of each. A run fails before it starts when a device it names isn't
in `devices`.

| Table | Scope | Session |
|---|---|---|
| `[browser]` | `browser_scope.Scope`: hosts, methods and paths; one login; pages, minutes | `browser.scoped(scope)`: see [browser-tools.md](browser-tools.md#scoped-sessions) |
| `[phone]` | `android_scope.Scope`: apps; keys; actions, minutes | `phone.scoped(scope)`: below |
| `[flipper]` | `flipper_scope.Scope`: the saved captures it may send (by path and sha256), the frequencies it may listen on; sends, minutes; or `cli = true`, its whole command line and pushing the skill's own files | `flipper.scoped(scope)`: see [flipper.md](flipper.md#a-narrow-session) |
| `[sdr]` | `sdr_scope.Scope`: minutes | `sdr.scoped(scope)`: `sdr_run` in its container (see [sdr.md](sdr.md#a-narrow-session)) |

Each session's workspace starts with a copy of the approved skill (`skill/`),
so a session can hand a device the skill's own files (`flipper_push("skill/config.txt", ...)`).

## Network

A run's sandbox has no network unless the skill has a `[network]` table
(`network_scope.Network`), and then only that, with nobody asked:

```toml
[network]
connect = ["10.0.1.118:502"]          # host:port, exactly: anything over it (Modbus, ssh, ...)
http = [{ url = "https://10.0.2.58:8971/api/amcrest/*", methods = ["GET"], login = true },
        { url = "http://10.0.2.34:8428/api/v1/query*" },
        { url = "https://nas.lan/api/**", cert = "<sha256 of its self-signed certificate>" }]
```

`http` servers are reached through the egress proxy request by request: it
reads each one (terminating TLS, or as plain HTTP) and lets through those
whose method (default GET) and path (an fnox-style glob; the query isn't
looked at) are listed; anything else there gets a 403, and a target with an
escaped or dot segment never matches. `login = true` sends them signed in
with the host's saved API login for that server (an `egress.SiteLogin`,
passed as `run_skill(..., network={"logins": ..., "fnox_bin": ..., "fnox_cwd": ...})`):
the run never sees the password or the session. No fnox rules or secret
placeholders reach a skill run. A skill may name `[network]` alone. The card
lists each entry (`describe()`); `report["network"]`, from the run's egress
audit log, says what went through and what was refused. Docker sandboxes have
no network, so a `[network]` skill needs libkrun.

Another device joins by an entry in `skill.KINDS` (how its scope is read, how
a session's tools are registered) and three things of its own: a scope with
`from_dict`, `to_dict`, `describe()` and `minutes`; `device.scoped(scope,
workspace=)`, a session that asks nobody for anything; and on the session
`close()` and `scope_report()`.

## A narrow phone session

```toml
[phone]
apps = ["com.amazon.mShop.android.shopping"]
actions = 150
minutes = 10
```

- **`apps`:** the session reads the screen, taps, types, swipes and presses
  keys only while one of them has the input focus, and only on what belongs
  to it (not another app's window over it). `phone_open` opens these alone, and is the way back when
  something else took the screen.
- **`keys`:** back, enter, delete, tab, search, escape and wakeup unless
  listed otherwise; not home, app_switch, menu, power or volume.
- **`actions`** counts taps, swipes, keys, typing and opening an app;
  **`minutes`** runs from the first use.
- **No lease**, and `request_phone` isn't registered for it. `close()`
  leaves the phone on its home screen if the session did anything.

What gets tapped is the script's to say, and the script is what was
approved: the scope keeps it in its apps and ends a run that goes on. A
script that taps by what a control says (`phone_tap_text`) stops when the
app changed and the control isn't there, and gets revised; one that taps a
point taps whatever is at it, so a review should ask for the first. The
report has each tap by what the control said.

## Tests

`test/test_device_skill.py`: skill.toml, parameters, the digest, the devices a
skill names; live (`AGENTD_LIVE=1`) a browser run in a sandbox of its own, and
with `AGENTD_LIVE_PHONE=<an emulator's serial>` a phone run in the emulator's
Settings app. `test/test_android.py` has the narrow phone session against a
fake adb, and live in Settings on the same emulator.
