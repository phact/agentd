"""
A device workflow as a skill (agentd.devices.skill): its skill.toml and parameters, the digest
an approval pins, the devices it names, and live (AGENTD_LIVE=1, a sandbox and Chrome) a
run in a sandbox of its own that has only its scoped session; the same on a phone
(AGENTD_LIVE_PHONE=<an emulator's serial>), in its Settings app.
"""
import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from agentd.devices import browser as br
from agentd.devices.skill import DeviceSkill, SkillChanged, _result, run_skill

LIVE = pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or br.find_chrome() is None,
                          reason="set AGENTD_LIVE=1 (needs Chrome and a sandbox; opens a browser window)")

TOML = '''
name = "job_search"
description = "Search the job board."

[parameters.query]
type = "string"
description = "What to search for"
max_length = 40
[parameters.pages]
type = "integer"
default = 1
minimum = 1
maximum = 3
[parameters.sort]
type = "string"
default = "date"
enum = ["date", "match"]

[browser]
pages = 6
minutes = 2
allow = [{ host = "HOST" }, { host = "HOST", methods = ["POST"], paths = ["/search"] }]
'''


def _skill(root: Path, run: str = "def run(query, pages=1, sort='date'):\n    return {'query': query}\n",
          toml: str = TOML, host: str = "jobs.example") -> Path:
    d = root / "job_search"
    d.mkdir(parents=True, exist_ok=True)
    (d / "skill.toml").write_text(toml.replace("HOST", host))
    (d / "run.py").write_text(run)
    return d


def test_parameters_are_checked_on_the_host(tmp_path):
    skill = DeviceSkill.load(_skill(tmp_path))
    assert skill.check({"query": "data"}) == {"query": "data", "pages": 1, "sort": "date"}
    assert skill.check({"query": "data", "pages": 3, "sort": "match"})["pages"] == 3
    for bad in ({}, {"query": 3}, {"query": "x" * 41}, {"query": "x", "pages": 4}, {"query": "x", "pages": True},
                {"query": "x", "pages": "2"}, {"query": "x", "sort": "random"}, {"query": "x", "url": "https://x"}):
        with pytest.raises(ValueError):
            skill.check(bad)
    schema = skill.schema()
    assert schema["required"] == ["query"] and schema["additionalProperties"] is False
    assert schema["properties"]["query"] == {"type": "string", "description": "What to search for", "maxLength": 40}
    scope = skill.scopes["browser"]
    assert list(skill.scopes) == ["browser"] and scope.pages == 6 and scope.allows("POST", "https://jobs.example/search")
    assert skill.minutes == 2 and skill.describe() == [
        "the browser: GET /* on jobs.example", "the browser: POST /search on jobs.example", "at most 6 pages, 2 min"]


PHONE = '''
[phone]
apps = ["com.shop.app"]
actions = 40
minutes = 3
'''


def test_a_skill_names_its_devices(tmp_path):
    both = DeviceSkill.load(_skill(tmp_path, toml=TOML + PHONE))
    assert list(both.scopes) == ["browser", "phone"] and both.minutes == 3
    assert both.scopes["phone"].apps == ("com.shop.app",)
    assert both.describe()[3:] == [
        "the phone: open and use com.shop.app",
        "at most 40 actions, 3 min"]
    phone = DeviceSkill.load(_skill(tmp_path / "p", toml=TOML[:TOML.index("[browser]")] + PHONE))
    assert list(phone.scopes) == ["phone"]

    def never(**opts):
        raise AssertionError("no sandbox for a skill whose device isn't here")
    with pytest.raises(LookupError, match="needs a phone"):
        asyncio.run(run_skill(phone, {"query": "x"}, {"browser": br.Browser(home=tmp_path)}, executor=never))
    with pytest.raises(LookupError, match="needs a browser and a phone"):
        asyncio.run(run_skill(both, {"query": "x"}, {}, executor=never))


