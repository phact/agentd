"""
Egress (agentd.egress): policy and fnox rules, placeholders, the scrubber,
the per-session CA, and the proxy end to end on the host (a stand-in for
agentd-net, a local HTTPS upstream): injection, refusal, scrubbing,
keep-alive, large and chunked bodies, pass-through and denial. With
AGENTD_LIVE=1, real sandboxes (native libkrun and Colima) reaching real
services through it.
"""
import asyncio
import json
import os
import shutil
import ssl
import tempfile
from pathlib import Path

import pytest

from agentd.egress import policy as pol
from agentd.egress import proxy as px
from agentd.egress.ca import SessionCA
from agentd.egress.policy import Allow, Policy, Route, SecretRule, SiteLogin
from agentd.egress.proxy import EgressProxy, Refused, Scrubber

REAL = "tok_REALSECRETxyz1234567890abcdef"


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #

def test_rules_and_allows():
    r = SecretRule("GH", "api.github.com", methods=("GET",), paths=("/repos/me/**",))
    assert r.matches("get", "/repos/me/app/pulls?state=open") and not r.matches("POST", "/repos/me/app")
    assert not r.matches("GET", "/repos/other/app")
    assert SecretRule("X", "h", paths=("/v1/*/items",)).matches("GET", "/v1/a/items")
    assert not SecretRule("X", "h", paths=("/v1/*/items",)).matches("GET", "/v1/a/b/items"), "* stays in a segment"
    a = Allow.parse("pypi.org")
    assert a.ports == (443, 80) and a.matches("pypi.org", "10.212.0.1", 443) and not a.matches("pypi.org", "", 22)
    assert Allow.parse("github.com:22").matches("github.com", "", 22)
    assert Allow.parse("*.example.com").matches("a.example.com", "", 443)
    assert Allow.parse("10.0.2.58:8001").matches(None, "10.0.2.58", 8001)
    p = Policy(rules=[r], allows=[a])
    assert p.connect("api.github.com", "", 443) == "intercept"
    assert p.connect("pypi.org", "", 443) == "pass"
    assert p.connect("evil.com", "", 443) == "deny" and p.connect(None, "1.2.3.4", 443) == "deny"


def test_fnox_rules_and_grants(tmp_path):
    cfg = tmp_path / "fnox.toml"
    cfg.write_text('[[proxy.rules]]\nsecret = "GH"\ndomain = "API.github.com"\nmethods = ["get"]\npaths = ["/**"]\n'
                   '[[proxy.rules]]\nsecret = "NPM"\ndomain = "registry.npmjs.org"\nheader = "Authorization"\n')
    rules = pol.load_rules([cfg])
    assert rules[0] == SecretRule("GH", "api.github.com", "authorization", ("GET",), ())
    assert rules[1].header == "authorization" and rules[1].methods == ()


def test_placeholders():
    ph = pol.make_placeholder("ghp_" + "a" * 36)
    assert ph.startswith("ghp_") and len(ph) == 40 and ph != "ghp_" + "a" * 36
    assert len(pol.make_placeholder("short")) >= 8


@pytest.mark.skipif(shutil.which("fnox") is None, reason="needs fnox")
def test_fnox_discovery_and_get(tmp_path):
    (tmp_path / "fnox.toml").write_text('[providers.plain]\ntype = "plain"\n[secrets]\n'
                                        'T = { provider = "plain", value = "v4lue", env = false }\n'
                                        '[[proxy.rules]]\nsecret = "T"\ndomain = "example.com"\n')
    files = pol.fnox_config_files(tmp_path)
    assert (tmp_path / "fnox.toml").resolve() in [f.resolve() for f in files]
    assert pol.fnox_get("T", tmp_path) == "v4lue"
    with pytest.raises(RuntimeError):
        pol.fnox_get("MISSING", tmp_path)


def test_secret_names_from_fnox_config(tmp_path, monkeypatch):
    monkeypatch.delenv("FNOX_PROFILE", raising=False)
    cfg = tmp_path / "fnox.toml"
    cfg.write_text('[providers.plain]\ntype = "plain"\n[secrets]\n'
                   'GH = { provider = "plain", value = "ghp_x", description = "GitHub PAT" }\n'
                   'DB = { provider = "plain", value = "pw" }\n'
                   '[profiles.work.secrets]\nWORK = { provider = "plain", value = "w", description = "work" }\n')
    assert pol.load_secret_names([cfg]) == {"GH": "GitHub PAT", "DB": ""}
    assert pol.load_secret_names([cfg], "work") == {"GH": "GitHub PAT", "DB": "", "WORK": "work"}
    ph = pol.opaque_placeholder()
    assert ph.startswith("agentd_ph_") and len(ph) == 34 and ph != pol.opaque_placeholder()


