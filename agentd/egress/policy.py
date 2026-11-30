"""What a sandbox's connections may do: fnox's secret rules plus agentd's allowlist.

Secret rules come from fnox's ``[proxy.rules]`` (the config files fnox itself
would load from the workspace, ``fnox config-files``)::

    [[proxy.rules]]
    secret = "GITHUB_TOKEN"
    domain = "api.github.com"
    header = "authorization"
    methods = ["GET"]            # default: any
    paths = ["/repos/me/**"]     # default: any
    placeholder = "ghp_000..."   # default: generated

A connection to a rule's domain on port 443 is intercepted (TLS terminated with
the session's CA) so the placeholder can be swapped for the real value in the
rule's header, for matching methods and paths only.

A site login (``Egress(logins=[SiteLogin(...)])``) is for a site whose API signs in with
a request, not a token: agentd makes that request itself, on the host, keeps the session
cookie it gets, and adds it to the sandbox's requests to that site (:class:`SiteLogin`).

The allowlist (``Egress(allow=[...])`` and grants) lets connections through
untouched: ``"pypi.org"`` (ports 443 and 80), ``"github.com:22"``,
``"*.githubusercontent.com"``, ``"10.0.2.58:8001"``. Everything else is
refused (or, with approvals on, asked about).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import secrets as _secrets
import string
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

DEFAULT_PORTS = (443, 80)


@dataclass(frozen=True)
class Grant:
    """The approval behind a policy entry: its id (None for an "always" rule
    saved in allow.toml by an earlier run) and decision."""
    decision: str                     # once | session | always
    approval: str | None = None
    expires: float | None = None      # time.time() it ends at (decided with a ttl)

    def live(self) -> bool:
        return self.expires is None or time.time() < self.expires


def _live(entry: "SecretRule | Allow") -> bool:
    return entry.grant is None or entry.grant.live()


@dataclass(frozen=True)
class SecretRule:
    secret: str
    domain: str
    header: str = "authorization"
    methods: tuple[str, ...] = ()     # empty: any
    paths: tuple[str, ...] = ()       # globs; empty: any
    placeholder: str | None = None
    port: int = 443                   # fnox rules are HTTPS on 443
    grant: Grant | None = field(default=None, compare=False)  # None: from the fnox config

    def matches(self, method: str, path: str) -> bool:
        if self.methods and method.upper() not in self.methods:
            return False
        path = path.split("?", 1)[0]
        return not self.paths or any(_glob(p, path) for p in self.paths)

    def summary(self) -> dict[str, Any]:
        return {"secret": self.secret, "host": self.domain, "header": self.header,
                "methods": list(self.methods), "paths": list(self.paths)}

    def describe(self) -> str:
        return (f"{self.secret} -> {self.domain} methods={','.join(self.methods) or '*'} "
                f"paths={','.join(self.paths) or '*'} header={self.header}")


def _glob(pattern: str, path: str) -> bool:
    """fnox-style path globs: ``**`` spans segments, ``*`` stays within one."""
    regex = re.escape(pattern).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace("\0", ".*")
    return re.fullmatch(regex, path) is not None


@dataclass(frozen=True)
class SiteLogin:
    """A site whose API a sandbox's programs use signed in, without the password or the session
    in the sandbox: on the first request there, agentd posts the login on the host (``path``,
    a JSON body of ``fields``: body field -> fnox secret name), keeps the cookies the answer
    sets, and adds them to the sandbox's requests to ``host:port`` that match ``methods`` and
    ``paths``. The site's own Set-Cookie for them never reaches the sandbox.

    ``username``: the secret (one of ``fields``) that's a name, not a secret: responses aren't
    scrubbed of its value. ``cookies``: the cookie names kept (empty: every one the login
    sets). ``fingerprint``: the SHA-256 of the server's certificate, for a server with a
    self-signed one: that certificate is expected, exactly, instead of one a CA signed.
    HTTPS only; HTTP/1.1 toward the site."""
    host: str                                   # a name or an IP literal, lowercase
    port: int = 443
    path: str = "/login"
    fields: tuple[tuple[str, str], ...] = ()    # (body field, secret name)
    username: str | None = None
    form: bool = False                          # the body is a form, not JSON
    headers: tuple[tuple[str, str], ...] = ()   # extra headers on the login request
    cookies: tuple[str, ...] = ()
    methods: tuple[str, ...] = ()               # empty: any
    paths: tuple[str, ...] = ()                 # globs; empty: any
    fingerprint: str | None = None              # hex, lowercase

    @property
    def site(self) -> str:
        return self.host if self.port == 443 else f"{self.host}:{self.port}"

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(name for _field, name in self.fields))

    def on(self, host: str | None, ip: str, port: int) -> bool:
        return port == self.port and self.host in ((host or "").lower(), ip.lower())

    def matches(self, method: str, path: str) -> bool:
        if self.methods and method.upper() not in self.methods:
            return False
        path = path.split("?", 1)[0]
        return not self.paths or any(_glob(p, path) for p in self.paths)

    def body(self, values: dict[str, str]) -> tuple[bytes, str]:
        """The login request's body and content type, with the secrets' ``values``."""
        data = {f: values[name] for f, name in self.fields}
        if self.form:
            from urllib.parse import urlencode
            return urlencode(data).encode(), "application/x-www-form-urlencoded"
        return json.dumps(data).encode(), "application/json"

    def summary(self) -> dict[str, Any]:
        return {"site": self.site, "methods": list(self.methods) or ["*"], "paths": list(self.paths) or ["*"]}

    @classmethod
    def from_login(cls, login: dict[str, Any]) -> "SiteLogin | None":
        """From a browser login (``{url, username, password, totp}``: secret names) with an
        ``api`` table saying how a program signs in there, or None without one::

            url = "https://10.0.2.58:8971/login"
            username = "NVR_USERNAME"
            password = "NVR_PASSWORD"
            [api]
            login = "/api/login"                               # POSTed, on url's host and port
            json = { user = "username", password = "password" }  # body field = which of the login's secrets
            methods = ["GET"]                                  # the requests signed in; default any
            fingerprint = "sha256:ab12..."                     # a self-signed server's certificate

        Also ``form`` (instead of ``json``), ``headers``, ``cookies`` (or ``cookie``), ``paths``."""
        api = login.get("api")
        if not isinstance(api, dict):
            return None
        url = urlsplit(str(login.get("url") or ""))
        if url.scheme != "https" or not url.hostname:
            raise ValueError(f"an API login needs an https url ({login.get('url')!r})")
        unknown = set(api) - {"login", "json", "form", "headers", "cookies", "cookie", "methods", "paths",
                              "fingerprint"}
        if unknown:
            raise ValueError(f"unknown keys in an API login: {sorted(unknown)}")
        body = api.get("json") or api.get("form")
        if not isinstance(body, dict) or not body or ("json" in api and "form" in api):
            raise ValueError("an API login says what its request sends: json = {...} or form = {...}")
        fields = []
        for name, which in body.items():
            if which not in ("username", "password", "totp") or not login.get(which):
                raise ValueError(f"{name} = {which!r}: the login's username, password or totp")
            fields.append((str(name), str(login[which])))
        path = str(api.get("login") or "")
        if not path.startswith("/"):
            raise ValueError(f"login is the path the request goes to ({path!r})")
        fingerprint = str(api.get("fingerprint") or "").lower().removeprefix("sha256:").replace(":", "")
        if fingerprint and not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("fingerprint is the SHA-256 of the server's certificate, in hex")
        cookies = api.get("cookies") or ([api["cookie"]] if api.get("cookie") else [])
        return cls(host=url.hostname.lower(), port=url.port or 443, path=path, fields=tuple(fields),
                   username=str(login["username"]) if login.get("username") else None, form="form" in api,
                   headers=tuple((str(k), str(v)) for k, v in (api.get("headers") or {}).items()),
                   cookies=tuple(str(c) for c in cookies),
                   methods=tuple(str(m).upper() for m in api.get("methods") or [] if m != "*"),
                   paths=tuple(str(p) for p in api.get("paths") or [] if p not in ("*", "/**")),
                   fingerprint=fingerprint or None)


@dataclass(frozen=True)
class Allow:
    host: str                 # exact name, "*.suffix", or an IP literal
    ports: tuple[int, ...]    # ports allowed
    grant: Grant | None = field(default=None, compare=False)  # None: from Egress(allow=...)

    @classmethod
    def parse(cls, spec: str, grant: Grant | None = None) -> "Allow":
        host, _, port = spec.rpartition(":") if spec.count(":") == 1 else (spec, "", "")
        if not port:
            return cls(spec.lower(), DEFAULT_PORTS, grant)
        return cls(host.lower(), (int(port),), grant)

    def summary(self) -> dict[str, Any]:
        return {"host": self.host, "ports": list(self.ports)}

    def matches(self, host: str | None, ip: str, port: int) -> bool:
        if port not in self.ports:
            return False
        names = [n for n in (host, ip) if n]
        return any(fnmatch.fnmatchcase(n.lower(), self.host) for n in names)


_URL = re.compile(r"(?P<scheme>https?)://(?P<host>[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\])(?::(?P<port>\d{1,5}))?"
                  r"(?P<path>/[^?#\s]*)")
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


@dataclass(frozen=True)
class Route:
    """HTTP(S) requests a sandbox may make to one server, each checked by its method and path
    (the proxy reads them: anything else there gets a 403). ``url``'s path is an fnox-style
    glob (``*`` within a segment, ``**`` across them); the query string isn't looked at.
    ``fingerprint``: the sha256 of the server's own certificate (a self-signed one), which it
    must present instead of one a CA vouches for.

        Route.parse("https://10.0.2.58:8971/api/amcrest/*", ["GET"], fingerprint="ab12…")
    """
    host: str
    port: int
    tls: bool
    paths: tuple[str, ...]
    methods: tuple[str, ...] = ("GET",)
    fingerprint: str | None = None

    @classmethod
    def parse(cls, url: str, methods: Any = None, fingerprint: str | None = None) -> "Route":
        m = _URL.fullmatch(str(url).strip())
        if not m:
            raise ValueError(f"{url!r} isn't an http(s)://host[:port]/path URL")
        if any(part in (".", "..") for part in m["path"].split("/")):
            raise ValueError(f"{url!r}: a path with . or .. segments")
        methods = tuple(str(x).upper() for x in (methods or ["GET"]))
        if not methods or set(methods) - _METHODS:
            raise ValueError(f"{url!r}: methods are some of {sorted(_METHODS)}")
        if fingerprint is not None:
            fingerprint = str(fingerprint).lower().replace(":", "")
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise ValueError(f"{url!r}: cert is the sha256 of the server's certificate (64 hex digits)")
            if m["scheme"] != "https":
                raise ValueError(f"{url!r}: cert is for https")
        tls = m["scheme"] == "https"
        return cls(m["host"].strip("[]").lower(), int(m["port"] or (443 if tls else 80)), tls, (m["path"],),
                   methods, fingerprint)

    def on(self, host: str | None, ip: str, port: int) -> bool:
        return port == self.port and any(n and n.lower() == self.host for n in (host, ip))

    def matches(self, method: str, path: str) -> bool:
        """``method path`` (a request's target) is one of these. A target with an escaped or
        dot segment, or that isn't a plain path, never is (a server could read it otherwise)."""
        path = path.split("?", 1)[0]
        if method.upper() not in self.methods or not path.startswith("/") or "\\" in path or "%" in path:
            return False
        if any(part in (".", "..") for part in path.split("/")):
            return False
        return any(_glob(p, path) for p in self.paths)

    def describe(self) -> str:
        url = f"{'https' if self.tls else 'http'}://{self.host}:{self.port}{','.join(self.paths)}"
        return f"{','.join(self.methods)} {url}" + (f" (certificate {self.fingerprint[:12]})" if self.fingerprint else "")

    def summary(self) -> dict[str, Any]:
        return {"host": self.host, "port": self.port, "tls": self.tls, "methods": list(self.methods),
                "paths": list(self.paths), **({"cert": self.fingerprint} if self.fingerprint else {})}


@dataclass
class Policy:
    rules: list[SecretRule] = field(default_factory=list)
    allows: list[Allow] = field(default_factory=list)
    # Single-use grants ("once" decided while nothing was held): gone once used.
    once_rules: list[SecretRule] = field(default_factory=list)
    once_allows: list[Allow] = field(default_factory=list)
    logins: Any = ()                  # SiteLogins, or a function returning the ones there are now
    routes: list[Route] = field(default_factory=list)  # servers reached request by request

    def routes_for(self, host: str | None, ip: str, port: int) -> list[Route]:
        return [r for r in self.routes if r.on(host, ip, port)]

    def site_logins(self) -> list[SiteLogin]:
        return list(self.logins() if callable(self.logins) else self.logins)

    def login_for(self, host: str | None, ip: str, port: int) -> SiteLogin | None:
        return next((l for l in self.site_logins() if l.on(host, ip, port)), None)

    def rules_for(self, host: str | None, port: int | None = None) -> list[SecretRule]:
        return [r for r in self.rules + self.once_rules
                if host and r.domain == host.lower() and (port is None or r.port == port) and _live(r)]

    def use(self, rule: SecretRule) -> None:
        """A rule was used to send its secret: a single-use one is spent."""
        for i, r in enumerate(self.once_rules):
            if r is rule:
                del self.once_rules[i]
                return

    def drop(self, approval_id: str) -> None:
        """Forget every entry an approval granted (it was revoked)."""
        for entries in (self.rules, self.allows, self.once_rules, self.once_allows):
            entries[:] = [e for e in entries if e.grant is None or e.grant.approval != approval_id]

    def connect(self, host: str | None, ip: str, port: int) -> str:
        """"intercept" | "pass" | "deny" for a new connection."""
        return self.match(host, ip, port)[0]

    def match(self, host: str | None, ip: str, port: int) -> tuple[str, Allow | SecretRule | None]:
        """connect()'s decision and the entry behind it when that's a grant (an
        approval's): the Allow, or for "intercept", a rule when only granted rules
        and allowances reach the host."""
        rules = self.rules_for(host, port)
        if rules:
            granted = all(r.grant for r in rules) and not any(
                a.grant is None and a.matches(host, ip, port) for a in self.allows)
            return "intercept", rules[0] if granted else None
        if self.login_for(host, ip, port) is not None or self.routes_for(host, ip, port):
            return "intercept", None
        for a in self.allows:
            if a.matches(host, ip, port) and _live(a):
                return "pass", a
        for i, a in enumerate(self.once_allows):
            if a.matches(host, ip, port) and _live(a):
                del self.once_allows[i]
                return "pass", a
        return "deny", None


# --------------------------------------------------------------------------- #
# fnox
# --------------------------------------------------------------------------- #

def fnox_config_files(cwd: Path, *, fnox: str = "fnox", profile: str | None = None) -> list[Path]:
    """The config files fnox would load from ``cwd`` (its own discovery)."""
    from agentd import fnox as _fnox

    return _fnox.config_files(cwd, fnox=fnox, profile=profile)


def load_rules(files: list[Path]) -> list[SecretRule]:
    """``[[proxy.rules]]`` from fnox config files (all of them, in order)."""
    rules: list[SecretRule] = []
    for path in files:
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for r in (data.get("proxy") or {}).get("rules") or []:
            if not r.get("secret") or not r.get("domain"):
                continue
            rules.append(SecretRule(
                secret=r["secret"], domain=str(r["domain"]).lower(),
                header=str(r.get("header", "authorization")).lower(),
                methods=tuple(m.upper() for m in r.get("methods") or [] if m != "*"),
                paths=tuple(p for p in r.get("paths") or [] if p not in ("*", "/**")),
                placeholder=r.get("placeholder"),
            ))
    return rules


def load_secret_names(files: list[Path], profile: str | None = None) -> dict[str, str]:
    """``{name: description}`` of the secrets fnox config files define (top-level
    ``[secrets]`` plus the profile's), read from the files: no values, no providers."""
    profiles = [p.strip() for p in (profile or os.environ.get("FNOX_PROFILE") or "").split(",") if p.strip()]
    names: dict[str, str] = {}
    for path in files:
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, ValueError):
            continue
        tables = [data.get("secrets") or {}]
        tables += [((data.get("profiles") or {}).get(p) or {}).get("secrets") or {} for p in profiles]
        for table in tables:
            for name, spec in table.items():
                desc = spec.get("description") if isinstance(spec, dict) else None
                names[name] = str(desc or names.get(name) or "")
    return names


