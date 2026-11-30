"""A device workflow as a skill: a script a human approved once, run in a sandbox of its own
that has nothing but narrow sessions of the devices it names: a browser held to a
browser_scope, a phone held to an android_scope, a Flipper held to a flipper_scope, an
RTL-SDR held to an sdr_scope.

A skill is a directory:

    elempleo_search/
      skill.toml    # what it's called, its parameters, what it may do on which device
      run.py       # def run(**parameters) -> something JSON can hold

    # skill.toml
    name = "elempleo_search"
    description = "Search elempleo.com for jobs; returns title, company, city and link of each."

    [parameters.query]
    type = "string"                    # string | integer | number | boolean
    description = "What to search for"
    [parameters.pages]
    type = "integer"
    default = 1                        # no default: required
    maximum = 5

    [browser]                          # browser_scope.Scope: all its browser session may do
    login = "www.elempleo.com"
    pages = 30
    minutes = 5
    allow = [{ host = "www.elempleo.com" }, { host = "*.elempleo.com", paths = ["/static/*"] }]

    # run.py: the device's tools, by the names an agent calls them
    from lib.tools import browser_open, browser_find

    def run(query, pages=1):
        browser_open(f"https://www.elempleo.com/co/ofertas-empleo/?q={query}")
        ...
        return {"jobs": jobs}

A phone workflow has a ``[phone]`` table instead (android_scope.Scope) and calls the phone
tools; a skill that names both gets a session of each:

    [phone]
    apps = ["com.amazon.mShop.android.shopping"]
    actions = 150
    minutes = 10

And one for a Flipper Zero a ``[flipper]`` table (flipper_scope.Scope): the saved captures
it may send, as they are now, and where it may listen:

    [flipper]
    send = [{ file = "/ext/subghz/Sauna_button.sub", sha256 = "9f2c…" }]
    sends = 3

or, for one that runs an app on it or writes a file it carries (``flipper_push("skill/x.txt",
...)``: a run's device sessions start with a copy of the approved skill), its whole command line:

    [flipper]
    cli = true
    minutes = 2

And an RTL-SDR an ``[sdr]`` table (sdr_scope.Scope): its container, for so many minutes:

    [sdr]
    minutes = 10

What it may reach on the network, beside its devices, is a ``[network]`` table
(network_scope.Network): connections to host:port as they are, and HTTP(S) requests checked
one by one, by method and path. A skill may name that alone:

    [network]
    connect = ["10.0.1.118:502"]
    http = [{ url = "https://10.0.2.58:8971/api/amcrest/*", cert = "ab12…" }]

    skill = DeviceSkill.load("elempleo_search")
    out = await run_skill(skill, {"query": "data engineer"}, {"browser": browser}, digest=approved)
    out["result"], out["report"]       # what run() returned; per device, what its session did and was refused

Each run boots a sandbox and throws it away: no network but its ``[network]``, no model
endpoints, no files but a copy of the skill, and on its bridge only the tools of its narrow sessions (no asking for
more). What the script does on a device is held to the scope by the device's gate, not by
the script: it can be wrong, and still not do more. ``digest`` pins the skill to what was
approved (:meth:`DeviceSkill.digest`): a skill that changed since isn't run.

A device kind (:data:`KINDS`) is what a skill can name: how its scope is read, and how a
session's tools are handed to the run. The device itself gives ``scoped(scope, workspace=)``,
a session that asks nobody for anything, with ``close()`` and ``scope_report()``; its scope
has ``from_dict``, ``to_dict``, ``describe()`` (lines for the human approving) and ``minutes``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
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

from agentd.sandbox.base import use_home

_NAME = re.compile(r"[a-z][a-z0-9_]{1,40}")
_TYPES: dict[str, tuple[type, ...]] = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
_PARAMETER_KEYS = {"type", "description", "default", "enum", "minimum", "maximum", "max_length"}
MAX_SKILL_BYTES = 1 << 20    # a skill's files, all told
MAX_RESULT_BYTES = 1 << 20   # what run() may return, as JSON
MAX_STRING = 500             # a string parameter's length, unless it says max_length
DEFAULT_MINUTES = 5          # a run's time, when its scopes give none


@dataclass(frozen=True)
class Kind:
    """A device a skill can name, by the table its scope is in."""
    scope: Callable[[dict[str, Any]], Any]   # the table -> its scope (ValueError when it isn't one)
    enable: Callable[[Any, Any], None]       # a scoped session, a ToolSet: the session's tools, in it


def _browser() -> Kind:
    from agentd.devices.browser import enable_browser_skills
    from agentd.devices.browser_scope import Scope
    return Kind(Scope.from_dict, lambda session, tools: enable_browser_skills(session, tools=tools))


def _phone() -> Kind:
    from agentd.devices.android import enable_android_skills
    from agentd.devices.android_scope import Scope
    return Kind(Scope.from_dict, lambda session, tools: enable_android_skills(session, tools=tools))


def _flipper() -> Kind:
    from agentd.devices.flipper import enable_flipper_skills
    from agentd.devices.flipper_scope import Scope
    return Kind(Scope.from_dict, lambda session, tools: enable_flipper_skills(session, tools=tools))


def _sdr() -> Kind:
    from agentd.devices.sdr import enable_sdr_skills
    from agentd.devices.sdr_scope import Scope
    return Kind(Scope.from_dict, lambda session, tools: enable_sdr_skills(session, tools=tools))


KINDS: dict[str, Callable[[], Kind]] = {"browser": _browser, "phone": _phone, "flipper": _flipper, "sdr": _sdr}  # made when a skill names one

# Runs in the sandbox, in the run's directory: the skill's run(**args), its result to a file.
_DRIVER = '''
import json, runpy, traceback
try:
    out = {"result": runpy.run_path("skill/run.py")["run"](**json.load(open("args.json")))}
    json.dumps(out)
except BaseException as e:
    out = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-4000:]}
with open("result.json", "w") as f:
    json.dump(out, f)
'''


class SkillChanged(Exception):
    """The skill's files aren't the ones that were approved."""


def _files(root: Path) -> list[tuple[str, bytes]]:
    """A skill's files (relative path, content), sorted: plain files only, nothing hidden."""
    out, size = [], 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"{rel} in the skill {root.name} isn't a plain file")
        if path.is_file():
            data = path.read_bytes()
            size += len(data)
            if size > MAX_SKILL_BYTES:
                raise ValueError(f"the skill {root.name} is over {MAX_SKILL_BYTES >> 20} MB")
            out.append((rel.as_posix(), data))
    return out


