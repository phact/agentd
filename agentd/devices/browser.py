"""A real Chrome as agent tools, on the host.

    from agentd.devices.browser import Browser, enable_browser_skills
    from agentd.devices.browser_profile import BaseProfile

    browser = Browser(workspace="/path/to/ws", approvals=approvals,
                      profile=BaseProfile(key="AGENTD_BROWSER_KEY"),   # None: a throwaway profile
                      logins={"example.com": {"url": "https://www.example.com/", "tier": "everyday",
                                              "username": "EXAMPLE_USER", "password": "EXAMPLE_PASSWORD",
                                              "totp": "EXAMPLE_TOTP"}})
    enable_browser_skills(browser)

* Headed Google Chrome driven over the DevTools Protocol through a pipe (no
  debugging port another local process could use). No ``navigator.webdriver``
  (``--disable-blink-features=AutomationControlled``), no ``Runtime.enable``,
  pages read from an isolated world; clicks and typing are real input events.
* Access is a lease (``request_browser``). With a ``profile``, each lease gets
  its own Chrome on a clone of a long-lived base profile, merged back when it
  ends (agentd.devices.browser_profile); without one, a throwaway profile.
* Sites with a stored session (every configured login, plus ``gated``) are
  reachable only with a grant for this session (``request_site``); the gate
  covers each site's registrable domain, every tab, popup, iframe and worker,
  WebSockets, and (through a local proxy Chrome is pointed at) anything else.
* Each site's login needs its own approval (``request_login``). The agent
  navigates to the form; ``browser_fill_login(site)`` fills it from fnox,
  picking the fields itself (the agent never points at one) and only on the
  login's hosts; the agent clicks submit. At most two failed fills per site per
  24 h. ``tier = "sensitive"`` logins are logged out when the session ends.
* An optional ``allow`` (host patterns) limits where the browser may go at all.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import fcntl
import fnmatch
import functools
import hashlib
import hmac
import itertools
import json
import logging
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterator
from urllib.parse import urlsplit

from agentd import fnox
from agentd import secrets as host_secrets
from agentd.devices.browser_profile import ROOT, BaseProfile, Clone, site_of
from agentd.sandbox.base import use_home
from agentd.devices.browser_proxy import PolicyProxy
from agentd.devices.browser_scope import Scope

logger = logging.getLogger(__name__)

CHROME_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser",
)
# AutomationControlled keeps navigator.webdriver false (it's true when driven over the
# pipe), at the cost of Chrome's "unsupported command-line flag" bar. Don't add
# --test-type to hide the bar: it also stops Chrome's component extensions, so the
# "Google ..." speech voices vanish from speechSynthesis.getVoices() (any site can see
# that) and Google's own pages can't reach the Hangouts services extension.
# No fixed --window-size: a fixed size is a tell.
STEALTH_FLAGS = ("--disable-blink-features=AutomationControlled", "--no-first-run",
                 "--no-default-browser-check", "--disable-features=Translate")
# The profile's cookies use their own key, not your everyday Chrome's "Chrome Safe Storage".
KEYCHAIN_FLAGS = ("--use-mock-keychain",) if sys.platform == "darwin" else ("--password-store=basic",)
_DEFAULT_PORTS = {"https": 443, "http": 80}
LOGIN_FORM_WAIT = 10.0  # seconds browser_fill_login waits for a form to fill
MAX_FAILED_FILLS = 2      # per site per 24 h, across agents, before the human must approve a retry
TOTP_WINDOW = 600.0       # seconds after a password fill when a lone numeric box counts as the TOTP step
_AUTO_ATTACH = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}
_POLICED_TARGETS = ("page", "iframe", "worker", "shared_worker", "service_worker")

# "Accept" buttons of common cookie-consent banners, clicked when a page opens and while a
# login form is filled (they steal focus and cover forms). Accepting cookies is fine.
CONSENT_ACCEPT = (
    "#onetrust-accept-btn-handler",                                  # OneTrust ("I understand", "Accept all")
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",        # Cookiebot
    "#CybotCookiebotDialogBodyButtonAccept",
    "#truste-consent-button",                                        # TrustArc
    "#didomi-notice-agree-button",                                   # Didomi
    ".osano-cm-accept-all",                                          # Osano
    ".cky-btn-accept",                                               # CookieYes
    ".cmplz-btn.cmplz-accept",                                       # Complianz
    "[data-testid='uc-accept-all-button']",                          # Usercentrics
    ".fc-cta-consent",                                               # Google consent (Funding Choices)
    ".cc-window .cc-allow, .cc-window .cc-dismiss",                  # Insites Cookie Consent
)
_CONSENT_JS = """(() => {
  const roots = [document, ...[...document.querySelectorAll('*')].filter(e => e.shadowRoot).map(e => e.shadowRoot)];
  for (const sel of %s) for (const root of roots) for (const el of root.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width > 2 && r.height > 2 && st.visibility !== 'hidden' && st.display !== 'none')
      return {x: r.left + r.width / 2, y: r.top + r.height / 2, sel};
  }
  return null;
})()""" % json.dumps(list(CONSENT_ACCEPT))

# Accessibility roles a snapshot lists: what can be acted on, and landmarks for context.
_INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "listbox", "option", "checkbox", "radio", "switch",
    "slider", "spinbutton", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "treeitem",
    "DisclosureTriangle", "ColorWell"})
_CONTEXT_ROLES = frozenset({"heading", "dialog", "alertdialog", "alert", "menu", "menubar", "tablist", "navigation",
                            "main", "Iframe"})
_QUIET_ROLES = frozenset({"", "generic", "none", "presentation", "InlineTextBox", "LineBreak", "RootWebArea",
                          "WebArea", "StaticText", "LabelText"})
_CHECKABLE_ROLES = frozenset({"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"})
_LAYOUT_ATTRS = frozenset({"type", "tabindex", "onclick", "placeholder", "title", "aria-label"})

# When the accessibility tree can't be read: interactive elements by selector, open shadow roots included.
_FALLBACK_JS = r"""
(() => {
  const sel = 'a[href],button,input,select,textarea,summary,[contenteditable=true],[role=button],[role=link],' +
    '[role=checkbox],[role=tab],[role=menuitem],[role=option],[role=switch],[role=combobox],[role=slider],' +
    '[role=radio],[tabindex]:not([tabindex="-1"]),[onclick],[aria-haspopup]';
  const roles = {A: 'link', BUTTON: 'button', SELECT: 'combobox', TEXTAREA: 'textbox', SUMMARY: 'DisclosureTriangle'};
  const info = el => {
    const type = (el.getAttribute('type') || '').toLowerCase();
    const role = el.getAttribute('role') || (el.tagName === 'INPUT' ? (['checkbox', 'radio'].includes(type) ? type :
      ['button', 'submit', 'reset'].includes(type) ? 'button' : 'textbox') : roles[el.tagName] || 'clickable');
    const value = (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') && type !== 'password' ? el.value || null : null;
    return {role, value, name: (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') ||
            el.getAttribute('title') || el.getAttribute('name') || '').trim().slice(0, 150),
            checked: el.checked === true, disabled: el.disabled === true};
  };
  const out = [];
  const visit = root => {
    for (const el of root.querySelectorAll('*')) {
      if (out.length >= 500) return;
      if (el.matches(sel)) {
        const r = el.getBoundingClientRect(), st = getComputedStyle(el);
        if (r.width >= 2 && r.height >= 2 && st.visibility !== 'hidden' && st.display !== 'none') out.push(%s);
      }
      if (el.shadowRoot) visit(el.shadowRoot);
    }
  };
  visit(document);
  return out;
})()
"""

# The element that has focus, through open shadow roots.
_ACTIVE_JS = ("(() => { let e = document.activeElement; while (e && e.shadowRoot && e.shadowRoot.activeElement) "
              "e = e.shadowRoot.activeElement; return e; })()")

# Pick a <select>'s option by value or visible text (the one synthetic event agentd sends: macOS
# draws the native popup itself, out of reach of input events).
_SELECT_FN = r"""function(want) {
  if (this.tagName !== 'SELECT') return {error: 'not a <select>: click it instead (custom dropdowns open on click and list their options)'};
  const w = String(want).trim().toLowerCase(), opts = [...this.options];
  const i = opts.findIndex(o => o.value.toLowerCase() === w || o.text.trim().toLowerCase() === w);
  if (i < 0) return {error: 'no option ' + JSON.stringify(want), options: opts.map(o => o.text.trim() || o.value)};
  this.selectedIndex = i;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return {selected: opts[i].text.trim(), value: opts[i].value};
}"""

_VIEWPORT_JS = ("({w: innerWidth, h: innerHeight, x: scrollX, y: scrollY, dpr: devicePixelRatio, "
                "sh: document.documentElement.scrollHeight, url: location.href, title: document.title})")

# Keys by name: (key, code, windowsVirtualKeyCode, text).
_KEYS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"), "tab": ("Tab", "Tab", 9, ""), "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""), "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "), "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""), "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""), "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""), "pagedown": ("PageDown", "PageDown", 34, ""),
    "insert": ("Insert", "Insert", 45, ""),
    **{f"f{i}": (f"F{i}", f"F{i}", 111 + i, "") for i in range(1, 13)},
    **{c: (c, f"Key{c.upper()}", ord(c.upper()), c) for c in "abcdefghijklmnopqrstuvwxyz"},
    **{d: (d, f"Digit{d}", ord(d), d) for d in "0123456789"},
}
_KEY_ALIASES = {"esc": "escape", "return": "enter", "del": "delete", "up": "arrowup", "down": "arrowdown",
                "left": "arrowleft", "right": "arrowright", "pgup": "pageup", "pgdn": "pagedown", "spacebar": "space"}
# Modifiers: (bit, key, code, windowsVirtualKeyCode); bits as CDP counts them.
_MODIFIERS = {"alt": (1, "Alt", "AltLeft", 18), "option": (1, "Alt", "AltLeft", 18), "ctrl": (2, "Control", "ControlLeft", 17),
              "control": (2, "Control", "ControlLeft", 17), "meta": (4, "Meta", "MetaLeft", 91),
              "cmd": (4, "Meta", "MetaLeft", 91), "command": (4, "Meta", "MetaLeft", 91),
              "shift": (8, "Shift", "ShiftLeft", 16)}
# Chrome on macOS doesn't run editing shortcuts from synthetic cmd+key events; it takes them as commands.
_MAC_COMMANDS = {("a", False): "selectAll", ("c", False): "copy", ("v", False): "paste", ("x", False): "cut",
                 ("z", False): "undo", ("z", True): "redo"}
_BUTTONS = {"left": 1, "right": 2, "middle": 4}
MAX_DOWNLOAD = 200 * 1024 * 1024  # bytes; larger downloads are cancelled
# Commands a JavaScript dialog doesn't hold up (everything else waits on the page).
_DIALOG_SAFE = frozenset({"Page.handleJavaScriptDialog", "Page.screencastFrameAck", "Page.startScreencast",
                          "Page.stopScreencast", "Target.getTargets", "Target.getTargetInfo", "Target.activateTarget"})


def _modifier_bits(spec: str | None) -> int:
    """"cmd+shift" -> CDP's modifier bits (Alt 1, Ctrl 2, Meta 4, Shift 8)."""
    bits = 0
    for part in filter(None, re.split(r"[+\s,]+", (spec or "").lower())):
        if part not in _MODIFIERS:
            raise ValueError(f"unknown modifier {part!r} (use cmd, ctrl, alt or option, shift)")
        bits |= _MODIFIERS[part][0]
    return bits


def _chord(chord: str) -> tuple[list[tuple[int, str, str, int]], tuple[str, str, int, str]]:
    """"cmd+a" -> (its modifiers, its key)."""
    *mods, name = [chord] if chord == "+" else chord.split("+")
    entries: dict[int, tuple[int, str, str, int]] = {}
    for m in mods:
        if m.lower() not in _MODIFIERS:
            raise ValueError(f"unknown modifier {m!r} in {chord!r} (use cmd, ctrl, alt or option, shift)")
        entries[_MODIFIERS[m.lower()][0]] = _MODIFIERS[m.lower()]
    low = _KEY_ALIASES.get(name.lower(), name.lower())
    if len(name) == 1 and name.isalpha() and name.isupper():  # "A": shift+a
        entries[8] = _MODIFIERS["shift"]
        key = _KEYS[low]
    elif low in _KEYS:
        key = _KEYS[low]
    elif len(name) == 1:
        key = (name, "", 0, name)
    else:
        raise ValueError(f"unknown key {name!r} in {chord!r} (e.g. Enter, Escape, Tab, ArrowDown, PageDown, F5, a)")
    return [entries[b] for b in sorted(entries)], key


def _jpeg_size(data: bytes) -> tuple[int, int]:
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    return 0, 0


def _png_size(data: bytes) -> tuple[int, int]:
    return struct.unpack(">II", data[16:24]) if data[:8] == b"\x89PNG\r\n\x1a\n" else (0, 0)


def _curve(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    """8-15 points from (x0, y0) to (x1, y1) along a slightly bent path, as a hand moves."""
    n, bend = random.randint(8, 15), random.uniform(-0.1, 0.1)
    cx, cy = (x0 + x1) / 2 - (y1 - y0) * bend, (y0 + y1) / 2 + (x1 - x0) * bend
    return [((1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x1, (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y1)
            for t in (i / n for i in range(1, n + 1))]


def _off_view(rect: list[float], v: dict) -> bool:
    """Whether a rect in document coordinates is outside the viewport."""
    x, y, w, h = rect
    return x + w <= v["x"] or x >= v["x"] + v["w"] or y + h <= v["y"] or y >= v["y"] + v["h"]


def _frame_label(url: str) -> str:
    parts = urlsplit(url or "")
    return parts.netloc or (url or "")[:60]


def _line(e: dict) -> str:
    parts = [f"[{e['ref']}]" if e["ref"] is not None else "-", e["role"]]
    if e["name"]:
        parts.append(json.dumps(e["name"], ensure_ascii=False))
    if e.get("value"):
        parts.append("value=" + json.dumps(e["value"], ensure_ascii=False))
    if e["states"]:
        parts.append("(" + ", ".join(e["states"]) + ")")
    if e.get("holds"):
        parts.append(f"(frame {e['holds']})")
    if e["offscreen"]:
        parts.append("offscreen")
    return "  " * e["depth"] + " ".join(parts)


def _ax_text(node: dict, by_id: dict, limit: int = 150) -> str:
    """The text under an accessibility node (its StaticText descendants), up to ``limit`` chars."""
    parts, stack, size = [], [node], 0
    while stack and size < limit:
        n = stack.pop()
        if (n.get("role") or {}).get("value") == "StaticText":
            text = ((n.get("name") or {}).get("value") or "").strip()
            if text:
                parts.append(text)
                size += len(text) + 1
            continue
        stack.extend(by_id[c] for c in reversed(n.get("childIds") or []) if c in by_id)
    return " ".join(parts)


def _quiet(fut: asyncio.Future) -> None:
    if not fut.cancelled():
        fut.exception()


class _DialogOpen(Exception):
    """A JavaScript dialog blocks the page."""

    def __init__(self, dialog: dict):
        super().__init__("a JavaScript dialog is open")
        self.dialog = dialog


def _acting(fn):
    """A browser tool: notes the agent's ``why``, answers with the open JavaScript dialog instead
    of hanging on it, reports downloads, and scrubs secrets from the result."""
    @functools.wraps(fn)
    async def tool(self, *args, why: str = "", **kwargs):
        self._note_action(fn.__name__, why)
        try:
            result = await fn(self, *args, **kwargs)
        except _DialogOpen as e:
            result = {"dialog": e.dialog, "hint": "a JavaScript dialog is open and blocks the page: answer it with "
                                                  "browser_dialog(accept, text)"}
        return self._extras(result)
    return tool


def find_chrome() -> str | None:
    for path in CHROME_PATHS:
        if os.path.exists(path):
            return path
    return shutil.which("google-chrome") or shutil.which("chromium")


def totp(seed_base32: str, at: float | None = None, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 code for a base32 seed (as authenticator apps show)."""
    key = base64.b32decode(seed_base32.replace(" ", "").upper() + "=" * (-len(seed_base32.replace(" ", "")) % 8))
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _host_port(spec: str) -> tuple[str, int]:
    """A login host ``host[:port]`` (``[v6]:port`` for IPv6) as (host, port); no port means 443."""
    spec = spec.lower()
    if spec.startswith("["):
        host, _, rest = spec[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else 443
    if spec.count(":") == 1:
        host, _, port = spec.partition(":")
        return host, int(port)
    return spec, 443


def _join_host_port(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class BrowserAccessError(PermissionError):
    pass


class _Pipe:
    """CDP over --remote-debugging-pipe: JSON messages, NUL-terminated."""

    def __init__(self, write_fd: int, read_fd: int):
        self.write_fd, self.read_fd = write_fd, read_fd
        self.ids = itertools.count(1)
        self.pending: dict[int, asyncio.Future] = {}
        self.handlers: dict[str, Any] = {}
        self.reader: asyncio.Task | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._buf = b""
        self._queue: asyncio.Queue = asyncio.Queue()
        loop.add_reader(self.read_fd, self._readable)
        self.reader = asyncio.ensure_future(self._dispatch())

    def _readable(self) -> None:
        try:
            data = os.read(self.read_fd, 1 << 16)
        except OSError:
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self.read_fd)
            self._queue.put_nowait(None)
            return
        self._buf += data
        while b"\0" in self._buf:
            msg, self._buf = self._buf.split(b"\0", 1)
            self._queue.put_nowait(json.loads(msg))

    async def _dispatch(self) -> None:
        while (msg := await self._queue.get()) is not None:
            if "id" in msg:
                fut = self.pending.pop(msg["id"], None)
                if fut and not fut.done():
                    fut.set_result(msg)
            elif msg.get("method") in self.handlers:
                asyncio.ensure_future(self.handlers[msg["method"]](msg.get("params", {}), msg.get("sessionId")))
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("Chrome went away"))

    async def send(self, method: str, params: dict | None = None, session: str | None = None,
                   timeout: float = 30) -> dict:
        i = next(self.ids)
        fut = asyncio.get_running_loop().create_future()
        self.pending[i] = fut
        msg = {"id": i, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        os.write(self.write_fd, json.dumps(msg).encode() + b"\0")
        res = await asyncio.wait_for(fut, timeout)
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error'].get('message')}")
        return res.get("result", {})

    def close(self) -> None:
        try:
            asyncio.get_running_loop().remove_reader(self.read_fd)
        except Exception:
            pass
        for fd in (self.write_fd, self.read_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        if self.reader:
            self.reader.cancel()



# Which fields a login fill uses, chosen by structure like a password manager (the agent
# never points at one). Returns elements (as remote objects) and a step, or an error.
_LOGIN_FIELDS_JS = r"""
(() => {
  const vis = e => { const r = e.getBoundingClientRect(), st = getComputedStyle(e);
                     return r.width > 2 && r.height > 2 && st.visibility !== 'hidden' && st.display !== 'none' && !e.disabled && !e.readOnly; };
  const inputs = [...document.querySelectorAll('input')].filter(vis);
  const ac = e => (e.getAttribute('autocomplete') || '').toLowerCase();
  const texty = inputs.filter(e => ['', 'text', 'email', 'tel', 'number'].includes((e.getAttribute('type') || '').toLowerCase()));
  const named = e => ((e.name || '') + ' ' + (e.id || '')).toLowerCase();
  const rank = e => /username|email/.test(ac(e)) ? 0 : e.type === 'email' ? 1 : /user|email|login/.test(named(e)) ? 2 : 9;
  const pw = inputs.filter(e => e.type === 'password');
  if (pw.length > 1) return {error: 'several password boxes (a sign-up or change-password form?)'};
  if (pw.length === 1) {
    const p = pw[0];
    let scope = p.form;
    if (!scope) { scope = p.parentElement;
      for (let i = 0; scope && i < 6 && !texty.some(e => scope.contains(e)); i++) scope = scope.parentElement; }
    const users = texty.filter(e => scope && scope.contains(e) && (!p.form || e.form === p.form) && rank(e) < 9)
                       .sort((a, b) => rank(a) - rank(b));
    return {step: 'password', password: p, username: users[0] || null};
  }
  const otp = texty.filter(e => ac(e).includes('one-time-code'));
  if (otp.length === 1) return {step: 'totp', totp: otp[0]};
  const numeric = e => e.inputMode === 'numeric' || ['tel', 'number'].includes(e.type) || /code|otp|token|2fa|mfa/.test(named(e));
  if (texty.length === 1 && numeric(texty[0]) && !(texty[0].maxLength > 10)) return {step: 'totp-lone', totp: texty[0]};
  // The account name first, the password on the next page: the page's one box, when it says it
  // takes one (Amazon's is a text box named "email", autocomplete=webauthn, inputmode=email).
  if (texty.length === 1 && (rank(texty[0]) < 9 || texty[0].inputMode === 'email')) return {step: 'username', username: texty[0]};
  if (!inputs.length) return {error: 'nothing to fill on this page'};
  return {error: 'no unambiguous login fields (fill it by hand in the browser window, or navigate to the login form)'};
})()
"""

_GRANTED = ("once", "session", "always")
# What a page loaded, by CDP resource type, for the person approving.
_RESOURCE = {"Document": "a frame", "Image": "an image", "Script": "a script", "XHR": "a request", "Fetch": "a request",
             "Ping": "a tracking ping", "Stylesheet": "a stylesheet", "Font": "a font", "Media": "media"}


_SCOPE_SEEN_MAX = 2000  # distinct requests a scoped session's report keeps
# Added to a scoped session's pages and scripts (a worker's policy is its script's): fetch and
# XHR as before, no ws: or wss:. A site's own policy still applies (the stricter of the two).
_SCOPE_CSP = "connect-src http: https: data: blob:"
_SCOPE_CSP_KINDS = ("Document", "Script", "Other")


def _runs_script(headers: list[dict[str, str]]) -> bool:
    """Whether a document's response is a page (HTML, XML, SVG, or no type given: Chrome guesses)
    rather than a file it shows or saves."""
    got = {h["name"].lower(): h["value"].lower() for h in headers}
    kind = got.get("content-type", "")
    return not got.get("content-disposition", "").startswith("attachment") and (
        not kind.strip() or any(k in kind for k in ("html", "xml", "svg")))


class _ScopedApprovals:
    """A scoped session's approver: a fingerprint to unlock its login's secrets in fnox, a retry
    after sign-ins that failed, and nothing that would widen what it may do."""

    def __init__(self, approvals: Any):
        self._approvals = approvals

    @property
    def items(self) -> dict:
        return self._approvals.items

    def request(self, kind: str, session: str, details: dict[str, Any], reason: str = "", unlock: Any = None) -> Any:
        if kind not in ("unlock", "browser_login_retry"):
            raise BrowserAccessError("a scoped browser session can't ask for more than its scope allows")
        return self._approvals.request(kind, session, details, reason, unlock=unlock)

    async def wait(self, *args: Any, **kwargs: Any) -> str:
        return await self._approvals.wait(*args, **kwargs)

    def saved_logins(self) -> list[str]:
        return []

    def saved_sites(self) -> list[str]:
        return []

    def saved_site_denies(self) -> list[str]:
        return []


def _short_url(url: str) -> str:
    """Scheme, host and path: no query (long, and can carry ids), at most 120 characters."""
    u = urlsplit(url)
    shown = f"{u.scheme}://{u.netloc}{u.path}"
    return shown if len(shown) <= 120 else shown[:119] + "…"

# The box that has focus (through same-origin iframes), if it's one you type into: its input
# type ("text", "email", "password", "number", ...) and where it is (top, bottom: CSS px of the
# viewport); null when there's none (or it's in another site's frame).
_EDITING_JS = r"""
(() => {
  let d = document, e = d.activeElement, dy = 0;
  for (let i = 0; i < 8 && e && e.tagName === 'IFRAME'; i++) {
    const f = e.getBoundingClientRect();
    // Focus is in another site's iframe (a checkout's card number): where that iframe is.
    if (!e.contentDocument) return {frame: true, top: dy + f.top, bottom: dy + f.bottom};
    dy += f.top; d = e.contentDocument; e = d.activeElement;
  }
  if (!e || e.disabled || e.readOnly) return null;
  let type = 'text';
  if (e.tagName === 'INPUT') {
    const t = (e.type || 'text').toLowerCase();
    if (['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'range', 'color', 'hidden'].includes(t)) return null;
    type = ['numeric', 'decimal'].includes((e.inputMode || '').toLowerCase()) ? 'number' : t;
  } else if (!(e.isContentEditable || e.tagName === 'TEXTAREA')) return null;
  const r = e.getBoundingClientRect();
  return {type, top: dy + r.top, bottom: dy + r.bottom};
})()
"""


@dataclass
class Browser:
    workspace: str | Path | None = None
    # site -> url (a suggested start page), hosts (patterns; default: the url's site and its
    # subdomains), tier ("everyday" | "sensitive"), logout_url, username/password/totp (fnox names)
    logins: dict[str, dict[str, Any]] = field(default_factory=dict)
    allow: list[str] | None = None        # host patterns the browser may reach (None: any)
    allowed: bool = False                 # skip the lease (logins and gated sites still need their own approval)
    logins_allowed: bool | set[str] = False  # sites whose logins need no approval (host code decided)
    gated: list[str] = field(default_factory=list)  # more sites with a stored session (registrable domains)
    profile: BaseProfile | None = None    # a long-lived base profile, cloned per session (None: throwaway)
    approvals: Any = None
    chrome: str | None = None
    fnox_cwd: str | Path | None = None    # where fnox finds the login secrets
    lease_until: float = 0.0
    home: str | Path | None = None        # where login attempts and locks go without a profile (default ~/.agentd)
    scope: Scope | None = None            # a narrow session: only what it allows, nothing asked (see scoped())
    _proc: Any = field(default=None, repr=False)
    _pipe: _Pipe | None = field(default=None, repr=False)
    _session: str | None = field(default=None, repr=False)
    _profile: Path | None = field(default=None, repr=False)
    _clone: Clone | None = field(default=None, repr=False)
    _proxy: PolicyProxy | None = field(default=None, repr=False)
    _pending: str | None = field(default=None, repr=False)
    _page_target: str | None = field(default=None, repr=False)
    _pages: dict[str, str] = field(default_factory=dict, repr=False)            # tab target id -> session
    _login_pending: dict[str, str] = field(default_factory=dict, repr=False)    # site -> approval id
    _login_grants: set[str] = field(default_factory=set, repr=False)           # logins approved for this session
    _site_pending: dict[str, str] = field(default_factory=dict, repr=False)     # gated site or URL -> approval id
    _site_grants: set[str] = field(default_factory=set, repr=False)            # gated sites, URLs granted this session
    _used: set[str] = field(default_factory=set, repr=False)                   # sites this session reached
    _logged_in: set[str] = field(default_factory=set, repr=False)              # logins filled this session
    _totp_until: dict[str, float] = field(default_factory=dict, repr=False)
    _attempt: dict[str, Any] | None = field(default=None, repr=False)          # the last password fill, unjudged
    _frames: dict[str, dict] = field(default_factory=dict, repr=False)  # iframe in its own process: session -> frame, parent session, url
    _refs: dict[tuple, int] = field(default_factory=dict, repr=False)     # (session, backendNodeId) -> ref, this document
    _nodes: dict[int, tuple] = field(default_factory=dict, repr=False)    # ref -> (session, backendNodeId, frame id)
    _ref_doc: tuple | None = field(default=None, repr=False)              # (tab, loader) the refs belong to
    _dialogs: dict[str, dict] = field(default_factory=dict, repr=False)   # session -> its open JavaScript dialog
    _dialog_event: asyncio.Event | None = field(default=None, repr=False)  # set while the current tab has one
    _navigating: int = field(default=0, repr=False)                       # agentd's own navigations in flight
    _notes: list[str] = field(default_factory=list, repr=False)           # for the next tool result
    _downloads: dict[str, dict] = field(default_factory=dict, repr=False)  # guid -> name, path, state, bytes
    _chooser: tuple | None = field(default=None, repr=False)              # (session, backendNodeId) of a file chooser
    _human: str | None = field(default=None, repr=False)                  # the hand-off approval while it's pending
    _actions: deque = field(default_factory=lambda: deque(maxlen=100), repr=False)  # recent tools and their why
    _watchers: list = field(default_factory=list, repr=False)             # live() queues
    _cast: tuple | None = field(default=None, repr=False)                 # (session, settings) being screencast
    _screen: tuple | None = field(default=None, repr=False)               # (width, height, scale) of the hand-off's screen
    _fitted: dict[str, tuple] = field(default_factory=dict, repr=False)   # tab session -> the viewport it's sized to
    _blocked: list[str] = field(default_factory=list, repr=False)
    _lock: asyncio.Lock | None = field(default=None, repr=False)
    _scope_seen: dict[tuple, int] = field(default_factory=dict, repr=False)  # (allowed, method, host, path, type) -> times
    _scope_pages: int = field(default=0, repr=False)                      # pages a scoped session has opened
    _scope_until: float = field(default=0.0, repr=False)                  # when its minutes end
    _scope_broken: str = field(default="", repr=False)                    # it got around its rules: why it ended
    _scope_sockets: dict[str, str] = field(default_factory=dict, repr=False)  # WebSocket request id -> its URL
    _socket_barred: set[str] = field(default_factory=set, repr=False)  # hosts shut by _on_websocket

    def __post_init__(self) -> None:
        self.chrome = self.chrome or find_chrome()
        if not self.chrome:
            raise RuntimeError("Google Chrome (or Chromium) not found")

    @property
    def _root(self) -> Path:
        if self.profile is not None:
            return self.profile.root
        return use_home(self.home) / "browser" if self.home is not None else ROOT

    # ------------------------------------------------------------------ #
    # Scoped sessions
    # ------------------------------------------------------------------ #

    def scoped(self, scope: Scope, workspace: str | Path | None = None) -> "Browser":
        """A separate session held to ``scope`` (browser_scope): its own Chrome, on a clone of
        the same base profile, that may make only the requests the scope allows and fill only
        its login. It needs no lease and asks nobody for anything, except a fingerprint when
        its login's secrets are locked in fnox. ``workspace``: where its downloads go and its
        uploads come from (None: it has neither)."""
        if scope.login is not None and scope.login not in self.logins:
            raise LookupError(f"no login configured for {scope.login!r} (have: {sorted(self.logins)})")
        return Browser(workspace=workspace, logins={scope.login: self.logins[scope.login]} if scope.login else {},
                       allowed=True, logins_allowed={scope.login} if scope.login else False, profile=self.profile,
                       approvals=_ScopedApprovals(self.approvals) if self.approvals is not None else None,
                       chrome=self.chrome, fnox_cwd=self.fnox_cwd, home=self.home, scope=scope)

    def _scope_over(self) -> str | None:
        """Why a scoped session may do no more, if so."""
        if self.scope is None:
            return None
        if self._scope_broken:
            return self._scope_broken
        if self._scope_until and time.time() >= self._scope_until:
            return f"this session's {self.scope.minutes:g} minutes are up"
        if self.scope.pages is not None and self._scope_pages > self.scope.pages:
            return f"this session opened its {self.scope.pages} pages"
        return None

    def scope_report(self) -> dict[str, Any]:
        """What a scoped session did: the requests it made and the ones held back (method, host,
        path, kind, times; never query strings), and the pages it opened."""
        allowed, blocked = [], []
        for key, times in self._scope_seen.items():
            if key != (None,):
                ok, method, host, path, kind = key
                (allowed if ok else blocked).append({"method": method, "host": host, "path": path, "kind": kind,
                                                     "times": times})
        over = self._scope_over()
        pages = min(self._scope_pages, self.scope.pages or self._scope_pages) if self.scope is not None else 0
        return {"pages": pages, "allowed": allowed, "blocked": blocked,
                **({"more": self._scope_seen[(None,)]} if (None,) in self._scope_seen else {}),
                **({"ended": over} if over else {})}

    # ------------------------------------------------------------------ #
    # Lease
    # ------------------------------------------------------------------ #

    def _base_unlock(self) -> tuple[list[str], Any] | None:
        """(the base profile's fnox key, an unlocker) when the encrypted base is locked."""
        p = self.profile
        if p is None or not p.key or p.password is not None or p.key_held:
            return None
        cwd = Path(p.fnox_cwd or self.fnox_cwd or os.getcwd()).resolve()
        missing = fnox.uncached([p.key], cwd)
        return (missing, lambda names, pw: fnox.fill(names, pw, cwd=cwd)) if missing else None

    def request(self, minutes: int, reason: str) -> dict[str, Any]:
        if self.allowed:
            return {"status": "allowed"}
        if self.approvals is None:
            raise BrowserAccessError("browser access needs an approver (none is configured)")
        approval = self.approvals.request("browser", "", {"minutes": int(minutes)}, reason,
                                          unlock=self._base_unlock())
        self._pending = approval.id
        return {"id": approval.id, "status": approval.status}

    async def _check(self) -> None:
        over = self._scope_over()
        if over is not None:
            await self.close()
            raise BrowserAccessError(f"{over}: it can't do more")
        if self.allowed:
            return
        if self._pending and self.approvals is not None:
            a = self.approvals.items.get(self._pending)
            if a is not None and a.status in _GRANTED:
                self.lease_until = (a.decided or time.time()) + 60 * int(a.details.get("minutes", 15))
                self._pending = None
        if time.time() < self.lease_until:
            return
        await self.close()  # an ended lease ends the session
        raise BrowserAccessError("no access to the browser right now: call request_browser(minutes, reason) "
                                 "and wait for a human to approve it")

    async def _unlock_base(self) -> None:
        """The encrypted base profile is locked in fnox: ask for an unlock and wait for it."""
        unlock = await asyncio.to_thread(self._base_unlock)
        if unlock is None:
            return
        if self.approvals is None:
            raise BrowserAccessError("the browser profile is locked in fnox, and no approver is configured to "
                                     "unlock it")
        approval = self.approvals.request("unlock", "", {"secrets": unlock[0], "what": "browser profile"},
                                          "open the browser profile", unlock=unlock)
        status = await self.approvals.wait(approval.id)
        if status not in _GRANTED:
            raise BrowserAccessError(f"the browser profile is locked in fnox: unlock approval {approval.id} is "
                                     f"{status}")

    async def unlock_profile(self) -> None:
        """Read the encrypted base profile's key now, asking for an unlock if fnox has it locked,
        rather than when the browser is next opened (with ``profile.hold_key`` it's kept)."""
        if self.profile is None or not self.profile.key or self.profile.key_held:
            return
        await self._unlock_base()
        await asyncio.to_thread(self.profile._password)

    # ------------------------------------------------------------------ #
    # Logins and their approvals
    # ------------------------------------------------------------------ #

    def _login_hosts(self, site: str) -> list[str]:
        """Where ``site``'s credentials may be typed, as ``host:port`` patterns."""
        conf = self.logins.get(site)
        if conf is None:
            raise LookupError(f"no login configured for {site!r} (have: {sorted(self.logins)})")
        if conf.get("hosts"):
            return [_join_host_port(*_host_port(h)) for h in conf["hosts"]]
        url = urlsplit(conf["url"]) if conf.get("url") else None
        host = (url.hostname or "").lower() if url else ""
        if not host:
            raise ValueError(f"login {site!r} needs a url or hosts (where its credentials may be typed)")
        port = url.port or _DEFAULT_PORTS.get(url.scheme, 443)
        if ":" in host:  # an IPv6 address
            return [_join_host_port(host, port)]
        # The url's site and its subdomains, so a saved example.com/login that redirects to
        # www.example.com/signin still counts; on the url's port only.
        base = host[4:] if host.startswith("www.") else host
        return [f"{base}:{port}", f"*.{base}:{port}"]

    def _login_sites(self, site: str) -> set[str]:
        """The registrable domains a login's session lives on (its hosts, identity providers included)."""
        return {site_of(_host_port(h)[0].lstrip("*.")) for h in self._login_hosts(site)}

    def _login_granted(self, site: str) -> bool:
        """Allowed by host code, for this session, or "always"."""
        hosts = self._login_hosts(site)
        if self.logins_allowed is True or site in (self.logins_allowed or ()) or site in self._login_grants:
            return True
        return self.approvals is not None and f"{site}@{hosts[0]}" in self.approvals.saved_logins()

    def request_login(self, site: str, reason: str) -> dict[str, Any]:
        hosts = self._login_hosts(site)
        if self._login_granted(site):
            return {"status": "allowed"}
        if self.approvals is None:
            raise BrowserAccessError("logins need an approver (none is configured)")
        names = self._login_secrets(site)
        missing = self._uncached(names)  # locked in fnox: approving will need the master password
        approval = self.approvals.request("browser_login", "", {
            "site": site, "host": hosts[0], "hosts": hosts, "secrets": names}, reason,
            unlock=(missing, self._fill) if missing else None)
        self._login_pending[site] = approval.id
        return {"id": approval.id, "status": approval.status}

    def _login_secrets(self, site: str) -> list[str]:
        conf = self.logins[site]
        return [conf[k] for k in ("username", "password", "totp") if conf.get(k)]

    def _fnox_dir(self) -> Path:
        return Path(self.fnox_cwd or os.getcwd()).resolve()

    def _uncached(self, names: list[str]) -> list[str]:
        return fnox.uncached(names, self._fnox_dir())

    def _fill(self, names: list[str], password: bytearray) -> dict[str, str]:
        return fnox.fill(names, password, cwd=self._fnox_dir())

    async def _ensure_unlocked(self, site: str) -> None:
        """A login approved earlier (always, session, by host code) whose secrets are locked in
        fnox asks for an unlock (the human's master password) and waits for it."""
        missing = await asyncio.to_thread(self._uncached, self._login_secrets(site))
        if not missing:
            return
        if self.approvals is None:
            raise BrowserAccessError(f"{site}'s credentials ({', '.join(missing)}) are locked in fnox, "
                                     "and no approver is configured to unlock them")
        approval = self.approvals.request("unlock", "", {"site": site, "host": self._login_hosts(site)[0],
                                                         "secrets": missing}, f"log in to {site}",
                                          unlock=(missing, self._fill))
        status = await self.approvals.wait(approval.id)
        if status not in _GRANTED:
            raise BrowserAccessError(f"{site}'s credentials are locked in fnox: unlock approval {approval.id} is "
                                     f"{status}" + ("" if status == "deny" else "; call browser_fill_login again "
                                                    "once it's approved"))
        if await asyncio.to_thread(self._uncached, missing):
            raise BrowserAccessError(f"{site}'s credentials are still locked in fnox")

    def _use_login(self, site: str, spend: bool = True) -> None:
        """Raise unless ``site``'s login is approved; a 'once' approval is spent here (with ``spend``)."""
        if self._login_granted(site):
            return
        if self.approvals is not None:
            a = self.approvals.items.get(self._login_pending.get(site, ""))
            if a is not None and a.status in _GRANTED:
                self._site_grants |= self._login_sites(site)  # the approval opens its sites for the session
                if a.status != "once":
                    self._login_grants.add(site)
                    del self._login_pending[site]
                elif spend:
                    del self._login_pending[site]
                return
            if a is not None and a.status == "deny":
                del self._login_pending[site]
                raise BrowserAccessError(f"the human denied logging in to {site}")
        raise BrowserAccessError(f"logging in to {site} needs approval: call request_login({site!r}, reason) "
                                 "and wait for a human to approve it")

    def _login_approved(self, site: str) -> bool:
        """Granted, or approved and not used yet (a login approval implies its sites' grant)."""
        if self._login_granted(site):
            return True
        a = self.approvals.items.get(self._login_pending.get(site, "")) if self.approvals is not None else None
        if a is not None and a.status in _GRANTED:
            self._site_grants |= self._login_sites(site)  # for the session, even once a 'once' is spent
            return True
        return False

    async def _login_host_ok(self, site: str) -> tuple[bool, str]:
        """Whether the page is on one of the login's hosts, address and port both."""
        url = (await self._send("Page.getFrameTree"))["frameTree"]["frame"].get("url", "")  # Chrome's, not the page's
        return self._url_on_login_host(site, url)

    def _url_on_login_host(self, site: str, url: str) -> tuple[bool, str]:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        try:
            port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
        except ValueError:
            port = None
        if not host or port is None:
            return False, url
        ok = any(fnmatch.fnmatchcase(host, h) and port == p for h, p in map(_host_port, self._login_hosts(site)))
        return ok, _join_host_port(host, port)

    async def _on_login_host(self, site: str, plan: dict | None = None) -> None:
        """The page, and the frame a fill plan's fields are in (and every frame between them),
        are on the login's hosts."""
        ok, host = await self._login_host_ok(site)
        if ok and plan and plan.get("frame"):
            ok, host = await self._frame_on_login_host(site, plan["frame"])
        if not ok:
            raise BrowserAccessError(f"the page is on {host!r}, not {site}'s login hosts "
                                     f"{self._login_hosts(site)}: its credentials are only typed there")

    async def _tab_frames(self) -> dict[str, dict]:
        """The current tab's frames, in document order: frame id -> session, url, parent frame id
        (Chrome's view, not the pages'). Iframes in their own process are listed under their own session."""
        frames: dict[str, dict] = {}

        def walk(tree: dict, session: str, parent: str | None) -> None:
            f = tree["frame"]
            # An iframe in its own process is its session's root: its parent is in another
            # session's tree (unknown: "?", so a check above it fails rather than stops there).
            parent = parent or f.get("parentId") or (frames.get(f["id"]) or {}).get("parent") or "?"
            frames[f["id"]] = {"session": session, "url": f.get("url", ""), "parent": parent}
            for child in tree.get("childFrames") or []:
                walk(child, session, f["id"])

        top = (await self._send("Page.getFrameTree"))["frameTree"]
        walk(top, self._session, None)
        frames[top["frame"]["id"]]["parent"] = None
        for session in [s for s in self._frames if self._tab_of(s) == self._session]:
            with contextlib.suppress(RuntimeError, asyncio.TimeoutError):
                walk((await self._send("Page.getFrameTree", session=session))["frameTree"], session, None)
        return frames

    async def _frame_on_login_host(self, site: str, frame: str, frames: dict | None = None) -> tuple[bool, str]:
        """Whether a frame and each frame above it are on the login's hosts (an iframe of the
        login's site inside another site doesn't count)."""
        frames = frames if frames is not None else await self._tab_frames()
        for _ in range(32):
            f = frames.get(frame)
            if f is None:
                return False, "a frame that's gone"
            ok, host = self._url_on_login_host(site, f["url"])
            if not ok:
                return False, host
            if f["parent"] is None:
                return True, host
            frame = f["parent"]
        return False, "frames nested too deep"

    # ------------------------------------------------------------------ #
    # The per-site gate
    # ------------------------------------------------------------------ #

    def _gated_sites(self) -> set[str]:
        sites = {site_of(g) for g in self.gated}
        for name in self.logins:
            with contextlib.suppress(LookupError, ValueError):
                sites |= self._login_sites(name)
        return sites

    def _site_granted(self, site: str, url: str = "") -> bool:
        """``url``: something a page loaded on its own (see _loaded_on_its_own), granted by
        itself, or by its site's grant."""
        entries = [site, url] if url else [site]
        if any(e in self._site_grants for e in entries):
            return True
        if self.approvals is not None:
            if any(e in self.approvals.saved_sites() for e in entries):
                return True
            for e in entries:
                a = self.approvals.items.get(self._site_pending.get(e, ""))
                if a is not None and a.status in _GRANTED:
                    self._site_grants.add(e)  # once and session both last this browser session
                    del self._site_pending[e]
                    return True
        for name in self.logins:
            with contextlib.suppress(LookupError, ValueError):
                if site in self._login_sites(name) and self._login_approved(name):
                    return True
        return False

    def _gate_closed(self, host: str, url: str = "") -> str | None:
        """The gated site ``host`` belongs to, if this session has no grant for it (or ``url``)."""
        site = site_of(host)
        return site if site in self._gated_sites() and not self._site_granted(site, url) else None

    def _site_never(self, site: str, url: str = "") -> bool:
        """The human said never: to the site, or to this URL a page loads on its own."""
        never = self.approvals.saved_site_denies() if self.approvals is not None else []
        return site in never or bool(url) and url in never

    def _allowlisted(self, host: str) -> bool:
        return self.allow is None or any(fnmatch.fnmatchcase(host, p) for p in self.allow)

    def _proxy_allows(self, host: str) -> bool:
        host = host.lower()
        if self.scope is not None:  # hosts only here; _on_scoped_request holds the rest back
            return self.scope.reaches(host) and self._scope_over() is None
        if not self._allowlisted(host):
            return False
        # The proxy sees hosts, not paths: a URL granted on its own opens its exact host here,
        # and _on_request holds the rest of that host's paths back.
        if self._gate_closed(host) is None:
            return True
        if host in self._socket_barred:  # a page opened a WebSocket there (_on_websocket)
            return False
        urls = [*self._site_grants, *(self.approvals.saved_sites() if self.approvals is not None else [])]
        return any("://" in u and (urlsplit(u).hostname or "") == host for u in urls)

    def request_site(self, site: str, reason: str) -> dict[str, Any]:
        site = site_of(site)
        if site not in self._gated_sites() or self._site_granted(site):
            return {"status": "allowed"}
        if self._site_never(site):
            return {"status": "never", "message": f"the human said never to using your account on {site}"}
        if self.approvals is None:
            raise BrowserAccessError(f"using your account on {site} needs an approver (none is configured)")
        approval = self.approvals.request("browser_site", "", {"site": site}, reason)
        self._site_pending[site] = approval.id
        return {"id": approval.id, "status": approval.status}

    def _blocked_urls(self) -> list[str]:
        """WebSockets to gated sites without a grant (request interception doesn't see them).
        Chrome 157 opens them all the same: the proxy refuses the site's hosts, and
        _on_websocket shuts the one a granted URL had opened there."""
        return [f"{scheme}://{h}/*" for site in sorted(self._gated_sites()) if not self._site_granted(site)
                for scheme in ("ws", "wss") for h in (site, f"*.{site}")]

    def _setup_page(self, session: str) -> list[asyncio.Future]:
        """Service workers bypassed, WebSockets to closed sites blocked. Sent at once, in order:
        a target held at start answers only once released, but applies them before it runs."""
        self._blocked = self._blocked_urls()
        return [asyncio.ensure_future(self._pipe.send(method, params, session)) for method, params in (
            ("Network.enable", {}), ("Network.setBypassServiceWorker", {"bypass": True}),
            ("Network.setBlockedURLs", {"urls": self._blocked}),
            # Dialogs and file choosers as events (no native window waits on anyone).
            ("Page.enable", {}), ("Page.setInterceptFileChooserDialog", {"enabled": True}))]

    async def _refresh_blocks(self) -> None:
        """Grants change WebSocket blocking (checked before each action)."""
        urls = self._blocked_urls()
        if self._pipe is None or urls == self._blocked:
            return
        self._blocked = urls
        for session in list(self._pages.values()):
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                await self._pipe.send("Network.setBlockedURLs", {"urls": self._blocked_urls()}, session)

    def _note_site(self, site: str) -> None:
        if site in self._used:
            return
        self._used.add(site)
        if self._clone is not None:
            sensitive = {s for name in self.logins if self.logins[name].get("tier") == "sensitive"
                         for s in self._login_sites(name)}
            self.profile.note(self._clone, used=[site], clear=[site] if site in sensitive else [])

    # ------------------------------------------------------------------ #
    # Chrome
    # ------------------------------------------------------------------ #

    async def _ensure(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._pipe is not None and self._proc is not None and self._proc.poll() is None:
                return
            await self._launch()

    async def _launch(self) -> None:
        if self.profile is not None:
            await self._unlock_base()
            self._clone = await asyncio.to_thread(self.profile.clone)
            self._profile = self._clone.dir
        else:
            self._profile = Path(tempfile.mkdtemp(prefix="agentd-browser-"))
        self._proxy = PolicyProxy(self._proxy_allows)
        port = await self._proxy.start()
        to_chrome_r, to_chrome_w = os.pipe()
        from_chrome_r, from_chrome_w = os.pipe()

        # Chrome reads commands on fd 3 and writes on fd 4: sh puts the pipes
        # there (Python closes unlisted fds after any pre-exec hook). cwd: the
        # profile, never the caller's directory (on macOS, file access by our
        # child is attributed to us). Every connection goes through the policy
        # proxy, loopback included.
        self._proc = subprocess.Popen(
            ["/bin/sh", "-c", f'exec "$0" "$@" 3<&{to_chrome_r} 4>&{from_chrome_w}', self.chrome,
             f"--user-data-dir={self._profile}", "--remote-debugging-pipe", *STEALTH_FLAGS, *KEYCHAIN_FLAGS,
             # A clone keeps session cookies (sites that sign you in without an expiry) like a
             # restored browser; it never has saved tabs to reopen.
             *(("--restore-last-session",) if self._clone is not None else ()),
             f"--proxy-server=http://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>", "about:blank"],
            cwd=self._profile, pass_fds=(to_chrome_r, from_chrome_w),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._pipe = _Pipe(to_chrome_w, from_chrome_r)
        await self._pipe.start()
        targets = (await self._pipe.send("Target.getTargets"))["targetInfos"]
        page = next((t for t in targets if t["type"] == "page"), None)
        if page is None:
            page = {"targetId": (await self._pipe.send("Target.createTarget", {"url": "about:blank"}))["targetId"]}
        self._page_target = page["targetId"]
        self._session = (await self._pipe.send("Target.attachToTarget",
                                               {"targetId": page["targetId"], "flatten": True}))["sessionId"]
        self._pages = {self._page_target: self._session}
        await self._send("Page.enable")  # lifecycle only; never Runtime.enable
        self._pipe.handlers.update({
            "Fetch.requestPaused": self._on_request, "Target.attachedToTarget": self._on_attached,
            "Target.detachedFromTarget": self._on_detached, "Page.javascriptDialogOpening": self._on_dialog,
            "Page.javascriptDialogClosed": self._on_dialog_closed, "Page.fileChooserOpened": self._on_file_chooser,
            "Page.screencastFrame": self._on_screencast_frame, "Browser.downloadWillBegin": self._on_download_begin,
            "Browser.downloadProgress": self._on_download_progress,
            "Network.webSocketCreated": self._on_websocket,
            "Network.webSocketWillSendHandshakeRequest": self._on_websocket})
        if self.scope is not None and self.scope.minutes and not self._scope_until:
            self._scope_until = time.time() + 60 * self.scope.minutes
        if self.scope is not None and self.workspace is None:
            await self._pipe.send("Browser.setDownloadBehavior", {"behavior": "deny"})  # nowhere to put them
        else:
            self._download_dir.mkdir(parents=True, exist_ok=True)
            await self._pipe.send("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "downloadPath": str(self._download_dir.resolve()), "eventsEnabled": True})
        await self._send("Fetch.enable", {"patterns": self._fetch_patterns()})
        await asyncio.gather(*self._setup_page(self._session), return_exceptions=True)
        # Every other target (new tabs and popups, iframes in their own process, workers) is held
        # at start until its requests are intercepted too.
        await self._pipe.send("Target.setAutoAttach", _AUTO_ATTACH)
        await self._send("Target.setAutoAttach", _AUTO_ATTACH)

    async def _on_attached(self, params: dict, session: str | None) -> None:
        info, child = params.get("targetInfo", {}), params.get("sessionId")
        queued: list[asyncio.Future] = []
        try:
            if info.get("targetId") != self._page_target and info.get("type") in _POLICED_TARGETS:
                await self._pipe.send("Fetch.enable", {"patterns": self._fetch_patterns()}, child)
                if info.get("type") in ("page", "iframe"):
                    await self._pipe.send("Target.setAutoAttach", _AUTO_ATTACH, child)
                    queued = self._setup_page(child)
                else:  # a worker's WebSockets are noticed too (_on_websocket)
                    queued = [asyncio.ensure_future(self._pipe.send("Network.enable", {}, child))]
                if info.get("type") == "page":
                    self._pages[info["targetId"]] = child
                elif info.get("type") == "iframe" and session:  # its frame id is its target id
                    self._frames[child] = {"frame": info["targetId"], "parent": session, "url": info.get("url", "")}
        except (RuntimeError, ConnectionError, asyncio.TimeoutError, AttributeError):
            pass
        finally:
            if params.get("waitingForDebugger") and self._pipe is not None:
                with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                    await self._pipe.send("Runtime.runIfWaitingForDebugger", {}, child)
            await asyncio.gather(*queued, return_exceptions=True)

    async def _on_detached(self, params: dict, session: str | None) -> None:
        tid = params.get("targetId")
        if tid in self._pages and tid != self._page_target:
            del self._pages[tid]
        self._frames.pop(params.get("sessionId"), None)
        if self._dialogs.pop(params.get("sessionId"), None) is not None:
            self._sync_dialog()

    async def _send(self, method: str, params: dict | None = None, timeout: float = 30,
                    session: str | None = None) -> dict:
        """A command to the current tab (or ``session``). A JavaScript dialog blocks the page: a
        command it would hold up raises _DialogOpen instead of waiting."""
        assert self._pipe is not None
        session = session or self._session
        if method in _DIALOG_SAFE:
            return await self._pipe.send(method, params, session, timeout)
        dialog = self._open_dialog()
        if dialog is not None:
            raise _DialogOpen(dialog)
        self._sync_dialog()  # none is open: a flag left set (its tab or frame went) would refuse everything
        sent = asyncio.ensure_future(self._pipe.send(method, params, session, timeout))
        while True:
            opened = asyncio.ensure_future(self._dialog_opened().wait())
            try:
                await asyncio.wait({sent, opened}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                opened.cancel()
            if sent.done():
                return sent.result()
            dialog = self._open_dialog()
            if dialog is not None:
                break
            self._sync_dialog()  # set, but for no dialog of this tab: keep waiting for the answer
        sent.add_done_callback(_quiet)
        raise _DialogOpen(dialog)

    # ------------------------------------------------------------------ #
    # Dialogs, file choosers, downloads
    # ------------------------------------------------------------------ #

    def _tab_of(self, session: str | None) -> str | None:
        """The tab (page session) a frame's session belongs to."""
        for _ in range(32):
            if session not in self._frames:
                break
            session = self._frames[session]["parent"]
        return session

    def _dialog_session(self) -> str | None:
        return next((s for s in self._dialogs if self._tab_of(s) == self._session), None)

    def _open_dialog(self) -> dict | None:
        """The current tab's open JavaScript dialog: type, message, default."""
        session = self._dialog_session()
        return dict(self._dialogs[session]) if session is not None else None

    def _dialog_opened(self) -> asyncio.Event:
        if self._dialog_event is None:
            self._dialog_event = asyncio.Event()
        return self._dialog_event

    def _sync_dialog(self) -> None:
        event = self._dialog_opened()
        event.set() if self._dialog_session() is not None else event.clear()

    async def _on_dialog(self, params: dict, session: str | None) -> None:
        if params.get("type") == "beforeunload" and self._navigating:  # leaving a page agentd navigates away from
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                await self._pipe.send("Page.handleJavaScriptDialog", {"accept": True}, session)
            self._notes.append("the page asked to confirm leaving it; agentd confirmed")
            return
        self._dialogs[session] = {"type": params.get("type"), "message": (params.get("message") or "")[:2000],
                                  "default": params.get("defaultPrompt") or ""}
        self._sync_dialog()

    async def _on_dialog_closed(self, params: dict, session: str | None) -> None:
        if self._dialogs.pop(session, None) is not None:
            self._sync_dialog()

    async def _on_file_chooser(self, params: dict, session: str | None) -> None:
        self._chooser = (session, params.get("backendNodeId"))

    @property
    def _download_dir(self) -> Path:
        return Path(self.workspace or ".") / ".agentd" / "downloads"

    async def _on_download_begin(self, params: dict, session: str | None) -> None:
        name = Path(str(params.get("suggestedFilename") or "")).name.strip(". ") or "download"
        self._downloads[params["guid"]] = {"name": name, "path": None, "state": "in_progress", "bytes": 0,
                                           "reported": None}

    async def _on_download_progress(self, params: dict, session: str | None) -> None:
        guid = params.get("guid")
        d = self._downloads.get(guid)
        if d is None or d["state"] != "in_progress":
            return
        d["bytes"] = int(params.get("receivedBytes") or 0)
        if max(d["bytes"], int(params.get("totalBytes") or 0)) > MAX_DOWNLOAD:
            d.update(state="canceled", error=f"larger than {MAX_DOWNLOAD // 2**20} MB")
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                await self._pipe.send("Browser.cancelDownload", {"guid": guid})
            (self._download_dir / guid).unlink(missing_ok=True)
        elif params.get("state") == "completed":
            stem, suffix = Path(d["name"]).stem, Path(d["name"]).suffix
            target, n = self._download_dir / d["name"], 1
            while target.exists():
                target, n = self._download_dir / f"{stem} ({n}){suffix}", n + 1
            with contextlib.suppress(OSError):
                (self._download_dir / guid).rename(target)
            d.update(state="completed", path=str(target))
        elif params.get("state") == "canceled":
            d["state"] = "canceled"

    def _download_news(self) -> list[dict]:
        """Downloads that started or ended since the last tool result."""
        news = []
        for d in self._downloads.values():
            if d["reported"] != d["state"]:
                d["reported"] = d["state"]
                news.append({k: d[k] for k in ("name", "path", "state", "bytes", "error") if d.get(k) is not None})
        return news

    def _note_action(self, tool: str, why: str = "") -> None:
        self._actions.append({"at": time.time(), "tool": tool, "why": (why or "")[:300]})
        logger.info("browser %s%s", tool, f": {why}" if why else "")

    def _extras(self, result: Any) -> Any:
        if isinstance(result, dict):
            news = self._download_news()
            if news:
                result["downloads"] = news
            if self._notes:
                result["notes"], self._notes = self._notes, []
        return host_secrets.scrub(result)

    def _fetch_patterns(self) -> list[dict[str, str]]:
        """Every request, before it's sent; in a scoped session its response too (_on_scoped_response)."""
        return [{"urlPattern": "*", "requestStage": stage}
                for stage in ("Request", *(("Response",) if self.scope is not None else ()))]

    def _scope_saw(self, allowed: bool, method: str, parts: Any, kind: str) -> None:
        key = (allowed, method, (parts.hostname or "").lower() + (f":{parts.port}" if parts.port else ""),
               parts.path or "/", kind)
        if key in self._scope_seen or len(self._scope_seen) < _SCOPE_SEEN_MAX:
            self._scope_seen[key] = self._scope_seen.get(key, 0) + 1
        else:
            self._scope_seen[(None,)] = self._scope_seen.get((None,), 0) + 1  # more than the report keeps

    async def _on_scoped_response(self, params: dict, session: str | None) -> None:
        """No WebSockets in a scoped session (the gate never sees what they carry): every page
        and worker script arrives with a policy that has Chrome refuse to open one."""
        rid = {"requestId": params["requestId"]}
        status, kind = params.get("responseStatusCode"), params.get("resourceType")
        headers = params.get("responseHeaders") or []
        policy = {"name": "Content-Security-Policy", "value": _SCOPE_CSP}
        try:
            if not status or status in (204, 205) or 300 <= status < 400 or kind not in _SCOPE_CSP_KINDS \
                    or (kind == "Document" and not _runs_script(headers)):
                await self._pipe.send("Fetch.continueRequest", rid, session)
            elif kind != "Document":  # a worker's policy is its script's
                await self._pipe.send("Fetch.continueResponse", {**rid, "responseCode": status,
                                                                 "responseHeaders": [*headers, policy]}, session)
            else:
                # Chrome reads a page's policy from the response as it came, whatever headers are
                # added to it here: so the page is handed over anew, whole (decoded: no encoding).
                body = await self._pipe.send("Fetch.getResponseBody", rid, session)
                data = body["body"] if body.get("base64Encoded") else base64.b64encode(body["body"].encode()).decode()
                kept = [h for h in headers if h["name"].lower() not in ("content-encoding", "content-length")]
                await self._pipe.send("Fetch.fulfillRequest", {**rid, "responseCode": status, "body": data,
                                                               "responseHeaders": [*kept, policy]}, session)
        except (RuntimeError, ConnectionError, asyncio.TimeoutError, KeyError):
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):  # not without its policy
                await self._pipe.send("Fetch.failRequest", {**rid, "errorReason": "BlockedByClient"}, session)

    async def _on_websocket(self, params: dict, session: str | None) -> None:
        """A scoped session opened a WebSocket all the same: it ends, there and then. Any
        other: one to a gated site without a grant gets nowhere (a URL granted on its own had
        opened its host at the proxy, which can't tell a socket from that URL): its host is
        shut for the rest of the browser session, the granted URL with it, or until the site
        itself is granted."""
        if "url" in params:  # webSocketCreated: where to; the handshake's event, next, doesn't say
            self._scope_sockets[params.get("requestId", "")] = params["url"]
            host = (urlsplit(params["url"]).hostname or "").lower()
            if self.scope is None and host and host not in self._socket_barred and self._gate_closed(host):
                self._socket_barred.add(host)
                cut = self._proxy.cut(host) if self._proxy is not None else 0
                logger.warning("browser: a page opened a WebSocket to %s without a grant for its site; "
                               "the host is shut for this session (%d connection(s) cut)", host, cut)
                self._notes.append(f"a page tried a WebSocket to {host}, a site you have no grant for; agentd "
                                   f"cut it and shut {host} for the rest of this browser session")
            return
        if self.scope is None or self._scope_broken:
            return
        parts = urlsplit(self._scope_sockets.get(params.get("requestId", ""), ""))
        self._scope_saw(False, "GET", parts, "WebSocket")
        self._scope_broken = f"a page opened a WebSocket to {parts.hostname}, which a scoped session may not"
        await self.close()

    async def _on_scoped_request(self, params: dict, session: str | None) -> None:
        """A scoped session's gate: its rules decide, alone (nobody is asked), until its pages
        or minutes run out."""
        if "responseStatusCode" in params or "responseErrorReason" in params:
            return await self._on_scoped_response(params, session)
        request = params.get("request", {})
        url, method = request.get("url", ""), str(request.get("method") or "GET").upper()
        parts = urlsplit(url)
        local = url.startswith(("data:", "blob:", "about:", "chrome:"))
        allowed = local or (self.scope.allows(method, url) and self._scope_over() is None)
        if (allowed and not local and params.get("resourceType") == "Document" and not params.get("redirectedRequestId")
                and params.get("frameId") in {self._page_target, *self._pages}):
            self._scope_pages += 1  # a page the session opened (not a redirect's next hop, not a frame)
            allowed = self._scope_over() is None
        if not local:
            self._scope_saw(allowed, method, parts, params.get("resourceType") or "")
            if allowed and parts.hostname:
                self._note_site(site_of(parts.hostname.lower()))
        try:
            if allowed:
                await self._pipe.send("Fetch.continueRequest", {"requestId": params["requestId"]}, session)
            else:
                await self._pipe.send("Fetch.failRequest", {"requestId": params["requestId"],
                                                            "errorReason": "BlockedByClient"}, session)
        except (RuntimeError, ConnectionError, asyncio.TimeoutError):
            pass

    async def _on_request(self, params: dict, session: str | None) -> None:
        if self.scope is not None:
            return await self._on_scoped_request(params, session)
        url = params.get("request", {}).get("url", "")
        host = (urlsplit(url).hostname or "").lower()
        local = url.startswith(("data:", "blob:", "about:", "chrome:"))
        allowed = local or self._allowlisted(host)
        if not allowed and self.approvals is not None:
            approval = self.approvals.request("browser_host", "", {"host": host}, "")
            allowed = approval.status in _GRANTED
            if allowed and approval.status in ("session", "always"):
                self.allow = (self.allow or []) + [host]
        if allowed and not local:
            gated = self._gate_closed(host)
            if gated is not None:
                page = await self._loaded_on_its_own(params, session)
                where = _short_url(url) if page is not None else ""
                if where and self._site_granted(gated, where):
                    gated = None
            if gated is not None:
                allowed = False
                entry = where or gated  # what Always and Never would cover (approvals.site_entry)
                # One question at a time about what pages load from a site on their own.
                asking = bool(where) and any(
                    "://" in e and site_of(urlsplit(e).hostname or "") == gated and self.approvals is not None
                    and getattr(self.approvals.items.get(i), "status", "") == "pending"
                    for e, i in self._site_pending.items())
                if (self.approvals is not None and entry not in self._site_pending and not asking
                        and not self._site_never(gated, where)):
                    approval = self.approvals.request(
                        "browser_site", "", {"site": gated, **({"url": where} if where else {})},
                        f"the agent opened {_short_url(url)}" if page is None else
                        f"{page or 'a page'} loaded {_RESOURCE.get(params.get('resourceType'), 'a request')} "
                        f"from {where} on its own (not something the agent opened)")
                    self._site_pending[entry] = approval.id
        if allowed and not local and host:
            self._note_site(site_of(host))
        try:
            if allowed:
                await self._pipe.send("Fetch.continueRequest", {"requestId": params["requestId"]}, session)
            else:
                await self._pipe.send("Fetch.failRequest", {"requestId": params["requestId"],
                                                            "errorReason": "BlockedByClient"}, session)
        except (RuntimeError, ConnectionError, asyncio.TimeoutError):
            pass

    async def _loaded_on_its_own(self, params: dict, session: str | None) -> str | None:
        """None if the agent opened this (a tab's own page); else the host of the page that
        loaded it ("" if that's unknown): an ad tracker on a shopping page, say."""
        if params.get("resourceType") == "Document" and params.get("frameId") in {self._page_target, *self._pages}:
            return None
        referer = next((v for k, v in params.get("request", {}).get("headers", {}).items()
                        if k.lower() == "referer"), "")
        if host := urlsplit(referer).hostname:
            return host
        tab = self._tab_of(session) or self._session
        target = next((t for t, s in self._pages.items() if s == tab), self._page_target)
        with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError, KeyError, TypeError):
            info = (await self._pipe.send("Target.getTargetInfo", {"targetId": target}))["targetInfo"]
            return urlsplit(info.get("url", "")).hostname or ""
        return ""

    async def close(self) -> dict[str, Any]:
        """Log out of sensitive sites, quit Chrome, and merge the session back into the base
        profile (or delete a throwaway one)."""
        sensitive = [name for name in self.logins if self.logins[name].get("tier") == "sensitive"
                     and self._login_sites(name) & self._used]
        if self._pipe is not None:
            for name in sensitive:  # end the session server-side too, where the site has a logout URL
                if self.logins[name].get("logout_url"):
                    with contextlib.suppress(Exception):
                        await self._send("Page.navigate", {"url": self.logins[name]["logout_url"]}, timeout=10)
                        await asyncio.sleep(2)
            with contextlib.suppress(Exception):
                await self._pipe.send("Browser.close", timeout=5)
            self._pipe.close()
            self._pipe = None
        if self._proc is not None:
            try:
                await asyncio.to_thread(self._proc.wait, 5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        if self._proxy is not None:
            await self._proxy.stop()
            self._proxy = None
        if self._clone is not None:
            clear = {s for name in sensitive for s in self._login_sites(name)}
            try:
                await asyncio.to_thread(self.profile.finish, self._clone, self._used, clear)
            except Exception as e:  # e.g. the base's key relocked: the journal finishes it next time
                logger.warning("browser: couldn't merge the session back yet (%s); it will be on the next start", e)
            self._clone = None
            self._profile = None
        elif self._profile is not None:
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None
        self._pages, self._frames, self._dialogs = {}, {}, {}
        self._fitted, self._screen = {}, None
        self._refs, self._nodes, self._ref_doc, self._chooser, self._cast = {}, {}, None, None, None
        self._login_grants.clear()  # "session" approvals end with the session
        self._site_grants.clear()
        self._socket_barred.clear()
        # A Deny lasts the session too: asked about again next time (still pending: still waited on).
        self._site_pending = {e: i for e, i in self._site_pending.items() if self.approvals is not None
                              and getattr(self.approvals.items.get(i), "status", "") == "pending"}
        self._used, self._logged_in = set(), set()
        return {"closed": True}

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #

    def _human_pending(self) -> bool:
        if self._human is None or self.approvals is None:
            return False
        a = self.approvals.items.get(self._human)
        return a is not None and a.status == "pending"

    async def _ready(self, *, dialog_ok: bool = False) -> None:
        if self._human_pending():
            raise BrowserAccessError("a person has the browser right now (browser_ask_human): wait until they "
                                     "hand it back")
        await self._check()
        await self._ensure()
        await self._refresh_blocks()
        dialog = self._open_dialog()
        if dialog is not None and not dialog_ok:
            raise _DialogOpen(dialog)

    async def _isolated(self, expression: str, by_value: bool = True, session: str | None = None,
                        frame: str | None = None) -> dict:
        """Evaluate in agentd's isolated world of a frame (default: the tab's main frame)."""
        if frame is None:
            frame = (await self._send("Page.getFrameTree", session=session))["frameTree"]["frame"]["id"]
        world = await self._send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "agentd"}, session=session)
        return await self._send("Runtime.evaluate", {"expression": expression, "contextId": world["executionContextId"],
                                                     "returnByValue": by_value, "awaitPromise": True}, session=session)

    async def _value(self, expression: str) -> Any:
        return (await self._isolated(expression)).get("result", {}).get("value")

    async def _viewport(self) -> dict:
        """Viewport size and scroll (CSS px), device pixel ratio, document height, url and title."""
        return await self._value(_VIEWPORT_JS) or {}

    @_acting
    async def open(self, url: str) -> dict[str, Any]:
        await self._ready()
        if not urlsplit(url).scheme:
            url = "https://" + url
        self._navigating += 1
        try:
            result = await self._send("Page.navigate", {"url": url})
            if result.get("errorText"):
                host = (urlsplit(url).hostname or "").lower()
                gated = self._gate_closed(host) if host else None
                error = result["errorText"]
                if self.scope is not None:
                    if self._scope_over() or not self.scope.allows("GET", url):
                        error = self._scope_over() or f"outside this session's scope: GET {_short_url(url)}"
                elif gated is not None:
                    error = (f"{gated} holds your signed-in session and this session has no grant for it: call "
                             f"request_site({gated!r}, reason)" + (" (or request_login)" if any(
                                 gated in self._login_sites(n) for n in self.logins) else ""))
                return {"url": url, "error": error}
            await self._settle()
        finally:
            self._navigating -= 1
        await self._dismiss_consent()
        await self._judge_attempt()
        return await self._snapshot()

    async def _settle(self) -> None:
        for _ in range(60):  # wait for the page to settle
            if await self._value("document.readyState") == "complete":
                break
            await asyncio.sleep(0.25)

    async def _dismiss_consent(self, rounds: int = 2) -> list[str]:
        """Click a known cookie-consent banner's accept button (real mouse events), up to ``rounds``
        times for two-step banners. Returns the selectors clicked."""
        clicked = []
        for _ in range(rounds):
            hit = await self._value(_CONSENT_JS)
            if not hit:
                break
            await self._mouse(hit["x"], hit["y"])
            clicked.append(hit["sel"])
            await asyncio.sleep(0.6)
        return clicked

    # Mouse and keys ------------------------------------------------------

    async def _mouse(self, x: float, y: float, button: str = "left", clicks: int = 1, modifiers: int = 0,
                     jitter: bool = True) -> None:
        """Move to (x, y) in CSS px of the viewport and click ``clicks`` times (real input events)."""
        if button not in _BUTTONS:
            raise ValueError("button is left, right or middle")
        if jitter:
            x, y = x + random.uniform(-2, 2), y + random.uniform(-2, 2)
        pause = (lambda: random.uniform(0.04, 0.12)) if jitter else (lambda: 0.02)
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers})
        await asyncio.sleep(random.uniform(0.05, 0.15) if jitter else 0.02)
        for count in range(1, max(1, min(int(clicks), 3)) + 1):
            for kind in ("mousePressed", "mouseReleased"):
                await self._send("Input.dispatchMouseEvent", {
                    "type": kind, "x": x, "y": y, "button": button, "clickCount": count, "modifiers": modifiers,
                    "buttons": _BUTTONS[button] if kind == "mousePressed" else 0})
                await asyncio.sleep(pause())

    async def _drag_path(self, points: list[tuple[float, float]], jitter: bool = True) -> None:
        (x, y), rest = points[0], points[1:]
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await self._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left",
                                                      "buttons": 1, "clickCount": 1})
        for x, y in rest:
            await asyncio.sleep(random.uniform(0.01, 0.02) if jitter else 0.015)
            await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "left",
                                                          "buttons": 1})
        await self._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left",
                                                      "buttons": 0, "clickCount": 1})

    async def _wheel(self, x: float, y: float, dx: float, dy: float) -> None:
        await self._send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy})

    async def _key(self, keys: str, repeat: int = 1) -> None:
        """Press space-separated chords ("Escape", "Tab Tab Enter", "cmd+a Backspace")."""
        chords = [_chord(c) for c in (keys or "").split()]  # parse all first: a typo sends nothing
        if not chords:
            raise ValueError("no keys given (e.g. Escape, Enter, cmd+a)")
        for _ in range(max(1, min(int(repeat or 1), 100))):
            for mods, (key, code, vk, text) in chords:
                bits = 0
                for bit, mkey, mcode, mvk in mods:
                    bits |= bit
                    await self._send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": mkey, "code": mcode,
                                                                "windowsVirtualKeyCode": mvk, "modifiers": bits})
                if bits & 8 and len(key) == 1 and key.isalpha():
                    key = text = key.upper()
                plain = bool(text) and not bits & 7  # a non-shift modifier types nothing
                down = {"type": "keyDown" if plain else "rawKeyDown", "key": key, "code": code,
                        "windowsVirtualKeyCode": vk, "modifiers": bits}
                if plain:
                    down.update(text=text, unmodifiedText=text)
                command = _MAC_COMMANDS.get((key.lower(), bool(bits & 8))) if sys.platform == "darwin" and bits & 4 else None
                if command:
                    down["commands"] = [command]
                await self._send("Input.dispatchKeyEvent", down)
                await asyncio.sleep(random.uniform(0.02, 0.06))
                await self._send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                                            "windowsVirtualKeyCode": vk, "modifiers": bits})
                for bit, mkey, mcode, mvk in reversed(mods):
                    bits &= ~bit
                    await self._send("Input.dispatchKeyEvent", {"type": "keyUp", "key": mkey, "code": mcode,
                                                                "windowsVirtualKeyCode": mvk, "modifiers": bits})
                await asyncio.sleep(random.uniform(0.03, 0.08))

    def _in_view(self, v: dict, *points: float) -> None:
        for x, y in zip(points[0::2], points[1::2]):
            if not (0 <= x < v["w"] and 0 <= y < v["h"]):
                raise ValueError(f"({x:g}, {y:g}) is outside the viewport ({v['w']}x{v['h']} CSS px): "
                                 "take a screenshot to see where things are")

    async def _after_input(self, settle: float = 0.5) -> dict[str, Any]:
        await asyncio.sleep(settle)
        await self._judge_attempt(wait=True)
        return await self._snapshot()

    @_acting
    async def click(self, ref: int, button: str = "left", clicks: int = 1, modifiers: str = "") -> dict[str, Any]:
        await self._ready()
        bits = _modifier_bits(modifiers)
        await self._mouse(*await self._center(ref), button=button, clicks=clicks, modifiers=bits)
        return await self._after_input()

    @_acting
    async def click_at(self, x: float, y: float, button: str = "left", clicks: int = 1,
                       modifiers: str = "") -> dict[str, Any]:
        await self._ready()
        bits = _modifier_bits(modifiers)
        self._in_view(await self._viewport(), x, y)
        await self._mouse(x, y, button=button, clicks=clicks, modifiers=bits)
        return await self._after_input()

    @_acting
    async def hover(self, x: float | None = None, y: float | None = None, ref: int | None = None) -> dict[str, Any]:
        await self._ready()
        if ref is not None:
            x, y = await self._center(ref)
        elif x is None or y is None:
            raise ValueError("hover needs x and y, or a ref")
        else:
            self._in_view(await self._viewport(), x, y)
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x + random.uniform(-1, 1),
                                                      "y": y + random.uniform(-1, 1)})
        await asyncio.sleep(0.4)  # menus that open on hover
        return await self._snapshot()

    @_acting
    async def drag(self, x0: float, y0: float, x1: float, y1: float) -> dict[str, Any]:
        await self._ready()
        self._in_view(await self._viewport(), x0, y0, x1, y1)
        await self._drag_path([(x0, y0), *_curve(x0, y0, x1, y1)])
        return await self._after_input(0.3)

    @_acting
    async def scroll(self, direction: str = "down", amount: int = 3, x: float | None = None, y: float | None = None,
                     ref: int | None = None) -> dict[str, Any]:
        await self._ready()
        if ref is not None:
            session, node, _ = self._node(ref)
            try:
                await self._scroll_into_view(session, node)
            except RuntimeError:
                raise LookupError(f"element {ref} is no longer on the page: take a new snapshot") from None
        else:
            step = {"down": (0, 100), "up": (0, -100), "right": (100, 0), "left": (-100, 0)}.get(direction)
            if step is None:
                raise ValueError("direction is up, down, left or right")
            v = await self._viewport()
            x, y = (v["w"] / 2 if x is None else x), (v["h"] / 2 if y is None else y)
            self._in_view(v, x, y)
            for _ in range(max(1, min(int(amount or 1), 50))):  # a few notches, as a hand scrolls
                await self._wheel(x, y, *step)
                await asyncio.sleep(0.04)
        await asyncio.sleep(0.3)
        v = await self._viewport()
        return {**await self._snapshot(), "scroll": [v["x"], v["y"]], "at_end": v["y"] + v["h"] >= v["sh"] - 2}

    @_acting
    async def key(self, keys: str, repeat: int = 1) -> dict[str, Any]:
        await self._ready()
        await self._key(keys, repeat)
        return await self._after_input(0.3)

    @_acting
    async def type(self, ref: int | None, text: str, submit: bool = False) -> dict[str, Any]:
        await self._ready()
        if ref is not None:
            session, node, frame = self._node(ref)
            try:
                await self._type_into(node, text, session=session, frame=frame)
            except RuntimeError:
                raise LookupError(f"element {ref} is no longer on the page: take a new snapshot") from None
        else:
            await self._type_focused(text)
        if submit:
            await self._key("Enter")
            await asyncio.sleep(0.3)
            await self._judge_attempt(wait=True)
        await asyncio.sleep(0.3)
        return await self._snapshot()

    async def _type_focused(self, text: str) -> None:
        """Type into whatever has focus, guarded like a ref (focus goes back to it if the page moves it)."""
        r = await self._isolated(_ACTIVE_JS, by_value=False)
        oid = r.get("result", {}).get("objectId")
        node = (await self._send("DOM.describeNode", {"objectId": oid}))["node"] if oid else None
        if node is None or node.get("nodeName") in ("BODY", "HTML"):
            raise LookupError("nothing has focus: click the field first (or pass its ref)")
        if node.get("nodeName") in ("IFRAME", "FRAME"):  # focus is inside a frame: type there, unguarded
            for ch in text:
                await self._send("Input.dispatchKeyEvent", {"type": "char", "text": ch})
                await asyncio.sleep(random.uniform(0.03, 0.09))
            return
        await self._type_into(node["backendNodeId"], text)

    @_acting
    async def select(self, ref: int, value: str) -> dict[str, Any]:
        await self._ready()
        session, node, frame = self._node(ref)
        try:
            handle = await self._handle(node, session, frame)
        except RuntimeError:
            raise LookupError(f"element {ref} is no longer on the page: take a new snapshot") from None
        r = await self._on(handle, _SELECT_FN, value, session=session) or {}
        if r.get("error"):
            return r
        await asyncio.sleep(0.3)
        return {**r, **await self._snapshot()}

    @_acting
    async def upload(self, paths: list[str], ref: int | None = None) -> dict[str, Any]:
        await self._ready()
        files = self._workspace_files(paths)
        if ref is not None:
            session, node, frame = self._node(ref)
            handle = await self._handle(node, session, frame)
            if not await self._on(handle, "function() { return this.tagName === 'INPUT' && this.type === 'file'; }",
                                  session=session):
                raise ValueError(f"element {ref} isn't a file input: click the page's upload button, then call "
                                 "browser_upload(paths) without a ref")
        elif self._chooser is not None and self._tab_of(self._chooser[0]) == self._session:
            session, node = self._chooser
        else:
            raise LookupError("no file chooser is open: click the page's upload button first (or pass the file "
                              "input's ref)")
        self._chooser = None
        await self._send("DOM.setFileInputFiles", {"files": [str(f) for f in files], "backendNodeId": node},
                         session=session)
        await asyncio.sleep(0.3)
        return {"uploaded": [f.name for f in files], **await self._snapshot()}

    def _workspace_files(self, paths: list[str]) -> list[Path]:
        """Workspace-relative paths of files, resolved and confirmed inside the workspace."""
        if self.workspace is None:
            raise BrowserAccessError("uploads come from the workspace, and this browser has none")
        root = Path(self.workspace).resolve()
        files = []
        for p in paths or []:
            rel = Path(str(p))
            full = (root / rel).resolve()
            if rel.is_absolute() or ".." in rel.parts or not full.is_relative_to(root):
                raise BrowserAccessError(f"{p!r} isn't in the workspace: upload workspace-relative paths only")
            if not full.is_file():
                raise FileNotFoundError(f"no file {p!r} in the workspace")
            files.append(full)
        if not files:
            raise ValueError("no files given")
        return files

    async def _history(self, delta: int) -> None:
        history = await self._send("Page.getNavigationHistory")
        i = history["currentIndex"] + delta
        if not 0 <= i < len(history["entries"]):
            raise LookupError("no page to go back to" if delta < 0 else "no page to go forward to")
        self._navigating += 1
        try:
            await self._send("Page.navigateToHistoryEntry", {"entryId": history["entries"][i]["id"]})
            await asyncio.sleep(0.3)
            await self._settle()
        finally:
            self._navigating -= 1

    @_acting
    async def back(self) -> dict[str, Any]:
        await self._ready()
        await self._history(-1)
        return await self._snapshot()

    @_acting
    async def forward(self) -> dict[str, Any]:
        await self._ready()
        await self._history(1)
        return await self._snapshot()

    @_acting
    async def reload(self) -> dict[str, Any]:
        await self._ready()
        self._navigating += 1
        try:
            await self._send("Page.reload")
            await asyncio.sleep(0.3)
            await self._settle()
        finally:
            self._navigating -= 1
        return await self._snapshot()

    @_acting
    async def wait(self, seconds: float = 2, text: str = "") -> dict[str, Any]:
        await self._ready()
        deadline = time.monotonic() + max(0.0, min(float(seconds), 10.0))
        found = None
        if text:
            found = False
            while not found:
                body = await self._value("document.body ? document.body.innerText : ''") or ""
                found = text.lower() in body.lower()
                if found or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.25)
        else:
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
        page = await self._snapshot()
        return page if found is None else {"found": found, **page}

    @_acting
    async def dialog(self, accept: bool = True, text: str = "") -> dict[str, Any]:
        await self._ready(dialog_ok=True)
        session = self._dialog_session()
        if session is None:
            raise LookupError("no dialog is open")
        dialog = self._dialogs.pop(session)
        params: dict[str, Any] = {"accept": bool(accept)}
        if text and dialog["type"] == "prompt":
            params["promptText"] = text
        await self._pipe.send("Page.handleJavaScriptDialog", params, session)
        self._sync_dialog()
        await asyncio.sleep(0.3)
        return {"answered": dialog, **await self._snapshot()}

    # Reading the page ----------------------------------------------------

    @_acting
    async def snapshot(self, ref: int | None = None, max_chars: int = 20000,
                       interactive_only: bool = True) -> dict[str, Any]:
        """The page: URL, title, the start of its text, and an outline of what can be acted on."""
        await self._ready()
        return await self._snapshot(ref, max_chars, interactive_only)

    async def _snapshot(self, ref: int | None = None, max_chars: int = 20000,
                        interactive_only: bool = True) -> dict[str, Any]:
        info = await self._value("({url: location.href, title: document.title, "
                                 "text: document.body ? document.body.innerText : ''})") or {}
        entries = await self._collect(interactive_only)
        if ref is not None:
            start = next((i for i, e in enumerate(entries) if e["ref"] == ref), None)
            if start is None:
                raise LookupError(f"no element {ref} on the page now: take a snapshot")
            base = entries[start]["depth"]
            end = next((i for i in range(start + 1, len(entries)) if entries[i]["depth"] <= base), len(entries))
            entries = [{**e, "depth": e["depth"] - base} for e in entries[start:end]]
        lines, size, truncated = [], 0, False
        for e in entries:
            line = _line(e)
            if size + len(line) + 1 > max(1000, int(max_chars or 20000)):
                truncated = True
                break
            lines.append(line)
            size += len(line) + 1
        text = info.get("text") or ""
        page = {"url": info.get("url"), "title": info.get("title"), "text": text[:2000], "text_total": len(text),
                "elements": "\n".join(lines)}
        if truncated:
            page.update(truncated=True, hint=f"{len(entries) - len(lines)} more elements: narrow with "
                                             "browser_snapshot(ref=...) on a section, or use browser_find")
        return page

    def _sync_refs(self, main_frame: dict) -> None:
        """Refs belong to one document: they reset when the tab's main frame navigates."""
        doc = (self._page_target, main_frame.get("loaderId"))
        if doc != self._ref_doc:
            self._ref_doc, self._refs, self._nodes = doc, {}, {}

    def _ref_for(self, session: str, node: int, frame: str | None) -> int:
        ref = self._refs.get((session, node))
        if ref is None:
            ref = self._refs[(session, node)] = len(self._refs) + 1
        self._nodes[ref] = (session, node, frame)
        return ref

    def _node(self, ref: int) -> tuple[str, int, str | None]:
        if ref not in self._nodes:
            raise LookupError(f"no element {ref} on this page: take a snapshot (refs reset when the page navigates)")
        return self._nodes[ref]

    async def _collect(self, interactive_only: bool = True) -> list[dict]:
        """What a snapshot lists, in document order across frames (iframes in their own process
        included) and shadow DOM: dicts with ref, depth, role, name, value, states, offscreen."""
        top = (await self._send("Page.getFrameTree"))["frameTree"]["frame"]
        self._sync_refs(top)
        view = await self._viewport()
        layouts: dict[str, dict] = {}
        owners: dict[str, dict] = {}
        out: list[dict] = []

        async def frame(session: str, frame_id: str | None, depth: int, offscreen: bool) -> None:
            try:
                nodes = (await self._send("Accessibility.getFullAXTree", {"frameId": frame_id} if frame_id else {},
                                          session=session))["nodes"]
            except RuntimeError:
                await self._fallback(session, frame_id, depth, offscreen, out)
                return
            if session not in layouts:
                layouts[session] = await self._layout(session, top["id"] if session == self._session else None)
                owners[session] = await self._frame_owners(session)
            lay, own = layouts[session], owners[session]
            by_id = {n["nodeId"]: n for n in nodes}
            stack = [(n, depth, offscreen, "") for n in reversed([n for n in nodes if not n.get("parentId")])]
            while stack:
                n, d, off, context = stack.pop()
                role = (n.get("role") or {}).get("value") or ""
                bid = n.get("backendDOMNodeId")
                info = lay.get(bid) if bid else None
                if info is not None and info["top"] and info["rect"] is not None:
                    off = _off_view(info["rect"], view)
                entry = None
                if not n.get("ignored") and self._listed(n, role, info, interactive_only, context):
                    entry = self._entry(n, role, info, session, frame_id, d, off)
                    if not entry["name"] and entry["role"] in ("clickable", "iframe"):
                        entry["name"] = _ax_text(n, by_id)[:150]  # generic elements have no name of their own
                    out.append(entry)
                inner = d + 1 if entry is not None else d
                name = entry["name"] if entry is not None else context
                if bid in own:  # an iframe: its document goes under it
                    child_session, child_frame, url = own[bid]
                    if entry is not None:
                        entry["holds"] = _frame_label(url)
                    await frame(child_session, child_frame, inner, off)
                for cid in reversed(n.get("childIds") or []):
                    if cid in by_id:
                        stack.append((by_id[cid], inner, off, name))

        await frame(self._session, top["id"], 0, False)
        return out

    def _listed(self, n: dict, role: str, info: dict | None, interactive_only: bool, context: str) -> bool:
        if role in _INTERACTIVE_ROLES or role in _CONTEXT_ROLES:
            return True
        props = {p["name"]: (p.get("value") or {}).get("value") for p in n.get("properties") or []}
        if props.get("editable") in ("plaintext", "richtext") and props.get("focusable"):
            return True
        if info is not None and info["clickable"]:
            return True
        if interactive_only:
            return False
        name = ((n.get("name") or {}).get("value") or "").strip()
        if role in ("StaticText", "LabelText"):
            return bool(name) and name not in context
        return role not in _QUIET_ROLES

    def _entry(self, n: dict, role: str, info: dict | None, session: str, frame_id: str | None, depth: int,
               offscreen: bool) -> dict:
        props = {p["name"]: (p.get("value") or {}).get("value") for p in n.get("properties") or []}
        attrs = info["attrs"] if info else {}
        value = (n.get("value") or {}).get("value")
        if attrs.get("type", "").lower() == "password" or value in (None, ""):
            value = None  # a password's value is never read
        states = []
        if role in _CHECKABLE_ROLES or "checked" in props:
            states.append({"true": "checked", "false": "unchecked", "mixed": "mixed"}.get(str(props.get("checked")).lower(),
                                                                                       "unchecked"))
        if str(props.get("pressed")).lower() == "true":
            states.append("pressed")
        if props.get("expanded") is not None:
            states.append("expanded" if props["expanded"] else "collapsed")
        for flag in ("selected", "disabled", "focused"):
            if props.get(flag) is True:
                states.append(flag)
        bid = n.get("backendDOMNodeId")
        name = ((n.get("name") or {}).get("value") or "").strip()
        shown = "iframe" if role == "Iframe" else "clickable" if role in _QUIET_ROLES else role
        return {"ref": self._ref_for(session, bid, frame_id) if bid else None, "depth": depth, "role": shown,
                "name": name[:150], "value": str(value)[:150] if value is not None else None, "states": states,
                "offscreen": offscreen, "extra": " ".join(v for k, v in attrs.items() if k in
                                                          ("placeholder", "title", "aria-label"))}

    async def _layout(self, session: str, top_frame: str | None) -> dict[int, dict]:
        """Per backendNodeId: some attributes, its box (document coordinates; only the top
        document's are compared with the viewport) and whether it looks clickable: the outermost
        element with a pointer cursor, a tabindex, or an onclick (handlers attached in script are
        invisible to the accessibility tree, and usually delegated to the root anyway)."""
        try:
            snap = await self._send("DOMSnapshot.captureSnapshot", {"computedStyles": ["cursor"]}, session=session)
        except RuntimeError:
            return {}
        strings, out = snap["strings"], {}
        for doc in snap["documents"]:
            top = top_frame is not None and strings[doc["frameId"]] == top_frame
            nodes, layout = doc["nodes"], doc["layout"]
            cursor, rects = {}, {}
            for k, ni in enumerate(layout["nodeIndex"]):
                style = layout["styles"][k]
                cursor[ni] = strings[style[0]] if style else ""
                rects[ni] = layout["bounds"][k]
            parents, kinds = nodes["parentIndex"], nodes.get("nodeType") or []
            attributes, bids = nodes.get("attributes") or [], nodes["backendNodeId"]
            inherited = [""] * len(bids)
            for ni, bid in enumerate(bids):
                parent = inherited[parents[ni]] if parents[ni] >= 0 else ""
                inherited[ni] = cursor.get(ni, parent)
                if ni >= len(kinds) or kinds[ni] != 1:
                    continue
                a = attributes[ni] if ni < len(attributes) else []
                attrs = {strings[a[i]]: strings[a[i + 1]] for i in range(0, len(a) - 1, 2) if strings[a[i]] in _LAYOUT_ATTRS}
                rect = rects.get(ni)
                try:
                    tabindex = int(attrs.get("tabindex", ""))
                except ValueError:
                    tabindex = -1
                clickable = rect is not None and rect[2] >= 2 and rect[3] >= 2 and (
                    (cursor.get(ni) == "pointer" and parent != "pointer") or tabindex >= 0 or "onclick" in attrs)
                out[bid] = {"attrs": attrs, "rect": rect, "top": top, "clickable": clickable}
        return out

    async def _frame_owners(self, session: str) -> dict[int, tuple[str, str | None, str]]:
        """The iframes whose documents a session holds or attached: owner backendNodeId ->
        (the document's session, its frame id there or None for that session's root, url)."""
        owners: dict[int, tuple[str, str | None, str]] = {}
        try:
            tree = (await self._send("Page.getFrameTree", session=session))["frameTree"]
        except RuntimeError:
            return owners
        own_process = {f["frame"]: s for s, f in self._frames.items() if f["parent"] == session}

        def walk(t: dict):
            for c in t.get("childFrames") or []:
                yield c["frame"]
                yield from walk(c)
        found = [(f["id"], session, f["id"], f.get("url", "")) for f in walk(tree) if f["id"] not in own_process]
        for fid, child in own_process.items():
            with contextlib.suppress(RuntimeError, KeyError):
                url = (await self._send("Page.getFrameTree", session=child))["frameTree"]["frame"].get("url", "")
                found.append((fid, child, None, url))
        for fid, child, child_frame, url in found:
            with contextlib.suppress(RuntimeError, KeyError):
                owner = await self._send("DOM.getFrameOwner", {"frameId": fid}, session=session)
                owners[owner["backendNodeId"]] = (child, child_frame, url)
        return owners

    async def _fallback(self, session: str, frame_id: str | None, depth: int, offscreen: bool, out: list) -> None:
        """A frame whose accessibility tree can't be read: its interactive elements by selector."""
        with contextlib.suppress(RuntimeError, KeyError):
            values = (await self._isolated(_FALLBACK_JS % "info(el)", session=session, frame=frame_id)
                      ).get("result", {}).get("value") or []
            handles = await self._isolated(_FALLBACK_JS % "el", by_value=False, session=session, frame=frame_id)
            oid = handles.get("result", {}).get("objectId")
            props = (await self._send("Runtime.getProperties", {"objectId": oid, "ownProperties": True},
                                      session=session)).get("result", []) if oid else []
            for p in sorted((p for p in props if p["name"].isdigit()), key=lambda p: int(p["name"])):
                i, node_oid = int(p["name"]), p.get("value", {}).get("objectId")
                if i >= len(values) or not node_oid:
                    continue
                bid = (await self._send("DOM.describeNode", {"objectId": node_oid}, session=session))["node"]["backendNodeId"]
                v = values[i]
                out.append({"ref": self._ref_for(session, bid, frame_id), "depth": depth, "role": v["role"],
                            "name": v["name"], "value": v.get("value"), "offscreen": offscreen, "extra": "",
                            "states": [s for s in ("checked", "disabled") if v.get(s)]})

    @_acting
    async def text(self, offset: int = 0, limit: int = 20000) -> dict[str, Any]:
        await self._ready()
        info = await self._value("({url: location.href, text: document.body ? document.body.innerText : ''})") or {}
        text, offset = info.get("text") or "", max(0, int(offset or 0))
        return {"url": info.get("url"), "text": text[offset:offset + max(1, int(limit or 20000))], "offset": offset,
                "total": len(text)}

    @_acting
    async def find(self, query: str, limit: int = 20) -> dict[str, Any]:
        await self._ready()
        words = [w for w in re.split(r"\W+", (query or "").lower()) if w]
        if not words:
            raise ValueError("describe the element, e.g. 'play button' or 'search box'")
        scored = []
        for i, e in enumerate(await self._collect(interactive_only=True)):
            if e["ref"] is None:
                continue
            hay = f"{e['role']} {e['name']} {e.get('value') or ''} {e['extra']}".lower()
            tokens = set(re.split(r"\W+", hay))
            score = sum(2 if w in tokens else 1 if w in hay else 0 for w in words) / (2 * len(words))
            if score > 0:
                scored.append((-score, i, e))
        scored.sort(key=lambda t: t[:2])
        return {"query": query, "matches": "\n".join(_line({**e, "depth": 0}) for _, _, e in scored[:max(1, int(limit or 20))])}

    @_acting
    async def screenshot(self, scale: float = 1.0, region: list[int] | None = None, png: bool = False) -> dict[str, Any]:
        await self._ready()
        v = await self._viewport()
        scale = max(0.1, float(scale or 1.0))
        if region:
            if len(region) != 4:
                raise ValueError("region is [x0, y0, x1, y1] in CSS px of the viewport")
            x0, y0 = max(0.0, float(region[0])), max(0.0, float(region[1]))
            x1, y1 = min(float(v["w"]), float(region[2])), min(float(v["h"]), float(region[3]))
            if x1 - x0 < 1 or y1 - y0 < 1:
                raise ValueError("region is empty or outside the viewport")
            scale = max(scale, min(4.0, v["w"] / (x1 - x0)))  # zoom in on it
        else:
            x0, y0, x1, y1 = 0.0, 0.0, float(v["w"]), float(v["h"])
        # Clip in document coordinates; pixels = CSS px x scale, whatever the display's pixel ratio.
        clip = {"x": v["x"] + x0, "y": v["y"] + y0, "width": x1 - x0, "height": y1 - y0, "scale": scale / (v["dpr"] or 1)}
        shot = await self._send("Page.captureScreenshot", {"format": "png" if png else "jpeg", "clip": clip,
                                                           **({} if png else {"quality": 80})})
        data = base64.b64decode(shot["data"])
        width, height = _png_size(data) if png else _jpeg_size(data)
        if self.workspace is None and self.scope is not None:
            raise BrowserAccessError("this session has no folder to keep a screenshot in")
        base = Path(self.workspace or ".") / ".agentd" / "browser"
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"page-{int(time.time() * 1000)}.{'png' if png else 'jpg'}"
        path.write_bytes(data)
        if width and abs(width - (x1 - x0) * scale) > 1:  # not what was asked (an unexpected pixel ratio): what it is
            scale = width / (x1 - x0)
        out = {"path": str(path), "width": width, "height": height, "scale": round(scale, 4),
               "viewport": [v["w"], v["h"]], "scroll": [v["x"], v["y"]], "url": v.get("url"), "title": v.get("title")}
        if region:
            out["origin"] = [x0, y0]
        return out

    # Where elements are --------------------------------------------------

    async def _scroll_into_view(self, session: str, node: int) -> None:
        frame = self._frames.get(session)
        if frame is not None:  # the iframe holding it, first
            owner = await self._send("DOM.getFrameOwner", {"frameId": frame["frame"]}, session=frame["parent"])
            await self._scroll_into_view(frame["parent"], owner["backendNodeId"])
        await self._send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": node}, session=session)

    async def _frame_offset(self, session: str) -> tuple[float, float]:
        """Where an iframe in its own process sits in the tab's viewport (box models in its
        session are relative to it); same-process frames need nothing."""
        x = y = 0.0
        for _ in range(16):
            frame = self._frames.get(session)
            if frame is None:
                break
            owner = await self._send("DOM.getFrameOwner", {"frameId": frame["frame"]}, session=frame["parent"])
            quad = (await self._send("DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]},
                                     session=frame["parent"]))["model"]["content"]
            x, y, session = x + quad[0], y + quad[1], frame["parent"]
        return x, y

    async def _center(self, ref: int) -> tuple[float, float]:
        session, node, _ = self._node(ref)
        try:
            await self._scroll_into_view(session, node)
            quad = (await self._send("DOM.getBoxModel", {"backendNodeId": node}, session=session))["model"]["content"]
            dx, dy = await self._frame_offset(session)
        except RuntimeError:
            raise LookupError(f"element {ref} is no longer on the page (or has no box): take a new snapshot") from None
        return dx + sum(quad[0::2]) / 4, dy + sum(quad[1::2]) / 4

    async def _handle(self, node: int, session: str | None = None, frame: str | None = None) -> str:
        """A handle on a DOM node in agentd's isolated world of its frame (the page's scripts can't see our calls)."""
        if frame is None:
            frame = (await self._send("Page.getFrameTree", session=session))["frameTree"]["frame"]["id"]
        world = await self._send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "agentd"}, session=session)
        obj = await self._send("DOM.resolveNode", {"backendNodeId": node, "executionContextId": world["executionContextId"]},
                               session=session)
        return obj["object"]["objectId"]

    async def _on(self, handle: str, function: str, *args: Any, session: str | None = None) -> Any:
        r = await self._send("Runtime.callFunctionOn", {"objectId": handle, "functionDeclaration": function,
                                                        "arguments": [{"value": a} for a in args],
                                                        "returnByValue": True}, session=session)
        return r.get("result", {}).get("value")

    async def _type_into(self, node: int, text: str, *, clear: bool = False, session: str | None = None,
                         frame: str | None = None) -> None:
        """Type ``text`` into a DOM node. Before each character, focus goes back to it if the
        page moved it (a cookie banner, a chat widget), so no keystroke lands elsewhere."""
        handle = await self._handle(node, session, frame)
        focused = "function() { const r = this.getRootNode(); return (r.activeElement || document.activeElement) === this; }"
        await self._send("DOM.focus", {"backendNodeId": node}, session=session)
        if clear:  # select what's there and delete it with a real key press (frameworks see the change)
            await self._on(handle, "function() { if (this.select) this.select(); else document.execCommand('selectAll'); }",
                           session=session)
            await self._key("Backspace")
        for ch in text:
            if not await self._on(handle, focused, session=session):
                await self._send("DOM.focus", {"backendNodeId": node}, session=session)
            await self._send("Input.dispatchKeyEvent", {"type": "char", "text": ch})
            await asyncio.sleep(random.uniform(0.03, 0.09))

    async def _fill_field(self, plan: dict, field: str, text: str) -> None:
        """Type a credential into a fill plan's field, verify the box got every character (by
        length only: the value is never read back), retype once if not, else fail rather than
        let it be submitted."""
        await self._dismiss_consent(rounds=1)  # banners often appear while the form is being filled
        node, session, frame = plan[field], plan.get("session"), plan.get("frame")
        handle = await self._handle(node, session, frame)
        length = "function() { return (this.value !== undefined ? this.value : this.textContent || '').length; }"
        for attempt in range(2):
            await self._type_into(node, text, clear=True, session=session, frame=frame)
            if (await self._on(handle, length, session=session) or 0) >= len(text):  # >=: some fields format what's typed
                return
        raise BrowserAccessError("the page took focus while typing (or the field doesn't take the whole "
                                 "credential): don't submit")

    # ------------------------------------------------------------------ #
    # Handing a step to a person
    # ------------------------------------------------------------------ #

    @_acting
    async def ask_human(self, reason: str, minutes: int = 10) -> dict[str, Any]:
        """Hand the browser to a person (an approval of kind browser_human) until they decide it:
        any grant means done, deny means they couldn't. Blocks the agent's other browser tools."""
        await self._ready()
        if self.approvals is None:
            raise BrowserAccessError("handing a step to a person needs an approver (none is configured)")
        info = host_secrets.scrub(await self._value("({url: location.href, title: document.title})") or {})
        approval = self.approvals.request("browser_human", "", {
            "reason": reason, "url": info.get("url"), "title": info.get("title"), "tab": (self._page_target or "")[:8]},
            reason)
        self._human = approval.id
        try:
            status = await self.approvals.wait(approval.id, timeout=60 * max(1, int(minutes or 10)))
        finally:
            self._human = None
            self._screen = None
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                await self._fit()  # the window's own size again, before the agent looks
        a = self.approvals.items.get(approval.id)
        if a is not None and a.status == "pending":
            a.status = "expired"  # nobody answered in time: off the approver's list
        out: dict[str, Any] = {"status": "done" if status in _GRANTED else "cancelled" if status == "deny" else "timeout"}
        if a is not None and a.note:
            out["note"] = a.note
        await self._ready()
        return {**out, **await self._snapshot()}

    async def human_input(self, event: dict[str, Any]) -> None:
        """Input from the person a step was handed to (only while that hand-off is pending), in CSS
        px of the viewport: tap, long_press (a right click), drag (points), scroll (dx, dy), text,
        key (chords as browser_key), back, dialog (accept, text), viewport (width, height in CSS px,
        scale: the person's screen; the page is laid out for it, its mobile layout, until the
        hand-off ends). Typed text is never logged."""
        if self._pipe is None or not self._human_pending():
            raise BrowserAccessError("no hand-off in progress: a person acts in the browser only after "
                                     "browser_ask_human")
        kind = event.get("type")
        logger.info("browser: human input (%s)", kind)
        try:
            if kind in ("tap", "long_press"):
                await self._mouse(float(event["x"]), float(event["y"]), button="left" if kind == "tap" else "right",
                                  jitter=False)
            elif kind == "drag":
                points = [(float(x), float(y)) for x, y in event["points"]]
                if len(points) < 2:
                    raise ValueError("a drag needs two points or more")
                await self._drag_path(points, jitter=False)
            elif kind == "scroll":
                await self._wheel(float(event["x"]), float(event["y"]), float(event.get("dx") or 0),
                                  float(event.get("dy") or 0))
            elif kind == "text":  # as a phone's keyboard commits it (sites' own key handlers can drop bare chars)
                if text := str(event.get("text") or ""):
                    await self._send("Input.insertText", {"text": text})
            elif kind == "key":
                await self._key(str(event.get("keys") or ""))
            elif kind == "back":
                await self._history(-1)
            elif kind == "viewport":
                w, h = int(event["width"]), int(event["height"])
                if not (200 <= w <= 2000 and 200 <= h <= 3000):
                    raise ValueError("a viewport is 200-2000 by 200-3000 CSS px")
                self._screen = (w, h, min(4.0, max(1.0, float(event.get("scale") or 2))))
                await self._fit()
                # A phone's keyboard coming up shrinks it: keep the box being typed into in view.
                await self._value("(() => { const e = document.activeElement;"
                                  " if (e && e !== document.body) e.scrollIntoView({block: 'nearest'}); })()")
            elif kind == "dialog":
                session = self._dialog_session()
                if session is None:
                    raise LookupError("no dialog is open")
                dialog = self._dialogs.pop(session)
                params: dict[str, Any] = {"accept": bool(event.get("accept", True))}
                if dialog["type"] == "prompt" and event.get("text"):
                    params["promptText"] = str(event["text"])
                await self._pipe.send("Page.handleJavaScriptDialog", params, session)
                self._sync_dialog()
            else:
                raise ValueError(f"unknown input {kind!r}")
        except _DialogOpen as e:
            raise BrowserAccessError(f"a {e.dialog.get('type')} dialog is open: answer it first "
                                     "({'type': 'dialog', 'accept': true})") from None

    async def live(self, max_width: int = 1080, quality: int = 60) -> AsyncIterator[dict[str, Any]]:
        """The current tab as JPEG frames, for a person to watch (following tab switches), while
        the browser lease lasts: jpeg, width/height (pixels), css_width/css_height, scroll, url,
        title, the agent's last action, an open dialog, and whether a hand-off is pending."""
        await self._check()
        await self._ensure()
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._watchers.append(queue)
        try:
            while self._pipe is not None:
                try:
                    await self._check()
                except BrowserAccessError:
                    return
                await self._fit()
                if self._cast is None or self._cast[0] != self._session:
                    await self._start_cast(max_width, quality)
                try:
                    params = await asyncio.wait_for(queue.get(), 0.5)
                except asyncio.TimeoutError:
                    continue
                yield await self._frame(params)
        finally:
            self._watchers.remove(queue)
            if not self._watchers:
                await self._stop_cast()
                with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                    await self._fit()

    async def _fit(self) -> None:
        """Lay the current tab out for the screen of the person a step is handed to (while the
        hand-off is pending: a phone reconnecting keeps it), else at the window's own size."""
        if self._pipe is None:
            self._fitted.clear()
            return
        want = self._screen if self._screen and self._human_pending() else None
        for session in [s for s in self._fitted if want is None or s != self._session]:
            del self._fitted[session]
            with contextlib.suppress(RuntimeError):  # a tab that's gone
                await self._pipe.send("Emulation.clearDeviceMetricsOverride", {}, session)
        if want is None or self._fitted.get(self._session) == want:
            return  # (a new size replaces the old in place: clearing it first would lay the page out
            # at the window's size in between, and pages drop focus on that)
        w, h, scale = want
        await self._pipe.send("Emulation.setDeviceMetricsOverride", {
            "width": w, "height": h, "deviceScaleFactor": scale, "mobile": True, "screenWidth": w, "screenHeight": h,
            "screenOrientation": {"type": "portraitPrimary" if h >= w else "landscapePrimary",
                                  "angle": 0 if h >= w else 90}}, self._session)
        self._fitted[self._session] = want
        if self._cast is not None and self._cast[0] == self._session:
            await self._start_cast(*self._cast[1])  # its frames at the new size

    async def _start_cast(self, max_width: int, quality: int) -> None:
        await self._stop_cast()
        self._cast = (self._session, (max_width, quality))
        await self._pipe.send("Page.startScreencast", {"format": "jpeg", "quality": int(quality),
                                                       "maxWidth": int(max_width), "everyNthFrame": 1}, self._session)

    async def _stop_cast(self) -> None:
        if self._cast is not None and self._pipe is not None:
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
                await self._pipe.send("Page.stopScreencast", {}, self._cast[0])
        self._cast = None

    async def _on_screencast_frame(self, params: dict, session: str | None) -> None:
        with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
            await self._pipe.send("Page.screencastFrameAck", {"sessionId": params.get("sessionId")}, session)
        if self._cast is None or session != self._cast[0]:
            return
        for queue in list(self._watchers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()  # a slow watcher gets the newest frame
            queue.put_nowait(params)

    async def _frame(self, params: dict) -> dict[str, Any]:
        meta, data = params.get("metadata") or {}, base64.b64decode(params.get("data") or "")
        width, height = _jpeg_size(data)
        info: dict = {}
        with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError):
            info = (await self._pipe.send("Target.getTargetInfo", {"targetId": self._page_target}))["targetInfo"]
        last = self._actions[-1] if self._actions else None
        human = self._human_pending()
        editing: dict = {}
        if human:  # so the person's phone brings up its keyboard (the right one) and keeps the box in view
            with contextlib.suppress(RuntimeError, ConnectionError, asyncio.TimeoutError, _DialogOpen):
                editing = await self._value(_EDITING_JS) or {}
                if editing.get("frame"):  # the box is in an iframe in its own process: ask the one with focus
                    inner: dict = {}
                    for session in [s for s in self._frames if self._tab_of(s) == self._session]:
                        with contextlib.suppress(RuntimeError, asyncio.TimeoutError):
                            inner = (await self._isolated(f"document.hasFocus() ? {_EDITING_JS} : null",
                                                          session=session)).get("result", {}).get("value") or {}
                        if inner and not inner.get("frame"):
                            break
                    editing = {"type": inner["type"], "top": editing["top"] + inner["top"],
                               "bottom": editing["top"] + inner["bottom"]} if inner.get("type") else {}
        return {"jpeg": data, "width": width, "height": height, "css_width": meta.get("deviceWidth"),
                "css_height": meta.get("deviceHeight"),
                "scroll": [meta.get("scrollOffsetX", 0), meta.get("scrollOffsetY", 0)],
                "url": host_secrets.scrub(info.get("url")), "title": host_secrets.scrub(info.get("title")),
                "action": host_secrets.scrub(last), "dialog": host_secrets.scrub(self._open_dialog()),
                "human": human, "editing": editing.get("type", ""),
                "editing_box": [editing["top"], editing["bottom"]] if editing else None}

    # ------------------------------------------------------------------ #
    # Tabs
    # ------------------------------------------------------------------ #

    @_acting
    async def tabs(self) -> list[dict[str, Any]]:
        await self._ready(dialog_ok=True)
        infos = (await self._pipe.send("Target.getTargets"))["targetInfos"]
        return [{"id": t["targetId"][:8], "url": t["url"], "title": t.get("title", ""),
                 "current": t["targetId"] == self._page_target}
                for t in infos if t["type"] == "page" and t["targetId"] in self._pages]

    def _tab(self, tab_id: str) -> str:
        matches = [t for t in self._pages if t.startswith(tab_id)]
        if len(matches) != 1:
            raise LookupError(f"no tab {tab_id!r}: see browser_tabs")
        return matches[0]

    def _use_tab(self, target: str) -> None:
        self._page_target, self._session = target, self._pages[target]
        self._sync_dialog()

    @_acting
    async def switch_tab(self, tab_id: str) -> dict[str, Any]:
        await self._ready(dialog_ok=True)
        target = self._tab(tab_id)
        self._use_tab(target)
        await self._pipe.send("Target.activateTarget", {"targetId": target})
        return await self._snapshot()

    @_acting
    async def new_tab(self, url: str) -> dict[str, Any]:
        await self._ready(dialog_ok=True)
        target = (await self._pipe.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
        for _ in range(50):  # attached (and policed) by auto-attach
            if target in self._pages:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("the new tab didn't attach")
        self._use_tab(target)
        return await Browser.open.__wrapped__(self, url)

    @_acting
    async def close_tab(self, tab_id: str) -> dict[str, Any]:
        await self._ready(dialog_ok=True)
        target = self._tab(tab_id)
        if len(self._pages) == 1:
            raise LookupError("that's the last tab: use browser_close to end the session")
        await self._pipe.send("Target.closeTarget", {"targetId": target})
        self._pages.pop(target, None)
        if target == self._page_target:
            self._use_tab(next(iter(self._pages)))
            await self._pipe.send("Target.activateTarget", {"targetId": self._page_target})
        return {"closed": tab_id, "tabs": await Browser.tabs.__wrapped__(self)}

    # ------------------------------------------------------------------ #
    # Filling a login form
    # ------------------------------------------------------------------ #

    async def _login_fields(self, site: str) -> dict[str, Any]:
        """{step, password/username/totp: backendNodeId, session, frame} for the current page, or
        {error}. The page's own form first; else one in an iframe (a sign-in pop-up) when that
        frame and every frame above it are on the login's hosts."""
        plan = await self._frame_login_fields(None, None)
        if plan.get("step") or "several" in plan.get("error", ""):
            return plan
        frames = await self._tab_frames()
        for frame_id, f in frames.items():
            if f["parent"] is None or not (await self._frame_on_login_host(site, frame_id, frames))[0]:
                continue
            with contextlib.suppress(RuntimeError, asyncio.TimeoutError):
                inner = await self._frame_login_fields(f["session"], frame_id)
                if inner.get("step") or "several" in inner.get("error", ""):
                    return inner
        return plan

    async def _frame_login_fields(self, session: str | None, frame: str | None) -> dict[str, Any]:
        r = await self._isolated(_LOGIN_FIELDS_JS, by_value=False, session=session, frame=frame)
        oid = r.get("result", {}).get("objectId")
        if not oid:
            return {"error": "couldn't read the page"}
        props = (await self._send("Runtime.getProperties", {"objectId": oid, "ownProperties": True},
                                  session=session))["result"]
        plan: dict[str, Any] = {"session": session, "frame": frame}
        for p in props:
            v = p.get("value", {})
            if v.get("type") == "string":
                plan[p["name"]] = v.get("value")
            elif v.get("objectId") and v.get("subtype") == "node":
                plan[p["name"]] = (await self._send("DOM.describeNode", {"objectId": v["objectId"]},
                                                    session=session))["node"]["backendNodeId"]
        return plan

    @contextlib.contextmanager
    def _fill_lock(self, site: str) -> Iterator[None]:
        """One fill at a time per site, across every agent on this machine."""
        self._root.mkdir(parents=True, exist_ok=True)
        with open(self._root / f"fill-{site_of(site)}.lock", "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BrowserAccessError(f"another agent is signing in to {site} right now") from None
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _attempts(self) -> Iterator[dict]:
        """The persisted fill attempts per site (shared by every agent), read and written under a lock."""
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._root / "attempts.json"
        with open(self._root / "attempts.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    data = json.loads(path.read_text())
                except (OSError, ValueError):
                    data = {}
                try:
                    yield data
                finally:  # saved even when the caller raises (a refusal records its retry approval)
                    cutoff = time.time() - 86400
                    data = {s: [a for a in v if a["at"] > cutoff] for s, v in data.items()}
                    path.write_text(json.dumps({s: v for s, v in data.items() if v}))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _check_attempts(self, site: str) -> None:
        """Refuse a fill after MAX_FAILED_FILLS unsuccessful ones in 24 h, until the human approves a retry."""
        with self._attempts() as data:
            recent = [a for a in data.get(site, []) if a["at"] > time.time() - 86400 and not a.get("cleared")
                      and a.get("failed") is not False]
            if len(recent) < MAX_FAILED_FILLS:
                return
            retry = self.approvals.items.get(data.get(f"retry:{site}", [{}])[0].get("id", "")) \
                if self.approvals is not None and data.get(f"retry:{site}") else None
            if retry is not None and retry.status in _GRANTED:
                for a in recent:
                    a["cleared"] = True
                data.pop(f"retry:{site}", None)
                return
            if retry is None or retry.status not in ("pending",):
                if self.approvals is None:
                    raise BrowserAccessError(f"{len(recent)} sign-ins to {site} in the last 24 h didn't get through; "
                                             "not trying again (sign in by hand in the browser window)")
                retry = self.approvals.request("browser_login_retry", "", {
                    "site": site, "attempts": [{"at": a["at"], "failed": a.get("failed")} for a in recent]},
                    f"{len(recent)} sign-ins to {site} in the last 24 h didn't get through")
                data[f"retry:{site}"] = [{"id": retry.id, "at": time.time()}]
            raise BrowserAccessError(f"{len(recent)} sign-ins to {site} in the last 24 h didn't get through "
                                     f"(wrong credentials, a challenge, or the site blocking us); not trying again "
                                     f"until the human approves a retry (approval {retry.id}). Never retry a login "
                                     "on your own.")

    async def _judge_attempt(self, wait: bool = False) -> None:
        """After a password fill was submitted: did the page move past the login form?"""
        a = self._attempt
        if a is None or time.time() - a["at"] < 1:
            return
        if wait:
            await asyncio.sleep(1.5)
            await self._settle()
        site = a["site"]
        on_login, _ = await self._login_host_ok(site)
        plan = await self._login_fields(site) if on_login else {}
        failed = bool(on_login and plan.get("step") == "password")
        self._attempt = None
        with self._attempts() as data:
            for rec in data.get(site, []):
                if rec["id"] == a["id"]:
                    rec["failed"] = failed
        if not failed:
            self._logged_in.add(site)

    @_acting
    async def fill_login(self, site: str) -> dict[str, Any]:
        """Fill the login form on the current page from fnox: fields picked by structure, only on
        the login's hosts, not submitted (the agent clicks the form's button)."""
        await self._ready()
        # A 'once' is spent when the password is typed; the TOTP step right after it is part of
        # the same login (only a code may be filled then).
        code_step_only = False
        try:
            self._use_login(site, spend=False)
        except BrowserAccessError:
            if time.time() > self._totp_until.get(site, 0):
                raise
            code_step_only = True
        await self._ensure_unlocked(site)
        await self._judge_attempt()
        self._check_attempts(site)
        await self._on_login_host(site)
        conf = self.logins[site]
        kw = {"cwd": self.fnox_cwd} if self.fnox_cwd else {}
        with self._fill_lock(site):
            deadline = time.monotonic() + LOGIN_FORM_WAIT  # forms built by JavaScript after the load
            while True:
                await self._dismiss_consent(rounds=1)
                plan = await self._login_fields(site)
                if plan.get("step") or time.monotonic() >= deadline or "several" in plan.get("error", ""):
                    break
                await asyncio.sleep(0.5)
            step = plan.get("step")
            if step is None:
                raise BrowserAccessError(f"can't fill {site}'s login here: {plan.get('error')}")
            if code_step_only and step not in ("totp", "totp-lone"):
                raise BrowserAccessError(f"logging in to {site} again needs approval: call request_login({site!r}, "
                                         "reason)")
            filled = []
            if step == "password":
                if plan.get("username") and conf.get("username"):
                    await self._fill_field(plan, "username", host_secrets.secret(conf["username"], **kw))
                    filled.append("username")
                await self._on_login_host(site, plan)  # still there, right before the password
                await self._fill_field(plan, "password", host_secrets.secret(conf["password"], **kw))
                filled.append("password")
                self._use_login(site)  # credentials typed: a 'once' approval is now used
                self._totp_until[site] = time.time() + TOTP_WINDOW
                rec = {"id": os.urandom(6).hex(), "at": time.time(), "failed": None}
                with self._attempts() as data:
                    data.setdefault(site, []).append(rec)
                self._attempt = {"site": site, **rec}
            elif step in ("totp", "totp-lone"):
                if not conf.get("totp"):
                    raise BrowserAccessError(f"this page asks for a one-time code, and {site}'s login has no TOTP "
                                             "seed (enter it by hand in the browser window)")
                if step == "totp-lone" and time.time() > self._totp_until.get(site, 0):
                    raise BrowserAccessError("a lone code box, but no password was filled for this site just "
                                             "before: not filling it")
                code = totp(host_secrets.secret(conf["totp"], **kw))
                host_secrets.remember(code)  # derived, not read from fnox: scrub it from snapshots too
                await self._fill_field(plan, "totp", code)
                filled.append("totp")
            elif step == "username":
                await self._fill_field(plan, "username", host_secrets.secret(conf["username"], **kw))
                filled.append("username")
        page = await self._snapshot()
        then = ("click the form's button (Continue, Next), then call browser_fill_login again on the password page"
                if filled == ["username"] else "click the form's sign-in button once (never retry a failed login)")
        return {"filled": filled, "next": then, **page}


# --------------------------------------------------------------------------- #
# Skills
# --------------------------------------------------------------------------- #

_BROWSER: Browser | None = None   # enable_browser_skills(browser) without tools=
_CURRENT: contextvars.ContextVar[Browser | None] = contextvars.ContextVar("agentd_browser", default=None)


def enable_browser_skills(browser: Browser, tools: Any = None) -> None:
    """Register the browser tools for ``browser``: in ``tools`` (an
    :class:`agentd.tool_decorator.ToolSet`, for this browser only), or by default in the global set."""
    global _BROWSER
    from agentd.egress.approvals import register_request_tool
    from agentd.tool_decorator import GLOBAL_TOOLS, bind

    if tools is None:
        _BROWSER = browser
    target = tools if tools is not None else GLOBAL_TOOLS
    for func in TOOLS:
        own = func if tools is None else bind(func, _CURRENT, browser)
        if browser.scope is not None and func in (request_browser, request_login, request_site, browser_ask_human):
            continue  # a scoped session has what its scope gives, and nobody to ask for more
        if func is request_browser:
            a = browser.approvals if not browser.allowed else None
            register_request_tool(own, a, *([a.wait_note()] if a else []), tools=target)
        elif func is request_login:
            a = browser.approvals if browser.logins_allowed is not True else None
            register_request_tool(own, a, *([a.wait_note()] if a else []), tools=target)
        elif func is request_site:
            register_request_tool(own, browser.approvals, *([browser.approvals.wait_note()]
                                                            if browser.approvals else []), tools=target)
        else:
            target.add(own)


def _b() -> Browser:
    browser = _CURRENT.get() or _BROWSER
    if browser is None:
        raise RuntimeError("browser tools aren't enabled")
    return browser


async def _answer(r: dict) -> dict:
    b = _b()
    if r.get("status") == "pending" and b.approvals is not None:
        r["status"] = await b.approvals.wait(r["id"])
    return r


async def request_browser(minutes: int, reason: str) -> dict:
    """Ask the human for a browser session for some minutes: a real, visible Chrome window on the host computer (not headless), with the human's saved sessions for approved sites. Nobody is usually watching it; ask with browser_ask_human when a step needs a person. Returns an approval id and its status; browser tools work once approved.

    minutes: how long the task needs the browser
    reason: what for, for the human approving
    """
    return await _answer(_b().request(minutes, reason))


async def request_login(site: str, reason: str) -> dict:
    """Ask the human to let you log in to one configured site (browser_fill_login). Each site needs its own approval, which also opens the site; returns an approval id and its status.

    site: a configured site name
    reason: why the task needs to be logged in there, for the human approving
    """
    return await _answer(_b().request_login(site, reason))


async def request_site(site: str, reason: str) -> dict:
    """Ask the human to let this session use a site where they're signed in (e.g. one browser_open said holds a signed-in session). Returns an approval id and its status.

    site: the site (e.g. example.com)
    reason: why the task needs it, for the human approving
    """
    return await _answer(_b().request_site(site, reason))


async def browser_open(url: str, why: str = "") -> dict:
    """Open a URL in the current tab; returns the page (see browser_snapshot).

    url: the address
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().open(url, why=why)


async def browser_snapshot(ref: int | None = None, max_chars: int = 20000, interactive_only: bool = True) -> dict:
    """The current page: URL, title, the start of its text (text_total says how long it is), and an outline of what you can act on, one element per line: [ref] role "name" value=... (states). It covers every frame (iframes included) and shadow DOM; refs stay valid while the page doesn't navigate. It doesn't show canvas, video or image content: use browser_screenshot for those.
    How to work: snapshot and refs first. When an element isn't listed or the page is visual (players, maps, canvases), take a screenshot and use browser_click_at and friends. On long pages, use browser_find; to read, use browser_text.

    ref: list only this element's part of the page (e.g. a dialog, a menu, a list)
    max_chars: how much outline to return (more is marked truncated)
    interactive_only: false lists text and structure too, not just what can be acted on
    """
    return await _b().snapshot(ref, max_chars, interactive_only)


async def browser_find(query: str, limit: int = 20) -> dict:
    """Find elements on the current page by description, for when the snapshot is long; describe the element ('play button', 'search box'). Returns matching outline lines with refs.

    query: what you're looking for
    limit: how many matches at most
    """
    return await _b().find(query, limit)


async def browser_text(offset: int = 0, limit: int = 20000) -> dict:
    """Read the current page's text (what a person would read), from offset; total says how long it is.

    offset: where to start, in characters
    limit: how many characters
    """
    return await _b().text(offset, limit)


async def browser_click(ref: int, button: str = "left", clicks: int = 1, modifiers: str = "", why: str = "") -> dict:
    """Click an element from the snapshot. If nothing changed, take a screenshot before trying again; don't click the same thing three times.

    ref: the element's number
    button: left, right or middle
    clicks: 1, 2 (double click) or 3
    modifiers: keys held while clicking, e.g. cmd, shift, cmd+shift
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().click(ref, button, clicks, modifiers, why=why)


async def browser_click_at(x: float, y: float, button: str = "left", clicks: int = 1, modifiers: str = "",
                           why: str = "") -> dict:
    """Click at a point of the viewport, in CSS px (from a screenshot: image x,y divided by its scale). For what the snapshot doesn't list (canvases, players, maps, iframes' insides). If nothing changed, take a screenshot before trying again.

    x: from the left of the viewport
    y: from the top of the viewport
    button: left, right or middle
    clicks: 1, 2 (double click) or 3
    modifiers: keys held while clicking, e.g. cmd, shift
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().click_at(x, y, button, clicks, modifiers, why=why)


async def browser_hover(x: float | None = None, y: float | None = None, ref: int | None = None, why: str = "") -> dict:
    """Move the mouse over an element (ref) or a point (x, y in CSS px), e.g. to open a menu that opens on hover; returns the page after.

    x: from the left of the viewport
    y: from the top of the viewport
    ref: an element's number instead of a point
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().hover(x, y, ref, why=why)


async def browser_drag(x0: float, y0: float, x1: float, y1: float, why: str = "") -> dict:
    """Drag with the mouse from one point to another (CSS px of the viewport): sliders, maps, reordering.

    x0: start, from the left
    y0: start, from the top
    x1: end, from the left
    y1: end, from the top
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().drag(x0, y0, x1, y1, why=why)


async def browser_scroll(direction: str = "down", amount: int = 3, x: float | None = None, y: float | None = None,
                         ref: int | None = None, why: str = "") -> dict:
    """Scroll with the mouse wheel at a point (default: the middle of the viewport), which scrolls whatever is under it (a list, a chat pane), or bring an element (ref) into view. Returns the page, the scroll position and whether the page is at its end.

    direction: down, up, left or right
    amount: wheel notches (about 100 px each)
    x: where, from the left of the viewport
    y: where, from the top of the viewport
    ref: an element to scroll into view instead
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().scroll(direction, amount, x, y, ref, why=why)


async def browser_key(keys: str, repeat: int = 1, why: str = "") -> dict:
    """Press keys: space-separated chords such as "Escape", "Tab Tab Enter", "cmd+a Backspace", "ArrowDown", "shift+Tab", "PageDown". They go to whatever has focus.

    keys: the chords, in order
    repeat: how many times to press them all
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().key(keys, repeat, why=why)


async def browser_type(text: str, ref: int | None = None, submit: bool = False, why: str = "") -> dict:
    """Type text into an element from the snapshot, or without a ref into whatever has focus (e.g. after browser_click_at on a field). Not for credentials: use browser_fill_login.

    text: what to type
    ref: the element's number (omit to type where the focus is)
    submit: press Enter afterwards
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().type(ref, text, submit, why=why)


async def browser_select(ref: int, value: str, why: str = "") -> dict:
    """Pick an option of a <select> (a combobox in the snapshot) by its value or visible text; with no match, returns the options. Custom dropdowns are clicked open instead, their options then appear in the snapshot.

    ref: the select's number
    value: the option's text or value
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().select(ref, value, why=why)


async def browser_upload(paths: list[str], ref: int | None = None, why: str = "") -> dict:
    """Upload workspace files: into a file input (ref), or, after clicking a page's upload button, into the file chooser it opened (no ref).

    paths: workspace-relative paths of the files
    ref: the file input's number, if the snapshot lists it
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().upload(paths, ref, why=why)


async def browser_back(why: str = "") -> dict:
    """Go back to the previous page in this tab.

    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().back(why=why)


async def browser_forward(why: str = "") -> dict:
    """Go forward again in this tab.

    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().forward(why=why)


async def browser_reload(why: str = "") -> dict:
    """Reload the current page.

    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().reload(why=why)


async def browser_wait(seconds: float = 2, text: str = "") -> dict:
    """Wait for the page (up to 10 seconds), or until some text appears on it; returns the page.

    seconds: how long at most
    text: return as soon as the page shows this text
    """
    return await _b().wait(seconds, text)


async def browser_dialog(accept: bool = True, text: str = "") -> dict:
    """Answer a JavaScript dialog (alert, confirm, prompt) that blocks the page; tools say when one is open.

    accept: OK (true) or Cancel (false)
    text: what to type into a prompt
    """
    return await _b().dialog(accept, text)


async def browser_screenshot(scale: float = 1.0, region: list[int] | None = None, png: bool = False) -> dict:
    """Take a screenshot of the viewport (or a region of it, zoomed in); returns the image's path. x,y in the image divided by scale (plus origin, for a region) = the CSS px coordinates for browser_click_at and friends.

    scale: image pixels per CSS px (below 1 for a smaller image)
    region: [x0, y0, x1, y1] in CSS px of the viewport, to zoom in on
    png: PNG instead of JPEG
    """
    return await _b().screenshot(scale, region, png)


async def browser_fill_login(site: str) -> dict:
    """Fill the login form on the current page with credentials the human stored (you never see them, and you don't pick the fields). Navigate to the form first; afterwards click its sign-in button once. A form that asks for the email or username alone first: it fills that, you click Continue, and you call this again on the password page (and once more on a code page). Never retry a failed login. Needs request_login(site) approved.

    site: a configured site name
    """
    return await _b().fill_login(site)


async def browser_ask_human(reason: str, minutes: int = 10) -> dict:
    """When a step needs a person (a CAPTCHA, a 2FA prompt, a choice only they can make), ask them to do it in this browser. They see it live on their phone and hand it back; this waits for them, then returns done, cancelled or timeout (with their note, if any) and the page. Say exactly what they should do.

    reason: what the person should do, exactly
    minutes: how long to wait for them
    """
    return await _b().ask_human(reason, minutes)


async def browser_tabs() -> list:
    """List the open tabs: id, URL, title and which one is current."""
    return await _b().tabs()


async def browser_new_tab(url: str, why: str = "") -> dict:
    """Open a URL in a new tab and make it current.

    url: the address
    why: one line on why you're doing this (shown to whoever watches the browser)
    """
    return await _b().new_tab(url, why=why)


async def browser_switch_tab(tab_id: str) -> dict:
    """Make another tab current (see browser_tabs); returns its page.

    tab_id: the tab's id
    """
    return await _b().switch_tab(tab_id)


async def browser_close_tab(tab_id: str) -> dict:
    """Close a tab.

    tab_id: the tab's id
    """
    return await _b().close_tab(tab_id)


async def browser_close() -> dict:
    """End the browser session (signed-in sessions are kept, except for sensitive sites)."""
    return await _b().close()


TOOLS = (request_browser, request_login, request_site, browser_open, browser_snapshot, browser_find, browser_text,
         browser_click, browser_click_at, browser_hover, browser_drag, browser_scroll, browser_key, browser_type,
         browser_select, browser_upload, browser_back, browser_forward, browser_reload, browser_wait, browser_dialog,
         browser_screenshot, browser_fill_login, browser_ask_human, browser_tabs, browser_new_tab, browser_switch_tab,
         browser_close_tab, browser_close)
