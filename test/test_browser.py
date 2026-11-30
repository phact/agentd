"""
The browser tools (agentd.devices.browser). Without Chrome: TOTP, login and
site approvals, the gate's logic, the attempt cap. With AGENTD_LIVE=1, a real
headed Chrome against a local test site (localhost stands for a site with a
signed-in session, 127.0.0.1 for any other): the gate (pages, WebSockets),
filling logins by structure (the agent navigates and submits), two-step and
TOTP steps, refusals, the attempt cap, banners and focus theft, popups, tabs,
a persistent base profile across sessions; and the screen-first tools: the
accessibility outline (menus, iframes, shadow DOM, stable refs, size), screenshots
in click coordinates, keys, scrolling, dialogs, selects, downloads, uploads,
history, the hand-off to a person, and the gate under point clicks.
"""
import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import pytest

from agentd import secrets
from agentd.devices import browser as br
from agentd.egress.approvals import Approvals

SEED = "JBSWY3DPEHPK3PXP"
LIVE = pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or br.find_chrome() is None or shutil.which("fnox") is None,
                          reason="set AGENTD_LIVE=1 (needs Chrome and fnox; opens a browser window)")


def _fnox(tmp_path):
    (tmp_path / "fnox.toml").write_text(
        '[providers.plain]\ntype = "plain"\n[secrets]\n'
        'SITE_USER = { provider = "plain", value = "alice@example.com" }\n'
        'SITE_PASS = { provider = "plain", value = "s3cret-pass-1234" }\n'
        f'SITE_TOTP = {{ provider = "plain", value = "{SEED}" }}\n')
    secrets.forget()


def _login(port, path="/login", **more):
    return {"url": f"http://localhost:{port}{path}", "hosts": [f"localhost:{port}"], "username": "SITE_USER",
            "password": "SITE_PASS", "totp": "SITE_TOTP", **more}


def _ref(page, text, role=None):
    """The ref of the outline line whose name is ``text`` (and role, if given)."""
    for line in (page.get("elements") or page.get("matches") or "").splitlines():
        m = re.match(r'\s*\[(\d+)\] (\S+) "(.*?)"', line)
        if m and m.group(3) == text and role in (None, m.group(2)):
            return int(m.group(1))
    raise AssertionError(f"no {text!r} in:\n{page.get('elements') or page.get('matches')}")


def test_totp_matches_rfc6238():
    # RFC 6238 test vector (SHA-1, 8 digits) for the ASCII seed "12345678901234567890"
    import base64

    seed = base64.b32encode(b"12345678901234567890").decode()
    assert br.totp(seed, at=59, digits=8) == "94287082"
    assert br.totp(seed, at=1111111109, digits=8) == "07081804"
    assert len(br.totp(SEED)) == 6


