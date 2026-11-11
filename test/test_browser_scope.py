"""
A scoped browser session (agentd.devices.browser_scope, Browser.scoped): its rules by host,
method and path; the gate that applies them and asks nobody; its page and minute limits;
its report. Live (AGENTD_LIVE=1, opens a browser window): a real Chrome held to a scope,
where a page and its worker try what the scope doesn't allow.
"""
import asyncio
import json
import os
import time

import pytest

from agentd.devices import browser as br
from agentd.devices.browser_scope import Scope
from agentd.egress.approvals import Approvals

CHROME = pytest.mark.skipif(br.find_chrome() is None, reason="needs Chrome")
LIVE = pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or br.find_chrome() is None,
                          reason="set AGENTD_LIVE=1 (needs Chrome; opens a browser window)")

SEARCH = {"login": "www.example.com", "pages": 3, "minutes": 5, "allow": [
    {"host": "www.example.com"}, {"host": "*.example.com", "paths": ["/static/*"]},
    {"host": "www.example.com", "methods": ["POST"], "paths": ["/search", "/api/search/*"]}]}


def test_rules_by_host_method_and_path():
    s = Scope.from_dict(SEARCH)
    assert s.allows("GET", "https://www.example.com/jobs?q=x") and s.allows("HEAD", "https://www.example.com/")
    assert s.allows("POST", "https://www.example.com/search?q=x")
    assert s.allows("POST", "https://www.example.com/api/search/v2/run")
    assert s.allows("OPTIONS", "https://www.example.com/search"), "a preflight, where some method is allowed"
    assert not s.allows("POST", "https://www.example.com/buy"), "a method only on its paths"
    assert not s.allows("POST", "https://www.example.com/search/../buy".replace("/search/..", ""))
    assert not s.allows("DELETE", "https://www.example.com/search")
    assert s.allows("GET", "https://cdn.example.com/static/app.js")
    assert not s.allows("GET", "https://cdn.example.com/account"), "subdomains only where a rule says"
    assert not s.allows("GET", "https://example.com/"), "*.example.com isn't example.com"
    assert not s.allows("GET", "https://evilexample.com/static/x") and not s.allows("GET", "https://example.org/")
    assert not s.allows("GET", "http://www.example.com/"), "https only, without a port"
    assert not s.allows("GET", "https://www.example.com:8443/"), "443 only, without a port"
    assert not s.allows("GET", "https://www.example.com:bad/") and not s.allows("GET", "file:///etc/passwd")
    assert s.reaches("WWW.example.com") and s.reaches("cdn.example.com") and not s.reaches("example.org")
    local = Scope.from_dict({"allow": [{"host": "127.0.0.1:8080", "methods": ["get", "post"]}]})
    assert local.allows("POST", "http://127.0.0.1:8080/x") and not local.allows("GET", "http://127.0.0.1:8081/x")
    assert Scope.from_dict(s.to_dict()) == s


@pytest.mark.parametrize("bad", [
    {"allow": []}, {"allow": [{"host": "*"}]}, {"allow": [{"host": "*.*.com"}]}, {"allow": [{"host": "a.com/x"}]},
    {"allow": [{"host": "a.com", "methods": ["FETCH"]}]}, {"allow": [{"host": "a.com", "paths": ["x"]}]},
    {"allow": [{"host": "a.com", "path": ["/x"]}]}, {"allow": [{"host": "a.com"}], "page": 3},
    {"allow": [{"host": "a.com"}], "pages": 0}, {"allow": [{"host": "a.com:99999"}]}])
def test_a_scope_names_its_sites_and_has_no_typos(bad):
    with pytest.raises(ValueError):
        Scope.from_dict(bad)


class _Pipe:
    def __init__(self):
        self.sent = []

    async def send(self, method, params=None, session=None, **kw):
        self.sent.append((method.split(".")[1], params["requestId"]))


def _paused(n, method, url, kind="XHR", frame="f", **more):
    return {"requestId": n, "request": {"url": url, "method": method}, "resourceType": kind, "frameId": frame, **more}