def test_a_skill_on_the_flipper_and_the_sdr(tmp_path):
    base = TOML[:TOML.index("[browser]")]
    both = DeviceSkill.load(_skill(tmp_path, toml=base + "[flipper]\ncli = true\nminutes = 2\n[sdr]\nminutes = 4\n"))
    assert list(both.scopes) == ["flipper", "sdr"] and both.minutes == 4
    assert both.describe()[-2:] == ["Use the RTL-SDR: any command in its container (it only receives)",
                                    "At most 4 min a run"]
    with pytest.raises(ValueError):
        DeviceSkill.load(_skill(tmp_path / "x", toml=base + "[sdr]\nchannels = 2\n"))


def test_a_skill_on_the_network(tmp_path):
    import json as _json
    from agentd.devices.network_scope import Network, report

    base = TOML[:TOML.index("[browser]")]
    net = ('[network]\nconnect = ["10.0.1.118:502"]\n'
           'http = [{ url = "https://10.0.2.58:8971/api/amcrest/*", cert = "' + "ab" * 32 + '" }]\n')
    s = DeviceSkill.load(_skill(tmp_path, toml=base + net))
    assert s.scopes == {} and s.network.connect == ("10.0.1.118:502",)
    assert s.describe() == ["Connect to 10.0.1.118:502 (anything it carries)",
                            "Send GET https://10.0.2.58:8971/api/amcrest/* (certificate abababababab)"]
    assert Network.from_dict(s.network.to_dict()) == s.network
    e = s.network.egress(tmp_path / "egress.jsonl")
    assert e.allow == ("10.0.1.118:502",) and e.approvals is None and not e.fnox and len(e.routes) == 1
    from agentd.egress import SiteLogin
    signed = Network.from_dict({"http": [{"url": "https://10.0.2.58:8971/api/**", "login": True}]})
    assert signed.describe() == ["Send GET https://10.0.2.58:8971/api/**, signed in with its saved login"]
    assert Network.from_dict(signed.to_dict()) == signed
    nvr = SiteLogin(host="10.0.2.58", port=8971, path="/api/login", fields=(("user", "U"), ("password", "P")))
    other = SiteLogin(host="10.0.2.59", port=8971, path="/api/login", fields=(("user", "U"),))
    e = signed.egress(tmp_path / "e.jsonl", logins=lambda: [other, nvr], fnox_cwd=tmp_path)
    assert e.logins == (nvr,) and e.fnox and not e.rules and e.secrets == () and e.fnox_cwd == tmp_path
    with pytest.raises(LookupError, match="no saved API login for 10.0.2.58:8971"):
        signed.egress(tmp_path / "e.jsonl", logins=[other])
    for bad in ({}, {"connect": ["*.lan:502"]}, {"connect": ["10.0.1.118"]}, {"http": ["https://x/"]},
                {"http": [{"url": "http://x/", "login": True}]}, {"http": [{"url": "https://x/", "login": "yes"}]},
                {"http": [{"url": "https://x/", "headers": []}]}, {"hosts": []}):
        with pytest.raises(ValueError):
            Network.from_dict(bad)
    (tmp_path / "egress.jsonl").write_text("\n".join(_json.dumps(x) for x in (
        {"event": "connect", "ip": "10.0.1.118", "port": 502, "decision": "pass"},
        {"event": "connect", "ip": "10.0.1.118", "port": 502, "decision": "pass"},
        {"event": "connect", "ip": "1.2.3.4", "port": 443, "decision": "deny"},
        {"event": "request", "host": "10.0.2.58", "method": "GET", "path": "/api/amcrest/latest.jpg"},
        {"event": "refused", "host": "10.0.2.58", "method": "GET", "path": "/api/config"})))
    assert report(tmp_path / "egress.jsonl") == {
        "actions": 3, "did": [{"what": "connect 10.0.1.118:502", "times": 2},
                              {"what": "GET 10.0.2.58/api/amcrest/latest.jpg", "times": 1}],
        "blocked": [{"what": "connect 1.2.3.4:443", "times": 1}, {"what": "GET 10.0.2.58/api/config", "times": 1}]}