async def _site(state):
    from aiohttp import web

    page = "<html><head><title>{t}</title></head><body>{b}</body></html>"

    async def login_form(request):
        return web.Response(content_type="text/html", text=page.format(t="Sign in", b=(
            '<form method="post" action="/login"><label>Email <input name="user" type="email"></label>'
            '<label>Password <input name="pw" type="password"></label><button>Sign in</button></form>')))

    async def old_login(request):
        raise web.HTTPFound("/login-js")

    async def login_js(request):
        script = ("setTimeout(() => { document.body.innerHTML = `<form method='post' action='/login'>"
                  "<label>Email <input name='user' type='email'></label><label>Password "
                  "<input name='pw' type='password'></label><button>Sign in</button></form>`; }, 1500)")
        return web.Response(content_type="text/html", text=page.format(t="Sign in", b=f"Loading...<script>{script}</script>"))

    async def login_hostile(request):
        # A prefilled username, a OneTrust banner that covers the page after 0.8 s, and a chat
        # widget that grabs focus twice while the password is typed.
        body = ("<form method='post' action='/login'><label>Email <input name='user' type='email' "
                "value='old@example.com'></label><label>Password <input id='pw' name='pw' type='password'>"
                "</label><button>Sign in</button></form>"
                "<script>setTimeout(() => { const b = document.createElement('div'); b.id = 'onetrust-banner-sdk';"
                "b.style = 'position:fixed;inset:0;background:#fff;z-index:9';"
                "b.innerHTML = `<button id='onetrust-accept-btn-handler'>I understand</button>`;"
                "document.body.appendChild(b); b.querySelector('button').onclick = () => { fetch('/consent');"
                "b.remove(); }; }, 800);"
                "let steals = 0; document.getElementById('pw').addEventListener('input', () => {"
                "if (steals++ < 2) { const c = document.createElement('textarea'); document.body.appendChild(c);"
                "c.focus(); } });</script>")
        return web.Response(content_type="text/html", text=page.format(t="Sign in", b=body))

    async def consent(request):
        state["consent"] = state.get("consent", 0) + 1
        return web.Response(text="ok")

    async def login_short(request):
        return web.Response(content_type="text/html", text=page.format(t="Sign in", b=(
            "<form method='post' action='/login'><input name='pw' type='password' maxlength='4'>"
            "<button>Sign in</button></form>")))

    async def login_framed(request):
        # A sign-in pop-up like OpenTable's: the page's own boxes, and the form in an iframe
        # (same site: in the page's process; ?to=host:port: that server's, maybe its own process).
        src = f"http://{request.query['to']}/login" if "to" in request.query else "/login"
        return web.Response(content_type="text/html", text=page.format(t="Restaurant", b=(
            "<input name='q' placeholder='Location, restaurant or cuisine'><select name='party'><option>2</option>"
            f"</select><button>Search</button><iframe src='{src}' width=400 height=200></iframe>")))

    async def popup(request):
        return web.Response(content_type="text/html", text=page.format(t="Links", b=(
            "<a href='https://example.org/' target='_blank'>Open elsewhere</a>")))

    async def nothing(request):
        return web.Response(content_type="text/html", text=page.format(t="Empty", b="no form here"))

    async def login(request):
        form = await request.post()
        state["login"] = (form.get("user"), form.get("pw"))
        if (form.get("user"), form.get("pw")) != ("alice@example.com", "s3cret-pass-1234"):
            return web.Response(content_type="text/html", text=page.format(t="Nope", b="wrong password"))
        raise web.HTTPFound("/2fa")

    async def twofa_form(request):
        return web.Response(content_type="text/html", text=page.format(t="Code", b=(
            '<form method="post" action="/2fa"><input name="code" type="text" placeholder="6-digit code">'
            '<button>Verify</button></form>')))

    async def twofa(request):
        form = await request.post()
        state["code"] = form.get("code")
        if form.get("code") not in (br.totp(SEED), br.totp(SEED, at=time.time() - 30)):
            return web.Response(content_type="text/html", text=page.format(t="Nope", b="bad code"))
        resp = web.HTTPFound("/home")
        resp.set_cookie("session", "abc")
        raise resp

    async def home(request):
        return web.Response(content_type="text/html", text=page.format(t="Home", b=(
            f'<h1>Welcome alice</h1><p id="c">clicks: {state.get("clicks", 0)}</p>'
            '<form method="post" action="/click"><button>Click me</button></form>')))

    async def click(request):
        state["clicks"] = state.get("clicks", 0) + 1
        raise web.HTTPFound("/home")

    async def signup(request):
        return web.Response(content_type="text/html", text=page.format(t="Sign up", b=(
            "<form method='post' action='/login'><input name='user' type='email'>"
            "<input name='pw' type='password'><input name='pw2' type='password'><button>Create</button></form>")))

    async def step1(request):
        return web.Response(content_type="text/html", text=page.format(t="Sign in", b=(
            "<form method='post' action='/step1'><input name='user' type='email' autocomplete='username'>"
            "<button>Next</button></form>")))

    async def step1_post(request):
        state["step_user"] = (await request.post()).get("user")
        raise web.HTTPFound("/step2")

    async def step1_plain(request):
        # Amazon's: a text box that only its name gives away, and a password box nobody sees.
        return web.Response(content_type="text/html", text=page.format(t="Sign in or create account", b=(
            "<form method='post' action='/step1'><input name='user' id='ap_email_login' type='text' "
            "autocomplete='webauthn' inputmode='email' aria-label='Enter mobile number or email'>"
            "<input name='password' type='password' style='display:none'><button>Continue</button></form>")))

    async def search_only(request):
        return web.Response(content_type="text/html", text=page.format(t="Search", b=(
            "<form action='/home'><input name='q' type='text' aria-label='Search'><button>Go</button></form>")))

    async def step2(request):
        return web.Response(content_type="text/html", text=page.format(t="Password", b=(
            "<form method='post' action='/step2'><input name='pw' type='password'><button>Sign in</button></form>")))

    async def step2_post(request):
        state["step_pw"] = (await request.post()).get("pw")
        raise web.HTTPFound("/home")

    async def whoami(request):
        return web.Response(content_type="text/html", text=page.format(
            t="Who", b=f"session={request.cookies.get('session', 'none')}"))

    async def ws_page(request):
        target = request.query["to"]
        return web.Response(content_type="text/html", text=page.format(t="WS", b=(
            f"<script>const w = new WebSocket('ws://{target}/ws'); w.onopen = () => fetch('/wsok');</script>")))

    async def ws(request):
        w = web.WebSocketResponse()
        await w.prepare(request)
        state["ws"] = state.get("ws", 0) + 1
        await asyncio.sleep(1)
        return w

    async def wsok(request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/login", login_form)
    app.router.add_get("/old-login", old_login)
    app.router.add_get("/login-js", login_js)
    app.router.add_get("/nothing", nothing)
    app.router.add_get("/popup", popup)
    app.router.add_get("/login-hostile", login_hostile)
    app.router.add_get("/consent", consent)
    app.router.add_get("/login-short", login_short)
    app.router.add_get("/login-framed", login_framed)
    app.router.add_post("/login", login)
    app.router.add_get("/2fa", twofa_form)
    app.router.add_post("/2fa", twofa)
    app.router.add_get("/home", home)
    app.router.add_post("/click", click)
    app.router.add_get("/signup", signup)
    app.router.add_get("/step1", step1)
    app.router.add_post("/step1", step1_post)
    app.router.add_get("/step1-plain", step1_plain)
    app.router.add_get("/search", search_only)
    app.router.add_get("/step2", step2)
    app.router.add_post("/step2", step2_post)
    app.router.add_get("/whoami", whoami)
    app.router.add_get("/ws-page", ws_page)
    app.router.add_get("/ws", ws)
    app.router.add_get("/wsok", wsok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


@LIVE
def test_live_login_flow_gate_tabs_and_popups(tmp_path):
    _fnox(tmp_path)

    async def main():
        state = {}
        runner, port = await _site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, approvals=approvals,
                       logins={"local": _login(port)})
        outputs = []
        try:
            # localhost holds a signed-in session: closed until this session gets a grant.
            page = await b.open(f"http://localhost:{port}/login")
            assert "request_site('localhost'" in page["error"] and "request_login" in page["error"], page
            ok = await b.open(f"http://127.0.0.1:{port}/home")
            assert ok["title"] == "Home", "other sites are open"
            with pytest.raises(br.BrowserAccessError, match="request_login"):
                await b.fill_login("local")
            approvals.decide(b.request_login("local", "check the clicks")["id"], "once")
            page = await b.open(f"http://localhost:{port}/login")  # the login approval opens its site
            outputs.append(page)
            assert page["title"] == "Sign in"

            r = await b.fill_login("local")
            outputs.append(r)
            assert r["filled"] == ["username", "password"] and "login" not in state, "filled, not submitted"
            page = await b.click(_ref(r, "Sign in"))
            outputs.append(page)
            assert state["login"] == ("alice@example.com", "s3cret-pass-1234") and page["title"] == "Code"
            r = await b.fill_login("local")  # the TOTP step, right after the password
            outputs.append(r)
            assert r["filled"] == ["totp"]
            page = await b.click(_ref(r, "Verify"))
            outputs.append(page)
            assert page["title"] == "Home" and state["code"] in (br.totp(SEED), br.totp(SEED, at=time.time() - 30))
            assert state["code"] in secrets.known_values(), "the typed code is scrubbed from what the agent sees"
            flat = json.dumps(outputs)
            assert "s3cret-pass-1234" not in flat and SEED not in flat and "alice@example.com" not in flat
            await b.open(f"http://localhost:{port}/login")
            with pytest.raises(br.BrowserAccessError, match="request_login"):
                await b.fill_login("local")  # "once" is spent

            # Tabs.
            await b.new_tab(f"http://127.0.0.1:{port}/popup")
            tabs = await b.tabs()
            assert len(tabs) == 2 and [t["title"] for t in tabs if t["current"]] == ["Links"]
            # A link that opens yet another tab is policed like the page (here: a host off the allowlist).
            b.allow = ["127.0.0.1", "localhost"]
            await b.click(_ref(await b.snapshot(), "Open elsewhere"))
            await asyncio.sleep(2)
            infos = (await b._pipe.send("Target.getTargets"))["targetInfos"]
            popup = next(t for t in infos if t["type"] == "page" and "example.org" in t["url"])
            sid = (await b._pipe.send("Target.attachToTarget", {"targetId": popup["targetId"], "flatten": True}))["sessionId"]
            frame = (await b._pipe.send("Page.getFrameTree", {}, sid))["frameTree"]["frame"]
            assert frame.get("unreachableUrl") == "https://example.org/", frame
            assert len(await b.tabs()) == 3, "the popup is a tab too"
            first = next(t["id"] for t in await b.tabs() if t["title"] == "Sign in")
            page = await b.switch_tab(first)
            assert page["title"] == "Sign in"
            await b.close_tab(next(t["id"] for t in await b.tabs() if t["title"] == "Links"))
            assert [t["title"] for t in await b.tabs() if t["current"]] == ["Sign in"] and len(await b.tabs()) == 2
            profile = b._profile
            await b.close()
            assert profile is not None and not profile.exists(), "a throwaway profile is deleted"
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_fill_picks_fields_by_structure(tmp_path):
    _fnox(tmp_path)

    async def main():
        state = {}
        runner, port = await _site(state)
        b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                       logins={"local": _login(port), "short": _login(port, "/login-short")})
        try:
            await b.open(f"http://localhost:{port}/signup")
            with pytest.raises(br.BrowserAccessError, match="several password boxes"):
                await b.fill_login("local")  # a sign-up form: refused
            await b.open(f"http://localhost:{port}/2fa")
            with pytest.raises(br.BrowserAccessError, match="no password was filled"):
                await b.fill_login("local")  # a lone code box with no login step before it
            await b.open(f"http://127.0.0.1:{port}/login")
            with pytest.raises(br.BrowserAccessError, match="login hosts"):
                await b.fill_login("local")  # same form, another site: credentials aren't typed there
            other, other_port = await _site({})
            try:
                await b.open(f"http://localhost:{other_port}/login")
                with pytest.raises(br.BrowserAccessError, match=f"localhost:{other_port}.*login hosts"):
                    await b.fill_login("local")  # same address, another port: another server
            finally:
                await other.cleanup()
            # Two steps: the username alone (explicitly marked), then the password alone.
            await b.open(f"http://localhost:{port}/step1")
            r = await b.fill_login("local")
            assert r["filled"] == ["username"]
            page = await b.click(_ref(r, "Next"))
            assert state["step_user"] == "alice@example.com" and page["title"] == "Password"
            r = await b.fill_login("local")
            assert r["filled"] == ["password"]
            await b.click(_ref(r, "Sign in"))
            assert state["step_pw"] == "s3cret-pass-1234"
            # The same, where only the box's name says it takes an email (Amazon); never a search box.
            state.clear()
            await b.open(f"http://localhost:{port}/step1-plain")
            r = await b.fill_login("local")
            assert r["filled"] == ["username"] and "again on the password page" in r["next"]
            page = await b.click(_ref(r, "Continue"))
            assert state["step_user"] == "alice@example.com" and page["title"] == "Password"
            await b.open(f"http://localhost:{port}/search")
            with pytest.raises(br.BrowserAccessError, match="no unambiguous login fields"):
                await b.fill_login("local")
            # A box that can't take the whole password: the fill fails before anything is submitted.
            await b.open(f"http://localhost:{port}/login-short")
            with pytest.raises(br.BrowserAccessError, match="took focus"):
                await b.fill_login("short")
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_fill_into_a_sign_in_iframe(tmp_path):
    _fnox(tmp_path)

    async def main():
        state = {}
        runner, port = await _site(state)
        here, other = f"localhost:{port}", f"127.0.0.1:{port}"
        b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                       logins={"local": _login(port), "both": _login(port, hosts=[here, other])})
        try:
            # The form in an iframe of the same site: filled there, submitted by the agent.
            await b.open(f"http://{here}/login-framed")
            r = await b.fill_login("local")
            assert r["filled"] == ["username", "password"] and "login" not in state
            await b.click(_ref(r, "Sign in"))
            for _ in range(50):
                if "login" in state:
                    break
                await asyncio.sleep(0.1)
            assert state.pop("login") == ("alice@example.com", "s3cret-pass-1234")
            assert "s3cret-pass-1234" not in json.dumps(r)
            # An iframe in its own process, its host one of the login's too.
            await b.open(f"http://{here}/login-framed?to={other}")
            r = await b.fill_login("both")
            assert r["filled"] == ["username", "password"]
            await b.click(_ref(r, "Sign in"))
            for _ in range(50):
                if "login" in state:
                    break
                await asyncio.sleep(0.1)
            assert state.pop("login") == ("alice@example.com", "s3cret-pass-1234")
            # An iframe from a host that isn't the login's: nothing is typed into it.
            await b.open(f"http://{here}/login-framed?to={other}")
            with pytest.raises(br.BrowserAccessError, match="can't fill local's login here"):
                await b.fill_login("local")
            # The login's site framed inside another site: refused at the page.
            await b.open(f"http://{other}/login-framed?to={here}")
            with pytest.raises(br.BrowserAccessError, match="login hosts"):
                await b.fill_login("local")
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_banners_focus_theft_and_late_forms(tmp_path):
    _fnox(tmp_path)

    async def main():
        state = {}
        runner, port = await _site(state)
        b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                       logins={"local": _login(port)})
        try:
            await b.open(f"http://localhost:{port}/login-hostile")
            r = await b.fill_login("local")
            await b.click(_ref(r, "Sign in"))
            assert state.get("consent") == 1, "the consent banner was accepted"
            assert state["login"] == ("alice@example.com", "s3cret-pass-1234"), \
                "the prefilled username was replaced and no keystroke went to the chat widget"
            await b.open(f"http://localhost:{port}/old-login")  # redirects; the form appears 1.5 s later
            r = await b.fill_login("local")
            assert r["filled"] == ["username", "password"]
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_gate_blocks_websockets(tmp_path):
    async def main():
        state = {}
        runner, port = await _site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, approvals=approvals, gated=["localhost"])
        try:
            await b.open(f"http://127.0.0.1:{port}/ws-page?to=localhost:{port}")
            await asyncio.sleep(1.5)
            assert state.get("ws", 0) == 0, "a page elsewhere can't reach the gated site, WebSockets included"
            await b.open(f"http://127.0.0.1:{port}/ws-page?to=127.0.0.1:{port}")
            await asyncio.sleep(1.5)
            assert state.get("ws") == 1, "other WebSockets work"
            r = b.request_site("localhost", "read my dashboard")
            approvals.decide(r["id"], "session")
            await b.open(f"http://127.0.0.1:{port}/ws-page?to=localhost:{port}")
            await asyncio.sleep(1.5)
            assert state["ws"] == 2, "granted for the session"
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_attempt_cap(tmp_path, monkeypatch):
    _fnox(tmp_path)
    (tmp_path / "fnox.toml").write_text((tmp_path / "fnox.toml").read_text().replace("s3cret-pass-1234", "wrong"))
    secrets.forget()
    monkeypatch.setattr(br, "LOGIN_FORM_WAIT", 2.0)

    async def main():
        state = {}
        runner, port = await _site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True, approvals=approvals,
                       logins={"local": _login(port, totp=None)})
        try:
            for _ in range(2):  # wrong password: back on a page with a password box
                await b.open(f"http://localhost:{port}/login")
                r = await b.fill_login("local")
                await b.click(_ref(r, "Sign in"))
                await b.open(f"http://localhost:{port}/login")
            with pytest.raises(br.BrowserAccessError, match="approves a retry") as e:
                await b.fill_login("local")
            retry = next(a for a in approvals.items.values() if a.kind == "browser_login_retry")
            assert len(retry.details["attempts"]) == 2 and str(retry.id) in str(e.value)
            other = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                               approvals=approvals, logins={"local": _login(port, totp=None)})
            with pytest.raises(br.BrowserAccessError, match="approves a retry"):
                other._check_attempts("local")  # counted across agents
            approvals.decide(retry.id, "once")
            r = await b.fill_login("local")
            assert r["filled"] == ["username", "password"]
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_base_profile_keeps_sessions(tmp_path):
    from agentd.devices.browser_profile import BaseProfile

    _fnox(tmp_path)

    async def main():
        state = {}
        runner, port = await _site(state)
        profile = BaseProfile(root=tmp_path / "browser")
        logins = {"local": _login(port)}
        try:
            for _ in range(2):  # sign in once; the next session is still signed in
                b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                               profile=profile, logins=logins)
                page = await b.open(f"http://localhost:{port}/whoami")
                if "session=abc" not in page["text"]:
                    await b.open(f"http://localhost:{port}/login")
                    await b.click(_ref(await b.fill_login("local"), "Sign in"))
                    await b.click(_ref(await b.fill_login("local"), "Verify"))
                    assert "session=abc" in (await b.open(f"http://localhost:{port}/whoami"))["text"]
                    first_clone = b._profile
                else:
                    state["kept"] = True
                await b.close()
            assert state.get("kept") and not first_clone.exists(), "kept in the base; the clone is gone"
            # A sensitive login is signed out (its data cleared) when the session ends.
            logins["local"]["tier"] = "sensitive"
            b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                           profile=profile, logins=logins)
            assert "session=abc" in (await b.open(f"http://localhost:{port}/whoami"))["text"]
            await b.close()
            b = br.Browser(workspace=tmp_path, allowed=True, fnox_cwd=tmp_path, logins_allowed=True,
                           profile=profile, logins=logins)
            assert "session=none" in (await b.open(f"http://localhost:{port}/whoami"))["text"]
            await b.close()
        finally:
            await runner.cleanup()
    asyncio.run(main())