@dataclass(frozen=True)
class DeviceSkill:
    name: str
    description: str
    parameters: dict[str, dict[str, Any]]
    scopes: dict[str, Any]   # device kind -> its scope: the sessions a run gets
    dir: Path
    network: Any = None      # network_scope.Network: what a run reaches beside its devices

    @classmethod
    def load(cls, directory: str | Path) -> "DeviceSkill":
        root = Path(directory).resolve()
        if not (root / "run.py").is_file():
            raise ValueError(f"the skill {root.name} has no run.py")
        d = tomllib.loads((root / "skill.toml").read_text())
        unknown = set(d) - {"name", "description", "parameters", "network", *KINDS}
        if unknown:
            raise ValueError(f"unknown keys in {root.name}/skill.toml: {sorted(unknown)}")
        if not any(kind in d for kind in (*KINDS, "network")):
            raise ValueError(f"{root.name}/skill.toml says what it may do on a device or the network: "
                             f"[{'] or ['.join((*KINDS, 'network'))}]")
        name, description = str(d.get("name") or ""), str(d.get("description") or "").strip()
        if not _NAME.fullmatch(name):
            raise ValueError(f"a skill's name is lowercase letters, digits and _ ({name!r})")
        if not description:
            raise ValueError(f"the skill {name} needs a description")
        parameters = d.get("parameters") or {}
        for key, p in parameters.items():
            if not key.isidentifier() or set(p) - _PARAMETER_KEYS or p.get("type") not in _TYPES:
                raise ValueError(f"the skill {name}'s parameter {key!r}: a type ({', '.join(_TYPES)}) and "
                                 f"{sorted(_PARAMETER_KEYS - {'type'})}")
        scopes = {kind: KINDS[kind]().scope(d[kind]) for kind in KINDS if kind in d}
        from agentd.devices.network_scope import Network
        network = Network.from_dict(d["network"]) if "network" in d else None
        skill = cls(name, description, parameters, scopes, root, network)
        skill.check({k: p["default"] for k, p in parameters.items() if "default" in p}, defaults_only=True)
        return skill

    def digest(self) -> str:
        """What an approval pins: every file of the skill, by name and content."""
        return _digest(self.dir)

    def describe(self) -> list[str]:
        """What a run may do, a line each, for the human approving the skill."""
        return [line for scope in self.scopes.values() for line in scope.describe()] + (
            self.network.describe() if self.network is not None else [])

    @property
    def minutes(self) -> float:
        """How long a run may take: its longest session."""
        return max((s.minutes or DEFAULT_MINUTES for s in self.scopes.values()), default=DEFAULT_MINUTES)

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