@CHROME
def test_scoped_session_has_only_its_scope(tmp_path):
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    logins = {"www.example.com": {"url": "https://www.example.com/login", "password": "P"},
              "bank.example": {"url": "https://bank.example/", "password": "B"}}
    main = br.Browser(workspace=tmp_path, approvals=approvals, logins=logins)
    with pytest.raises(LookupError):
        main.scoped(Scope.from_dict({**SEARCH, "login": "nope.example"}))
    b = main.scoped(Scope.from_dict(SEARCH))
    assert list(b.logins) == ["www.example.com"] and b.workspace is None and b.profile is main.profile
    assert b._login_granted("www.example.com"), "its login needs no approval"
    with pytest.raises(LookupError):
        b.request_login("bank.example", "x")
    with pytest.raises(br.BrowserAccessError, match="scope"):
        b.approvals.request("browser_site", "", {"site": "bank.example"}, "x")
    with pytest.raises(br.BrowserAccessError, match="scope"):
        b.approvals.request("browser_host", "", {"host": "example.org"}, "x")
    assert not approvals.list(pending_only=True), "nobody was asked"
    assert b.approvals.request("unlock", "", {"secrets": ["P"]}, "log in").kind == "unlock"
    assert b._proxy_allows("cdn.example.com") and not b._proxy_allows("bank.example")
    assert [p["requestStage"] for p in b._fetch_patterns()] == ["Request", "Response"]
    assert [p["requestStage"] for p in main._fetch_patterns()] == ["Request"]

    from agentd.tool_decorator import ToolSet
    tools = ToolSet()
    br.enable_browser_skills(b, tools=tools)
    names = set(tools.schemas)
    assert "browser_open" in names and "browser_fill_login" in names
    assert not names & {"request_browser", "request_login", "request_site", "browser_ask_human"}


@CHROME
def test_gate_applies_the_rules_and_the_limits(tmp_path):
    b = br.Browser(workspace=tmp_path).scoped(Scope.from_dict({**SEARCH, "login": None}))
    b._pipe, b._page_target = _Pipe(), "tab"

    async def main():
        w = "https://www.example.com"
        for n, args in enumerate([
                ("GET", f"{w}/", "Document", "tab"),                        # 0 page 1
                ("GET", "https://cdn.example.com/static/app.js", "Script"),  # 1
                ("POST", f"{w}/search?q=secret"),                            # 2
                ("POST", f"{w}/search?q=other"),                             # 3
                ("POST", f"{w}/buy"),                                        # 4 blocked
                ("GET", "https://tracker.example.org/p.gif", "Image"),       # 5 blocked
                ("GET", "data:text/plain,hi"),                               # 6 local
                ("GET", f"{w}/jobs", "Document", "tab"),                     # 7 page 2
                ("GET", f"{w}/ad", "Document", "an-iframe"),                 # 8 a frame: not a page
                ("POST", f"{w}/buy", "Document", "tab"),                     # 9 blocked: not a page
                ("GET", f"{w}/jobs/2", "Document", "tab"),                   # 10 page 3
                ("GET", f"{w}/jobs/3", "Document", "tab"),                   # 11 page 4: over
                ("GET", f"{w}/more")]):                                      # 12 over: nothing more
            await b._on_scoped_request(_paused(n, *args), None)
        await b._on_scoped_request(_paused(13, "GET", f"{w}/x", "Document", "tab", redirectedRequestId="r"), None)
    asyncio.run(main())
    verdicts = [("continueRequest" == what) for what, _ in b._pipe.sent]
    assert verdicts == [True, True, True, True, False, False, True, True, True, False, True, False, False, False]
    report = b.scope_report()
    assert report["pages"] == 3 and "3 pages" in report["ended"]
    assert {"method": "POST", "host": "www.example.com", "path": "/search", "kind": "XHR", "times": 2} in report["allowed"]
    assert {"method": "POST", "host": "www.example.com", "path": "/buy", "kind": "XHR", "times": 1} in report["blocked"]
    assert any(r["host"] == "tracker.example.org" for r in report["blocked"])
    assert "secret" not in json.dumps(report), "no query strings"
    assert not b._proxy_allows("www.example.com"), "over: the proxy lets nothing more through"
    b._pipe = None
    with pytest.raises(br.BrowserAccessError, match="3 pages"):
        asyncio.run(b._check())


