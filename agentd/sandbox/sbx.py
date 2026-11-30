"""Docker Sandboxes (``sbx``) backend: one sbx microVM per sandbox.

Same model as the other backends, with an sbx sandbox as the boundary:

  * ``sbx create ... shell <shares>`` makes the microVM, under a governance
    profile if one is given (``profile``) and from a template that has the
    harness CLIs (``template``; see ``agentd-sandbox sbx setup``).
  * The channel is the host-held ``sbx exec -i -u root`` process: sandboxd
    speaks the mux protocol on its stdin/stdout (``--stdio``), as with Docker.
    Commands, the MCP bridge and the model proxies go over it, so credentials
    stay on the host.
  * ``sbx rm -f`` removes the microVM on stop.

Unlike the other backends the sandbox has a network: whatever sbx's policy
(the profile, or the local policy) allows, through sbx's own proxy. agentd
adds nothing to it and takes nothing away; its egress proxy, fnox secrets and
network approvals are libkrun-only. Commands in the sandbox inherit sbx's
proxy settings (``HTTPS_PROXY``, ...), with agentd's own loopback endpoints
exempted.

Shared directories must be somewhere sbx may mount (under the home directory,
not ``/tmp``), which includes agentd's home (``~/.agentd``).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from agentd.sandbox.base import DEFAULT_HOME, HERE, SANDBOX_FILES, Sandbox

NAME_PREFIX = "agentd-"
# Hosts agentd serves on the sandbox's loopback: never through sbx's proxy.
NO_PROXY = ("localhost", "127.0.0.1", "127.0.0.2", "::1")


def templates_file(home: Path | None = None) -> Path:
    """Where ``agentd-sandbox sbx setup`` records the templates it built."""
    return Path(home or DEFAULT_HOME) / "sbx" / "templates.json"


def load_templates(home: Path | None = None) -> dict:
    """``{"default": name, "templates": {full name: {"harnesses": {...}, "built": ...}}}``."""
    try:
        data = json.loads(templates_file(home).read_text())
    except (OSError, ValueError):
        return {"default": None, "templates": {}}
    data.setdefault("default", None)
    data.setdefault("templates", {})
    return data


def default_template(home: Path | None = None) -> str | None:
    return load_templates(home)["default"]


def full_template_name(name: str) -> str:
    """``agentd-agents:1`` -> ``docker.io/library/agentd-agents:1`` (how sbx stores a saved template)."""
    if ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    first = name.split("/", 1)[0]
    if "/" not in name:
        return f"docker.io/library/{name}"
    if "." not in first and ":" not in first and first != "localhost":
        return f"docker.io/{name}"
    return name


def sbx_run(sbx: str, *args: str, timeout: float = 60, input: str | None = None) -> subprocess.CompletedProcess:
    """Run an sbx command that must never prompt."""
    return subprocess.run([sbx, *args], capture_output=True, text=True, timeout=timeout,
                          input=input, stdin=None if input is not None else subprocess.DEVNULL)


def list_sandboxes(sbx: str = "sbx") -> list[str]:
    r = sbx_run(sbx, "ls", "--json")
    if r.returncode != 0:
        raise RuntimeError(f"sbx ls failed: {(r.stderr or r.stdout).strip()}")
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return []
    items = data.get("sandboxes", []) if isinstance(data, dict) else data
    return [i["name"] for i in items or [] if isinstance(i, dict) and i.get("name")]


def list_profiles(sbx: str = "sbx") -> list[str]:
    r = sbx_run(sbx, "policy", "profile", "ls", "--json")
    if r.returncode != 0:
        return []
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return []
    items = data.get("profiles", []) if isinstance(data, dict) else data
    return [i if isinstance(i, str) else i.get("name", "") for i in items or []]


def list_templates(sbx: str = "sbx") -> list[str]:
    r = sbx_run(sbx, "template", "ls", "--json")
    if r.returncode != 0:
        return []
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return []
    items = data.get("templates", data.get("images", [])) if isinstance(data, dict) else data
    names = []
    for i in items or []:
        if isinstance(i, dict) and i.get("repository"):
            names.append(f"{i['repository']}:{i.get('tag') or 'latest'}")
    return names


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def prune_orphans(home: Path | None = None, sbx: str = "sbx") -> list[str]:
    """Remove sbx sandboxes agentd made under ``home`` whose agentd process is gone.

    A sandbox outlives a crashed agentd (sbx's daemon keeps it), so each
    session records its sandbox's name and its owner's pid; this removes the
    ones whose owner no longer runs. Returns the names removed."""
    sessions = Path(home or DEFAULT_HOME) / "sessions"
    removed = []
    for record in sorted(sessions.glob("*/sbx.json")):
        try:
            data = json.loads(record.read_text())
            name, pid = str(data["name"]), int(data["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not name.startswith(NAME_PREFIX) or _alive(pid):
            continue
        r = sbx_run(sbx, "rm", "-f", name, timeout=120)
        if r.returncode == 0 or name not in list_sandboxes(sbx):
            removed.append(name)
            shutil.rmtree(record.parent, ignore_errors=True)
    return removed


@dataclass(kw_only=True)
class SbxSandbox(Sandbox):
    # Governance profile for the sandbox (``sbx policy profile ls``). None:
    # sbx's local policy applies.
    profile: str | None = None
    # Template (image) to boot. None: sbx's stock shell image, which has no harness CLIs.
    template: str | None = None
    sbx: str = "sbx"
    # Names besides NO_PROXY's that agentd serves on the sandbox's loopback (see session.TLS_HOSTS).
    no_proxy: tuple[str, ...] = ()
    create_timeout: float = 300.0
    boot_timeout: float = 30.0
    _proc: asyncio.subprocess.Process | None = field(default=None, init=False, repr=False)
    _created: bool = field(default=False, init=False, repr=False)
    _user_ids: tuple[int, int] | None = field(default=None, init=False, repr=False)

    backend = "sbx"

    @property
    def sandbox_name(self) -> str:
        return f"{NAME_PREFIX}{self.id}"

    def create_argv(self, code_dir: Path) -> list[str]:
        argv = [self.sbx, "create", "--no-progress", "--name", self.sandbox_name,
                "--cpus", str(self.cpus), "--memory", f"{self.mem_mib}m"]
        if self.profile:
            argv += ["--profile", self.profile]
        if self.template:
            argv += ["--template", self.template, "--pull", "never"]
        argv.append("shell")
        shares = self._shares()
        # sbx's first folder must be writable: the workspace, else an empty one of the session's.
        primary = self.workspace_path
        if primary is None:
            scratch = self.session_dir / "work"
            scratch.mkdir(parents=True, exist_ok=True)
            argv.append(str(scratch))
        else:
            argv.append(primary)
        for _, target, host, read_only in shares:
            if target == primary and not read_only:
                continue
            spec = str(host) if target == str(host) else f"{host}:{target}"
            argv.append(spec + (":ro" if read_only else ""))
        argv.append(f"{code_dir}:ro")
        return argv

    def exec_argv(self, code_dir: Path) -> list[str]:
        argv = [self.sbx, "exec", "-i", "-u", "root"]
        for k, v in self.env.items():
            argv += ["-e", f"{k}={v}"]
        # Commands inherit sandboxd's environment, which is sbx's (its proxy
        # settings among it); keep agentd's loopback endpoints off that proxy.
        extra = ",".join((*NO_PROXY, *self.no_proxy))
        script = (f'export NO_PROXY="${{NO_PROXY:+$NO_PROXY,}}{extra}" no_proxy="${{no_proxy:+$no_proxy,}}{extra}"; '
                  f'exec python3 -P {shlex.quote(str(code_dir / "sandboxd.py"))} --stdio')
        return [*argv, self.sandbox_name, "/bin/sh", "-c", script]

    async def _sbx(self, *args: str, timeout: float) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.sbx, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return 124, f"sbx {args[0]} did not finish in {timeout:.0f}s"
        return proc.returncode or 0, out.decode(errors="replace").strip()

    async def _boot(self) -> None:
        if shutil.which(self.sbx) is None:
            raise RuntimeError("sbx (Docker Sandboxes) is not installed")
        code_dir = self.session_dir / "agentd"
        code_dir.mkdir(parents=True, exist_ok=True)
        for name in SANDBOX_FILES:
            shutil.copy2(HERE / name, code_dir / name)
        argv = self.create_argv(code_dir)
        (self.session_dir / "sbx.json").write_text(json.dumps({"name": self.sandbox_name, "pid": os.getpid()}))
        self._created = True  # from here on, stop() removes it (a failed create may leave one behind)
        code, out = await self._sbx(*argv[1:], timeout=self.create_timeout)
        if code != 0:
            raise RuntimeError(f"sbx create failed ({shlex.join(argv)}): {out[-2000:]}")

        log = open(self.session_dir / "console.log", "wb")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.exec_argv(code_dir), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=log, limit=16 * 1024 * 1024)
        finally:
            log.close()
        try:
            await self._attach(self._proc.stdout, self._proc.stdin, timeout=self.boot_timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"sbx sandbox {self.sandbox_name} did not come up: {self._console_tail()}") from None
        except Exception as e:
            raise RuntimeError(f"sbx sandbox {self.sandbox_name} failed to start: {e}; {self._console_tail()}") from e

        if self.user:
            out_b, code = await self.exec(["/bin/sh", "-c", f"id -u {shlex.quote(self.user)} && id -g {shlex.quote(self.user)}"],
                                          user="root")
            ids = out_b.decode(errors="replace").split()
            if code != 0 or len(ids) != 2:
                raise RuntimeError(f"the sbx template has no user {self.user!r} "
                                   f"(template: {self.template or 'the stock shell image'})")
            self._user_ids = (int(ids[0]), int(ids[1]))

    def _expected_user_ids(self) -> tuple[int, int]:
        # sbx maps the sandbox user's files to the host user itself, whatever the ids.
        return self._user_ids or super()._expected_user_ids()

    def _setup_commands(self) -> list[str]:
        if not self.user:
            return []
        # sbx creates missing mount points as root; give the user the ones
        # inside its home (e.g. ~/.claude for ~/.claude/projects).
        home = Path(f"/home/{self.user}")
        dirs = set()
        for _, target, _, _ in self._shares():
            path = Path(target)
            if path.is_relative_to(home):
                parent = path.parent
                while parent != home and parent.is_relative_to(home):
                    dirs.add(str(parent))
                    parent = parent.parent
        return [f"chown {self.user}: " + " ".join(shlex.quote(d) for d in sorted(dirs))] if dirs else []

    async def _teardown(self) -> None:
        if self._proc is not None:
            try:
                await asyncio.wait_for(self._proc.wait(), 10)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                await self._proc.wait()
        if self._created:
            code, out = await self._sbx("rm", "-f", self.sandbox_name, timeout=120)
            if code != 0 and "not found" not in out.lower() and "no such" not in out.lower():
                # Keep the record so `agentd-sandbox sbx prune` can find it.
                raise RuntimeError(f"sbx rm {self.sandbox_name} failed: {out[-500:]}")
            self._created = False


# --------------------------------------------------------------------------- #
# Building the template (agentd-sandbox sbx setup)
# --------------------------------------------------------------------------- #

TEMPLATE_NAME = "agentd-agents"
# What the build downloads from; allowed for the build sandbox alone when no
# build profile is given.
BUILD_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
               "claude.ai", "downloads.claude.ai", "storage.googleapis.com", "deb.debian.org")
# Harness CLIs the template gets (the ones with a place in Docker Sandboxes): CLI name -> version command.
TEMPLATE_CLIS = {"claude": "claude --version", "codex": "codex --version"}

_INSTALL = r"""
set -eu
export DEBIAN_FRONTEND=noninteractive
missing=""
for c in git rg ps unzip curl; do command -v "$c" >/dev/null 2>&1 || missing="$missing $c"; done
if [ -n "$missing" ]; then
  echo "installing packages (missing:$missing)"
  apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git ripgrep procps unzip
  rm -rf /var/lib/apt/lists/*
fi
id agent >/dev/null 2>&1 || useradd --create-home --shell /bin/bash agent
arch="$(uname -m)"
mkdir -p /opt/codex
curl -fsSL "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-package-${arch}-unknown-linux-musl.tar.gz" \
  | tar -xz -C /opt/codex
rm -rf /opt/codex/codex-resources/voice
ln -sf /opt/codex/bin/codex /usr/local/bin/codex
su agent -c "curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_CODE_VERSION}"
ln -sf /home/agent/.local/bin/claude /usr/local/bin/claude
ln -sf "$(command -v python3)" /usr/local/bin/python3 2>/dev/null || true
"""


def pinned_versions() -> dict[str, str]:
    """The harness versions agentd's own image pins (images/agents/Dockerfile)."""
    import re

    text = (HERE / "images" / "agents" / "Dockerfile").read_text()
    return dict(re.findall(r"^ARG (\w+_VERSION)=(\S+)$", text, re.MULTILINE))


def agentd_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("agentd")
    except PackageNotFoundError:
        return "dev"


def setup_plan(build_profile: str | None, name: str, tag: str) -> list[str]:
    full = full_template_name(f"{name}:{tag}")
    versions = pinned_versions()
    network = (f"under sbx profile {build_profile!r}" if build_profile else
               "with these hosts allowed for that sandbox only: " + ", ".join(BUILD_HOSTS))
    return [
        f"create a temporary sbx sandbox (stock shell image, no shared folders) {network}",
        f"install in it: Codex {versions.get('CODEX_VERSION')}, Claude Code {versions.get('CLAUDE_CODE_VERSION')} "
        "(and git, ripgrep, procps, unzip if missing)",
        f"save it as sbx template {full} and remove the sandbox",
        f"record the template in {templates_file()}",
    ]


def setup(build_profile: str | None = None, name: str = TEMPLATE_NAME, tag: str | None = None, *,
          sbx: str = "sbx", home: Path | None = None, log=print) -> dict:
    """Build the sbx template with the harness CLIs; returns its record.

    Boots sbx's stock shell image, installs Codex and Claude Code as agentd's
    own image does, and saves the result with ``sbx template save``. The build
    needs the network: ``build_profile`` is an sbx profile that allows GitHub
    and the Claude Code download host; without one, :data:`BUILD_HOSTS` are
    allowed for the build sandbox only (it is removed afterwards)."""
    import time

    if shutil.which(sbx) is None:
        raise RuntimeError("sbx (Docker Sandboxes) is not installed")
    if build_profile and build_profile not in list_profiles(sbx):
        raise RuntimeError(f"no sbx profile {build_profile!r} (see `sbx policy profile ls`)")
    tag = tag or agentd_version()
    full = full_template_name(f"{name}:{tag}")
    box = f"{NAME_PREFIX}build-{os.urandom(3).hex()}"
    versions = pinned_versions()

    def run(*args: str, timeout: float = 120, input: str | None = None) -> str:
        r = sbx_run(sbx, *args, timeout=timeout, input=input)
        if r.returncode != 0:
            raise RuntimeError(f"sbx {' '.join(args[:3])} failed: {(r.stdout + r.stderr).strip()[-3000:]}")
        return r.stdout

    create = ["create", "--no-progress", "--name", box]
    if build_profile:
        create += ["--profile", build_profile]
    log(f"creating build sandbox {box}")
    try:
        run(*create, "shell", timeout=600)
        if not build_profile:
            run("policy", "allow", "network", "--sandbox", box, ",".join(BUILD_HOSTS))
        log("installing the harness CLIs")
        env = [a for k in ("CODEX_VERSION", "CLAUDE_CODE_VERSION") for a in ("-e", f"{k}={versions[k]}")]
        try:
            run("exec", "-i", "-u", "root", *env, box, "/bin/sh", "-s", timeout=1200, input=_INSTALL)
        except RuntimeError as e:
            hint = (f"profile {build_profile!r} must allow " if build_profile else
                    "sbx's policy (perhaps your organization's) must allow ") + ", ".join(BUILD_HOSTS)
            raise RuntimeError(f"{e}\nThe build downloads the CLIs: {hint}. `sbx policy log` shows what was denied.") from None
        harnesses = {}
        for cli, command in TEMPLATE_CLIS.items():
            out = run("exec", "-u", "agent", box, "/bin/sh", "-c", f"PATH=/usr/local/bin:$PATH {command}").strip()
            harnesses[cli] = out.splitlines()[-1] if out else "?"
            log(f"  {cli}: {harnesses[cli]}")
        run("stop", box, timeout=300)
        log(f"saving template {full}")
        run("template", "save", box, f"{name}:{tag}", timeout=1200)
    finally:
        sbx_run(sbx, "rm", "-f", box, timeout=300)
    record = {"harnesses": harnesses, "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "agentd": agentd_version(), "build_profile": build_profile}
    data = load_templates(home)
    data["templates"][full] = record
    data["default"] = full
    path = templates_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    log(f"template {full} is ready (recorded in {path})")
    return {"name": full, **record}


def status_report(profile: str | None = None, sbx: str = "sbx") -> tuple[bool, str]:
    """(ready, report) for the sbx backend: installed, the profile, the default template and its CLIs."""
    if shutil.which(sbx) is None:
        return False, "sbx: not installed (https://docs.docker.com/ai/sandboxes/)"
    lines, ready = [], True
    try:
        profiles, templates = list_profiles(sbx), list_templates(sbx)
        list_sandboxes(sbx)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        return False, f"sbx: not usable: {e}"
    lines.append("sbx profiles: " + (", ".join(profiles) or "none (sbx's local policy applies)"))
    if profile is not None:
        ok = profile in profiles
        ready &= ok
        lines.append(f"profile {profile}: {'found' if ok else 'NOT FOUND'}")
    data = load_templates()
    default = data["default"]
    if default is None:
        ready = False
        lines.append("template: none built (run `agentd-sandbox sbx setup`)")
    else:
        present = default in templates
        ready &= present
        clis = ", ".join(f"{k} ({v})" for k, v in data["templates"].get(default, {}).get("harnesses", {}).items())
        lines.append(f"template {default}: {'present' if present else 'MISSING from `sbx template ls`'}; harnesses: {clis}")
    return ready, "\n".join(lines)
