"""An RTL-SDR plugged into another machine, as agent tools, over ssh and Docker there.

    from agentd.devices.sdr import Sdr, enable_sdr_skills

    sdr = Sdr(host="tato@10.0.2.34", name="vega", approvals=approvals)
    enable_sdr_skills(sdr)

The tools run on the host (behind agentd's bridge); the sandbox never talks to that
machine. ``request_sdr(minutes, reason)`` creates an approval (kind ``sdr``), a lease like
the Flipper's. Once approved, and until it ends, all of it is there:

- ``sdr_run(command, seconds)``: a shell command line in a container on that machine
  that has the dongle, the rtl-sdr tools, rtl_433 and sox, and a folder (``/sdr``, kept
  between runs) - nothing else of the machine, and no network. What it printed comes
  back, as it printed it.
- ``sdr_pull(path, to)``: a file of ``/sdr`` into the workspace.

``sdr.scoped(scope)`` is a session for a workflow a human approved once (sdr_scope):
sdr_run alone, for its minutes, no lease.

An RTL-SDR only receives. The machine needs Docker and the ssh login in its docker
group; the image (``rosey-sdr``) is built there the first time. librtlsdr takes the
dongle from Linux's TV driver for each run, so that needs no change on the machine.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentd.devices.sdr_scope import Scope

IMAGE = "rosey-sdr"
DOCKERFILE = """\
FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends rtl-sdr rtl-433 sox \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /sdr
"""
FOLDER = "rosey-sdr/files"         # /sdr: in the ssh login's home on that machine
DONGLES = ("0bda:2838", "0bda:2832")  # the RTL2832U's USB ids
MAX_SECONDS = 600                  # how long a run may go: a listen goes on until it's stopped
MAX_SAID = 20_000                  # characters of a run's output handed back (sdr_pull copies a whole file)
MAX_OUT = 1 << 20                  # bytes of output read from a run (one that writes samples to stdout)
MAX_FILE = 200 << 20               # a file's size, to be copied into the workspace
GRANTED = ("once", "session", "always")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .()+\-]{0,120}(/[A-Za-z0-9_][A-Za-z0-9_ .()+\-]{0,120}){0,4}")


class SdrAccessError(PermissionError):
    pass


def file_path(path: str) -> str:
    """``path`` in /sdr, relative to it."""
    p = path.strip().removeprefix("/sdr/")
    if not _FILE.fullmatch(p) or any(part in (".", "..") or part.startswith(".") for part in p.split("/")):
        raise ValueError(f"{path!r} isn't a file in /sdr (letters, digits, spaces, _ . ( ) + -)")
    return p


def _script(command: str, seconds: float) -> str:
    """What runs on the machine, through ssh: the command in the container, its output cut."""
    inner = f"timeout -s INT -k 5 {seconds:g} bash -c {shlex.quote(command)} 2>&1 | head -c {MAX_OUT}"
    find = " ".join(f"-e ' {d} '" for d in DONGLES)
    return f"""
d=$(lsusb | grep {find} | sed -nE '1s#^Bus ([0-9]+) Device ([0-9]+).*#/dev/bus/usb/\\1/\\2#p')
[ -n "$d" ] || {{ echo "no RTL-SDR is plugged into $(hostname)"; exit 90; }}
docker image inspect {IMAGE} >/dev/null 2>&1 || docker build -q -t {IMAGE} - >/dev/null <<'EOF' || exit 91
{DOCKERFILE}EOF
mkdir -p ~/{FOLDER}
exec docker run --rm --name {IMAGE} --network none --user "$(id -u):$(id -g)" --group-add 0 \\
  --device "$d" -v ~/{FOLDER}:/sdr {IMAGE} bash -o pipefail -c {shlex.quote(inner)}