def test_scrubber_across_chunks():
    s = Scrubber({b"SECRET": b"######"})
    out = b"".join(s.feed(c) for c in [b"xxSEC", b"RE", b"Tyy SE", b"CRET"]) + s.flush()
    assert out == b"xx######yy ######"
    assert Scrubber({}).feed(b"abc") == b"abc"


# --------------------------------------------------------------------------- #
# The proxy on the host, against a local HTTPS upstream
# --------------------------------------------------------------------------- #

class Guest:
    """What agentd-net does: header, wait for the accept byte, then bytes."""

    def __init__(self, sock: Path, ca_pem: bytes):
        self.sock, self.ca_pem = sock, ca_pem

    async def connect(self, host, port, tls=True, alpn=("http/1.1",)):
        reader, writer = await asyncio.open_unix_connection(str(self.sock))
        writer.write(json.dumps({"v": 1, "src": "10.211.0.2:1", "dst": "10.212.0.1", "port": port,
                                 "host": host}).encode() + b"\n")
        accept = await reader.read(1)
        if accept != b"\x01":
            writer.close()
            return None
        if not tls:
            return reader, writer
        ctx = ssl.create_default_context(cadata=self.ca_pem.decode())
        ctx.set_alpn_protocols(list(alpn))
        protocol = writer.transport.get_protocol()
        transport = await asyncio.get_running_loop().start_tls(writer.transport, protocol, ctx, server_hostname=host)
        tls_writer = asyncio.StreamWriter(transport, protocol, reader, asyncio.get_running_loop())
        tls_writer._plain = writer  # see agentd.egress.proxy._start_tls_server
        if hasattr(protocol, "_replace_writer"):
            protocol._replace_writer(tls_writer)
        return reader, tls_writer


async def _upstream(seen: list):
    """A local HTTPS server (cert for "localhost" from a test CA) that echoes headers."""
    from aiohttp import web

    test_ca = SessionCA("test upstream CA")

    async def echo(request):
        body = await request.read()
        seen.append({"auth": request.headers.get("authorization"), "path": request.path, "len": len(body),
                     "accept_encoding": request.headers.get("accept-encoding")})
        if request.path == "/chunked":
            resp = web.StreamResponse()
            resp.enable_chunked_encoding()
            await resp.prepare(request)
            for part in (b"start ", REAL.encode()[:7], REAL.encode()[7:], b" end"):
                await resp.write(part)
            await resp.write_eof()
            return resp
        return web.json_response({"you_sent": request.headers.get("authorization"), "len": len(body)},
                                 headers={"x-echo": request.headers.get("authorization", "")})

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=test_ca.server_context("localhost", ("http/1.1",)))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, test_ca


async def _request(reader, writer, method, path, headers=b"", body=b""):
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n".encode() + headers
                 + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    length = None
    chunked = b"transfer-encoding: chunked" in head.lower()
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    if chunked:
        data = b""
        while True:
            size = int((await reader.readuntil(b"\r\n")).strip(), 16)
            chunk = await reader.readexactly(size + 2)
            if size == 0:
                break
            data += chunk[:-2]
        return head, data
    return head, await reader.readexactly(length or 0)


