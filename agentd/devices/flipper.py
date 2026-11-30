"""A Flipper Zero as agent tools, over its USB serial CLI on the host.

    from agentd.devices.flipper import Flipper, enable_flipper_skills

    flipper = Flipper(approvals=approvals)   # the one plugged in; port="/dev/cu.usbmodemflip_Name1" names one
    enable_flipper_skills(flipper)

The tools run on the host (behind agentd's bridge); the sandbox never talks to the
device. ``request_flipper(minutes, reason)`` creates an approval (kind ``flipper``), a
lease like the phone's. Once approved, and until it ends, the whole Flipper is there:

- ``flipper_cli(command, seconds)``: one command on its command line, and what it
  printed, as it printed it. Nothing is in between: it transmits, writes, runs apps.
- ``flipper_pull(path, to)`` / ``flipper_push(file, path)``: a file of its into the
  workspace, a workspace file onto it.

``flipper.scoped(scope)`` is a narrow session for a workflow a human approved once
(flipper_scope): flipper_cli alone, sending its captures and listening on its
frequencies only, so many sends and minutes, no lease; or, with ``cli`` in its scope, its
whole command line and flipper_push of the skill's own files (its workspace).
"""
from __future__ import annotations

import asyncio
import contextvars
import glob
import hashlib
import os
import re
import select
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentd.devices.flipper_scope import Scope

PROMPT = b">: "
CAPTURES = "/ext/subghz"           # where the Flipper keeps what its Sub-GHz app saved
MAX_FILE = 8 << 20                 # a file's size, to be copied off it or onto it
CHUNK = 512                        # bytes it takes at a time, of a file copied onto it
MAX_SECONDS = 120                  # how long a command may run: a listen goes on until it's stopped
MAX_SAID = 20_000                  # characters of a command's output handed back (flipper_pull copies a whole file)
MAX_REPEAT = 10                    # times a scoped session sends a capture in one go
GREETING_S = 1.5                   # how long a new connection's banner and prompt are waited for
BANDS_MHZ = ((300.0, 348.0), (387.0, 464.0), (779.0, 928.0))  # what its radio (a CC1101) tunes to
GRANTED = ("once", "session", "always")
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[=>]|\x07")
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .()+\-]{0,80}")
# What a scoped session runs: a send of a saved capture, a listen at a frequency.
_SEND = re.compile(r'subghz tx_from_file (?:"(?P<quoted>[^"]+)"|(?P<bare>\S+))(?: (?P<repeat>\d+))?(?: \d+)?')
_LISTEN = re.compile(r"subghz rx (\d+)(?: 0)?")


class FlipperAccessError(PermissionError):
    pass


def find_flipper() -> str | None:
    """The serial port of the Flipper that's plugged in (the first, if there are several)."""
    for pattern in ("/dev/cu.usbmodemflip_*", "/dev/serial/by-id/usb-Flipper_Devices_Inc._Flipper_*"):
        if (found := sorted(glob.glob(pattern))):
            return found[0]
    return None


def capture_path(path: str) -> str:
    """``path`` as the Flipper's path of a saved capture (or ValueError): a .sub file under
    /ext/subghz, named with nothing its command line could take for something else."""
    path = path.strip()
    if not path.startswith("/"):
        path = f"{CAPTURES}/{path}"
    parts = path.split("/")[1:]
    if parts[:2] != ["ext", "subghz"] or len(parts) < 3 or not path.endswith(".sub") \
            or not all(_SEGMENT.fullmatch(part) and not part.endswith(" ") for part in parts):
        raise ValueError(f"{path!r} isn't a saved capture: a .sub file under {CAPTURES}")
    return path


def file_path(path: str) -> str:
    """``path`` as a file on the Flipper (or ValueError): under /ext or /int, named with
    nothing its command line could take for something else."""
    parts = path.strip().split("/")
    if parts[0] or len(parts) < 3 or parts[1] not in ("ext", "int") \
            or not all(_SEGMENT.fullmatch(part) and not part.endswith(" ") for part in parts[1:]):
        raise ValueError(f"{path!r} isn't a file on the Flipper: a path under /ext (its SD card), like /ext/subghz/Garage.sub")
    return path.strip()