"""


@dataclass
class Sdr:
    host: str                             # ssh destination of the machine it's plugged into
    name: str = ""                        # what it's called there (default: the host)
    workspace: str | Path | None = None
    allowed: bool = False                 # skip the lease (host code decided)
    approvals: Any = None                 # agentd.egress.approvals.Approvals, for the lease
    ssh: tuple[str, ...] = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
    lease_until: float = 0.0
    scope: Scope | None = None            # a narrow session: sdr_run for its minutes, nothing asked (see scoped())
    _lease: str | None = field(default=None, repr=False)      # the approval the lease came from
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)  # one run at a time
    _scope_runs: list[str] = field(default_factory=list, repr=False)
    _scope_until: float = field(default=0.0, repr=False)
    _scope_ended: str | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ #
    # A narrow session
    # ------------------------------------------------------------------ #

    def scoped(self, scope: Scope, workspace: str | Path | None = None) -> "Sdr":
        """A session of this SDR held to ``scope`` (sdr_scope): sdr_run for its minutes. It
        needs no lease and asks nobody for anything."""
        return Sdr(host=self.host, name=self.name, workspace=workspace, allowed=True, ssh=self.ssh, scope=scope,
                   _lock=self._lock)

    def close(self) -> None:
        """End a scoped session."""
        if self.scope is not None:
            self._scope_ended = self._scope_ended or "this session has ended"

    def scope_report(self) -> dict[str, Any]:
        """What a scoped session ran."""
        did = [{"what": "run", "on": c[:80], "times": self._scope_runs.count(c)} for c in dict.fromkeys(self._scope_runs)]
        return {"actions": len(self._scope_runs), "did": did, "blocked": [],
                **({"ended": self._scope_ended} if self._scope_ended not in (None, "this session has ended") else {})}

    # ------------------------------------------------------------------ #
    # Lease
    # ------------------------------------------------------------------ #

    def _check(self) -> None:
        if self.scope is not None:
            if not self._scope_until and self.scope.minutes:
                self._scope_until = time.time() + 60 * self.scope.minutes
            if not self._scope_ended and self._scope_until and time.time() >= self._scope_until:
                self._scope_ended = f"this session's {self.scope.minutes:g} minutes are up"
            if self._scope_ended:
                raise SdrAccessError(self._scope_ended)
        if self.allowed:
            return
        a = self.approvals.items.get(self._lease) if self._lease and self.approvals is not None else None
        if a is not None and a.status in GRANTED:  # (a lease that was revoked has ended)
            self.lease_until = (a.decided or time.time()) + 60 * int(a.details.get("minutes", 15))
            if time.time() < self.lease_until:
                return
        raise SdrAccessError("no access to the SDR right now: call request_sdr(minutes, reason) "
                             "and wait for a human to approve it")

    async def request(self, minutes: int, reason: str) -> dict[str, Any]:
        if self.allowed:
            return {"status": "allowed"}
        if self.approvals is None:
            raise SdrAccessError("SDR access needs an approver (none is configured)")
        minutes = max(1, min(int(minutes), 240))
        approval = self.approvals.request("sdr", "", {"device": f"RTL-SDR on {self.where()}", "minutes": minutes},
                                          reason)
        self._lease = approval.id
        return {"id": approval.id, "status": await self.approvals.wait(approval.id)}

    # ------------------------------------------------------------------ #
    # The device
    # ------------------------------------------------------------------ #

    def where(self) -> str:
        return self.name or self.host.rpartition("@")[2]

    def _ssh(self, script: str, seconds: float, out: Any = subprocess.PIPE) -> subprocess.CompletedProcess:
        if not self._lock.acquire(timeout=5):
            raise RuntimeError("the SDR is busy with another run: try again when it's done")
        try:
            return subprocess.run([*self.ssh, self.host, script], stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=subprocess.STDOUT, timeout=seconds + 120)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{self.where()} didn't answer") from None
        finally:
            self._lock.release()

    def run(self, command: str, seconds: float = 30) -> dict[str, Any]:
        """A command line in the SDR's container, and what it printed."""
        command = command.strip()
        if not command or len(command) > 2000 or "\0" in command:
            raise ValueError("a command is a shell command line, up to 2000 characters")
        seconds = max(1.0, min(float(seconds), MAX_SECONDS))
        self._check()
        if self.scope is not None:
            self._scope_runs.append(command)
        done = self._ssh(_script(command, seconds), seconds)
        text = done.stdout.decode("utf-8", "replace")
        if done.returncode == 255 and not text.strip():
            raise RuntimeError(f"couldn't reach {self.where()} over ssh")
        if 'name "/rosey-sdr" is already in use' in text:
            raise RuntimeError("the SDR is busy with another run: try again when it's done")
        if done.returncode in (90, 91):
            raise RuntimeError(text.strip()[-500:] or f"the SDR isn't set up on {self.where()}")
        return {"said": text[:MAX_SAID],
                **({"cut": f"{len(text) - MAX_SAID} more characters (write to a file, then sdr_pull it)"}
                   if len(text) > MAX_SAID else {}),
                **({"stopped": f"still going after {seconds:g} s"} if done.returncode == 124 else
                   {"exit": done.returncode} if done.returncode else {})}

    def _inside(self, file: str) -> Path:
        """``file`` in the workspace, as a path there."""
        if self.workspace is None:
            raise RuntimeError("there's no workspace to copy to")
        root = Path(self.workspace).resolve()
        there = (root / file).resolve()
        if root not in there.parents:
            raise ValueError(f"{file!r} isn't a path in the workspace")
        return there

    def pull(self, path: str, to: str = "") -> dict[str, Any]:
        """Copy a file of /sdr into the workspace."""
        self._check()
        if self.scope is not None:
            raise SdrAccessError("this session doesn't copy files: what a run prints is what it hands back")
        path = file_path(path)
        to = to or f"sdr/{path.rsplit('/', 1)[-1]}"
        dest = self._inside(to)
        there = shlex.quote(f"{FOLDER}/{path}")
        size = self._ssh(f"stat -c %s -- ~/{there}", 30)
        if size.returncode or not size.stdout.strip().isdigit():
            raise RuntimeError(f"/sdr/{path} isn't there: {size.stdout.decode('utf-8', 'replace').strip()[:200]}")
        if int(size.stdout) > MAX_FILE:
            raise ValueError(f"/sdr/{path} is {int(size.stdout) >> 20} MB: over the {MAX_FILE >> 20} MB there's room "
                             "for here (cut it, or make it smaller, with sdr_run first)")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        with part.open("wb") as f:
            got = self._ssh(f"cat -- ~/{there}", 600, out=f)
        if got.returncode or part.stat().st_size != int(size.stdout):
            part.unlink(missing_ok=True)
            raise RuntimeError(f"/sdr/{path} didn't arrive whole")
        part.replace(dest)
        h = hashlib.sha256()
        with dest.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return {"saved": to, "bytes": dest.stat().st_size, "sha256": h.hexdigest()}