@pytest.fixture
def unlocked(monkeypatch):
    """fnox has every login secret (locked vaults: test_unlock_* below)."""
    monkeypatch.setattr(br.Browser, "_uncached", lambda self, names: [])


def test_logins_need_approval_per_site(tmp_path, unlocked):
    from agentd.egress.approvals import Approvals

    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    logins = {"gh": {"url": "https://github.com/login", "username": "GH_USER", "password": "GH_PASS",
                     "totp": "GH_TOTP"},
              "bank": {"hosts": ["*.bank.example"], "password": "BANK_PASS"},
              "bad": {"password": "X"}}
    b = br.Browser(chrome="/bin/true", allowed=True, approvals=approvals, logins=logins)

    with pytest.raises(LookupError):
        b.request_login("nope", "x")
    with pytest.raises(ValueError, match="url or hosts"):
        b.request_login("bad", "x")
    with pytest.raises(br.BrowserAccessError, match="request_login"):
        b._use_login("gh")

    req = b.request_login("gh", "open a PR")
    a = approvals.items[req["id"]]
    assert a.kind == "browser_login" and a.details == {
        "site": "gh", "host": "github.com:443", "hosts": ["github.com:443", "*.github.com:443"],
        "secrets": ["GH_USER", "GH_PASS", "GH_TOTP"]}
    with pytest.raises(br.BrowserAccessError):
        b._use_login("gh")  # still pending
    approvals.decide(req["id"], "once")
    b._use_login("gh", spend=False)
    b._use_login("gh", spend=False)  # checked, not spent (e.g. no form on the page yet)
    b._use_login("gh")
    with pytest.raises(br.BrowserAccessError, match="request_login"):
        b._use_login("gh")  # spent
    with pytest.raises(br.BrowserAccessError):
        b._use_login("bank")  # gh's approval says nothing about bank

    approvals.decide(b.request_login("bank", "pay a bill")["id"], "session")
    b._use_login("bank")
    b._use_login("bank")
    asyncio.run(b.close())
    with pytest.raises(br.BrowserAccessError):
        b._use_login("bank")  # session approvals end with the browser session

    approvals.decide(b.request_login("bank", "again")["id"], "deny")
    with pytest.raises(br.BrowserAccessError, match="denied"):
        b._use_login("bank")

    approvals.decide(b.request_login("gh", "every day")["id"], "always")
    assert approvals.saved_logins() == ["gh@github.com:443"]
    fresh = br.Browser(chrome="/bin/true", allowed=True, approvals=Approvals(allow_file=tmp_path / "allow.toml"),
                       logins=logins)
    fresh._use_login("gh")  # remembered
    assert b.request_login("gh", "x") == {"status": "allowed"}

    pre = br.Browser(chrome="/bin/true", logins=logins, logins_allowed={"bank"})
    pre._use_login("bank")
    with pytest.raises(br.BrowserAccessError):
        pre._use_login("gh")


