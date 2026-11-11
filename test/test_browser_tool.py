"""
A browser workflow as a tool (agentd.devices.browser_tool): its tool.toml and parameters,
the digest an approval pins, and live (AGENTD_LIVE=1, a sandbox and Chrome) a run in a
sandbox of its own that has only its scoped session.
"""
import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from agentd.devices import browser as br
from agentd.devices.browser_tool import BrowserTool, ToolChanged, _result, run_browser_tool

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

[scope]
pages = 6
minutes = 2
allow = [{ host = "HOST" }, { host = "HOST", methods = ["POST"], paths = ["/search"] }]
'''


def _tool(root: Path, run: str = "def run(query, pages=1, sort='date'):\n    return {'query': query}\n",
          toml: str = TOML, host: str = "jobs.example") -> Path:
    d = root / "job_search"
    d.mkdir(parents=True, exist_ok=True)
    (d / "tool.toml").write_text(toml.replace("HOST", host))
    (d / "run.py").write_text(run)
    return d


def test_parameters_are_checked_on_the_host(tmp_path):
    tool = BrowserTool.load(_tool(tmp_path))
    assert tool.check({"query": "data"}) == {"query": "data", "pages": 1, "sort": "date"}
    assert tool.check({"query": "data", "pages": 3, "sort": "match"})["pages"] == 3
    for bad in ({}, {"query": 3}, {"query": "x" * 41}, {"query": "x", "pages": 4}, {"query": "x", "pages": True},
                {"query": "x", "pages": "2"}, {"query": "x", "sort": "random"}, {"query": "x", "url": "https://x"}):
        with pytest.raises(ValueError):
            tool.check(bad)
    schema = tool.schema()
    assert schema["required"] == ["query"] and schema["additionalProperties"] is False
    assert schema["properties"]["query"] == {"type": "string", "description": "What to search for", "maxLength": 40}
    assert tool.scope.pages == 6 and tool.scope.allows("POST", "https://jobs.example/search")


@pytest.mark.parametrize("change", [
    ("name = \"job_search\"", "name = \"Job Search\""), ("description = \"Search the job board.\"", ""),
    ("type = \"integer\"", "type = \"url\""), ("default = 1", "default = 9"), ("[scope]", "[scope]\nanything = true"),
    ("allow = [", "allowed = ["), ("max_length = 40", "pattern = \".*\"")])
def test_a_tool_that_doesnt_say_what_it_is_isnt_loaded(tmp_path, change):
    with pytest.raises(ValueError):
        BrowserTool.load(_tool(tmp_path, toml=TOML.replace(*change)))


def test_digest_is_every_file(tmp_path):
    d = _tool(tmp_path)
    tool = BrowserTool.load(d)
    approved = tool.digest()
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "run.pyc").write_bytes(b"x")
    assert tool.digest() == approved, "not what Python leaves behind"
    (d / "helpers.py").write_text("x = 1\n")
    assert tool.digest() != approved, "a file more"
    (d / "helpers.py").unlink()
    (d / "run.py").write_text((d / "run.py").read_text() + "\n")
    assert tool.digest() != approved, "a byte more"
    (d / "data").symlink_to("/etc")
    with pytest.raises(ValueError, match="plain file"):
        tool.digest()


def test_a_changed_tool_isnt_run(tmp_path):
    d = _tool(tmp_path)
    tool = BrowserTool.load(d)
    approved = tool.digest()
    (d / "run.py").write_text("def run(**kw):\n    return 'something else'\n")

    def never(**opts):
        raise AssertionError("no sandbox for a tool that changed")
    with pytest.raises(ToolChanged):
        asyncio.run(run_browser_tool(tool, {"query": "x"}, br.Browser(home=tmp_path), executor=never, digest=approved))
    assert not list((tmp_path / "tool-runs").iterdir()), "nothing of the run is left"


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
    home = Path(tempfile.mkdtemp(prefix="tool-", dir=Path.home() / ".agentd" / "tmp"))

    async def main():
        state = {}
        runner, port = await _site(state)
        here = f"127.0.0.1:{port}"
        tool = BrowserTool.load(_tool(home / "tools", RUN.replace("HOST", here).replace("PORT", str(port)), host=here))
        try:
            out = await run_browser_tool(tool, {"query": "data"}, br.Browser(home=home / "agentd"),
                                         executor=live_executor, digest=tool.digest())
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
    assert r["sees"] == ["args.json", "skills", "tool"], "its box: the tool, its arguments, the bindings"
    assert not r["models"], "no model endpoints"
    blocked = {(x["method"], x["host"], x["path"]) for x in out["report"]["blocked"]}
    assert ("POST", here, "/buy") in blocked and out["report"]["pages"] == 1
    assert not list((home / "agentd" / "tool-runs").iterdir()), "nothing of the run is left"