# ---------------------------------------------------------------------- #
# Agent-facing tools
# ---------------------------------------------------------------------- #

_SDR: Sdr | None = None
_CURRENT: contextvars.ContextVar[Sdr | None] = contextvars.ContextVar("agentd_sdr", default=None)


def _sdr() -> Sdr:
    sdr = _CURRENT.get() or _SDR
    if sdr is None:
        raise RuntimeError("SDR tools are not enabled")
    return sdr


async def request_sdr(minutes: int, reason: str) -> dict:
    """Ask the human for the RTL-SDR (a radio receiver, 24 MHz to 1.7 GHz; it can't transmit) for a number of minutes. Waits for their answer.

    minutes: how long the lease should last
    reason: why the task needs it, for the human approving
    """
    return await _sdr().request(minutes, reason)


async def sdr_run(command: str, seconds: float = 30) -> dict:
    """Run a shell command line in the RTL-SDR's container; `said` is what it printed. It has the dongle, the rtl-sdr tools (rtl_test, rtl_fm, rtl_sdr, rtl_power, rtl_eeprom), rtl_433 and sox, and /sdr (its working folder, kept between runs); no network. E.g. `rtl_433 -F json -M level` (decodes 433 MHz sensors and remotes), `rtl_power -f 88M:108M:200k -i 5 -1 scan.csv` (a sweep), `rtl_fm -f 89.7M -M wbfm -s 200k -r 48k - | sox -t raw -r 48k -e signed -b 16 -c 1 - fm.wav` (audio). A run still going after `seconds` is stopped (SIGINT, so files are finished).

    command: the command line (bash)
    seconds: how long to let it run (up to 600)
    """
    return await asyncio.to_thread(_sdr().run, command, seconds)


async def sdr_pull(path: str, to: str = "") -> dict:
    """Copy a file from the RTL-SDR's /sdr folder into your workspace (a recording, a scan, up to 200 MB), to read, analyse or send there.

    path: the file in /sdr (e.g. fm.wav)
    to: where in the workspace (default: sdr/<the file's name>)
    """
    return await asyncio.to_thread(_sdr().pull, path, to)


TOOLS = (request_sdr, sdr_run, sdr_pull)


def enable_sdr_skills(sdr: Sdr, tools: Any = None) -> None:
    """Register the SDR tools for ``sdr``. ``tools``: a ToolSet (see agentd.tool_decorator)
    to register in, bound to this SDR; default: the global set, the one SDR of this process.
    A narrow session (``sdr.scoped``) gets sdr_run alone."""
    global _SDR
    from agentd.egress.approvals import register_request_tool
    from agentd.tool_decorator import GLOBAL_TOOLS, bind

    if tools is None:
        _SDR = sdr
        target, funcs = GLOBAL_TOOLS, TOOLS
    else:
        target, funcs = tools, tuple(bind(func, _CURRENT, sdr) for func in TOOLS)
    for func, own in zip(TOOLS, funcs):
        if sdr.scope is not None:
            if func is sdr_run:
                target.add(own)
        elif func is request_sdr:
            register_request_tool(own, sdr.approvals if not sdr.allowed else None, tools=target)
        else:
            target.add(own)
