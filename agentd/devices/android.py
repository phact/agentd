"""Android phones as agent tools, over adb on the host.

    from agentd.devices.android import Android, enable_android_skills

    phone = Android(serial="R5CT...", workspace="/path/to/workspace", apps={"com.google.android.gm"},
                    approvals=approvals)   # or allowed=True to skip the lease
    enable_android_skills(phone)

The tools run on the host (behind agentd's bridge); the sandbox never talks
to the device. Access is a lease: ``request_phone(minutes, reason)`` creates
an approval (the same webhook as egress); once approved, the phone tools work
until the lease ends. ``apps`` limits which apps ``phone_open`` may launch.
Taps are opaque (a tool can't tell "send" from "scroll"), so the real
boundaries are the lease, the app list, what the phone is logged into (use
a dedicated phone), and someone watching (e.g. scrcpy).

Screenshots are written into the workspace (``.agentd/phone/``) so the
harness can look at them (Claude Code's Read, Codex's image viewer).

``phone.scoped(scope)`` is a narrow session for a workflow a human approved once
(android_scope): its apps only, so many actions and minutes, no lease.
"""
from __future__ import annotations

import contextvars
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentd.devices.android_scope import Scope

# The screen reader for a screen that won't hold still (android_ui/UiDump.java), and how
# long a phone that needed it is read with it first: the stock one takes 10 s to give up.
_UIDUMP = Path(__file__).parent / "android_ui" / "uidump.jar"
_UIDUMP_ID = hashlib.sha256(_UIDUMP.read_bytes()).hexdigest()[:8] if _UIDUMP.is_file() else "none"
_RESTLESS: dict[str, float] = {}  # serial -> until when
RESTLESS_S = 600

KEYS = {"back": 4, "home": 3, "enter": 66, "delete": 67, "tab": 61, "menu": 82, "app_switch": 187,
        "power": 26, "volume_up": 24, "volume_down": 25, "search": 84, "escape": 111, "wakeup": 224}


def find_adb() -> str | None:
    for candidate in (shutil.which("adb"),
                      os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
                      os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
                      os.path.join(os.environ.get("ANDROID_HOME", "/nonexistent"), "platform-tools", "adb")):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


class PhoneAccessError(PermissionError):
    pass


