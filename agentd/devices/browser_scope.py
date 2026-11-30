"""What a narrow browser session may do (:meth:`agentd.devices.browser.Browser.scoped`): the
requests it may make, by host, method and path; the one login it may use; how many pages
and minutes it gets.

    scope = Scope.from_dict({
        "login": "www.example.com", "pages": 20, "minutes": 5,
        "allow": [{"host": "*.example.com"},                                           # GET anything
                  {"host": "www.example.com", "methods": ["POST"], "paths": ["/search"]}]})
    session = browser.scoped(scope)    # its own Chrome, on a clone of the same base profile
    await session.open("https://www.example.com/")
    ...
    await session.close()
    session.scope_report()             # the requests it made, and the ones held back

For a deterministic browser workflow a human approved once, by its scope: whatever drives
the session (a script, a page it lands on) can't do more than the rules say. A scoped
session asks nobody for anything (no lease, no site or host approvals): a request no rule
allows fails, and is listed in the report so the scope can be fixed and approved again.

A rule:

  * ``host``: a hostname, or ``*.`` and one for its subdomains (``example.com`` and
    ``*.example.com`` are two rules), so a scope always names its sites. Without a port:
    https on 443 only. ``host:port``: that port, http or https.
  * ``methods``: default ``["GET"]``. GET covers HEAD; a CORS preflight (OPTIONS) is allowed
    wherever some method is.
  * ``paths``: shell patterns on the URL's path (``*`` crosses ``/``), default ``["/*"]``.
    The query string isn't matched.

No WebSockets in a scoped session (the gate sees a request, not what a socket carries
after it): its pages and worker scripts arrive with a policy that has Chrome refuse to open
one, and a session that opens one all the same ends there.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_PORTS = {"https": 443, "http": 80}


@dataclass(frozen=True)
class Rule:
    host: str                               # "example.com" | "*.example.com", lowercase, no port
    port: int | None = None                 # None: https on 443
    methods: tuple[str, ...] = ("GET",)
    paths: tuple[str, ...] = ("/*",)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Rule":
        unknown = set(d) - {"host", "methods", "paths"}
        if unknown:
            raise ValueError(f"unknown keys in a scope rule: {sorted(unknown)}")
        host, _, port = str(d.get("host") or "").strip().lower().partition(":")
        name = host[2:] if host.startswith("*.") else host
        if not name or any(c in name for c in "*?[]/@ "):
            raise ValueError(f"a scope rule's host is a hostname, or *. and one ({d.get('host')!r})")
        if port and not (port.isdigit() and 0 < int(port) < 65536):
            raise ValueError(f"bad port in {d.get('host')!r}")
        methods = tuple(str(m).upper() for m in d.get("methods") or ("GET",))
        if set(methods) - set(METHODS):
            raise ValueError(f"unknown methods {sorted(set(methods) - set(METHODS))} for {host}")
        paths = tuple(str(p) for p in d.get("paths") or ("/*",))
        if not all(p.startswith("/") for p in paths):
            raise ValueError(f"paths start with / ({list(paths)} for {host})")
        return cls(host, int(port) if port else None, methods, paths)

    def to_dict(self) -> dict[str, Any]:
        return {"host": self.host + (f":{self.port}" if self.port else ""), "methods": list(self.methods),
                "paths": list(self.paths)}

    def on_host(self, host: str) -> bool:
        return fnmatch.fnmatchcase(host, self.host)

    def covers(self, scheme: str, host: str, port: int, path: str) -> bool:
        if not self.on_host(host):
            return False
        if (port != self.port) if self.port else (scheme, port) != ("https", 443):
            return False
        return any(fnmatch.fnmatchcase(path, p) for p in self.paths)

    def lets(self, method: str) -> bool:
        return method in self.methods or method == "OPTIONS" or (method == "HEAD" and "GET" in self.methods)


@dataclass(frozen=True)
class Scope:
    rules: tuple[Rule, ...]
    login: str | None = None      # the one configured login the session may fill
    pages: int | None = None      # pages the session may open (top-level loads), all told
    minutes: float | None = None  # how long it may run, from its first use

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Scope":
        unknown = set(d) - {"allow", "login", "pages", "minutes"}
        if unknown:
            raise ValueError(f"unknown keys in a scope: {sorted(unknown)}")
        rules = tuple(Rule.from_dict(r) for r in d.get("allow") or ())
        if not rules:
            raise ValueError("a scope allows something: allow = [{host = ...}]")
        for key in ("pages", "minutes"):
            if d.get(key) is not None and not d[key] > 0:
                raise ValueError(f"{key} is a positive number")
        return cls(rules, d.get("login") or None, d.get("pages"), d.get("minutes"))

    def to_dict(self) -> dict[str, Any]:
        return {"allow": [r.to_dict() for r in self.rules],
                **{k: v for k in ("login", "pages", "minutes") if (v := getattr(self, k)) is not None}}

    def describe(self) -> list[str]:
        """What it allows, a line each, for the human approving it."""
        limits = [f"{self.pages} pages"] * (self.pages is not None) + \
                 [f"{self.minutes:g} min"] * (self.minutes is not None)
        return [*(f"the browser: {', '.join(r.methods)} {', '.join(r.paths)} on {r.to_dict()['host']}"
                  for r in self.rules),
                *([f"sign in with the saved login for {self.login}"] if self.login else []),
                *([f"at most {', '.join(limits)}"] if limits else [])]

    def allows(self, method: str, url: str) -> bool:
        parts = urlsplit(url)
        try:
            port = parts.port or _PORTS.get(parts.scheme)
        except ValueError:
            return False
        host = (parts.hostname or "").lower()
        if not host or port is None:
            return False
        return any(r.covers(parts.scheme, host, port, parts.path or "/") and r.lets(method.upper())
                   for r in self.rules)

    def reaches(self, host: str) -> bool:
        """Whether any rule is about ``host`` (what the proxy, which sees only hosts, can check)."""
        return any(r.on_host(host.lower()) for r in self.rules)
