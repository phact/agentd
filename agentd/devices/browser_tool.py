"""A browser workflow as a tool: a script a human approved once, run in a sandbox of its
own that has nothing but a scoped browser session (browser_scope).

A tool is a directory:

    elempleo_search/
      tool.toml    # what it's called, its parameters, its scope
      run.py       # def run(**parameters) -> something JSON can hold

    # tool.toml
    name = "elempleo_search"
    description = "Search elempleo.com for jobs; returns title, company, city and link of each."

    [parameters.query]
    type = "string"                    # string | integer | number | boolean
    description = "What to search for"
    [parameters.pages]
    type = "integer"
    default = 1                        # no default: required
    maximum = 5

    [scope]                            # browser_scope.Scope: all the session may do
    login = "www.elempleo.com"
    pages = 30
    minutes = 5
    allow = [{ host = "www.elempleo.com" }, { host = "*.elempleo.com", paths = ["/static/*"] }]

    # run.py: the browser tools, by the names an agent calls them
    from lib.tools import browser_open, browser_find

    def run(query, pages=1):
        browser_open(f"https://www.elempleo.com/co/ofertas-empleo/?q={query}")
        ...
        return {"jobs": jobs}

    tool = BrowserTool.load("elempleo_search")
    out = await run_browser_tool(tool, {"query": "data engineer"}, browser, digest=approved)
    out["result"], out["report"]       # what run() returned; what the session did and was refused

Each run boots a sandbox and throws it away: no network, no model endpoints, no files but a
copy of the tool and what the session downloads, and on its bridge only the browser tools of
one scoped session (no asking for more). What the script does in the browser is held to the
scope by the browser's gate, not by the script: it can be wrong, and still not do more.
``digest`` pins the tool to what was approved (:meth:`BrowserTool.digest`): a tool that
changed since isn't run.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agentd.devices.browser import Browser, enable_browser_skills
from agentd.devices.browser_scope import Scope
from agentd.sandbox.base import use_home

_NAME = re.compile(r"[a-z][a-z0-9_]{1,40}")
_TYPES: dict[str, tuple[type, ...]] = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
_PARAMETER_KEYS = {"type", "description", "default", "enum", "minimum", "maximum", "max_length"}
MAX_TOOL_BYTES = 1 << 20     # a tool's files, all told
MAX_RESULT_BYTES = 1 << 20   # what run() may return, as JSON
MAX_STRING = 500             # a string parameter's length, unless it says max_length
DEFAULT_MINUTES = 5          # a run's time, when its scope gives none

# Runs in the sandbox, in the run's directory: the tool's run(**args), its result to a file.
_DRIVER = '''
import json, runpy, traceback
try:
    out = {"result": runpy.run_path("tool/run.py")["run"](**json.load(open("args.json")))}
    json.dumps(out)
except BaseException as e:
    out = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-4000:]}
with open("result.json", "w") as f:
    json.dump(out, f)
'''


class ToolChanged(Exception):
    """The tool's files aren't the ones that were approved."""


def _files(root: Path) -> list[tuple[str, bytes]]:
    """A tool's files (relative path, content), sorted: plain files only, nothing hidden."""
    out, size = [], 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"{rel} in the tool {root.name} isn't a plain file")
        if path.is_file():
            data = path.read_bytes()
            size += len(data)
            if size > MAX_TOOL_BYTES:
                raise ValueError(f"the tool {root.name} is over {MAX_TOOL_BYTES >> 20} MB")
            out.append((rel.as_posix(), data))
    return out