def test_request_tools_wait_for_the_answer(tmp_path, unlocked):
    from agentd.egress.approvals import Approvals

    approvals = Approvals(hold=5, allow_file=tmp_path / "allow.toml")
    b = br.Browser(chrome="/bin/true", approvals=approvals,
                   logins={"gh": {"url": "https://github.com/login", "password": "P"}})
    br.enable_browser_skills(b)
    from agentd.tool_decorator import FUNCTION_REGISTRY, SCHEMA_REGISTRY

    async def main():
        async def approve_soon():
            await asyncio.sleep(0.3)
            approvals.decide(next(iter(approvals.items)), "session")
        t0 = time.monotonic()
        r, _ = await asyncio.gather(FUNCTION_REGISTRY["request_login"](site="gh", reason="x"), approve_soon())
        assert r["status"] == "session" and time.monotonic() - t0 < 2, "returned as soon as it was decided"
        approvals.hold = 0.3
        r = await FUNCTION_REGISTRY["request_browser"](minutes=5, reason="y")
        assert r["status"] == "pending", "undecided: back after the hold"
    try:
        assert "waits up to 5 seconds" in SCHEMA_REGISTRY["request_login"]["function"]["description"]
        asyncio.run(main())
    finally:
        for f in br.TOOLS:
            FUNCTION_REGISTRY.pop(f.__name__, None)
            SCHEMA_REGISTRY.pop(f.__name__, None)


def test_lease_needs_approval(tmp_path):
    if br.find_chrome() is None:
        pytest.skip("needs Chrome")
    from agentd.egress.approvals import Approvals

    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    b = br.Browser(workspace=tmp_path, approvals=approvals)

    async def main():
        with pytest.raises(br.BrowserAccessError, match="request_browser"):
            await b.snapshot()
        req = b.request(5, "look something up")
        approvals.decide(req["id"], "session")
        await b._check()
        assert 290 < b.lease_until - time.time() <= 300
    asyncio.run(main())


def test_login_hosts_key_on_address_and_port():
    b = br.Browser(chrome="/bin/true", logins={
        "url": {"url": "http://localhost:8080/login", "password": "P"},
        "https": {"url": "https://www.example.com/login", "password": "P"},
        "hosts": {"hosts": ["app.example.com", "localhost:9000", "[::1]:9001"], "password": "P"},
        "v6": {"url": "http://[::1]:8080/", "password": "P"}})
    assert b._login_hosts("url") == ["localhost:8080", "*.localhost:8080"]
    assert b._login_hosts("https") == ["example.com:443", "*.example.com:443"]
    assert b._login_hosts("hosts") == ["app.example.com:443", "localhost:9000", "[::1]:9001"]
    assert b._login_hosts("v6") == ["[::1]:8080"]
    assert b._login_sites("hosts") == {"example.com", "localhost", "::1"}


def test_gate_logic(tmp_path, unlocked):
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    b = br.Browser(chrome="/bin/true", approvals=approvals, gated=["examplemail.com"],
                   logins={"bank": {"url": "https://www.examplebank.com/login", "password": "P"},
                           "sso": {"url": "https://app.example.com/", "hosts": ["app.example.com", "login.example-idp.com"],
                                   "password": "Q"}})
    assert b._gated_sites() == {"examplebank.com", "examplemail.com", "example.com", "example-idp.com"}
    assert not b._proxy_allows("api.examplebank.com"), "the whole registrable domain, not just the login's hosts"
    assert b._proxy_allows("news.example.org")
    assert "wss://*.examplebank.com/*" in b._blocked_urls()
    approvals.decide(b.request_site("www.examplebank.com", "pay a bill")["id"], "session")
    assert b._proxy_allows("api.examplebank.com") and "wss://*.examplebank.com/*" not in b._blocked_urls()
    approvals.decide(b.request_login("sso", "x")["id"], "once")
    assert b._proxy_allows("login.example-idp.com"), "a login approval opens its sites, identity provider included"
    approvals.decide(b.request_site("examplemail.com", "y")["id"], "always")
    fresh = br.Browser(chrome="/bin/true", approvals=Approvals(allow_file=tmp_path / "allow.toml"),
                       gated=["examplemail.com"])
    assert fresh._proxy_allows("examplemail.com") and not br.Browser(chrome="/bin/true", gated=["examplemail.com"],
                                                                  )._proxy_allows("x.examplemail.com")


def test_a_socket_to_a_closed_site_shuts_its_host(tmp_path):
    """A URL granted on its own opens its host at the proxy; a WebSocket there (no request
    interception sees one) shuts the host again, until the site itself is granted."""
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    approvals._save("browser_sites", "https://px.examplemail.com/collect")  # that URL, always
    b = br.Browser(chrome="/bin/true", approvals=approvals, gated=["examplemail.com"])
    assert b._proxy_allows("px.examplemail.com") and not b._proxy_allows("www.examplemail.com")
    cut = []
    b._proxy = type("P", (), {"cut": lambda self, host: cut.append(host) or 1})()

    def created(url):
        asyncio.run(b._on_websocket({"requestId": "1", "url": url}, None))
    created("wss://news.example.org/live")
    assert cut == [] and b._proxy_allows("news.example.org"), "a site that isn't gated: its sockets are its own"
    created("wss://px.examplemail.com/live")
    assert cut == ["px.examplemail.com"] and not b._proxy_allows("px.examplemail.com")
    assert "px.examplemail.com" in b._notes[-1]
    created("wss://px.examplemail.com/live")
    assert cut == ["px.examplemail.com"], "once"
    approvals.decide(b.request_site("examplemail.com", "read mail")["id"], "session")
    assert b._proxy_allows("px.examplemail.com"), "the site's own grant opens it again"
    created("wss://www.examplemail.com/live")
    assert cut == ["px.examplemail.com"] and b._proxy_allows("www.examplemail.com")