def frequency_hz(mhz: float) -> int:
    """A frequency in MHz as Hz (or ValueError when the Flipper's radio can't tune to it)."""
    if isinstance(mhz, bool) or not isinstance(mhz, (int, float)) \
            or not any(low <= mhz <= high for low, high in BANDS_MHZ):
        raise ValueError(f"{mhz!r} MHz isn't a frequency the Flipper tunes to: "
                         + ", ".join(f"{low:g}-{high:g}" for low, high in BANDS_MHZ) + " MHz")
    return round(mhz * 1e6)


class _Port:
    """The Flipper's CLI on a serial port: opened for a command, closed after it."""

    def __init__(self, port: str) -> None:
        try:
            self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            raise RuntimeError(f"couldn't open the Flipper at {port}: {e.strerror or e} "
                               "(is it plugged in, and is nothing else, like qFlipper, using it?)") from None
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0  # raw: no translation, no echo, no signals
            attrs[2] = (attrs[2] | termios.CLOCAL | termios.CREAD | termios.CS8) & ~termios.PARENB & ~termios.CSTOPB
            attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 0, 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            # It greets a new connection with a banner and a prompt; a quiet one gets a nudge.
            if not self.read(GREETING_S).endswith(PROMPT):
                self.write(b"\r")
                if not self.read(3).endswith(PROMPT):
                    raise RuntimeError("the Flipper isn't answering on its command line (is something running "
                                       "on it that uses it?)")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def write(self, data: bytes) -> None:
        end = time.monotonic() + 10
        while data:
            if time.monotonic() > end:
                raise RuntimeError("the Flipper stopped taking input")
            if select.select([], [self.fd], [], 0.5)[1]:
                try:
                    data = data[os.write(self.fd, data):]
                except BlockingIOError:
                    pass
                except OSError as e:
                    raise RuntimeError(f"lost the Flipper: {e.strerror or e}") from None

    def read(self, seconds: float, until: bytes | None = PROMPT) -> bytes:
        """What it says in ``seconds``, or until it has said ``until`` (its next prompt)."""
        buf, end = b"", time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], min(left, 0.2))[0]:
                continue
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            except OSError as e:
                raise RuntimeError(f"lost the Flipper: {e.strerror or e}") from None
            if not chunk:
                raise RuntimeError("lost the Flipper: it was unplugged")
            buf += chunk
            if until and buf.endswith(until):
                break
        return buf

    def run(self, command: str, seconds: float = 15) -> tuple[bytes, bool]:
        """A command's output (without its echo and the prompt after it), and whether it was
        still going after ``seconds`` and had to be stopped (Ctrl+C): a listen always is."""
        self.write(command.encode() + b"\r")
        out = self.read(seconds)
        stopped = not out.endswith(PROMPT)
        if stopped:
            self.write(b"\x03")
            out += self.read(5)
            if not out.endswith(PROMPT):
                raise RuntimeError(f"the Flipper didn't stop `{command.split()[0]}` (unplug it and plug it in again)")
        _, _, out = out[:-len(PROMPT)].partition(b"\n")  # its echo of the command
        return out, stopped


def _text(out: bytes) -> str:
    return _ANSI.sub(b"", out).decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()