async def run_skill(skill: DeviceSkill, args: dict[str, Any], devices: dict[str, Any], *,
                    executor: Callable[..., Any] | None = None, home: str | Path | None = None,
                    digest: str | None = None, network: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run ``skill`` with ``args`` in a sandbox of its own, on a session of each device it names
    (``devices``: kind -> device, ``{"browser": browser, "phone": phone}``) held to the skill's
    scope for it. Returns ``{"ok", "result" | "error", "report", "seconds", "log"}``:
    ``report`` is, per device, what its session did and what it was refused (scope_report).

    ``executor``: makes the sandbox from the options it's given (default: the one agentd would
    pick), e.g. ``lambda **o: KrunExecutor(colima=True, image="mine", **o)``. ``home``: where
    the run's files go while it lasts (default: a device's, else agentd's). ``digest``: the
    approved :meth:`DeviceSkill.digest`; anything else raises :class:`SkillChanged`. ``network``:
    what a ``[network]`` run may use of the host's (network_scope.Network.egress: ``logins``,
    ``fnox_bin``, ``fnox_cwd``)."""
    from agentd.mcp_bridge import MCPBridge
    from agentd.ptc import setup_skills_directory
    from agentd.tool_decorator import ToolSet

    args, started = skill.check(args), time.time()
    missing = [kind for kind in skill.scopes if devices.get(kind) is None]
    if missing:
        raise LookupError(f"{skill.name} needs a {' and a '.join(missing)}, and there's none here")
    if home is None:
        home = next((h for kind in skill.scopes if (h := getattr(devices[kind], "home", None))), None)
    home = use_home(home)
    (home / "skill-runs").mkdir(parents=True, exist_ok=True)
    # box/: all the sandbox sees (the skill, its arguments, its result). files/: the sessions'
    # screenshots and downloads, which the sandbox doesn't (nor can it point them elsewhere).
    run = Path(tempfile.mkdtemp(prefix=f"{skill.name}-", dir=home / "skill-runs")).resolve()
    box = run / "box"
    ex = bridge = None
    sessions: dict[str, Any] = {}
    out: dict[str, Any] = {"ok": False}
    try:
        shutil.copytree(skill.dir, box / "skill", ignore=shutil.ignore_patterns(".*", "__pycache__"))
        if digest is not None and _digest(box / "skill") != digest:  # the copy it will run
            raise SkillChanged(f"{skill.name} changed since it was approved")
        (box / "args.json").write_text(json.dumps(args))
        tools = ToolSet()
        for kind, scope in skill.scopes.items():  # each starts with the approved skill: files it hands a device
            shutil.copytree(box / "skill", run / "files" / kind / "skill")
            sessions[kind] = devices[kind].scoped(scope, workspace=run / "files" / kind)
            KINDS[kind]().enable(sessions[kind], tools)
        net = {"egress": skill.network.egress(run / "egress.jsonl", home, **(network or {}))} \
            if skill.network is not None else {}
        ex = (executor or _default_executor)(tools=tools, home=home, models=False, sync_transcripts=False,
                                             timeout=int(60 * skill.minutes) + 30, cpus=1, mem_mib=512, **net)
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
        for session in sessions.values():
            with contextlib.suppress(Exception):
                if inspect.isawaitable(closing := session.close()):
                    await closing
        out["report"] = {kind: session.scope_report() for kind, session in sessions.items()}
        if skill.network is not None:
            from agentd.devices.network_scope import report
            out["report"]["network"] = report(run / "egress.jsonl")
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