def test_proxy_injects_refuses_scrubs_and_streams(monkeypatch, tmp_path):
    async def main():
        seen = []
        runner, port, test_ca = await _upstream(seen)
        monkeypatch.setattr(px, "_UPSTREAM_CA", test_ca.pem.decode())
        monkeypatch.setattr(px, "_LOCAL_UPSTREAMS", True)
        sock = Path(tempfile.mkdtemp(dir="/tmp", prefix="eg-")) / "streams.sock"
        ph = pol.make_placeholder(REAL)
        rules = [SecretRule("TOKEN", "localhost", methods=("GET", "PUT"), paths=("/ok/**",), port=port)]
        ca = SessionCA()
        proxy = EgressProxy(sock, Policy(rules=rules, allows=[Allow.parse(f"localhost:{port + 1}")]),
                            secrets={"TOKEN": REAL}, placeholders={"TOKEN": ph}, ca=ca,
                            audit_path=tmp_path / "audit.jsonl", session="t")
        await proxy.start()
        try:
            guest = Guest(sock, ca.pem)
            reader, writer = await guest.connect("localhost", port)
            auth = f"Authorization: Bearer {ph}\r\n".encode()
            head, body = await _request(reader, writer, "GET", "/ok/a", auth)
            assert b"200" in head.split(b"\r\n")[0]
            assert seen[-1]["auth"] == f"Bearer {REAL}", "the real value reached the server"
            assert seen[-1]["accept_encoding"] == "identity"
            assert REAL.encode() not in head + body and ph.encode() in body, "echoes are scrubbed back"
            # keep-alive: a second request on the same connection, with a 5 MB body
            big = os.urandom(5 * 1024 * 1024)
            head, body = await _request(reader, writer, "PUT", "/ok/big", auth, big)
            assert seen[-1]["len"] == len(big) and json.loads(body)["len"] == len(big)
            # wrong path: refused, connection closed
            head, body = await _request(reader, writer, "GET", "/nope", auth)
            assert b"403" in head.split(b"\r\n")[0]
            err = json.loads(body)["error"]
            assert err["secret"] == "TOKEN" and err["path"] == "/nope" and "TOKEN -> localhost" in err["rules"][0]
            writer.close()

            # no placeholder: passes through untouched
            reader, writer = await guest.connect("localhost", port)
            head, body = await _request(reader, writer, "GET", "/anything", b"Authorization: Bearer mine\r\n")
            assert seen[-1]["auth"] == "Bearer mine"
            writer.close()

            # denied: HTTPS gets a 403 saying why; other ports are closed before any byte flows
            reader, writer = await guest.connect("evil.example", 443)
            head, body = await _request(reader, writer, "GET", "/", b"")
            assert b"403" in head.split(b"\r\n")[0] and "isn't allowed" in json.loads(body)["error"]["message"]
            writer.close()
            assert await guest.connect("evil.example", 5432, tls=False) is None
            audit = [json.loads(l) for l in (tmp_path / "audit.jsonl").read_text().splitlines()]
            assert {"event": "refused", "secret": "TOKEN"}.items() <= next(a for a in audit if a["event"] == "refused").items()
            assert any(a["event"] == "connect" and a["decision"] == "deny" for a in audit)
            assert all(REAL not in json.dumps(a) for a in audit), "the audit log never holds secrets"
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


def test_proxy_scrubs_chunked_split_secrets(monkeypatch, tmp_path):
    async def main():
        seen = []
        runner, port, test_ca = await _upstream(seen)
        monkeypatch.setattr(px, "_UPSTREAM_CA", test_ca.pem.decode())
        monkeypatch.setattr(px, "_LOCAL_UPSTREAMS", True)
        sock = Path(tempfile.mkdtemp(dir="/tmp", prefix="eg-")) / "streams.sock"
        ph = pol.make_placeholder(REAL)
        ca = SessionCA()
        proxy = EgressProxy(sock, Policy(rules=[SecretRule("TOKEN", "localhost", port=port)]),
                            secrets={"TOKEN": REAL}, placeholders={"TOKEN": ph}, ca=ca)
        await proxy.start()
        try:
            reader, writer = await Guest(sock, ca.pem).connect("localhost", port)
            head, body = await _request(reader, writer, "GET", "/chunked", f"Authorization: {ph}\r\n".encode())
            assert body == b"start " + ph.encode() + b" end"
            writer.close()
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


# --------------------------------------------------------------------------- #
# Site logins
# --------------------------------------------------------------------------- #

def test_site_login_from_a_browser_login():
    login = {"url": "https://10.0.2.58:8971/login", "username": "NVR_USER", "password": "NVR_PASS",
             "api": {"login": "/api/login", "json": {"user": "username", "password": "password"},
                     "cookie": "nvr_token", "methods": ["get"], "fingerprint": "SHA256:" + "AB" * 32}}
    site = SiteLogin.from_login(login)
    assert (site.host, site.port, site.site, site.path) == ("10.0.2.58", 8971, "10.0.2.58:8971", "/api/login")
    assert site.fields == (("user", "NVR_USER"), ("password", "NVR_PASS")) and site.username == "NVR_USER"
    assert site.secrets == ("NVR_USER", "NVR_PASS") and site.cookies == ("nvr_token",)
    assert site.fingerprint == "ab" * 32 and site.methods == ("GET",)
    assert site.matches("GET", "/api/config?x=1") and not site.matches("POST", "/api/config")
    assert json.loads(site.body({"NVR_USER": "admin", "NVR_PASS": "pw"})[0]) == {"user": "admin", "password": "pw"}
    assert SiteLogin.from_login({"url": "https://example.com/", "password": "P"}) is None
    for bad in ({"login": "/l", "json": {"user": "email"}},            # not one of the login's secrets
                {"login": "/l", "json": {"code": "totp"}},              # the login has no totp
                {"login": "l", "json": {"user": "username"}},           # not a path
                {"login": "/l"},                                        # nothing to send
                {"login": "/l", "json": {"user": "username"}, "fingerprint": "abc"},
                {"login": "/l", "json": {"user": "username"}, "nope": 1}):
        with pytest.raises(ValueError):
            SiteLogin.from_login({**login, "api": bad})
    with pytest.raises(ValueError):
        SiteLogin.from_login({**login, "url": "http://10.0.2.58:5000/"})

    policy = Policy(logins=lambda: [site])
    assert policy.connect(None, "10.0.2.58", 8971) == "intercept"
    assert policy.connect(None, "10.0.2.58", 443) == "deny" and policy.connect(None, "10.0.2.59", 8971) == "deny"