@dataclass
class Flipper:
    port: str | None = None               # its serial port (None: the Flipper that's plugged in)
    workspace: str | Path | None = None
    allowed: bool = False                 # skip the lease (host code decided)
    approvals: Any = None                 # agentd.egress.approvals.Approvals, for the lease
    lease_until: float = 0.0
    scope: Scope | None = None            # a narrow session: only what it allows, nothing asked (see scoped())
    _lease: str | None = field(default=None, repr=False)      # the approval the lease came from
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)  # one command at a time
    _scope_seen: dict[tuple, int] = field(default_factory=dict, repr=False)   # (allowed, what, on) -> times
    _scope_sends: int = field(default=0, repr=False)
    _scope_until: float = field(default=0.0, repr=False)
    _scope_ended: str | None = field(default=None, repr=False)
    _scope_closed: bool = field(default=False, repr=False)

    # ------------------------------------------------------------------ #
    # A narrow session
    # ------------------------------------------------------------------ #

    def scoped(self, scope: Scope, workspace: str | Path | None = None) -> "Flipper":
        """A session of this Flipper held to ``scope`` (flipper_scope): sending its captures
        and listening on its frequencies only, so many sends and minutes (or anything, with
        ``cli``). It needs no lease and asks nobody for anything. ``workspace``: what it may
        push, with ``cli`` (a run's copy of the skill)."""
        return Flipper(port=self.port, workspace=workspace, allowed=True, scope=scope, _lock=self._lock)

    def _scope_over(self) -> str | None:
        """Why a scoped session may do no more, if so."""
        if self.scope is None:
            return None
        if not self._scope_ended and not self._scope_closed and self._scope_until \
                and time.time() >= self._scope_until:
            self._scope_ended = f"this session's {self.scope.minutes:g} minutes are up"
        return self._scope_ended or ("this session has ended" if self._scope_closed else None)

    def _saw(self, allowed: bool, what: str, on: str = "") -> None:
        key = (allowed, what, on[:80])
        if key in self._scope_seen or len(self._scope_seen) < 200:
            self._scope_seen[key] = self._scope_seen.get(key, 0) + 1

    def _refuse(self, what: str, on: str, why: str) -> None:
        self._saw(False, what, on)
        raise FlipperAccessError(why)

    def close(self) -> None:
        """End a scoped session."""
        if self.scope is not None:
            self._scope_over()
            self._scope_closed = True

    def scope_report(self) -> dict[str, Any]:
        """What a scoped session did and what was held back: sends by capture, listening
        by frequency, how often."""
        did, blocked = [], []
        for (ok, what, on), times in self._scope_seen.items():
            (did if ok else blocked).append({"what": what, **({"on": on} if on else {}), "times": times})
        return {"actions": self._scope_sends, "did": did, "blocked": blocked,
                **({"ended": self._scope_ended} if self._scope_ended else {})}

    # ------------------------------------------------------------------ #
    # Lease
    # ------------------------------------------------------------------ #

    def _check(self) -> None:
        if self.scope is not None:
            if not self._scope_until and self.scope.minutes:
                self._scope_until = time.time() + 60 * self.scope.minutes
            if (over := self._scope_over()):
                raise FlipperAccessError(over)
        if self.allowed:
            return
        a = self.approvals.items.get(self._lease) if self._lease and self.approvals is not None else None
        if a is not None and a.status in GRANTED:  # (a lease that was revoked has ended)
            self.lease_until = (a.decided or time.time()) + 60 * int(a.details.get("minutes", 15))
            if time.time() < self.lease_until:
                return
        raise FlipperAccessError("no access to the Flipper right now: call request_flipper(minutes, reason) "
                                 "and wait for a human to approve it")

    async def request(self, minutes: int, reason: str) -> dict[str, Any]:
        if self.allowed:
            return {"status": "allowed"}
        if self.approvals is None:
            raise FlipperAccessError("Flipper access needs an approver (none is configured)")
        minutes = max(1, min(int(minutes), 240))
        approval = self.approvals.request("flipper", "", {"device": self.name(), "minutes": minutes}, reason)
        self._lease = approval.id
        return {"id": approval.id, "status": await self.approvals.wait(approval.id)}

    # ------------------------------------------------------------------ #
    # The device
    # ------------------------------------------------------------------ #

    def name(self) -> str:
        """What it's called (its port says: flip_<name>), without asking it."""
        m = re.search(r"flip_([A-Za-z0-9]+?)\d?$|Flipper_([A-Za-z0-9]+)-", self.port or find_flipper() or "")
        return (m.group(1) or m.group(2)) if m else "Flipper"

    def _port(self) -> _Port:
        port = self.port or find_flipper()
        if not port:
            raise RuntimeError("no Flipper is plugged in")
        if not self._lock.acquire(timeout=5):
            raise RuntimeError("the Flipper is busy with another command (listening?): try again when it's done")
        try:
            return _Port(port)
        except BaseException:
            self._lock.release()
            raise

    def _run(self, command: str, seconds: float = 15) -> tuple[bytes, bool]:
        cli = self._port()
        try:
            return cli.run(command, seconds)
        finally:
            cli.close()
            self._lock.release()

    def _read(self, path: str, most: int = MAX_FILE) -> bytes:
        said, stopped = self._run(f'storage read "{path}"', seconds=MAX_SECONDS)
        head, _, rest = said.partition(b"\n")
        m = re.fullmatch(r"Size: (\d+)", _text(head))
        if m is None:
            raise RuntimeError(f"the Flipper couldn't read {path}: {_text(said).removeprefix('Storage error: ')[:200]}")
        size = int(m.group(1))
        if size > most:
            raise ValueError(f"{path} is {size >> 10} KB: over the {most >> 10} KB there's room for here")
        if stopped or len(rest) < size:
            raise RuntimeError(f"the Flipper sent {len(rest)} of {path}'s {size} bytes")
        return rest[:size]

    def _inside(self, file: str) -> Path:
        """``file`` in the workspace, as a path there."""
        if self.workspace is None:
            raise RuntimeError("there's no workspace to copy to or from")
        root = Path(self.workspace).resolve()
        there = (root / file).resolve()
        if root not in there.parents:
            raise ValueError(f"{file!r} isn't a path in the workspace")
        return there

    def pull(self, path: str, to: str = "") -> dict[str, Any]:
        """Copy a file of the Flipper's into the workspace."""
        self._check()
        if self.scope is not None:
            self._refuse("pull", path, "this session doesn't copy files off the Flipper")
        path = file_path(path)
        to = to or f"flipper/{path.rsplit('/', 1)[1]}"
        dest = self._inside(to)
        data = self._read(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return {"saved": to, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def push(self, file: str, path: str) -> dict[str, Any]:
        """Copy a workspace file onto the Flipper, in place of what's at ``path``."""
        self._check()
        if self.scope is not None and not self.scope.cli:
            self._refuse("push", path, "this session doesn't copy files onto the Flipper")
        path, data = file_path(path), self._inside(file).read_bytes()
        if self.scope is not None:
            self._saw(True, "push", path)
        if not 0 < len(data) <= MAX_FILE:
            raise ValueError(f"{file} is {len(data)} bytes: a file copied onto the Flipper is 1 byte to {MAX_FILE >> 20} MB")
        cli = self._port()
        try:
            cli.run(f'storage remove "{path}"')  # it appends to what's there
            for at in range(0, len(data), CHUNK):
                piece = data[at:at + CHUNK]
                cli.write(f'storage write_chunk "{path}" {len(piece)}\r'.encode())
                said = cli.read(10, until=b"Ready\r\n")
                if not said.endswith(b"Ready\r\n"):
                    cli.write(b"\x03")
                    why = _text(said.partition(b"\n")[2])[:200]
                    raise RuntimeError(f"the Flipper wouldn't take {path}: {why}")
                cli.write(piece)
                if not cli.read(15).endswith(PROMPT):
                    raise RuntimeError(f"the Flipper stopped taking {path} at byte {at}")
            md5, _ = cli.run(f'storage md5 "{path}"')
        finally:
            cli.close()
            self._lock.release()
        if _text(md5) != hashlib.md5(data).hexdigest():
            raise RuntimeError(f"{path} didn't arrive whole on the Flipper: {_text(md5)[:200]}")
        return {"saved": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def run(self, command: str, seconds: float = 15) -> dict[str, Any]:
        """One command on its command line, and what it printed. A lease is for all of it; a
        scoped session sends its captures and listens on its frequencies, nothing else."""
        command = command.strip()
        if not command or len(command) > 500 or any(ord(c) < 32 or ord(c) == 127 for c in command):
            raise ValueError("a command is one line")
        seconds = max(1.0, min(float(seconds), MAX_SECONDS))
        self._check()
        if self.scope is not None and self.scope.cli:
            self._saw(True, "run", command)
        elif self.scope is not None:
            command = self._within(command)
        said, stopped = self._run(command, seconds)
        text = _text(said)
        return {"said": text[:MAX_SAID],
                **({"cut": f"{len(text) - MAX_SAID} more characters (flipper_pull copies a whole file)"}
                   if len(text) > MAX_SAID else {}),
                **({"stopped": f"still going after {seconds:g} s"} if stopped else {})}

    def _within(self, command: str) -> str:
        """A scoped session's command, as it's run: one its scope has, or FlipperAccessError."""
        send, listen = _SEND.fullmatch(command), _LISTEN.fullmatch(command)
        if send:
            path, repeat = capture_path(send["quoted"] or send["bare"]), int(send["repeat"] or 1)
            if path not in dict(self.scope.send) or not 1 <= repeat <= MAX_REPEAT:
                self._refuse("send", path, f"{path}, {repeat} times, isn't a send this session may make")
            if self.scope.sends is not None and self._scope_sends >= self.scope.sends:
                self._scope_ended = f"this session made its {self.scope.sends} sends"
                raise FlipperAccessError(self._scope_ended)
            if hashlib.sha256(self._read(path)).hexdigest() != dict(self.scope.send)[path]:
                self._refuse("send", path, f"{path} changed on the Flipper since this session was approved: not sent")
            self._scope_sends += 1
            self._saw(True, "send", path)
            return f'subghz tx_from_file "{path}" {repeat} 0'
        if listen and any(frequency_hz(mhz) == int(listen.group(1)) for mhz in self.scope.listen):
            self._saw(True, "listen", f"{int(listen.group(1)) / 1e6:g} MHz")
            return command
        self._refuse("run", command, f"`{command}` isn't in this session's scope: it sends its captures "
                     "(subghz tx_from_file) and listens on its frequencies (subghz rx <Hz> 0)")


# ---------------------------------------------------------------------- #
# Agent-facing tools
# ---------------------------------------------------------------------- #

_FLIPPER: Flipper | None = None
_CURRENT: contextvars.ContextVar[Flipper | None] = contextvars.ContextVar("agentd_flipper", default=None)


def _flipper() -> Flipper:
    flipper = _CURRENT.get() or _FLIPPER
    if flipper is None:
        raise RuntimeError("Flipper tools are not enabled")
    return flipper


async def request_flipper(minutes: int, reason: str) -> dict:
    """Ask the human for the Flipper Zero for a number of minutes: all of it, transmitting included. Waits for their answer.

    minutes: how long the lease should last
    reason: why the task needs it, for the human approving
    """
    return await _flipper().request(minutes, reason)


async def flipper_cli(command: str, seconds: float = 15) -> dict:
    """Run one command on the Flipper Zero's command line; `said` is what it printed, as it printed it. `help` lists its commands, and a command without arguments says how it's used. E.g. `info device`, `storage list /ext/subghz`, `subghz rx 433920000 0` (listen: it goes on for `seconds`, then is stopped), `subghz tx_from_file "/ext/subghz/X.sub" 1 0` (transmit a saved capture). It refuses most radio commands while an app is open on its screen.

    command: the command, one line
    seconds: how long to let it run (up to 120); one still going then is stopped
    """
    return await asyncio.to_thread(_flipper().run, command, seconds)


async def flipper_pull(path: str, to: str = "") -> dict:
    """Copy a file from the Flipper's SD card into your workspace (a recording, any file up to 8 MB), to read or analyse there.

    path: the file on the Flipper (e.g. /ext/subghz/Garage.sub)
    to: where in the workspace (default: flipper/<the file's name>)
    """
    return await asyncio.to_thread(_flipper().pull, path, to)


async def flipper_push(file: str, path: str) -> dict:
    """Copy a file from your workspace onto the Flipper's SD card, in place of what's at that path (e.g. a .sub you wrote, to transmit).

    file: the file in the workspace
    path: where on the Flipper (e.g. /ext/subghz/Made.sub)
    """
    return await asyncio.to_thread(_flipper().push, file, path)


TOOLS = (request_flipper, flipper_cli, flipper_pull, flipper_push)


def enable_flipper_skills(flipper: Flipper, tools: Any = None) -> None:
    """Register the Flipper tools for ``flipper``. ``tools``: a ToolSet (see
    agentd.tool_decorator) to register in, bound to this Flipper; default: the global
    set, the one Flipper of this process. A narrow session (``flipper.scoped``) gets
    flipper_cli alone, and flipper_push with ``cli`` in its scope."""
    global _FLIPPER
    from agentd.egress.approvals import register_request_tool
    from agentd.tool_decorator import GLOBAL_TOOLS, bind

    if tools is None:
        _FLIPPER = flipper
        target, funcs = GLOBAL_TOOLS, TOOLS
    else:
        target, funcs = tools, tuple(bind(func, _CURRENT, flipper) for func in TOOLS)
    for func, own in zip(TOOLS, funcs):
        if func is request_flipper:
            if flipper.scope is None:
                register_request_tool(own, flipper.approvals if not flipper.allowed else None, tools=target)
        elif flipper.scope is None or func is flipper_cli or (func is flipper_push and flipper.scope.cli):
            target.add(own)
