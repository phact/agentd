# RTL-SDR

`agentd.devices.sdr` gives an agent an RTL-SDR (an RTL2832U dongle: a radio
receiver, roughly 24 MHz to 1.7 GHz) that's plugged into another machine.

```python
from agentd.devices.sdr import Sdr, enable_sdr_skills

sdr = Sdr(host="tato@10.0.2.34", name="vega", approvals=approvals, workspace=ws)
enable_sdr_skills(sdr, tools=tools)
```

| Tool | |
|---|---|
| `request_sdr(minutes, reason)` | asks a human for the SDR, and waits for the answer |
| `sdr_run(command, seconds)` | a shell command line in its container; `said` is what it printed. One still going after `seconds` (up to 600) is stopped with SIGINT, so the files it writes are finished |
| `sdr_pull(path, to)` | copies a file of `/sdr` into the workspace (`sdr/<name>` by default), up to 200 MB |

## Permission

One: **the lease** (approval kind `sdr`, details `device`, `minutes`), like the
Flipper's. Revoking the approval ends it. While it lasts everything the
container has is there, with nothing in between: the rtl-sdr tools, rtl_433,
sox, bash. The dongle can't transmit.

## A narrow session

For a [device skill](device-skills.md): `sdr.scoped(scope)` with an
`sdr_scope.Scope` (`[sdr] minutes = 10`). It has `sdr_run` alone (what a run
prints comes back; no `sdr_pull`), for its minutes, with no lease.
`scope_report()`: the command lines it ran.

## The machine

The tools run on agentd's host and reach the machine over ssh (`BatchMode`: a
key, no prompts). Each run is a container there (`rosey-sdr`, Ubuntu with
`rtl-sdr`, `rtl-433` and `sox`, built the first time) with the dongle as its
only device, `~/rosey-sdr/files` as `/sdr`, no network, as the ssh login's
user. So the machine needs Docker and the login in its `docker` group, and
nothing else: librtlsdr takes the dongle from Linux's TV driver
(`dvb_usb_rtl28xxu`) for the run and gives it back after. One run at a time
(the container's name). A run's output is cut at 1 MB there and 20 000
characters here: samples go to a file, then `sdr_pull`.

`test/test_sdr.py`: a fake ssh. With `AGENTD_LIVE_SDR=<ssh destination>`, a
short scan on the real one.