async def _nvr(seen: list, password: str):
    """A local HTTPS server with a self-signed certificate that signs in with a JSON POST and a cookie."""
    from aiohttp import web

    state = {"session": 0, "logins": 0}

    async def login(request):
        body = await request.json()
        state["logins"] += 1
        seen.append({"path": request.path, "csrf": request.headers.get("x-csrf-token")})
        if body != {"user": "admin", "password": password}:
            return web.json_response({"message": "Login failed"}, status=401)
        state["session"] += 1
        resp = web.json_response({"ok": True})
        resp.set_cookie("nvr_token", f"jwt-{state['session']}-{'x' * 30}", httponly=True, max_age=3600)
        resp.set_cookie("theme", "dark")
        return resp

    async def api(request):
        token = request.cookies.get("nvr_token")
        seen.append({"path": request.path, "method": request.method, "cookie": request.headers.get("cookie")})
        if token != f"jwt-{state['session']}-{'x' * 30}" or request.method != "GET":
            return web.json_response({"message": "Unauthorized"}, status=401)
        resp = web.json_response({"user": "admin", "your_token": token, "password_hint": password})
        if request.path == "/api/refresh":  # the site renews the session on its own
            state["session"] += 1
            resp.set_cookie("nvr_token", f"jwt-{state['session']}-{'x' * 30}", httponly=True, max_age=3600)
            resp.set_cookie("seen_tour", "1")
        return resp

    app = web.Application()
    app.router.add_post("/api/login", login)
    app.router.add_route("*", "/{tail:.*}", api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0,
                       ssl_context=SessionCA("its own CA").server_context("nvr.internal", ("http/1.1",)))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    der = ssl.PEM_cert_to_DER_cert(await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", port)))
    import hashlib
    return runner, port, hashlib.sha256(der).hexdigest(), state


async def _by_address(sock: Path, ca_pem: bytes, port: int):
    """A guest connecting to an IP address (no name): what agentd-net sends then."""
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(json.dumps({"v": 1, "src": "10.211.0.2:1", "dst": "127.0.0.1", "port": port}).encode() + b"\n")
    if await reader.read(1) != b"\x01":
        writer.close()
        return None
    ctx = ssl.create_default_context(cadata=ca_pem.decode())  # the session CA names the address
    protocol = writer.transport.get_protocol()
    transport = await asyncio.get_running_loop().start_tls(writer.transport, protocol, ctx,
                                                           server_hostname="127.0.0.1")
    tls_writer = asyncio.StreamWriter(transport, protocol, reader, asyncio.get_running_loop())
    tls_writer._plain = writer
    if hasattr(protocol, "_replace_writer"):
        protocol._replace_writer(tls_writer)
    return reader, tls_writer


def _nvr_login(port: int, fingerprint: str, **kw) -> SiteLogin:
    return SiteLogin(host="127.0.0.1", port=port, path="/api/login",
                     fields=(("user", "NVR_USER"), ("password", "NVR_PASS")), username="NVR_USER",
                     headers=(("x-csrf-token", "1"),), cookies=("nvr_token",), methods=("GET",),
                     fingerprint=fingerprint, **kw)


def test_proxy_signs_in_to_a_site(monkeypatch, tmp_path):
    """The proxy signs in on the host; the sandbox's GETs go with the session, and it sees
    neither the password nor the cookie."""
    from agentd.fnox import SecretMissing
    PASSWORD = "hunter2-very-secret"

    async def main():
        seen = []
        runner, port, fingerprint, state = await _nvr(seen, PASSWORD)
        monkeypatch.setattr(px, "_LOCAL_UPSTREAMS", True)
        sock = Path(tempfile.mkdtemp(dir="/tmp", prefix="eg-")) / "streams.sock"
        ca = SessionCA()
        vault = {"NVR_USER": "admin", "NVR_PASS": PASSWORD}
        locked, asked = {"NVR_USER", "NVR_PASS"}, []

        async def load(name):
            if name in locked:
                raise SecretMissing(name)
            proxy.add_secret(name, vault[name])

        async def ask(kind, **details):
            asked.append((kind, details))
            locked.clear()  # the human unlocked the vault
            return True, "apr_1", "once"

        proxy = EgressProxy(sock, Policy(logins=[_nvr_login(port, fingerprint)]), secrets={}, placeholders={},
                            ca=ca, audit_path=tmp_path / "audit.jsonl", session="t", ask=ask, load=load)
        await proxy.start()
        try:
            reader, writer = await _by_address(sock, ca.pem, port)
            head, body = await _request(reader, writer, "GET", "/api/config", b"Cookie: mine=1; nvr_token=forged\r\n")
            assert b"200" in head.split(b"\r\n")[0], head
            assert asked == [("unlock", {"secrets": ["NVR_USER", "NVR_PASS"], "host": f"127.0.0.1:{port}"})]
            assert seen[0] == {"path": "/api/login", "csrf": "1"} and state["logins"] == 1
            token = f"jwt-1-{'x' * 30}"
            assert seen[-1]["cookie"] == f"mine=1; nvr_token={token}", "its own cookies, ours instead of its forgery"
            answer = json.loads(body)
            assert answer["user"] == "admin", "a username isn't scrubbed"
            assert token.encode() not in head + body and PASSWORD.encode() not in head + body
            assert answer["your_token"] == "*" * len(token) and answer["password_hint"] == "*" * len(PASSWORD)

            # the same session again (no second login); the site renews it: kept on the host, not passed on
            head, body = await _request(reader, writer, "GET", "/api/refresh")
            assert state["logins"] == 1 and b"200" in head.split(b"\r\n")[0]
            assert b"nvr_token" not in head and b"seen_tour=1" in head, "only the session's cookie is held back"
            head, body = await _request(reader, writer, "GET", "/api/config")
            assert seen[-1]["cookie"] == f"nvr_token=jwt-2-{'x' * 30}" and b"200" in head.split(b"\r\n")[0]

            # a request the login doesn't cover goes as the sandbox sent it
            head, body = await _request(reader, writer, "POST", "/api/config", b"Cookie: mine=1\r\n", b"{}")
            assert b"401" in head.split(b"\r\n")[0] and seen[-1]["cookie"] == "mine=1"

            # the site ended the session: that request gets its 401, the next one signs in again
            state["session"] += 10
            head, body = await _request(reader, writer, "GET", "/api/config")
            assert b"401" in head.split(b"\r\n")[0] and state["logins"] == 1
            head, body = await _request(reader, writer, "GET", "/api/config")
            assert b"200" in head.split(b"\r\n")[0] and state["logins"] == 2
            writer.close()

            audit = [json.loads(l) for l in (tmp_path / "audit.jsonl").read_text().splitlines()]
            assert [a["status"] for a in audit if a["event"] == "login"] == [200, 200]
            assert any(a["event"] == "request" and a.get("login") == f"127.0.0.1:{port}" for a in audit)
            assert not any(a.get("login") for a in audit if a["event"] == "request" and a["method"] == "POST")
            assert all(PASSWORD not in json.dumps(a) and "jwt-" not in json.dumps(a) for a in audit)
        finally:
            await proxy.stop()
            await runner.cleanup()

    asyncio.run(main())


def test_site_login_refused_or_wrong_certificate(monkeypatch, tmp_path):
    async def main():
        seen = []
        runner, port, fingerprint, state = await _nvr(seen, "the-real-one")
        monkeypatch.setattr(px, "_LOCAL_UPSTREAMS", True)
        sock = Path(tempfile.mkdtemp(dir="/tmp", prefix="eg-")) / "streams.sock"
        ca = SessionCA()
        try:
            # a wrong saved password: a 403 saying so, and the site isn't asked again right away
            proxy = EgressProxy(sock, Policy(logins=[_nvr_login(port, fingerprint)]),
                                secrets={"NVR_USER": "admin", "NVR_PASS": "an-old-one"}, placeholders={}, ca=ca,
                                audit_path=tmp_path / "audit.jsonl", session="t")
            await proxy.start()
            for _ in range(2):
                reader, writer = await _by_address(sock, ca.pem, port)
                head, body = await _request(reader, writer, "GET", "/api/config")
                err = json.loads(body)["error"]
                assert b"403" in head.split(b"\r\n")[0] and "refused the saved login (HTTP 401)" in err["message"]
                assert err["login"] == f"127.0.0.1:{port}" and "an-old-one" not in body.decode()
                writer.close()
            assert state["logins"] == 1 and not [s for s in seen if s["path"] != "/api/login"]
            await proxy.stop()

            # not the certificate the login names: nothing is sent there, not even the request
            proxy = EgressProxy(sock, Policy(logins=[_nvr_login(port, "0" * 64)]),
                                secrets={"NVR_USER": "admin", "NVR_PASS": "the-real-one"}, placeholders={}, ca=ca,
                                audit_path=tmp_path / "audit.jsonl", session="t")
            await proxy.start()
            assert await _by_address(sock, ca.pem, port) is None
            assert state["logins"] == 1
            audit = [json.loads(l) for l in (tmp_path / "audit.jsonl").read_text().splitlines()]
            assert "certificate" in next(a for a in audit if a["event"] == "upstream_failed")["error"]
            await proxy.stop()
        finally:
            await runner.cleanup()

    asyncio.run(main())


def test_routes():
    r = Route.parse("https://10.0.2.58:8971/api/amcrest/*", ["get"], fingerprint="AB" * 32)
    assert (r.host, r.port, r.tls, r.methods, r.fingerprint) == ("10.0.2.58", 8971, True, ("GET",), "ab" * 32)
    assert r.matches("GET", "/api/amcrest/latest.jpg?h=480") and not r.matches("POST", "/api/amcrest/latest.jpg")
    for bad in ("/api/amcrest/x/y", "/api/config", "/api/amcrest/../config", "/api/amcrest/%2e%2e",
                "http://evil/api/amcrest/x", "/api/amcrest/.."):
        assert not r.matches("GET", bad), bad
    assert Route.parse("http://vm.lan/api/**").port == 80 and Route.parse("http://vm.lan/api/**").matches("GET", "/api/v1/q")
    assert r.describe() == "GET https://10.0.2.58:8971/api/amcrest/* (certificate abababababab)"
    for url, kw in (("ftp://x/", {}), ("https://x", {}), ("https://x/a/../b", {}), ("https://x/", {"methods": ["BREW"]}),
                    ("https://x/", {"fingerprint": "12"}), ("http://x/", {"fingerprint": "ab" * 32})):
        with pytest.raises(ValueError):
            Route.parse(url, **kw)
    policy = Policy(routes=[r], allows=[Allow.parse("10.0.2.58:8971")])
    assert policy.connect(None, "10.0.2.58", 8971) == "intercept", "a route is read, even where a host is allowed"
    assert policy.connect(None, "10.0.2.58", 443) == "deny"


def test_proxy_lets_a_route_through_request_by_request(monkeypatch, tmp_path):
    """A server with routes: only their requests reach it (a self-signed one, by its certificate;
    plain HTTP too), the rest get a 403 from the proxy."""
    from aiohttp import web

    async def main():
        seen = []
        runner, port, fingerprint, state = await _nvr(seen, "pw")

        async def plain_api(request):
            seen.append({"plain": request.path, "method": request.method})
            return web.json_response({"ok": True})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", plain_api)
        plain = web.AppRunner(app)
        await plain.setup()
        site = web.TCPSite(plain, "127.0.0.1", 0)
        await site.start()
        plain_port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(px, "_LOCAL_UPSTREAMS", True)
        sock = Path(tempfile.mkdtemp(dir="/tmp", prefix="eg-")) / "streams.sock"
        ca = SessionCA()
        routes = [Route.parse(f"https://127.0.0.1:{port}/api/amcrest/*", fingerprint=fingerprint),
                  Route.parse(f"http://127.0.0.1:{plain_port}/api/v1/**", ["GET", "POST"])]
        proxy = EgressProxy(sock, Policy(routes=routes), secrets={}, placeholders={}, ca=ca,
                            audit_path=tmp_path / "audit.jsonl", session="t")
        await proxy.start()
        try:
            reader, writer = await _by_address(sock, ca.pem, port)
            head, _ = await _request(reader, writer, "GET", "/api/amcrest/latest.jpg?h=480")
            assert b"401" in head.split(b"\r\n")[0] and seen[-1]["path"] == "/api/amcrest/latest.jpg"  # it got there
            for method, path in (("GET", "/api/config"), ("POST", "/api/amcrest/x"), ("GET", "/api/amcrest/../config"),
                                 ("GET", "/api/amcrest/%2e%2e/config")):
                head, body = await _request(reader, writer, method, path)
                assert b"403" in head.split(b"\r\n")[0] and json.loads(body)["error"]["type"] == "agentd_egress"
                reader, writer = await _by_address(sock, ca.pem, port)   # a refusal closes the connection
            assert [x["path"] for x in seen] == ["/api/amcrest/latest.jpg"]
            writer.close()

            reader, writer = await asyncio.open_unix_connection(str(sock))  # plain HTTP, by address
            writer.write(json.dumps({"v": 1, "src": "10.211.0.2:1", "dst": "127.0.0.1", "port": plain_port}).encode() + b"\n")
            assert await reader.read(1) == b"\x01"
            head, _ = await _request(reader, writer, "POST", "/api/v1/import", body=b"x 1")
            assert b"200" in head.split(b"\r\n")[0] and seen[-1] == {"plain": "/api/v1/import", "method": "POST"}
            head, _ = await _request(reader, writer, "DELETE", "/api/v1/admin")
            assert b"403" in head.split(b"\r\n")[0] and len(seen) == 2
            writer.close()
            await proxy.stop()

            # not the certificate the route names: nothing goes there
            proxy = EgressProxy(sock, Policy(routes=[Route.parse(f"https://127.0.0.1:{port}/**", fingerprint="0" * 64)]),
                                secrets={}, placeholders={}, ca=ca, audit_path=tmp_path / "audit2.jsonl", session="t")
            await proxy.start()
            assert await _by_address(sock, ca.pem, port) is None
            audit = [json.loads(l) for l in (tmp_path / "audit2.jsonl").read_text().splitlines()]
            assert fingerprint in next(a for a in audit if a["event"] == "upstream_failed")["error"]
        finally:
            await proxy.stop()
            await runner.cleanup()
            await plain.cleanup()

    asyncio.run(main())


def test_ca_outlives_its_certificates():
    """A sandbox that runs for weeks: its CA is still good, and a site gets a new certificate
    before the one it has runs out."""
    import datetime

    ca = SessionCA()
    now = datetime.datetime.now(datetime.timezone.utc)
    assert ca.cert.not_valid_after_utc > now + datetime.timedelta(days=365)
    key = ("10.0.2.58", ("http/1.1",))
    first = ca.server_context(*key)
    assert ca.server_context(*key) is first
    renew = ca._contexts[key][1]
    assert now + datetime.timedelta(hours=23) < renew < now + datetime.timedelta(hours=25), "at half its two days"
    ca._contexts[key] = (first, now - datetime.timedelta(seconds=1))  # a day later
    again = ca.server_context(*key)
    assert again is not first and ca.server_context(*key) is again


def test_ca_contexts():
    ca = SessionCA()
    assert b"BEGIN CERTIFICATE" in ca.pem
    ctx = ca.server_context("api.github.com", ("h2", "http/1.1"))
    assert ca.server_context("api.github.com", ("h2", "http/1.1")) is ctx, "cached per host"


# --------------------------------------------------------------------------- #
# Live: real sandboxes, real services
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or shutil.which("fnox") is None,
                    reason="set AGENTD_LIVE=1 (needs fnox and internet)")