@dataclass(frozen=True)
class BrowserTool:
    name: str
    description: str
    parameters: dict[str, dict[str, Any]]
    scope: Scope
    dir: Path

    @classmethod
    def load(cls, directory: str | Path) -> "BrowserTool":
        root = Path(directory).resolve()
        if not (root / "run.py").is_file():
            raise ValueError(f"the tool {root.name} has no run.py")
        d = tomllib.loads((root / "tool.toml").read_text())
        unknown = set(d) - {"name", "description", "parameters", "scope"}
        if unknown:
            raise ValueError(f"unknown keys in {root.name}/tool.toml: {sorted(unknown)}")
        name, description = str(d.get("name") or ""), str(d.get("description") or "").strip()
        if not _NAME.fullmatch(name):
            raise ValueError(f"a tool's name is lowercase letters, digits and _ ({name!r})")
        if not description:
            raise ValueError(f"the tool {name} needs a description")
        parameters = d.get("parameters") or {}
        for key, p in parameters.items():
            if not key.isidentifier() or set(p) - _PARAMETER_KEYS or p.get("type") not in _TYPES:
                raise ValueError(f"the tool {name}'s parameter {key!r}: a type ({', '.join(_TYPES)}) and "
                                 f"{sorted(_PARAMETER_KEYS - {'type'})}")
        tool = cls(name, description, parameters, Scope.from_dict(d.get("scope") or {}), root)
        tool.check({k: p["default"] for k, p in parameters.items() if "default" in p}, defaults_only=True)
        return tool

    def digest(self) -> str:
        """What an approval pins: every file of the tool, by name and content."""
        return _digest(self.dir)

    def schema(self) -> dict[str, Any]:
        """Its parameters as a JSON schema (for the agent that calls it)."""
        properties = {k: {"type": p["type"], **{j: p[j] for j in ("description", "default", "enum", "minimum", "maximum")
                                                if j in p},
                          **({"maxLength": p.get("max_length", MAX_STRING)} if p["type"] == "string" else {})}
                      for k, p in self.parameters.items()}
        return {"type": "object", "properties": properties, "additionalProperties": False,
                "required": [k for k, p in self.parameters.items() if "default" not in p]}

    def check(self, args: dict[str, Any], defaults_only: bool = False) -> dict[str, Any]:
        """``args`` as run() gets them (defaults filled in), or ValueError: nothing it didn't
        declare, each of its type and within its limits."""
        unknown = set(args) - set(self.parameters)
        if unknown:
            raise ValueError(f"{self.name} has no parameter {sorted(unknown)} (it has: {sorted(self.parameters)})")
        out = {}
        for key, p in self.parameters.items():
            if key not in args:
                if "default" in p:
                    out[key] = p["default"]
                elif not defaults_only:
                    raise ValueError(f"{self.name} needs {key}")
                continue
            value = args[key]
            if not isinstance(value, _TYPES[p["type"]]) or (isinstance(value, bool) and p["type"] != "boolean"):
                raise ValueError(f"{self.name}: {key} is a {p['type']}")
            if "enum" in p and value not in p["enum"]:
                raise ValueError(f"{self.name}: {key} is one of {p['enum']}")
            if isinstance(value, str) and len(value) > p.get("max_length", MAX_STRING):
                raise ValueError(f"{self.name}: {key} is at most {p.get('max_length', MAX_STRING)} characters")
            if not isinstance(value, (str, bool)) and not p.get("minimum", value) <= value <= p.get("maximum", value):
                raise ValueError(f"{self.name}: {key} is out of range")
            out[key] = value
        return out


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    for rel, data in _files(root):
        h.update(f"{rel}\0{len(data)}\0".encode() + data)
    return h.hexdigest()


def _default_executor(**opts: Any) -> Any:
    """The sandbox agentd would pick (sandbox.executor.default_executor), with ``opts``."""
    from agentd.sandbox.executor import DockerExecutor, KrunExecutor, colima_available, krun_available

    choice = os.environ.get("AGENTD_SANDBOX") or (
        "krun" if krun_available() else "krun-colima" if colima_available() else "docker")
    if choice == "docker":
        return DockerExecutor(**opts)
    return KrunExecutor(colima=choice == "krun-colima", **opts)