@dataclass
class Android:
    serial: str | None = None
    workspace: str | Path | None = None
    apps: set[str] | None = None          # allowed packages for phone_open (None: any)
    allowed: bool = False                 # skip the lease (host code decided)
    approvals: Any = None                 # agentd.egress.approvals.Approvals, for leases
    adb: str | None = None
    lease_until: float = 0.0
    scope: Scope | None = None            # a narrow session: only what it allows, nothing asked (see scoped())
    _pending: str | None = field(default=None, repr=False)
    _scope_seen: dict[tuple, int] = field(default_factory=dict, repr=False)  # (allowed, what, on, app) -> times
    _scope_actions: int = field(default=0, repr=False)                    # actions a scoped session has made
    _scope_until: float = field(default=0.0, repr=False)                  # when its minutes end
    _scope_ended: str | None = field(default=None, repr=False)            # the limit it reached
    _scope_closed: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.adb = self.adb or find_adb()
        if not self.adb:
            raise RuntimeError("adb not found: install Android platform-tools")

    # ------------------------------------------------------------------ #
    # A narrow session
    # ------------------------------------------------------------------ #

    def scoped(self, scope: Scope, workspace: str | Path | None = None) -> "Android":
        """A session of this phone held to ``scope`` (android_scope): its apps only, so many
        actions and minutes. It needs no lease and asks
        nobody for anything. ``workspace``: where its screenshots go."""
        return Android(serial=self.serial, workspace=workspace, apps=set(scope.apps), allowed=True, adb=self.adb,
                       scope=scope)

    def _scope_over(self) -> str | None:
        """Why a scoped session may do no more, if so."""
        if self.scope is None:
            return None
        if not self._scope_ended and not self._scope_closed:
            if self.scope.actions is not None and self._scope_actions > self.scope.actions:
                self._scope_ended = f"this session made its {self.scope.actions} actions"
            elif self._scope_until and time.time() >= self._scope_until:
                self._scope_ended = f"this session's {self.scope.minutes:g} minutes are up"
        return self._scope_ended or ("this session has ended" if self._scope_closed else None)

    def _saw(self, allowed: bool, what: str, on: str = "", app: str = "") -> None:
        key = (allowed, what, " ".join(on.split())[:60], app)
        if key in self._scope_seen or len(self._scope_seen) < 300:
            self._scope_seen[key] = self._scope_seen.get(key, 0) + 1
        else:
            self._scope_seen[(None,)] = self._scope_seen.get((None,), 0) + 1

    def _refuse(self, what: str, on: str, app: str, why: str) -> None:
        self._saw(False, what, on, app)
        raise PhoneAccessError(why)

    def _front(self) -> str:
        """The app whose window has the input focus."""
        out = self._run("shell", "dumpsys", "window")
        m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([A-Za-z][\w.]*)/", out)
        if m:
            return m.group(1)
        root = _tree(self._dump()).find("node")  # a pop-up or a panel: no app in its window's name
        return (root.get("package") if root is not None else "") or ""

    def _in_scope(self, what: str, on: str = "") -> str:
        """For a scoped session: one of its apps has the screen (or PhoneAccessError)."""
        front = self._front()
        if front not in self.scope.apps:
            self._refuse(what, on, front, f"{front or 'something else'} has the screen, not one of this session's "
                         f"apps ({', '.join(self.scope.apps)}): phone_open one of them")
        return front

    def _act(self, what: str, on: str = "", app: str = "") -> None:
        """Count an action a scoped session is about to make."""
        self._scope_actions += 1
        if (over := self._scope_over()):
            raise PhoneAccessError(over)
        self._saw(True, what, on, app)

    def _touch(self, what: str, x: int, y: int, xml: str | None = None) -> None:
        """For a scoped session: what's under (x, y) is one of its apps' (or PhoneAccessError);
        what the control there says goes in the report."""
        self._in_scope(what)
        app, labels = under(xml if xml is not None else self._dump(), int(x), int(y))
        on = next((label for label in labels if label), "")
        if app not in self.scope.apps:
            self._refuse(what, on, app, f"({x}, {y}) is on {app or 'nothing'}, not one of this session's apps")
        self._act(what, on, app)

    def close(self) -> None:
        """End a scoped session: back to the home screen, if it did anything."""
        if self.scope is None or self._scope_closed:
            return
        self._scope_over()
        self._scope_closed = True  # nothing more
        if self._scope_actions:
            try:
                self._run("shell", "input", "keyevent", str(KEYS["home"]))
            except (RuntimeError, subprocess.TimeoutExpired):
                pass

    def scope_report(self) -> dict[str, Any]:
        """What a scoped session did and what was held back: taps and swipes by what they were
        on, keys, apps opened, how often (never what it typed)."""
        did, blocked = [], []
        for key, times in self._scope_seen.items():
            if key != (None,):
                ok, what, on, app = key
                (did if ok else blocked).append({"what": what, **({"on": on} if on else {}),
                                                 **({"app": app} if app else {}), "times": times})
        over = self._scope_ended
        actions = min(self._scope_actions, self.scope.actions or self._scope_actions) if self.scope is not None else 0
        return {"actions": actions, "did": did, "blocked": blocked,
                **({"more": self._scope_seen[(None,)]} if (None,) in self._scope_seen else {}),
                **({"ended": over} if over else {})}

    # ------------------------------------------------------------------ #

    def _run(self, *args: str, binary: bool = False, timeout: float = 30) -> Any:
        argv = [self.adb] + (["-s", self.serial] if self.serial else []) + list(args)
        r = subprocess.run(argv, capture_output=True, timeout=timeout, text=not binary)
        if r.returncode != 0:
            err = r.stderr if not binary else r.stderr.decode(errors="replace")
            raise RuntimeError(f"adb {' '.join(args[:3])} failed: {err.strip()[:300]}")
        return r.stdout

    def devices(self) -> list[dict[str, str]]:
        out = subprocess.run([self.adb, "devices", "-l"], capture_output=True, text=True, timeout=15).stdout
        devs = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                info = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
                devs.append({"serial": parts[0], "state": parts[1], "model": info.get("model", "")})
        return devs

    # ------------------------------------------------------------------ #
    # Lease
    # ------------------------------------------------------------------ #

    def _check(self) -> None:
        if self.scope is not None:
            if not self._scope_until and self.scope.minutes:
                self._scope_until = time.time() + 60 * self.scope.minutes
            if (over := self._scope_over()):
                raise PhoneAccessError(over)
        if self.allowed:
            return
        if self._pending and self.approvals is not None:
            a = self.approvals.items.get(self._pending)
            if a is not None and a.status in ("once", "session", "always"):
                self.lease_until = (a.decided or time.time()) + 60 * int(a.details.get("minutes", 15))
                self._pending = None
        if time.time() < self.lease_until:
            return
        raise PhoneAccessError("no access to the phone right now: call request_phone(minutes, reason) "
                               "and wait for a human to approve it")

    def request(self, minutes: int, reason: str) -> dict[str, Any]:
        if self.allowed:
            return {"status": "allowed"}
        if self.approvals is None:
            raise PhoneAccessError("phone access needs an approver (none is configured)")
        approval = self.approvals.request("device", "", {"device": self.serial or "default",
                                                         "minutes": int(minutes)}, reason)
        self._pending = approval.id
        return {"id": approval.id, "status": approval.status}

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #

    def screenshot(self) -> dict[str, Any]:
        self._check()
        if self.scope is not None:
            self._in_scope("screenshot")
        png = self._run("exec-out", "screencap", "-p", binary=True)
        base = Path(self.workspace or ".") / ".agentd" / "phone"
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"screen-{int(time.time() * 1000)}.png"
        path.write_bytes(png)
        width = int.from_bytes(png[16:20], "big") if png[:8] == b"\x89PNG\r\n\x1a\n" else None
        height = int.from_bytes(png[20:24], "big") if width else None
        return {"path": str(path), "width": width, "height": height}

    def ui(self, limit: int = 200) -> list[dict[str, Any]]:
        """On-screen elements worth acting on: text, description, id, and where to tap."""
        self._check()
        if self.scope is not None:
            self._in_scope("read")
        return parse_ui(self._dump())[:limit]

    def _dump(self) -> str:
        """The screen, as XML. ``uiautomator dump`` waits for the screen to hold still first,
        and one that keeps moving (something playing, a timer) never does: then, and for a
        while after, it's read by agentd's own reader (``android_ui/``), which doesn't wait."""
        said = ""
        if _RESTLESS.get(self.serial or "", 0) < time.time():
            said = self._run("exec-out", "uiautomator", "dump", "/dev/stdout", timeout=60)
            if "<?xml" in said:
                return _xml(said)
            if "idle state" not in said:
                raise RuntimeError(f"couldn't read the phone's screen: {said.strip()[:200] or 'nothing came back'}")
        jar = f"/data/local/tmp/agentd-uidump-{_UIDUMP_ID}.jar"
        read = ("exec-out", f"CLASSPATH=/system/framework/uiautomator.jar:{jar} app_process /system/bin UiDump")
        for push in (False, True):  # the second time: it wasn't on the phone yet
            if push:
                self._run("push", str(_UIDUMP), jar)
            try:
                out = self._run(*read)
            except RuntimeError as e:
                out = str(e)
            if "<?xml" in out:
                break
        if "<?xml" not in out:
            _RESTLESS.pop(self.serial or "", None)
            raise RuntimeError(f"couldn't read the phone's screen: {(out or said).strip()[:200] or 'nothing came back'}")
        _RESTLESS[self.serial or ""] = time.time() + RESTLESS_S
        return _xml(out)

    def tap(self, x: int, y: int, _xml: str | None = None) -> dict[str, Any]:
        self._check()
        if self.scope is not None:
            self._touch("tap", x, y, _xml)
        self._run("shell", "input", "tap", str(int(x)), str(int(y)))
        return {"tapped": [int(x), int(y)]}

    def tap_text(self, text: str) -> dict[str, Any]:
        self._check()
        wanted = text.strip().lower()
        if self.scope is not None:
            self._in_scope("read")
        xml = self._dump()
        elements = parse_ui(xml)
        match = (next((e for e in elements if (e["text"] or "").lower() == wanted
                       or (e["desc"] or "").lower() == wanted), None)
                 or next((e for e in elements if wanted in (e["text"] or "").lower()
                          or wanted in (e["desc"] or "").lower()), None))
        if match is None:
            raise LookupError(f"nothing on screen says {text!r}")
        self.tap(*match["center"], _xml=xml)
        return {"tapped": match}

    def type(self, text: str) -> dict[str, Any]:
        self._check()
        if self.scope is not None:
            self._act("type", app=self._in_scope("type"))
        self._run("shell", "input", "text", escape_text(text))
        return {"typed": len(text)}

    def key(self, name: str) -> dict[str, Any]:
        self._check()
        code = KEYS.get(name.lower())
        if code is None:
            raise ValueError(f"unknown key {name!r}; one of {sorted(KEYS)}")
        if self.scope is not None:
            if name.lower() not in self.scope.keys:
                self._refuse("key", name.lower(), "", f"this session may not press {name} (it may: "
                             f"{', '.join(self.scope.keys) or 'no keys'})")
            self._act("key", name.lower(), "" if name.lower() == "wakeup" else self._in_scope("key", name.lower()))
        self._run("shell", "input", "keyevent", str(code))
        return {"key": name}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> dict[str, Any]:
        self._check()
        if self.scope is not None:
            self._touch("swipe", x1, y1)
        self._run("shell", "input", "swipe", *(str(int(v)) for v in (x1, y1, x2, y2, ms)))
        return {"swiped": [x1, y1, x2, y2]}

    def open(self, package: str) -> dict[str, Any]:
        self._check()
        if not re.fullmatch(r"[A-Za-z][\w.]*", package):
            raise ValueError(f"not a package name: {package!r}")
        if self.apps is not None and package not in self.apps:
            if self.scope is not None:
                self._saw(False, "open", package)
            raise PhoneAccessError(f"{package} isn't in this phone's allowed apps: {sorted(self.apps)}")
        if self.scope is not None:
            self._act("open", package)
        # --pct-syskeys 0: without it monkey refuses on a device with no physical keys (an emulator)
        self._run("shell", "monkey", "-p", package, "--pct-syskeys", "0", "-c", "android.intent.category.LAUNCHER", "1")
        return {"opened": package}

    def list_apps(self) -> list[str]:
        self._check()
        out = self._run("shell", "pm", "list", "packages", "-3")
        pkgs = sorted(line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:"))
        return [p for p in pkgs if self.apps is None or p in self.apps]


def _xml(out: str) -> str:
    return out[out.find("<?xml"): out.rfind(">") + 1]


def parse_ui(xml: str) -> list[dict[str, Any]]:
    elements = []
    for node in ET.fromstring(xml).iter("node"):
        a = node.attrib
        text, desc = a.get("text") or None, a.get("content-desc") or None
        clickable = a.get("clickable") == "true"
        if not (text or desc or clickable):
            continue
        m = re.findall(r"\d+", a.get("bounds", ""))
        if len(m) != 4:
            continue
        x1, y1, x2, y2 = map(int, m)
        if x2 <= x1 or y2 <= y1:
            continue
        elements.append({"text": text, "desc": desc, "id": a.get("resource-id") or None,
                         "class": (a.get("class") or "").rsplit(".", 1)[-1], "clickable": clickable,
                         "center": [(x1 + x2) // 2, (y1 + y2) // 2], "bounds": [x1, y1, x2, y2]})
    return elements


def _tree(xml: str) -> ET.Element:
    return ET.fromstring(xml)


def _bounds(node: ET.Element) -> tuple[int, int, int, int] | None:
    m = re.findall(r"-?\d+", node.get("bounds", ""))
    return tuple(map(int, m)) if len(m) == 4 else None


def under(xml: str, x: int, y: int) -> tuple[str, list[str]]:
    """What a touch at (x, y) lands on: the app (package) of the innermost element there, and
    what the control hit says: the texts and descriptions of the innermost clickable element
    there and of what's in it, short of the controls inside it, which say their own (nothing
    clickable there: the innermost element's own)."""
    chain, node = [], _tree(xml)
    while True:
        inside = [c for c in node.findall("node")
                  if (b := _bounds(c)) and b[0] <= x < b[2] and b[1] <= y < b[3]]
        if not inside:
            break
        node = inside[-1]  # later siblings are drawn over earlier ones
        chain.append(node)
    if not chain:
        return "", []
    hit = next((n for n in reversed(chain) if n.get("clickable") == "true"), None)

    def says(n: ET.Element, top: bool = True) -> list[str]:
        if not top and n.get("clickable") == "true":
            return []
        return [v for v in (n.get("text"), n.get("content-desc")) if v] + \
               [v for c in (n.findall("node") if hit is not None else []) for v in says(c, False)]
    return chain[-1].get("package") or "", says(hit if hit is not None else chain[-1])


def escape_text(text: str) -> str:
    """For `adb shell input text`: spaces as %s, shell metacharacters escaped."""
    out = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in "()<>|;&*\\~\"'`$?#![]{}":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


# --------------------------------------------------------------------------- #
# Skills
# --------------------------------------------------------------------------- #

_PHONE: Android | None = None   # enable_android_skills(phone) without tools=
_CURRENT: contextvars.ContextVar[Android | None] = contextvars.ContextVar("agentd_phone", default=None)


def enable_android_skills(phone: Android, tools: Any = None) -> None:
    """Register the phone_* tools (host-side, behind agentd's bridge) for ``phone``: in ``tools``
    (an :class:`agentd.tool_decorator.ToolSet`, for this phone only), or by default in the global set."""
    global _PHONE
    from agentd.egress.approvals import register_request_tool
    from agentd.tool_decorator import GLOBAL_TOOLS, bind

    if tools is None:
        _PHONE = phone
    target = tools if tools is not None else GLOBAL_TOOLS
    for func in TOOLS:
        own = func if tools is None else bind(func, _CURRENT, phone)
        if phone.scope is not None and func is request_phone:
            continue  # a scoped session has what its scope gives, and nobody to ask for more
        if func is request_phone:
            register_request_tool(own, phone.approvals if not phone.allowed else None, tools=target)
        else:
            target.add(own)


def _phone() -> Android:
    phone = _CURRENT.get() or _PHONE
    if phone is None:
        raise RuntimeError("phone tools aren't enabled")
    return phone


def request_phone(minutes: int, reason: str) -> dict:
    """Ask the human for access to the phone for some minutes. Returns an approval id; phone tools work once approved.

    minutes: how long the task needs the phone
    reason: what for, for the human approving
    """
    return _phone().request(minutes, reason)


def phone_screenshot() -> dict:
    """Take a screenshot of the phone; returns the PNG's path (look at it with your image/file viewer)."""
    return _phone().screenshot()


def phone_ui() -> list:
    """List what's on the phone's screen: text, description, id and the center to tap."""
    return _phone().ui()


def phone_tap(x: int, y: int) -> dict:
    """Tap the phone screen at x, y (pixels).

    x: horizontal position
    y: vertical position
    """
    return _phone().tap(x, y)


def phone_tap_text(text: str) -> dict:
    """Tap the on-screen element showing this text (or with this description).

    text: the label to tap
    """
    return _phone().tap_text(text)


def phone_type(text: str) -> dict:
    """Type text into the focused field on the phone.

    text: what to type
    """
    return _phone().type(text)


def phone_key(name: str) -> dict:
    """Press a phone key: back, home, enter, delete, tab, menu, app_switch, search, escape, volume_up, volume_down, wakeup (turn the screen on).

    name: the key
    """
    return _phone().key(name)


def phone_swipe(x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> dict:
    """Swipe on the phone screen from (x1, y1) to (x2, y2).

    x1: start x
    y1: start y
    x2: end x
    y2: end y
    ms: duration in milliseconds
    """
    return _phone().swipe(x1, y1, x2, y2, ms)


def phone_open(package: str) -> dict:
    """Open an app on the phone by its package name (see phone_apps).

    package: e.g. com.google.android.gm
    """
    return _phone().open(package)


def phone_apps() -> list:
    """List the apps installed on the phone (that this agent may open)."""
    return _phone().list_apps()


TOOLS = (request_phone, phone_screenshot, phone_ui, phone_tap, phone_tap_text, phone_type, phone_key,
         phone_swipe, phone_open, phone_apps)