@pytest.mark.parametrize("backend", ["krun", "krun-colima"])
def test_live_sandbox_egress(backend, tmp_path):
    from agentd.egress import Egress
    from agentd.sandbox.base import DEFAULT_HOME
    from agentd.sandbox.executor import KrunExecutor, colima_available, krun_available

    if not {"krun": krun_available, "krun-colima": colima_available}[backend]():
        pytest.skip(f"{backend} is not set up")
    (DEFAULT_HOME / "tmp").mkdir(parents=True, exist_ok=True)
    ws = Path(tempfile.mkdtemp(dir=DEFAULT_HOME / "tmp", prefix="egress-"))
    try:
        # httpbin's basic-auth only says 200 to the right credentials: proof of injection.
        (ws / "fnox.toml").write_text(
            '[providers.plain]\ntype = "plain"\n[secrets]\n'
            f'TOKEN = {{ provider = "plain", value = "{REAL}", env = false }}\n'
            'BASIC = { provider = "plain", value = "dXNlcjpwYXNzd2Q=", env = false }\n'
            '[[proxy.rules]]\nsecret = "TOKEN"\ndomain = "httpbin.org"\nmethods = ["GET"]\npaths = ["/anything/**"]\n'
            '[[proxy.rules]]\nsecret = "BASIC"\ndomain = "httpbin.org"\npaths = ["/basic-auth/**"]\n')
        egress = Egress(allow=("pypi.org", "github.com:22"), audit=tmp_path / "audit.jsonl")
        with KrunExecutor(egress=egress, colima=True if backend == "krun-colima" else None) as ex:
            def sh(cmd):
                out, code = ex.execute_bash(cmd, ws)
                assert REAL not in out and "dXNlcjpwYXNzd2Q=" not in out, "a real secret reached the sandbox"
                return out, code

            assert sh("echo $TOKEN")[0] != REAL
            out, _ = sh('curl -sS --http2 https://httpbin.org/basic-auth/user/passwd -H "Authorization: Basic $BASIC"')
            assert json.loads(out) == {"authenticated": True, "user": "user"}, out
            out, _ = sh('curl -sS --http1.1 https://httpbin.org/basic-auth/user/passwd -H "Authorization: Basic $BASIC"')
            assert json.loads(out)["authenticated"] is True
            out, _ = sh('curl -sS https://httpbin.org/anything/x -H "Authorization: Bearer $TOKEN"')
            assert json.loads(out)["headers"]["Authorization"].startswith("Bearer tok_"), "echo scrubbed to the placeholder"
            out, _ = sh('curl -sS -X POST https://httpbin.org/anything/x -H "Authorization: Bearer $TOKEN"')
            assert json.loads(out)["error"]["secret"] == "TOKEN"
            out, _ = sh("curl -sS -m 10 https://example.com/")
            assert "isn't allowed" in json.loads(out)["error"]["message"], "unlisted hosts get a 403 saying why"
            out, _ = sh("curl -sS -m 20 -o /dev/null -w '%{http_code}' https://pypi.org/simple/six/")
            assert out.strip() == "200"
            out, _ = sh("python3 -c \"import socket; print(socket.create_connection(('github.com', 22), 10).recv(8))\"")
            assert "SSH-2.0" in out
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def _lan_address() -> str | None:
    """This machine's address on its LAN (no packet is sent)."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return None


def test_on_this_host():
    lan = _lan_address()
    for addr in [("127.0.0.1", 0), ("127.0.0.2", 0), ("0.0.0.0", 0), ("::1", 0, 0, 0), ("::", 0, 0, 0),
                 ("::ffff:127.0.0.1", 0, 0, 0)] + ([(lan, 0)] if lan else []):
        assert px.on_this_host(addr), addr
    for addr in [("8.8.8.8", 0), ("10.211.0.2", 0), ("2001:4860:4860::8888", 0, 0, 0)]:
        assert not px.on_this_host(addr), addr


@pytest.mark.parametrize("backend", ["krun", "krun-colima"])
def test_sandbox_cant_reach_this_machine(backend, tmp_path):
    """Whatever the allowlist says, a sandbox can't connect to the machine agentd
    runs on (where agentd and the app around it listen): not its own addresses,
    not a name that resolves to its loopback; and nobody is asked about it."""
    import socket
    import socketserver
    import threading

    from agentd.egress import Egress
    from agentd.egress.approvals import Approvals
    from agentd.sandbox.executor import KrunExecutor, colima_available, krun_available
    from test.test_sandbox import workdir

    if not {"krun": krun_available, "krun-colima": colima_available}[backend]():
        pytest.skip(f"{backend} is not set up")
    lan = _lan_address()
    if lan is None:
        pytest.skip("no LAN address")
    try:
        loopback_name = {a[4][0] for a in socket.getaddrinfo("localtest.me", 80)} <= {"127.0.0.1", "::1"}
    except OSError:
        loopback_name = False

    hits = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            hits.append(self.client_address)
            self.request.sendall(self.request.recv(10))

    server = socketserver.ThreadingTCPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    approvals = Approvals(home=tmp_path / "home", hold=0.3)
    egress = Egress(allow=(f"{lan}:{port}", f"localtest.me:{port}", "localtest.me"), audit=tmp_path / "audit.jsonl")
    try:
        with workdir() as ws, KrunExecutor(egress=egress, approvals=approvals,
                                           colima=True if backend == "krun-colima" else None) as ex:
            def connect(host, p):
                code = (f"import socket; s = socket.create_connection(({host!r}, {p}), 10); s.sendall(b'x'); "
                        "print('got', s.recv(10))")
                out, _ = ex.execute_bash(f'python3 -c "{code}"', ws)
                return out

            out = connect(lan, port)  # allowed by the allowlist
            assert "got b'x'" not in out, out
            assert "got b'x'" not in connect(lan, 22)  # not allowed: refused without asking
            if loopback_name:
                assert "got b'x'" not in connect("localtest.me", port)
                out, _ = ex.execute_bash("curl -sS -m 10 http://localtest.me/", ws)
                assert "the machine agentd runs on" in json.loads(out)["error"]["message"], out
        assert hits == [], "a connection reached this machine"
        assert approvals.list() == [], "nobody is asked"
        refused = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
        refused = [e for e in refused if e.get("reason") == "this host"]
        assert {(e.get("host") or e["ip"], e["port"]) for e in refused} >= {(lan, port), (lan, 22)}
        if loopback_name:
            assert {("localtest.me", port), ("localtest.me", 80)} <= {(e.get("host"), e["port"]) for e in refused}
    finally:
        server.shutdown()
        server.server_close()
