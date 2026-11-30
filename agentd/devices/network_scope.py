"""What a skill's run may reach on the network: the ``[network]`` table a human approved.

    [network]
    connect = ["10.0.1.118:502"]          # a connection to host:port, its bytes as they are
    http = [{ url = "https://10.0.2.58:8971/api/amcrest/*", methods = ["GET"], login = true },
            { url = "http://10.0.2.34:8428/api/v1/query*" }]

- ``connect``: host:port, each one exactly (no wildcards): the run's connections there pass
  as they are, whatever they carry (a device's own protocol, like Modbus).
- ``http``: servers reached request by request: agentd's egress proxy reads each request and
  lets through the ones whose method (``methods``, default GET) and path (the URL's, an
  fnox-style glob: ``*`` within a segment, ``**`` across) are here; anything else there gets
  a 403. ``cert``: the sha256 of the server's own certificate, for an https server whose
  certificate no CA vouches for (a self-signed one). ``login = true``: its requests go signed
  in with the saved API login for that server (agentd.egress.SiteLogin, which the host hands
  :meth:`Network.egress`): agentd signs in on the host, and the run never sees the password
  or the session.

Nothing else is reachable, and nobody is asked: :meth:`Network.egress` is the run's
:class:`agentd.egress.Egress`, with no approver. :func:`report` reads its audit log back.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_KEYS = {"connect", "http"}
_HTTP_KEYS = {"url", "methods", "cert", "login"}
_CONNECT = re.compile(r"(?P<host>[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\]):(?P<port>\d{1,5})")


@dataclass(frozen=True)
class Network:
    connect: tuple[str, ...] = ()
    http: tuple[Any, ...] = ()    # agentd.egress.policy.Route
    signed: tuple[str, ...] = ()  # host:port of the routes that go signed in (login = true)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Network":
        from agentd.egress.policy import Route

        unknown = set(d) - _KEYS
        if unknown:
            raise ValueError(f"unknown keys in a skill's [network]: {sorted(unknown)} (it has: {sorted(_KEYS)})")
        connect = []
        for spec in d.get("connect") or []:
            m = _CONNECT.fullmatch(str(spec).strip())
            if not m or not 0 < int(m["port"]) < 65536:
                raise ValueError(f"[network] connect: {spec!r} isn't host:port (one host, one port)")
            connect.append(f"{m['host'].lower()}:{int(m['port'])}")
        http, signed = [], []
        for entry in d.get("http") or []:
            if not isinstance(entry, dict) or "url" not in entry or set(entry) - _HTTP_KEYS:
                raise ValueError(f"[network] http is a list of {{url, methods, cert, login}} ({entry!r})")
            if not isinstance(entry.get("login", False), bool):
                raise ValueError(f"[network] http: login is true or false ({entry!r})")
            route = Route.parse(entry["url"], entry.get("methods"), entry.get("cert"))
            if entry.get("login") and not route.tls:
                raise ValueError(f"[network] http: a login is for https ({entry['url']!r})")
            http.append(route)
            if entry.get("login") and f"{route.host}:{route.port}" not in signed:
                signed.append(f"{route.host}:{route.port}")
        if not connect and not http:
            raise ValueError("a skill's [network] says what it connects to or which requests it makes")
        return cls(tuple(connect), tuple(http), tuple(signed))

    def to_dict(self) -> dict[str, Any]:
        return {**({"connect": list(self.connect)} if self.connect else {}),
                **({"http": [{"url": f"{'https' if r.tls else 'http'}://{r.host}:{r.port}{r.paths[0]}",
                              "methods": list(r.methods), **({"cert": r.fingerprint} if r.fingerprint else {}),
                              **({"login": True} if f"{r.host}:{r.port}" in self.signed else {})}
                             for r in self.http]} if self.http else {})}

    def describe(self) -> list[str]:
        """What a run may reach, a line each, for the human approving it."""
        return ([f"Connect to {c} (anything it carries)" for c in self.connect]
                + [f"Send {r.describe()}" + (", signed in with its saved login" if f"{r.host}:{r.port}" in self.signed
                                              else "") for r in self.http])

    def egress(self, audit: Path, home: Path | None = None, logins: Any = (), **fnox: Any) -> Any:
        """The run's network: this and nothing else, nobody asked, every decision to ``audit``.
        ``logins``: the SiteLogins there are (or a function returning them), of which the run
        gets the ones its ``login = true`` servers need (LookupError for one that isn't
        there); ``fnox``: fnox_bin, fnox_cwd, fnox_profile, to read their secrets with."""
        from agentd.egress import Egress
        found = []
        for site in self.signed:
            host, _, port = site.rpartition(":")
            login = next((l for l in (logins() if callable(logins) else logins) if l.on(host, host, int(port))), None)
            if login is None:
                raise LookupError(f"there's no saved API login for {site} (login = true in [network] http)")
            found.append(login)
        return Egress(allow=self.connect, routes=self.http, fnox=bool(found), rules=False, secrets=(), logins=found,
                      approvals=None, audit=audit, home=home, **(fnox if found else {}))


def report(audit: Path) -> dict[str, Any]:
    """What a run's network did and what it was refused, from its egress audit log."""
    seen: dict[tuple[bool, str], int] = {}
    try:
        lines = audit.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        where = f"{e.get('host') or e.get('ip')}:{e.get('port')}" if e.get("port") else str(e.get("host"))
        if e.get("event") == "connect" and e.get("decision") in ("pass", "deny"):
            key = (e["decision"] == "pass", f"connect {where}")
        elif e.get("event") in ("request", "refused"):
            key = (e["event"] == "request", f"{e.get('method')} {e.get('host')}{e.get('path')}")
        elif e.get("event") in ("upstream_failed", "tls_failed"):
            key = (False, f"{where}: {e.get('error')}")
        else:
            continue
        if key in seen or len(seen) < 200:
            seen[key] = seen.get(key, 0) + 1
    did = [{"what": w[:200], "times": n} for (ok, w), n in seen.items() if ok]
    blocked = [{"what": w[:300], "times": n} for (ok, w), n in seen.items() if not ok]
    return {"actions": sum(x["times"] for x in did), "did": did, "blocked": blocked}