@CHROME
def test_minutes_run_out(tmp_path):
    b = br.Browser(workspace=tmp_path).scoped(Scope.from_dict({"allow": [{"host": "a.com"}], "minutes": 1}))
    b._pipe = _Pipe()
    b._scope_until = time.time() + 60
    asyncio.run(b._on_scoped_request(_paused(0, "GET", "https://a.com/"), None))
    b._scope_until = time.time() - 1
    asyncio.run(b._on_scoped_request(_paused(1, "GET", "https://a.com/"), None))
    assert [what for what, _ in b._pipe.sent] == ["continueRequest", "failRequest"]
    b._pipe = None
    with pytest.raises(br.BrowserAccessError, match="1 minutes are up"):
        asyncio.run(b._check())


async def _site(state):
    from aiohttp import web

    def count(name):
        async def handler(request):
            state[name] = state.get(name, 0) + 1
            return web.Response(text="ok")
        return handler

    async def home(request):
        port = request.url.port
        return web.Response(content_type="text/html", text=f"""<html><head><title>Jobs</title></head><body>jobs
<script>(async () => {{
  await Promise.allSettled([fetch('/search?q=secret', {{method: 'POST'}}), fetch('/buy', {{method: 'POST'}}),
                            fetch('http://localhost:{port}/other', {{mode: 'no-cors'}})]);
  try {{ new WebSocket('ws://127.0.0.1:{port}/ws?from=page'); }} catch (e) {{}}
  const frame = document.body.appendChild(document.createElement('iframe'));  // a fresh window's WebSocket
  try {{ new frame.contentWindow.WebSocket('ws://127.0.0.1:{port}/ws?from=frame'); }} catch (e) {{}}
  new Worker('/worker.js');
  setTimeout(() => {{ document.title = 'done'; }}, 1500);
}})()</script></body></html>""")

    async def worker(request):
        port = request.url.port
        return web.Response(content_type="application/javascript", text=(
            f"fetch('/search', {{method: 'POST'}}); fetch('/buy', {{method: 'POST'}});"
            f"try {{ new WebSocket('ws://127.0.0.1:{port}/ws?from=worker'); }} catch (e) {{}}"))

    async def ws(request):
        w = web.WebSocketResponse()
        await w.prepare(request)
        state.setdefault("ws", []).append(request.query.get("from"))
        await w.close()
        return w

    async def buy_form(request):
        return web.Response(content_type="text/html", text=(
            "<html><head><title>Cart</title></head><body><form method='post' action='/buy'><button>Buy</button>"
            "</form><script>document.forms[0].submit()</script></body></html>"))

    async def away(request):
        raise web.HTTPFound(f"http://localhost:{request.url.port}/other")

    async def page(request):
        state["cookies"] = dict(request.cookies)
        return web.Response(content_type="text/html", text="<html><head><title>P</title></head><body>p</body></html>")

    async def latin(request):  # compressed, not UTF-8, sets cookies: a page handed over anew is the same page
        r = web.Response(body="<html><head><title>Búsqueda</title></head><body>año</body></html>".encode("latin-1"),
                         headers={"Content-Type": "text/html; charset=iso-8859-1"})
        r.set_cookie("a", "1")
        r.set_cookie("b", "2")
        r.enable_compression(web.ContentCoding.gzip)
        return r

    app = web.Application()
    app.router.add_get("/", home)
    app.router.add_get("/worker.js", worker)
    app.router.add_get("/ws", ws)
    app.router.add_get("/buy-form", buy_form)
    app.router.add_get("/away", away)
    app.router.add_get("/p", page)
    app.router.add_get("/latin", latin)
    app.router.add_get("/other", count("other"))
    app.router.add_post("/search", count("search"))
    app.router.add_post("/buy", count("buy"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


@CHROME
def test_a_websocket_all_the_same_ends_the_session(tmp_path):
    b = br.Browser(workspace=tmp_path).scoped(Scope.from_dict({"allow": [{"host": "a.com"}]}))

    async def main():
        await b._on_websocket({"requestId": "1", "url": "wss://a.com/live?token=secret"}, None)
        assert b._scope_over() is None, "made isn't sent: Chrome refuses it before"
        await b._on_websocket({"requestId": "1", "request": {"headers": {}}}, None)
        with pytest.raises(br.BrowserAccessError, match="WebSocket to a.com"):
            await b._check()
    asyncio.run(main())
    report = b.scope_report()
    assert report["blocked"] == [{"method": "GET", "host": "a.com", "path": "/live", "kind": "WebSocket", "times": 1}]
    assert "WebSocket" in report["ended"] and not b._proxy_allows("a.com")


def test_which_documents_are_pages():
    def h(**kw):
        return [{"name": k.replace("_", "-"), "value": v} for k, v in kw.items()]
    assert br._runs_script(h(Content_Type="text/html; charset=utf-8")) and br._runs_script(h(Server="x"))
    assert br._runs_script(h(content_type="image/svg+xml")) and br._runs_script(h(content_type="application/xhtml+xml"))
    assert not br._runs_script(h(content_type="application/pdf")) and not br._runs_script(h(content_type="text/plain"))
    assert not br._runs_script(h(content_type="text/html", content_disposition="attachment; filename=x.html"))


@LIVE
def test_live_chrome_is_held_to_the_scope(tmp_path):
    async def main():
        state = {}
        runner, port = await _site(state)
        here = f"127.0.0.1:{port}"
        scope = Scope.from_dict({"pages": 5, "allow": [
            {"host": here}, {"host": here, "methods": ["POST"], "paths": ["/search"]}]})
        b = br.Browser(workspace=tmp_path).scoped(scope)
        try:
            await b.open(f"http://{here}/")
            for _ in range(50):
                if await b._value("document.title") == "done":
                    break
                await asyncio.sleep(0.2)
            await asyncio.sleep(1)
            assert state.get("search") == 2, "the page and its worker may search"
            assert not state.get("buy"), "neither may POST elsewhere"
            assert not state.get("other"), "nor reach another host"
            assert not state.get("ws"), "nor open a WebSocket, from the page, a fresh frame or the worker"
            await b.open(f"http://{here}/buy-form")  # page 2: submits a form to /buy
            await asyncio.sleep(1)
            assert not state.get("buy"), "a form posted to a path outside the scope goes nowhere"
            r = await b.open(f"http://{here}/away")   # page 3: redirects to another host
            assert not state.get("other"), "a redirect out of the scope isn't followed"
            r = await b.open(f"http://localhost:{port}/other")
            assert "outside this session's scope" in r["error"] and not state.get("other")
            r = await b.open(f"http://{here}/latin")   # page 4
            assert r["title"] == "Búsqueda", r
            await b.open(f"http://{here}/p")           # page 5
            assert state["cookies"] == {"a": "1", "b": "2"}, "the page's cookies were kept"
            r = await b.open(f"http://{here}/p")       # page 6: over
            assert "5 pages" in r["error"], r
            with pytest.raises(br.BrowserAccessError, match="5 pages"):
                await b.open(f"http://{here}/p")
            report = b.scope_report()
            blocked = {(x["method"], x["host"], x["path"]) for x in report["blocked"]}
            assert {("POST", here, "/buy"), ("GET", f"localhost:{port}", "/other")} <= blocked, report
            assert "secret" not in json.dumps(report)
        finally:
            await b.close()
            await runner.cleanup()
    asyncio.run(main())