def fnox_get(name: str, cwd: Path, *, fnox: str = "fnox", profile: str | None = None) -> str:
    """One secret's value, from fnox on the host (no prompts; :class:`agentd.fnox.SecretMissing` if locked)."""
    from agentd import fnox as _fnox

    return _fnox.get(name, cwd, fnox=fnox, profile=profile)


def make_placeholder(value: str) -> str:
    """Same length as ``value``, keeping a short type prefix such as ``ghp_``
    (so SDKs that check the format accept it, and scrubbing never changes a
    response's length)."""
    m = re.match(r"^[A-Za-z]{2,8}[_-]", value)
    prefix = m.group(0) if m else ""
    alphabet = string.ascii_letters + string.digits
    body = "".join(_secrets.choice(alphabet) for _ in range(max(len(value) - len(prefix), 8)))
    return (prefix + body)[: max(len(value), len(prefix) + 8)]


def opaque_placeholder() -> str:
    """A placeholder for a secret not read yet (its format unknown)."""
    alphabet = string.ascii_letters + string.digits
    return "agentd_ph_" + "".join(_secrets.choice(alphabet) for _ in range(24))


def rules_summary(rules: list[SecretRule]) -> list[dict[str, Any]]:
    return [{"secret": r.secret, "domain": r.domain, "header": r.header, "methods": list(r.methods) or ["*"],
             "paths": list(r.paths) or ["*"]} for r in rules]