def test_proxy_cuts_a_hosts_connections():
    from agentd.devices.browser_proxy import PolicyProxy

    async def main():
        got = []

        async def upstream(reader, writer):
            while data := await reader.read(100):
                got.append(data)
            writer.close()
        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        shut = set()
        proxy = PolicyProxy(lambda host: host not in shut)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", await proxy.start())
            w.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in await r.readuntil(b"\r\n\r\n")
            w.write(b"one")
            await asyncio.sleep(0.2)
            shut.add("127.0.0.1")
            assert proxy.cut("127.0.0.1") == 1 and proxy.cut("127.0.0.1") == 0
            assert await r.read() == b"", "closed from the proxy's side"
            await asyncio.sleep(0.2)
            assert got == [b"one"]
            r2, w2 = await asyncio.open_connection("127.0.0.1", proxy.port)
            w2.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
            assert b"403" in await r2.readline()
            w2.close()
        finally:
            await proxy.stop()
            server.close()
    asyncio.run(main())


@LIVE
def test_live_socket_to_a_closed_site(tmp_path):
    """A shop page with a gated site's pixel on it, allowed always as that URL: a WebSocket to
    the pixel's host gets nothing through, and the host is shut for the session."""
    async def main():
        from aiohttp import web
        state = {"said": []}

        async def shop(request):
            there = f"localhost:{request.url.port}"
            return web.Response(content_type="text/html", text=f"""<html><head><title>Shop</title></head><body>cart
<img src='http://{there}/pixel' width=1 height=1>
<script>
function sock(n) {{ try {{ const s = new WebSocket('ws://{there}/ws?n=' + n); s.onopen = () => s.send('said-' + n); }} catch (e) {{}} }}
if (location.hash == '#sockets') {{
  setTimeout(() => sock(1), 500); setTimeout(() => sock(2), 1500);
  setTimeout(() => {{ new Image().src = 'http://{there}/pixel?again=1'; }}, 2200);
  setTimeout(() => {{ document.title = 'done'; }}, 3000);
}}</script></body></html>""")

        async def pixel(request):
            state["pixel"] = state.get("pixel", 0) + 1
            return web.Response(content_type="image/gif", body=b"GIF89a")

        async def ws(request):
            w = web.WebSocketResponse()
            await w.prepare(request)
            state["ws"] = state.get("ws", 0) + 1
            async for m in w:
                state["said"].append(m.data)
            return w
        app = web.Application()
        for path, handler in (("/shop", shop), ("/pixel", pixel), ("/ws", ws)):
            app.router.add_get(path, handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, approvals=approvals, gated=["localhost"])
        try:
            await b.open(f"http://127.0.0.1:{port}/shop")
            asked = [a for a in approvals.items.values() if a.kind == "browser_site" and a.status == "pending"]
            assert [a.details for a in asked] == [{"site": "localhost", "url": f"http://localhost:{port}/pixel"}]
            approvals.decide(asked[0].id, "always")
            await b.close()
            await b.open(f"http://127.0.0.1:{port}/shop#sockets")
            for _ in range(40):
                if await b._value("document.title") == "done":
                    break
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.5)
            print("pixel", state.get("pixel"), "ws", state.get("ws", 0), "said", state["said"])
            assert "localhost" in b._socket_barred and not b._proxy_allows("localhost")
            assert state.get("pixel") == 1, "the granted URL loaded, and not again once its host was shut"
            assert state["said"] == [] and state.get("ws", 0) == 0, "no socket got through"
            assert any("WebSocket" in n for n in (await b.snapshot()).get("notes", []))
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


def test_attempt_cap_bookkeeping(tmp_path):
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    b = br.Browser(chrome="/bin/true", approvals=approvals, logins={"bank": {"url": "https://bank.example/",
                                                                             "password": "P"}})
    b._check_attempts("bank")
    with b._attempts() as data:
        data["bank"] = [{"id": "a", "at": time.time(), "failed": True},
                        {"id": "b", "at": time.time(), "failed": None},      # unjudged counts against it
                        {"id": "c", "at": time.time(), "failed": False},     # a success doesn't
                        {"id": "d", "at": time.time() - 90000, "failed": True}]  # older than 24 h
    with pytest.raises(br.BrowserAccessError, match="approves a retry"):
        b._check_attempts("bank")
    with pytest.raises(br.BrowserAccessError):
        b._check_attempts("bank")
    assert len([a for a in approvals.items.values() if a.kind == "browser_login_retry"]) == 1, "asked once"
    approvals.decide(next(iter(approvals.items)), "once")
    b._check_attempts("bank")
    b._check_attempts("bank")
    with b._fill_lock("bank"):
        with pytest.raises(br.BrowserAccessError, match="another agent"):
            with b._fill_lock("bank"):
                pass


def test_two_browsers_in_their_own_tool_sets(tmp_path, unlocked):
    from agentd.egress.approvals import Approvals
    from agentd.tool_decorator import FUNCTION_REGISTRY, ToolSet

    before = br._BROWSER, FUNCTION_REGISTRY.get("request_browser")
    sets = {}
    for name, hold in (("a", 5), ("b", 7)):
        approvals = Approvals(hold=hold, allow_file=tmp_path / f"{name}.toml")
        sets[name] = (ToolSet(), approvals)
        br.enable_browser_skills(br.Browser(chrome="/bin/true", approvals=approvals, home=tmp_path / name),
                                 tools=sets[name][0])

    async def main():
        for tools, approvals in sets.values():
            approvals.hold = 0.1
            r = await tools.functions["request_browser"](minutes=5, reason="y")
            assert r["status"] == "pending" and list(approvals.items) == [r["id"]], "asked its own approvals"
    asyncio.run(main())
    assert "waits up to 5 seconds" in sets["a"][0].schemas["request_browser"]["function"]["description"]
    assert "waits up to 7 seconds" in sets["b"][0].schemas["request_browser"]["function"]["description"]
    assert (br._BROWSER, FUNCTION_REGISTRY.get("request_browser")) == before, "nothing global"


# --------------------------------------------------------------------------- #
# The screen-first tools, reading, dialogs, downloads, uploads, hand-off
# --------------------------------------------------------------------------- #