@pytest.mark.parametrize("change", [
    ("name = \"job_search\"", "name = \"Job Search\""), ("description = \"Search the job board.\"", ""),
    ("type = \"integer\"", "type = \"url\""), ("default = 1", "default = 9"), ("[browser]", "[browser]\nanything = true"),
    ("allow = [", "allowed = ["), ("max_length = 40", "pattern = \".*\""), ("[browser]", "[desktop]"),
    ("[browser]", "[phone]"), ("[browser]", "[phone]\napps = [\"com.x\"]\ntap = [\"x\"]\n[browser]"),
    (TOML[TOML.index("[browser]"):], "")])
def test_a_skill_that_doesnt_say_what_it_is_isnt_loaded(tmp_path, change):
    with pytest.raises(ValueError):
        DeviceSkill.load(_skill(tmp_path, toml=TOML.replace(*change)))


def test_digest_is_every_file(tmp_path):
    d = _skill(tmp_path)
    skill = DeviceSkill.load(d)
    approved = skill.digest()
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "run.pyc").write_bytes(b"x")
    assert skill.digest() == approved, "not what Python leaves behind"
    (d / "helpers.py").write_text("x = 1\n")
    assert skill.digest() != approved, "a file more"
    (d / "helpers.py").unlink()
    (d / "run.py").write_text((d / "run.py").read_text() + "\n")
    assert skill.digest() != approved, "a byte more"
    (d / "data").symlink_to("/etc")
    with pytest.raises(ValueError, match="plain file"):
        skill.digest()


def test_a_changed_skill_isnt_run(tmp_path):
    d = _skill(tmp_path)
    skill = DeviceSkill.load(d)
    approved = skill.digest()
    (d / "run.py").write_text("def run(**kw):\n    return 'something else'\n")

    def never(**opts):
        raise AssertionError("no sandbox for a skill that changed")
    with pytest.raises(SkillChanged):
        asyncio.run(run_skill(skill, {"query": "x"}, {"browser": br.Browser(home=tmp_path)}, executor=never,
                             digest=approved))
    assert not list((tmp_path / "skill-runs").iterdir()), "nothing of the run is left"


def test_result_is_read_as_a_plain_file(tmp_path):
    (tmp_path / "secret").write_text('{"result": "host file"}')
    (tmp_path / "result.json").symlink_to(tmp_path / "secret")
    assert "without a result" in _result(tmp_path / "result.json", 0)["error"]
    (tmp_path / "result.json").unlink()
    (tmp_path / "result.json").write_text("[1, 2]")
    assert "no readable result" in _result(tmp_path / "result.json", 0)["error"]
    (tmp_path / "result.json").write_text('{"result": [1, 2]}')
    assert _result(tmp_path / "result.json", 0) == {"result": [1, 2]}


RUN = '''
import os, socket, urllib.request
from lib import tools
from lib.tools import browser_open, browser_text

def run(query, pages=1, sort="date"):
    opened = browser_open(f"http://HOST/")
    away = browser_open("http://localhost:PORT/other")
    try:
        urllib.request.urlopen("http://HOST/other", timeout=3)
        net = "reached"
    except Exception as e:
        net = type(e).__name__
    return {"query": query, "title": opened.get("title"), "away": away.get("error"), "net": net,
            "tools": sorted(n for n in dir(tools) if n.startswith(("browser_", "request_"))),
            "sees": sorted(os.listdir(".")), "home": sorted(os.listdir(os.path.expanduser("~")))[:20],
            "models": [p for p in (8080, 8081) if socket.socket().connect_ex(("127.0.0.1", p)) == 0]}
'''