async def run_browser_tool(tool: BrowserTool, args: dict[str, Any], browser: Browser, *,
                           executor: Callable[..., Any] | None = None, home: str | Path | None = None,
                           digest: str | None = None) -> dict[str, Any]:
    """Run ``tool`` with ``args`` in a sandbox of its own, on a session of ``browser`` held to
    the tool's scope. Returns ``{"ok", "result" | "error", "report", "seconds", "log"}``:
    ``report`` is what the session did and what it was refused (Browser.scope_report).

    ``executor``: makes the sandbox from the options it's given (default: the one agentd would
    pick), e.g. ``lambda **o: KrunExecutor(colima=True, image="mine", **o)``. ``home``: where
    the run's files go while it lasts (default: the browser's). ``digest``: the approved
    :meth:`BrowserTool.digest`; anything else raises :class:`ToolChanged`."""
    from agentd.mcp_bridge import MCPBridge
    from agentd.ptc import setup_skills_directory
    from agentd.tool_decorator import ToolSet

    args, started = tool.check(args), time.time()
    home = use_home(home if home is not None else browser.home)
    (home / "tool-runs").mkdir(parents=True, exist_ok=True)
    # box/: all the sandbox sees (the tool, its arguments, its result). files/: the session's
    # screenshots and downloads, which the sandbox doesn't (nor can it point them elsewhere).
    run = Path(tempfile.mkdtemp(prefix=f"{tool.name}-", dir=home / "tool-runs")).resolve()
    box = run / "box"
    session = ex = bridge = None
    out: dict[str, Any] = {"ok": False}
    try:
        shutil.copytree(tool.dir, box / "tool", ignore=shutil.ignore_patterns(".*", "__pycache__"))
        if digest is not None and _digest(box / "tool") != digest:  # the copy it will run
            raise ToolChanged(f"{tool.name} changed since it was approved")
        (box / "args.json").write_text(json.dumps(args))
        session = browser.scoped(tool.scope, workspace=run / "files")
        tools = ToolSet()
        enable_browser_skills(session, tools=tools)
        minutes = tool.scope.minutes or DEFAULT_MINUTES
        ex = (executor or _default_executor)(tools=tools, home=home, models=False, sync_transcripts=False,
                                             timeout=int(60 * minutes) + 30, cpus=1, mem_mib=512)
        bridge = MCPBridge(socket_path=ex.bridge_socket_path)  # in this loop: so are the session's tools
        await bridge.start_async()
        await setup_skills_directory(box / "skills", None, {}, bridge_socket_path=ex.bridge_socket_path,
                                     bridge_cache={"bridge": bridge}, executor=ex)
        log, code = await ex.execute_python_async(_DRIVER, box, pythonpath=box / "skills")
        out["log"] = log[-4000:]
        await asyncio.to_thread(ex.close)  # nothing of the run is left to change what's read next
        ex = None
        got = _result(box / "result.json", code)
        out.update(ok="error" not in got, **{k: got[k] for k in ("result", "error", "trace") if k in got})
    except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()
            out["report"] = session.scope_report()
        if bridge is not None:
            with contextlib.suppress(Exception):
                await bridge.stop()
        if ex is not None:
            await asyncio.to_thread(ex.close)
        shutil.rmtree(run, ignore_errors=True)
        out["seconds"] = round(time.time() - started, 1)
    return out


def _result(path: Path, code: int) -> dict[str, Any]:
    """What the run left in its result file: read as a plain file, never through a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {"error": f"the run ended without a result (exit {code})"}
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_RESULT_BYTES + 1)
    if len(data) > MAX_RESULT_BYTES:
        return {"error": f"the result is over {MAX_RESULT_BYTES >> 20} MB"}
    try:
        got = json.loads(data)
    except ValueError:
        got = None
    return got if isinstance(got, dict) and ("result" in got or "error" in got) else {
        "error": f"the run left no readable result (exit {code})"}
