"""One sandbox session: the sandbox plus everything wired to it on the host.

A ``SandboxSession`` is what PTC's executor (:mod:`agentd.sandbox.executor`)
and the harnesses (Claude Code, Codex, ...) share, so switching harness keeps
the same sandbox: files, installed packages and running processes survive.
The sandbox is a libkrun microVM (``backend="krun"``) or a Docker container
(``backend="docker"``) or a Docker Sandboxes microVM (``backend="sbx"``);
everything else is identical.

It boots lazily with:
  * the workspace (and PTC's skills dir if outside it) at their host paths,
  * each harness's transcript folder from the host (see ``transcripts``),
  * sandbox-side endpoints: ``bridge`` (MCP bridge, for the skills CLI),
    ``anthropic`` and ``openai`` (model APIs, each via a host
    :class:`ModelProxy` that adds the real credential),

All of it lives on one event loop (the executor's), because the mux
connection is bound to the loop it was opened on.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from agentd.model_proxy import (Credentials, ModelProxy, ModelUpstream, default_anthropic_credentials,
                                default_openai_upstream)
from agentd.sandbox.base import DEFAULT_HOME, Endpoint, Sandbox
from agentd.sandbox.docker import DEFAULT_IMAGE, DockerSandbox
from agentd.sandbox.krun import KrunSandbox
from agentd.sandbox.sbx import SbxSandbox

DEFAULT_ROOTFS = Path(os.environ.get("AGENTD_ROOTFS", DEFAULT_HOME / "rootfs" / "agents"))
BACKENDS = ("krun", "docker", "sbx")
SANDBOX_USER = "agent"
SANDBOX_HOME = f"/home/{SANDBOX_USER}"
SANDBOX_BRIDGE_SOCKET = "/run/agentd/bridge.sock"
ANTHROPIC_ENDPOINT = ("tcp", "127.0.0.1", 8080)
OPENAI_ENDPOINT = ("tcp", "127.0.0.1", 8081)
# Real hostnames served inside the sandbox over TLS (agentd.sandbox.tls), for
# clients that require them: hostname -> sandbox loopback address.
TLS_HOSTS = {"chatgpt.com": "127.0.0.2"}
# Sandbox-side ports for extra model upstreams (see SandboxSession.model_upstream).
UPSTREAM_PORTS = range(8090, 8190)
SANDBOX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


@dataclass
class TranscriptMount:
    """A harness's session-log store: a host dir shared at a sandbox path,
    synced to ``native_dir`` (where the CLI keeps sessions on the host)."""

    sandbox_path: str
    host_dir: Path
    native_dir: Path | None = None


@dataclass
class SandboxSession:
    workspace: Path
    backend: str = "krun"
    rootfs: Path = DEFAULT_ROOTFS  # krun: base image directory (on the Colima VM's disk with colima)
    image: str = DEFAULT_IMAGE      # docker: image name
    colima: str | None = None       # krun: run inside this Colima profile's VM
    sbx_profile: str | None = None  # sbx: governance profile (None: sbx's local policy)
    sbx_template: str | None = None  # sbx: template with the harness CLIs (agentd-sandbox sbx setup)
    user: str = SANDBOX_USER
    cpus: int = 2
    mem_mib: int = 2048
    skills_dir: Path | None = None
    anthropic_credentials: Credentials | None = None
    # harness name -> where its transcripts go; filled in by the harnesses'
    # defaults (see agentd.harness) unless given explicitly.
    transcripts: dict[str, TranscriptMount] = field(default_factory=dict)
    # Host socket the MCP bridge listens on (PTC may pick it before boot).
    bridge_socket_path: Path | None = None
    # Root of the transcript stores (default ~/.agentd/transcripts).
    transcripts_root: Path | None = None
    # Copy transcripts to each CLI's native path after every turn.
    sync_transcripts: bool = True
    # Extra host directories shared read-only, as {sandbox_path: host_path}.
    read_only_mounts: dict[str, Path] = field(default_factory=dict)
    # Extra host directories the sandbox may change, as {sandbox_path: host_path}.
    writable_mounts: dict[str, Path] = field(default_factory=dict)
    # Network access through agentd's egress proxy (agentd.egress.Egress);
    # libkrun only. None: no network at all.
    egress: Any = None
    # Where this session's sockets and sandbox state live (see agentd.sandbox.base.use_home).
    home: Path = DEFAULT_HOME
    # False: no model endpoints and no transcript folders (a sandbox that only runs code:
    # its one way out is the bridge).
    models: bool = True

    def __post_init__(self) -> None:
        if self.backend not in BACKENDS:
            raise ValueError(f"unknown sandbox backend {self.backend!r}; expected one of {BACKENDS}")
        self.workspace = Path(self.workspace).resolve()
        self.tag = os.urandom(4).hex()
        self.home = Path(self.home)
        run_dir = self.home / "run"
        self.bridge_socket_path = self.bridge_socket_path or run_dir / f"{self.tag}-bridge.sock"
        self.sandbox: Sandbox | None = None
        self._proxies: list[ModelProxy] = []
        self.openai_credentials: Credentials | None = None
        self._upstreams: dict[ModelUpstream, str] = {}
        self._egress = None
        self._upstream_lock = asyncio.Lock()
        self.started_at: float | None = None  # time.monotonic() when the sandbox came up

    async def start(self) -> "SandboxSession":
        if self.sandbox is not None:
            return self
        from agentd.harness import default_transcript_mounts

        root = self.transcripts_root or (self.home / "transcripts" if self.home != DEFAULT_HOME else None)
        if self.models:
            for name, mount in default_transcript_mounts(self.workspace, root).items():
                self.transcripts.setdefault(name, mount)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.bridge_socket_path.parent.mkdir(parents=True, exist_ok=True)

        run_dir = self.home / "run"
        model_endpoints: dict[str, Endpoint] = {}
        tls_endpoints: dict[str, Endpoint] = {}
        proxies: list[ModelProxy] = []
        if self.models:
            anthropic = ModelProxy(
                run_dir / f"{self.tag}-anthropic.sock",
                self.anthropic_credentials or default_anthropic_credentials(),
            )
            upstream, self.openai_credentials, prefixes = default_openai_upstream()
            openai = ModelProxy(run_dir / f"{self.tag}-openai.sock", self.openai_credentials, upstream, prefixes)
            proxies = [anthropic, openai]
            model_endpoints = {"anthropic": Endpoint(ANTHROPIC_ENDPOINT, ("unix", str(anthropic.socket_path))),
                               "openai": Endpoint(OPENAI_ENDPOINT, ("unix", str(openai.socket_path)))}
            if upstream.startswith("https://chatgpt.com"):
                from agentd.sandbox.tls import server_context

                chatgpt = ModelProxy(run_dir / f"{self.tag}-chatgpt.sock", self.openai_credentials, upstream,
                                     prefixes, ssl_context=server_context("chatgpt.com"))
                proxies.append(chatgpt)
                tls_endpoints["chatgpt.com"] = Endpoint(
                    ("tcp", TLS_HOSTS["chatgpt.com"], 443), ("unix", str(chatgpt.socket_path)))
        # Credentials are only read when a request arrives, so starting them is free.
        for proxy in proxies:
            await proxy.start()
            self._proxies.append(proxy)

        mounts: dict[str, Path] = dict(self.writable_mounts)
        if self.skills_dir is not None and self.skills_dir.is_dir() and not self.skills_dir.is_relative_to(self.workspace):
            mounts[str(self.skills_dir)] = self.skills_dir
        for mount in self.transcripts.values():
            mount.host_dir.mkdir(parents=True, exist_ok=True)
            mounts[mount.sandbox_path] = mount.host_dir

        egress_extra: dict[str, Any] = {}
        if self.egress is not None:
            if self.backend != "krun":
                raise ValueError(
                    "egress (agentd's network proxy, fnox secrets and network approvals) is only available "
                    "with libkrun sandboxes; " + (
                        "an sbx sandbox's network is governed by its sbx policy profile (and `sbx secret`)"
                        if self.backend == "sbx" else "Docker sandboxes have no network"))
            from agentd.egress import EgressSession

            self._egress = EgressSession(self.egress, self.workspace, run_dir / f"{self.tag}-egress.sock",
                                         session=self.tag)
            try:
                await self._egress.start()
            except BaseException:
                await self._stop_proxies()
                raise
            egress_extra["net_streams"] = self._egress.socket_path

        common = dict(
            workspace=self.workspace,
            mounts=mounts,
            read_only_mounts=dict(self.read_only_mounts),
            endpoints={
                "bridge": Endpoint(("unix", SANDBOX_BRIDGE_SOCKET), ("unix", str(self.bridge_socket_path))),
                **model_endpoints,
                **tls_endpoints,
            },
            cpus=self.cpus,
            mem_mib=self.mem_mib,
            user=self.user,
            home=self.home,
        )
        if self.backend == "krun":
            sandbox: Sandbox = KrunSandbox(rootfs=self.rootfs, colima=self.colima, **egress_extra, **common)
        elif self.backend == "sbx":
            sandbox = SbxSandbox(profile=self.sbx_profile, template=self.sbx_template,
                                 no_proxy=tuple(TLS_HOSTS), **common)
        else:
            sandbox = DockerSandbox(image=self.image, **common)
        try:
            await sandbox.start()
            if tls_endpoints:
                await self._trust_tls_hosts(sandbox, list(tls_endpoints))
            if self._egress is not None:
                script, ca = self._egress.trust_script()
                out, code = await sandbox.exec(["/bin/sh", "-c", script], stdin=ca, user="root")
                if code != 0:
                    raise RuntimeError(f"installing the egress CA failed: {out.decode(errors='replace')}")
        except BaseException:
            await self._stop_proxies()
            if self._egress is not None:
                await self._egress.stop()
                self._egress = None
            raise
        self.sandbox = sandbox
        self.started_at = time.monotonic()
        return self

    async def model_upstream(self, upstream: ModelUpstream) -> str:
        """The base URL inside the sandbox for ``upstream``, proxied from the host.

        Started on first use: a :class:`ModelProxy` on the host that adds the
        key (if any) and, for ``api="chat"``, translates the Responses API, plus
        a sandbox-side endpoint on the next free port in UPSTREAM_PORTS."""
        if self.sandbox is None:
            raise RuntimeError("the sandbox session is not running")
        if not self.models:
            raise RuntimeError("this sandbox session has no model endpoints (models=False)")
        async with self._upstream_lock:
            if upstream in self._upstreams:
                return self._upstreams[upstream]
            index = len(self._upstreams)
            if index >= len(UPSTREAM_PORTS):
                raise RuntimeError("too many model upstreams in one sandbox session")
            port = UPSTREAM_PORTS[index]
            proxy = ModelProxy(
                self.home / "run" / f"{self.tag}-upstream{index}.sock",
                upstream.credentials(),
                upstream.origin,
                (upstream.path + "/",),
                responses_via_chat=upstream.base_url.rstrip("/") if upstream.api == "chat" else None,
                flatten_namespaces=True,
            )
            await proxy.start()
            self._proxies.append(proxy)
            await self.sandbox.add_endpoint(
                f"upstream{index}", Endpoint(("tcp", "127.0.0.1", port), ("unix", str(proxy.socket_path))))
            url = f"http://127.0.0.1:{port}{upstream.path}"
            self._upstreams[upstream] = url
            return url

    async def stop(self) -> None:
        if self.sandbox is not None:
            await self.sandbox.stop()
            self.sandbox = None
            await asyncio.to_thread(self.sync_transcripts_out)
        await self._stop_proxies()
        if self._egress is not None:
            await self._egress.stop()
            self._egress = None
        self.bridge_socket_path.unlink(missing_ok=True)

    async def _trust_tls_hosts(self, sandbox: Sandbox, hosts: list[str]) -> None:
        """Point ``hosts`` at their sandbox endpoints and trust agentd's CA (this sandbox only)."""
        from agentd.sandbox.tls import ensure_ca

        ca_cert, _ = ensure_ca()
        entries = "".join(f"{TLS_HOSTS[h]} {h}\\n" for h in hosts)
        out, code = await sandbox.exec(
            ["/bin/sh", "-c", f"printf '{entries}' >> /etc/hosts && cat >> /etc/ssl/certs/ca-certificates.crt"],
            stdin=ca_cert.read_bytes(), user="root",
        )
        if code != 0:
            raise RuntimeError(f"sandbox TLS setup failed: {out.decode(errors='replace')}")

    async def _stop_proxies(self) -> None:
        for proxy in self._proxies:
            await proxy.stop()
        self._proxies.clear()

    def sync_transcripts_out(self, harness: str | None = None) -> list[Path]:
        """Copy new/changed transcripts to the CLIs' native paths (blocking I/O)."""
        from agentd.harness.transcripts import sync_out

        if not self.sync_transcripts:
            return []
        copied: list[Path] = []
        for name, mount in self.transcripts.items():
            if mount.native_dir is not None and (harness is None or name == harness):
                copied += sync_out(mount.host_dir, mount.native_dir)
        return copied

    def pull_transcript(self, harness: str, session_id: str) -> list[Path]:
        """Bring a session from the native path into the store if newer there."""
        from agentd.harness.transcripts import pull_in

        mount = self.transcripts.get(harness)
        if mount is None or mount.native_dir is None or not self.sync_transcripts:
            return []
        return pull_in(harness, mount.host_dir, mount.native_dir, session_id)

    def base_env(self) -> dict[str, str]:
        """Environment every exec, shell and harness CLI gets in the sandbox."""
        skills = self.skills_dir or (self.workspace / "skills")
        env = {
            "PATH": f"{skills}:{SANDBOX_PATH}",
            "PTC_SKILLS_DIR": str(skills),
            "MCP_BRIDGE_SOCKET": SANDBOX_BRIDGE_SOCKET,
        }
        if self._egress is not None:
            env.update(self._egress.sandbox_env())  # secret placeholders, CA settings
        return env