async def _tools_site(state):
    """Pages on 127.0.0.1 (localhost is another site: its iframes run in their own process)."""
    from aiohttp import web

    def page(title, body):
        return web.Response(content_type="text/html",
                            text=f"<html><head><title>{title}</title></head><body style='margin:8px'>{body}</body></html>")

    async def hit(request):
        state.setdefault("hits", []).append(request.query.get("w"))
        return web.Response(text="ok")

    async def menu(request):
        return page("Player", (
            "<h1>Player</h1><div id=more tabindex=0 aria-haspopup=menu style='display:inline-block;padding:8px'>More</div>"
            "<div id=m role=menu style='display:none'><div role=menuitem onclick=\"fetch('/hit?w=next')\">Play next</div>"
            "<div role=menuitem>Add to queue</div></div>"
            "<div class=row style='cursor:pointer;padding:6px'><span>Song row one</span></div>"
            "<script>more.addEventListener('mouseenter', () => m.style.display = 'block');"
            "document.addEventListener('click', e => { if (e.target.closest('.row')) fetch('/hit?w=row'); });</script>"))

    async def frames(request):
        port = request.url.port
        return page("Frames", f"<p>Outer</p><iframe src='http://localhost:{port}/inner' width=300 height=120 "
                              "style='border:0;margin-left:40px'></iframe>")

    async def inner(request):
        return page("Inner", "<button onclick=\"fetch('/hit?w=inner')\" style='margin:30px'>Inner button</button>")

    async def shadow(request):
        return page("Shadow", "<div id=host></div><script>const r = host.attachShadow({mode: 'open'});"
                              "r.innerHTML = '<button>Shadow button</button>';"
                              "r.querySelector('button').onclick = () => fetch('/hit?w=shadow');</script>")

    async def refs(request):
        return page("Refs", "<div id=top></div><button onclick=\"fetch('/hit?w=target')\">Target</button>"
                            "<button onclick=\"const b = document.createElement('button'); b.textContent = 'New one';"
                            "document.getElementById('top').appendChild(b)\">Add</button>")

    async def many(request):
        return page("Many", "<nav aria-label=Pager><button>Prev</button><button>Next page</button></nav>"
                    + "".join(f"<button>Item {i}</button>" for i in range(500)))

    async def geometry(request):
        return page("Geometry", "<div style='height:3000px'></div>"
                    "<div id=box style='position:absolute;left:500px;top:900px;width:60px;height:60px;background:#f00'></div>"
                    "<script>document.addEventListener('click', e => document.body.dataset.click = e.clientX + ',' + e.clientY);"
                    "</script>")

    async def keys(request):
        return page("Keys", "<input id=a value='hello world' aria-label=First><input id=b aria-label=Second>"
                    "<div id=modal role=dialog aria-label=Modal>Modal <button>OK</button></div>"
                    "<script>document.addEventListener('keydown', e => { if (e.key === 'Escape') modal.remove(); });</script>")

    async def scroller(request):
        return page("Scroller", "<div id=s style='height:200px;width:300px;overflow:auto'><div style='height:3000px'>"
                    "inner</div></div><div style='height:3000px'></div>")

    async def dialogs(request):
        return page("Dialogs", "<button onclick=\"alert('Hello there')\">Alert</button>"
                    "<button onclick=\"document.body.dataset.p = prompt('Name?')\">Prompt</button>")

    async def select(request):
        return page("Select", "<select aria-label=Fruit onchange=\"document.body.dataset.f = this.value\">"
                    "<option value=a>Apple</option><option value=b>Banana</option></select>")

    async def files(request):
        return page("Files", "<a href='/report'>Get the report</a>"
                    "<input type=file id=f aria-label=Attachment onchange=\"document.body.dataset.u = this.files[0].name\">"
                    "<button onclick='f.click()'>Choose file</button>")

    async def report(request):
        return web.Response(body=b"quarterly numbers\n", headers={"Content-Disposition": "attachment; filename=report.txt"})

    async def late(request):
        return page("Late", "<script>setTimeout(() => document.body.append('Ready now'), 1000)</script>")

    async def gate(request):
        return page("Gate", f"<a href='http://localhost:{request.url.port}/private' "
                            "style='display:block;width:200px;height:40px'>Private place</a>")

    async def private(request):
        state["private"] = state.get("private", 0) + 1
        return page("Private", "signed in")

    async def tracker(request):  # a shopping page with another site's ad pixel on it
        return page("Shop", f"<p>Cart</p><img src='http://localhost:{request.url.port}/private?uid=42' width=1 height=1>")

    async def human(request):
        return page("Human", "<button onclick=\"fetch('/hit?w=human')\" style='width:120px;height:40px'>Press</button>"
                             "<input id=code type=password aria-label=Code>")

    app = web.Application()
    for path, handler in (("/hit", hit), ("/menu", menu), ("/frames", frames), ("/inner", inner), ("/shadow", shadow),
                          ("/refs", refs), ("/many", many), ("/geometry", geometry), ("/keys", keys),
                          ("/scroller", scroller), ("/dialogs", dialogs), ("/select", select), ("/files", files),
                          ("/report", report), ("/late", late), ("/gate", gate), ("/private", private),
                          ("/tracker", tracker), ("/human", human)):
        app.router.add_get(path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def _hits(state, what, timeout=5):
    for _ in range(int(timeout / 0.1)):
        if what in state.get("hits", []):
            return True
        await asyncio.sleep(0.1)
    return False


def _png_pixels(data):
    """(width, height, rows of RGB(A) bytes) of a PNG (8-bit RGB or RGBA)."""
    import struct
    import zlib

    width, height = struct.unpack(">II", data[16:24])
    bpp = 4 if data[25] == 6 else 3
    idat, i = b"", 8
    while i < len(data):
        n, kind = struct.unpack(">I", data[i:i + 4])[0], data[i + 4:i + 8]
        if kind == b"IDAT":
            idat += data[i + 8:i + 8 + n]
        i += 12 + n
    raw, stride, rows, prev, pos = zlib.decompress(idat), width * bpp, [], bytearray(width * bpp), 0
    for _ in range(height):
        f, line = raw[pos], bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        for x in range(stride):
            a, b, c = (line[x - bpp] if x >= bpp else 0), prev[x], (prev[x - bpp] if x >= bpp else 0)
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    return width, height, bpp, rows


def _red_box(path):
    """The bounding box (image pixels) of the pure red pixels in a PNG."""
    width, height, bpp, rows = _png_pixels(Path(path).read_bytes())
    xs, ys = [], []
    for y, row in enumerate(rows):
        for x in range(width):
            r, g, b = row[x * bpp:x * bpp + 3]
            if r > 200 and g < 60 and b < 60:
                xs.append(x)
                ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


@LIVE
def test_live_reading_menus_frames_shadow_refs_and_size(tmp_path):
    async def main():
        state = {}
        runner, port = await _tools_site(state)
        b = br.Browser(workspace=tmp_path, allowed=True)
        base = f"http://127.0.0.1:{port}"
        try:
            # Menus: hidden until hovered, then listed and clickable; a div with a delegated
            # click handler (a pointer cursor) is listed too, named by its text.
            page = await b.open(f"{base}/menu")
            assert "Play next" not in page["elements"] and 'heading "Player"' in page["elements"], page["elements"]
            await b.click(_ref(page, "Song row one", "clickable"))
            assert await _hits(state, "row")
            page = await b.hover(ref=_ref(page, "More", "clickable"), why="open the menu")
            assert 'menuitem "Play next"' in page["elements"] and "[" in page["elements"]
            await b.click(_ref(page, "Play next", "menuitem"))
            assert await _hits(state, "next")

            # A cross-origin iframe (its own process): listed under its iframe with the frame,
            # clicked by ref (offset added) and at its point.
            page = await b.open(f"{base}/frames")
            assert f"(frame localhost:{port})" in page["elements"], page["elements"]
            lines = page["elements"].splitlines()
            frame_line = next(i for i, line in enumerate(lines) if "(frame " in line)
            assert "Inner button" in lines[frame_line + 1] and lines[frame_line + 1].startswith("  "), lines
            ref = _ref(page, "Inner button", "button")
            await b.click(ref)
            assert await _hits(state, "inner")
            state["hits"].clear()
            x, y = await b._center(ref)
            await b.click_at(x, y)
            assert await _hits(state, "inner"), "a point click reaches into the iframe"

            # Shadow DOM.
            page = await b.open(f"{base}/shadow")
            await b.click(_ref(page, "Shadow button", "button"))
            assert await _hits(state, "shadow")

            # Stable refs: same element, same number; still good after the DOM changes elsewhere.
            page = await b.open(f"{base}/refs")
            target, add = _ref(page, "Target"), _ref(page, "Add")
            assert _ref(await b.snapshot(), "Target") == target
            page = await b.click(add)
            assert "New one" in page["elements"] and _ref(page, "Target") == target
            await b.click(target)
            assert await _hits(state, "target")
            page = await b.open(f"{base}/refs")  # a navigation starts the numbering over
            with pytest.raises(LookupError):
                await b.click(max(target, add) + 1)

            # Size: 500 buttons are cut with a hint, never silently; a section by ref; find.
            page = await b.open(f"{base}/many")
            assert len(page["elements"]) < 21000
            small = await b.snapshot(max_chars=2000)
            assert small["truncated"] is True and "browser_find" in small["hint"]
            nav = _ref(page, "Pager", "navigation")
            section = await b.snapshot(ref=nav)
            assert section["elements"].splitlines()[0].startswith(f"[{nav}] navigation") and "Next page" in section["elements"]
            assert "Item 1" not in section["elements"]
            found = await b.find("next page button")
            assert found["matches"].splitlines()[0].endswith('button "Next page"'), found
            text = await b.text(offset=0, limit=50)
            assert text["total"] > 1000 and len(text["text"]) == 50 and page["text_total"] == text["total"]
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_screenshots_keys_and_scrolling(tmp_path):
    async def main():
        state = {}
        runner, port = await _tools_site(state)
        b = br.Browser(workspace=tmp_path, allowed=True)
        base = f"http://127.0.0.1:{port}"
        try:
            # Screenshot pixels match click coordinates (scrolled, scaled, whatever the display's ratio).
            await b.open(f"{base}/geometry")
            await b.scroll("down", 6)
            shot = await b.screenshot(scale=0.5, png=True)
            v = await b._viewport()
            assert shot["scale"] == 0.5 and abs(shot["width"] - v["w"] * 0.5) <= 1 and shot["scroll"][1] > 0
            box = _red_box(shot["path"])
            rect = await b._value("(() => { const r = box.getBoundingClientRect(); return [r.left, r.top]; })()")
            assert box is not None and abs(box[0] / shot["scale"] - rect[0]) <= 2 and abs(box[1] / shot["scale"] - rect[1]) <= 2
            cx, cy = (box[0] + box[2]) / 2 / shot["scale"], (box[1] + box[3]) / 2 / shot["scale"]
            await b.click_at(cx, cy, why="click the red box")
            clicked = [float(c) for c in (await b._value("document.body.dataset.click")).split(",")]
            assert rect[0] <= clicked[0] <= rect[0] + 60 and rect[1] <= clicked[1] <= rect[1] + 60
            zoom = await b.screenshot(region=[rect[0] - 20, rect[1] - 20, rect[0] + 80, rect[1] + 80], png=True)
            assert zoom["scale"] > 1 and zoom["origin"] == [rect[0] - 20, rect[1] - 20]
            zbox = _red_box(zoom["path"])
            assert abs(zbox[0] / zoom["scale"] + zoom["origin"][0] - rect[0]) <= 2
            with pytest.raises(ValueError, match="outside the viewport"):
                await b.click_at(v["w"] + 10, 10)
            jpeg = await b.screenshot()
            assert jpeg["path"].endswith(".jpg") and Path(jpeg["path"]).read_bytes()[:2] == b"\xff\xd8"

            # Keys: select-all and delete (a real cmd+a on macOS), Tab, Escape.
            page = await b.open(f"{base}/keys")
            await b.click(_ref(page, "First", "textbox"))
            await b.key("cmd+a Backspace" if sys.platform == "darwin" else "ctrl+a Backspace")
            assert await b._value("document.getElementById('a').value") == ""
            await b.key("Tab")
            assert await b._value("document.activeElement.id") == "b"
            await b.type(None, "typed here")
            assert await b._value("document.getElementById('b').value") == "typed here"
            page = await b.key("Escape")
            assert 'dialog "Modal"' not in page["elements"]

            # Scrolling at a point scrolls the inner scroller under it, not the page.
            await b.open(f"{base}/scroller")
            r = await b._value("(() => { const r = s.getBoundingClientRect(); return [r.left + 100, r.top + 100]; })()")
            page = await b.scroll("down", 3, x=r[0], y=r[1])
            assert await b._value("s.scrollTop") > 0 and page["scroll"] == [0, 0] and page["at_end"] is False
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_dialogs_selects_downloads_uploads_and_history(tmp_path, caplog):
    import logging

    (tmp_path / "notes.txt").write_text("hello")
    (tmp_path.parent / "outside.txt").write_text("no")

    async def main():
        state = {}
        runner, port = await _tools_site(state)
        b = br.Browser(workspace=tmp_path, allowed=True)
        base = f"http://127.0.0.1:{port}"
        try:
            # An alert doesn't hang the tools: the click returns it, browser_dialog answers it.
            page = await b.open(f"{base}/dialogs")
            started = time.monotonic()
            r = await b.click(_ref(page, "Alert"))
            assert r["dialog"] == {"type": "alert", "message": "Hello there", "default": ""} and time.monotonic() - started < 3
            assert (await b.snapshot())["dialog"]["type"] == "alert", "every tool says so until it's answered"
            r = await b.dialog(accept=True)
            assert r["answered"]["type"] == "alert" and "dialog" not in r and r["title"] == "Dialogs"
            r = await b.click(_ref(page, "Prompt"))
            assert r["dialog"]["type"] == "prompt"
            await b.dialog(accept=True, text="Ada")
            assert await b._value("document.body.dataset.p") == "Ada"

            # Selects by visible text; a miss lists the options.
            page = await b.open(f"{base}/select")
            fruit = _ref(page, "Fruit", "combobox")
            r = await b.select(fruit, "banana")
            assert r["selected"] == "Banana" and await b._value("document.body.dataset.f") == "b"
            assert (await b.select(fruit, "cherry"))["options"] == ["Apple", "Banana"]

            # Downloads land in the workspace and are reported; uploads come from it only.
            page = await b.open(f"{base}/files")
            r = await b.click(_ref(page, "Get the report", "link"))
            downloads = r.get("downloads", [])
            for _ in range(20):
                if any(d["state"] == "completed" for d in downloads):
                    break
                downloads += (await b.wait(0.5)).get("downloads", [])
            done = next(d for d in downloads if d["state"] == "completed")
            assert done["name"] == "report.txt" and Path(done["path"]).read_text() == "quarterly numbers\n"
            assert Path(done["path"]).parent == tmp_path / ".agentd" / "downloads"
            page = await b.snapshot()
            r = await b.upload(["notes.txt"], _ref(page, "Attachment"))
            assert r["uploaded"] == ["notes.txt"] and await b._value("document.body.dataset.u") == "notes.txt"
            for bad in ("../outside.txt", str(tmp_path.parent / "outside.txt")):
                with pytest.raises(br.BrowserAccessError, match="isn't in the workspace"):
                    await b.upload([bad], _ref(page, "Attachment"))
            await b.open(f"{base}/files")
            with pytest.raises(LookupError, match="no file chooser"):
                await b.upload(["notes.txt"])
            await b.click(_ref(await b.snapshot(), "Choose file"))  # the page opens its chooser
            await b.upload(["notes.txt"])
            assert await b._value("document.body.dataset.u") == "notes.txt"

            # Back, forward, waiting for text.
            await b.open(f"{base}/select")
            assert (await b.back())["title"] == "Files" and (await b.forward())["title"] == "Select"
            await b.open(f"{base}/late")
            r = await b.wait(5, text="Ready now")
            assert r["found"] is True
            assert (await b.reload())["title"] == "Late"
        finally:
            await b.close()
            await runner.cleanup()

    with caplog.at_level(logging.INFO, logger="agentd.devices.browser"):
        asyncio.run(main())


@LIVE
def test_live_hand_off_to_a_person(tmp_path, caplog):
    import logging

    async def main():
        state = {}
        runner, port = await _tools_site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, approvals=approvals)
        try:
            page = await b.open(f"http://127.0.0.1:{port}/human", why="the puzzle page")
            with pytest.raises(br.BrowserAccessError, match="no hand-off"):
                await b.human_input({"type": "tap", "x": 10, "y": 10})
            frames = b.live()
            frame = await asyncio.wait_for(frames.__anext__(), 10)  # someone can watch any time in a lease
            assert frame["jpeg"][:2] == b"\xff\xd8" and frame["width"] > 0 and frame["css_width"] > 0
            assert frame["human"] is False and frame["action"]["why"] == "the puzzle page"

            ask = asyncio.create_task(b.ask_human("Press the button and type the code", minutes=2))
            for _ in range(50):
                pending = [a for a in approvals.items.values() if a.kind == "browser_human"]
                if pending:
                    break
                await asyncio.sleep(0.1)
            a = pending[0]
            assert a.details["reason"] == "Press the button and type the code" and a.details["title"] == "Human"
            with pytest.raises(br.BrowserAccessError, match="a person has the browser"):
                await b.snapshot()  # the agent is kept off meanwhile

            press = await b._value("(() => { const r = document.querySelector('button').getBoundingClientRect();"
                                   " return [r.left + r.width / 2, r.top + r.height / 2]; })()")
            await b.human_input({"type": "tap", "x": press[0], "y": press[1]})
            assert await _hits(state, "human")
            code = await b._value("(() => { const r = code.getBoundingClientRect();"
                                  " return [r.left + 10, r.top + r.height / 2]; })()")
            await b.human_input({"type": "tap", "x": code[0], "y": code[1]})
            await b.human_input({"type": "text", "text": "secret-typed-123"})
            assert await b._value("code.value") == "secret-typed-123"
            for _ in range(20):  # the phone knows a password box has focus (its keyboard comes up)
                frame = await asyncio.wait_for(frames.__anext__(), 10)
                if frame["editing"]:
                    break
            assert frame["human"] is True and frame["editing"] == "password", frame["editing"]
            assert frame["editing_box"][1] > frame["editing_box"][0] > 0, "where it is, to keep it in view"

            # The person's phone: the page is laid out for its screen (its mobile layout), and
            # taps land in that layout.
            desk = await b._value("innerWidth")
            with pytest.raises(ValueError, match="viewport"):
                await b.human_input({"type": "viewport", "width": 50, "height": 700})
            await b.human_input({"type": "viewport", "width": 390, "height": 700, "scale": 3})
            for _ in range(20):
                frame = await asyncio.wait_for(frames.__anext__(), 10)
                if frame["css_width"] == 390:
                    break
            assert frame["css_width"] == 390 and frame["css_height"] == 700, frame
            # No viewport tag: the 980 px layout a phone gives such a page, shown zoomed out;
            # a tap at a point on the picture lands there.
            assert await b._value("innerWidth") == 980
            state["hits"].clear()
            k = await b._value("visualViewport.scale")
            press = await b._value("(() => { const r = document.querySelector('button').getBoundingClientRect();"
                                   " return [r.left + r.width / 2, r.top + r.height / 2]; })()")
            await b.human_input({"type": "tap", "x": press[0] * k, "y": press[1] * k})
            assert await _hits(state, "human")
            # A mobile site (its viewport tag): laid out at the phone's width.
            await b._value("document.head.insertAdjacentHTML('beforeend', "
                           "'<meta name=viewport content=\"width=device-width, initial-scale=1\">')")
            await asyncio.sleep(0.3)
            assert await b._value("[innerWidth, matchMedia('(max-width: 500px)').matches]") == [390, True]
            state["hits"].clear()
            press = await b._value("(() => { const r = document.querySelector('button').getBoundingClientRect();"
                                   " return [r.left + r.width / 2, r.top + r.height / 2]; })()")
            await b.human_input({"type": "tap", "x": press[0], "y": press[1]})
            assert await _hits(state, "human")
            for _ in range(20):
                frame = await asyncio.wait_for(frames.__anext__(), 10)
                if not frame["editing"]:
                    break
            assert frame["editing"] == "", "a button has focus now"

            approvals.decide(a.id, "once", note="all done")
            r = await asyncio.wait_for(ask, 5)
            assert r["status"] == "done" and r["note"] == "all done" and r["title"] == "Human"
            assert await b._value("innerWidth") == desk, "the window's own size again for the agent"
            assert "secret-typed-123" not in json.dumps(r), "a password's value is never read"
            with pytest.raises(br.BrowserAccessError, match="no hand-off"):
                await b.human_input({"type": "tap", "x": 10, "y": 10})
            ask = asyncio.create_task(b.ask_human("Pick one", minutes=1))
            await asyncio.sleep(0.5)
            approvals.decide(next(x.id for x in approvals.items.values() if x.details.get("reason") == "Pick one"), "deny")
            assert (await asyncio.wait_for(ask, 5))["status"] == "cancelled"
            await frames.aclose()
            assert b._cast is None, "the screencast stops with its last watcher"
        finally:
            await b.close()
            await runner.cleanup()

    with caplog.at_level(logging.DEBUG, logger="agentd.devices.browser"):
        asyncio.run(main())
    assert "secret-typed-123" not in caplog.text and "human input (text)" in caplog.text