@LIVE
def test_live_run_in_a_sandbox_of_its_own(live_executor):
    from test.test_browser_scope import _site
    home = Path(tempfile.mkdtemp(prefix="skill-", dir=Path.home() / ".agentd" / "tmp"))

    async def main():
        state = {}
        runner, port = await _site(state)
        here = f"127.0.0.1:{port}"
        skill = DeviceSkill.load(_skill(home / "skills", RUN.replace("HOST", here).replace("PORT", str(port)), host=here))
        try:
            out = await run_skill(skill, {"query": "data"}, {"browser": br.Browser(home=home / "agentd")},
                                 executor=live_executor, digest=skill.digest())
        finally:
            await runner.cleanup()
        return out, here, state
    out, here, state = asyncio.run(main())
    assert out["ok"], out
    r = out["result"]
    assert r["query"] == "data" and r["title"] == "Jobs"
    assert "outside this session's scope" in r["away"] and not state.get("other")
    assert r["net"] != "reached", "the sandbox has no network of its own"
    assert "browser_open" in r["tools"] and not [t for t in r["tools"] if t.startswith("request_")]
    assert "browser_ask_human" not in r["tools"]
    assert r["sees"] == ["args.json", "skill", "skills"], "its box: the skill, its arguments, the bindings"
    assert not r["models"], "no model endpoints"
    report = out["report"]["browser"]
    blocked = {(x["method"], x["host"], x["path"]) for x in report["blocked"]}
    assert ("POST", here, "/buy") in blocked and report["pages"] == 1
    assert not list((home / "agentd" / "skill-runs").iterdir()), "nothing of the run is left"


PHONE_RUN = '''
import time
from lib import tools
from lib.tools import phone_key, phone_open, phone_tap_text, phone_ui

def run(query, pages=1, sort="date"):
    phone_key("wakeup")
    phone_open("com.android.settings")
    for _ in range(20):
        seen = phone_ui()
        if isinstance(seen, list) and seen:
            break
        time.sleep(0.5)
    held, home = phone_tap_text("place your order"), phone_key("home")
    return {"texts": [e["text"] for e in seen if e.get("text")][:40], "held": held.get("error"),
            "home": home.get("error"),
            "tools": sorted(n for n in dir(tools) if n.startswith(("phone_", "request_", "browser_")))}
'''


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or not os.environ.get("AGENTD_LIVE_PHONE"),
                    reason="set AGENTD_LIVE=1 and AGENTD_LIVE_PHONE=<an emulator's serial> (needs adb and a sandbox)")
def test_live_phone_run_in_a_sandbox_of_its_own(live_executor):
    from agentd.devices import android as an

    home = Path(tempfile.mkdtemp(prefix="skill-", dir=Path.home() / ".agentd" / "tmp"))
    toml = TOML[:TOML.index("[browser]")] + '''
[phone]
apps = ["com.android.settings"]
actions = 10
minutes = 2
'''
    skill = DeviceSkill.load(_skill(home / "skills", PHONE_RUN, toml=toml))
    phone = an.Android(serial=os.environ["AGENTD_LIVE_PHONE"])  # no lease: the session needs none
    phone._run("shell", "am", "force-stop", "com.android.settings")  # from its first screen
    out = asyncio.run(run_skill(skill, {"query": "x"}, {"phone": phone}, executor=live_executor,
                               home=home / "agentd", digest=skill.digest()))
    assert out["ok"], out
    r = out["result"]
    assert any("network" in t.lower() for t in r["texts"]), r["texts"]
    assert "nothing on screen says" in r["held"] and "may not press home" in r["home"]
    assert "phone_tap" in r["tools"] and not [t for t in r["tools"] if t.startswith(("request_", "browser_"))]
    report = out["report"]["phone"]
    assert {"what": "open", "on": "com.android.settings", "times": 1} in report["did"]
    assert report["blocked"] == [{"what": "key", "on": "home", "times": 1}], report
    assert phone._front() != "com.android.settings", "left on the home screen"
    assert not list((home / "agentd" / "skill-runs").iterdir()), "nothing of the run is left"