@LIVE
def test_live_gate_holds_for_point_clicks(tmp_path):
    async def main():
        state = {}
        runner, port = await _tools_site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, approvals=approvals, gated=["localhost"])
        try:
            page = await b.open(f"http://127.0.0.1:{port}/gate")
            link = _ref(page, "Private place", "link")
            x, y = await b._center(link)
            by_ref = await b.click(link)
            await b.open(f"http://127.0.0.1:{port}/gate")
            by_point = await b.click_at(x, y)
            assert state.get("private", 0) == 0, "a gated site without a grant is never reached"
            assert by_ref["title"] != "Private" and by_point["title"] != "Private"
            asked = [a for a in approvals.items.values() if a.kind == "browser_site"]
            assert [a.details for a in asked] == [{"site": "localhost"}]
            assert asked[0].reason == f"the agent opened http://localhost:{port}/private"
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())


@LIVE
def test_live_gate_says_what_a_page_loaded_on_its_own(tmp_path):
    """An ad pixel from a gated site is asked about as just that, and Never and Always
    cover that URL alone (from any page), not the site."""
    async def main():
        state = {}
        runner, port = await _tools_site(state)
        approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=0.2)
        b = br.Browser(workspace=tmp_path, allowed=True, approvals=approvals, gated=["localhost"])
        pixel = f"http://localhost:{port}/private"
        try:
            def asked():
                return [a for a in approvals.items.values() if a.kind == "browser_site" and a.status == "pending"]
            await b.open(f"http://127.0.0.1:{port}/tracker")
            assert state.get("private", 0) == 0
            assert [(a.details, a.reason) for a in asked()] == [(
                {"site": "localhost", "url": pixel},
                f"127.0.0.1 loaded an image from {pixel} on its own (not something the agent opened)")]
            approvals.decide(asked()[0].id, "never")
            assert approvals.saved_site_denies() == [pixel] and approvals.saved_sites() == []

            await b.close()
            await b.open(f"http://127.0.0.1:{port}/tracker")  # a new browser session: still never
            assert asked() == [] and state.get("private", 0) == 0, "never: blocked without asking"
            await b.open(f"http://127.0.0.1:{port}/gate")
            await b.click(_ref(await b.snapshot(), "Private place", "link"))
            assert [a.details for a in asked()] == [{"site": "localhost"}], "the site itself is still asked about"
            approvals.decide(asked()[0].id, "deny")

            approvals.unsave_site(pixel)
            await b.close()
            await b.open(f"http://127.0.0.1:{port}/tracker")
            approvals.decide(asked()[0].id, "always")
            assert approvals.saved_sites() == [pixel]
            await b.close()
            await b.open(f"http://127.0.0.1:{port}/tracker")
            await asyncio.sleep(0.5)
            assert state.get("private", 0) == 1 and asked() == [], "always: that URL loads, from then on"
            await b.open(f"http://127.0.0.1:{port}/gate")
            await b.click(_ref(await b.snapshot(), "Private place", "link"))
            assert state.get("private", 0) == 1 and [a.details for a in asked()] == [{"site": "localhost"}]
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())
