"""omp (oh-my-pi) as a harness, running entirely inside the sandbox session.

By default a conversation keeps one ``omp --mode rpc`` (:mod:`agentd.harness.
omp_live`, on :mod:`agentd.harness.live`, like Claude Code's): a turn is a
message to it, a new question while a turn runs steers it, ``interrupt`` aborts
the run and keeps the session, and a session idle for ``idle_minutes`` is closed
(the next turn resumes it). With ``persistent=False`` each turn is one
``omp -p --mode json`` run (``--resume <id>`` to continue), prompt on stdin,
inside the sandbox. Its model calls go to a provider agentd
writes into ``~/.omp/agent/models.yml`` (see :mod:`agentd.harness.routes`),
always through a host proxy that holds the real credential. Tool approval is
``yolo``: the sandbox is the boundary.

Options: ``model`` (default model; a call's ``model=`` wins), ``upstream``
(a :class:`~agentd.model_proxy.ModelUpstream`), ``config`` (omp settings,
passed as a ``--config`` overlay), ``context_window`` / ``max_tokens`` (the
model's limits, which omp can't look up for a custom provider).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from agentd.harness import routes
from agentd.harness.events import HarnessEvent
from agentd.harness.live import LiveHarness, LiveTurn
from agentd.model_proxy import ModelUpstream
from agentd.sandbox.executor import SandboxExecutor
from agentd.sandbox.session import SandboxSession

_API = {"anthropic": "anthropic-messages", "openai-responses": "openai-responses", "openai-chat": "openai-completions"}
PROVIDER = "agentd"


@dataclass
class OmpHarness(LiveHarness):
    executor: SandboxExecutor
    extra_args: list[str] = field(default_factory=list)  # extra `omp` flags
    upstream: ModelUpstream | None = None
    model: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    context_window: int = 128_000
    max_tokens: int = 16_384
    persistent: bool = True  # one `omp --mode rpc` per conversation (False: an `omp -p` per turn)
    idle_minutes: float = 10.0
    # Unprompted turns (a background job's output waking the session), as for ClaudeCodeHarness.
    on_unprompted: Callable[[LiveTurn], Any] | None = None
    name = "omp"
    _live: dict = field(default_factory=dict, init=False, repr=False)
    _unprompted: asyncio.Queue | None = field(default=None, init=False, repr=False)
    _caller_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)

    async def prepare(self, cwd) -> SandboxSession:
        return await self.executor.ensure_session(cwd)

    async def _write(self, session: SandboxSession, path: str, content: str) -> None:
        cache = session.__dict__.setdefault("_omp_files", {})
        if cache.get(path) == content:
            return
        out, code = await self.executor.run(session.sandbox.exec(
            ["/bin/sh", "-c", f'mkdir -p "$(dirname {path})" && cat > {path}'], stdin=content.encode()))
        if code != 0:
            raise RuntimeError(f"writing {path} failed: {out.decode(errors='replace')}")
        cache[path] = content

    def models_file(self, route: routes.ModelRoute) -> str:
        base = route.origin if route.api == "anthropic" else route.base_url
        return json.dumps({"providers": {PROVIDER: {  # JSON is valid YAML
            "baseUrl": base, "api": _API[route.api], "apiKey": routes.PLACEHOLDER_KEY,
            "models": [{"id": route.model, "name": route.model,
                        "contextWindow": self.context_window, "maxTokens": self.max_tokens}],
        }}}, indent=2)

    def argv(self, route: routes.ModelRoute, *, resume: str | None, append_system_prompt: str | None,
             config_path: str | None, live: bool = False) -> list[str]:
        mode = ["--mode", "rpc"] if live else ["-p", "--mode", "json"]
        argv = ["omp", *mode, "--model", f"{PROVIDER}/{route.model}",
                "--approval-mode", "yolo", "--no-title", "--no-lsp"]
        if resume:
            argv += ["--resume", resume]
        if append_system_prompt:
            argv += ["--append-system-prompt", append_system_prompt]
        if config_path:
            argv += ["--config", config_path]
        return argv + list(self.extra_args)

    async def run(self, prompt: str, *, cwd, model: str | None = None, resume: str | None = None,
                  append_system_prompt: str | None = None) -> AsyncIterator[HarnessEvent]:
        session = await self.prepare(cwd)
        if self.persistent:
            async for event in self._run_live(session, prompt, model=model or self.model, resume=resume,
                                              append_system_prompt=append_system_prompt):
                yield event
            return
        route, config_path = await self._setup(session, model or self.model)
        argv = self.argv(route, resume=resume, append_system_prompt=append_system_prompt, config_path=config_path)
        lines = self.executor.stream_exec(argv, cwd=str(session.workspace), stdin=prompt.encode())
        parser = OmpEvents(resume)
        async with aclosing(lines):  # closing it kills omp in the sandbox
            async for kind, value in lines:
                if kind == "exit":
                    for event in parser.finish(value.get("exit")):
                        yield event
                    break
                for event in parser.feed(value):
                    yield event


    async def _setup(self, session: SandboxSession, model: str | None) -> tuple[routes.ModelRoute, str | None]:
        """The model's route, written into omp's models.yml, and the settings overlay's path."""
        route = await routes.resolve(self.executor, session, model, self.upstream, "omp")
        await self._write(session, "/home/agent/.omp/agent/models.yml", self.models_file(route))
        config_path = None
        if self.config:
            text = json.dumps(self.config, indent=2)
            config_path = f"/home/agent/.omp/agent/agentd-{hashlib.sha256(text.encode()).hexdigest()[:12]}.yml"
            await self._write(session, config_path, text)
        return route, config_path

    async def _process(self, session, *, model, resume, append_system_prompt):
        """The conversation's ``omp --mode rpc`` (``resume``'s), else a new one; another model
        means a new one (it reads its model from models.yml at start)."""
        from agentd.harness.omp_live import OmpRpcSession

        proc = self._live.get(resume) if resume else None
        if proc is not None and proc.alive:
            if not model or model == proc.model:
                return proc
            await proc.close()
        route, config_path = await self._setup(session, model)
        argv = self.argv(route, resume=resume, append_system_prompt=append_system_prompt, config_path=config_path,
                         live=True)
        proc = OmpRpcSession(self.executor, argv, cwd=str(session.workspace), env={}, model=model,
                             **self._callbacks())
        if resume:
            proc.session_id = resume
            self._live[resume] = proc
        await proc.start()
        return proc


class OmpEvents:
    """omp's ``--mode json`` lines -> harness events."""

    def __init__(self, session_id: str | None = None):
        self.session_id = session_id
        self.last_text = ""
        self.error: str | None = None
        self.ended = False
        self.tail: list[str] = []

    def feed(self, line: bytes) -> list[HarnessEvent]:
        try:
            e = json.loads(line)
        except ValueError:
            if line.strip():
                self.tail = (self.tail + [line.decode(errors="replace")])[-20:]
            return []
        t = e.get("type")
        if t == "session":
            self.session_id = e.get("id") or self.session_id
        elif t == "tool_execution_start":
            return [HarnessEvent("tool_use", name=e.get("toolName", ""), data=e.get("args"), id=e.get("toolCallId", ""))]
        elif t == "tool_execution_end":
            result = e.get("result") or {}
            return [HarnessEvent("tool_result", name=e.get("toolName", ""), data=result.get("content", result),
                                 id=e.get("toolCallId", ""), is_error=bool(e.get("isError")))]
        elif t == "message_end":
            msg = e.get("message") or {}
            if msg.get("role") != "assistant":
                return []
            if msg.get("stopReason") == "error" or msg.get("errorMessage"):
                self.error = msg.get("errorMessage") or "the model call failed"
            text = "".join(c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text")
            if text:
                self.last_text = text
                return [HarnessEvent("text", text=text)]
        elif t == "agent_end":
            self.ended = True
        return []

    def finish(self, exit_code: Any) -> list[HarnessEvent]:
        if self.error or not self.ended or exit_code not in (0, None):
            message = self.error or f"omp exited {exit_code}: " + "\n".join(self.tail)
            return [HarnessEvent("result", text=message, session_id=self.session_id, is_error=True)]
        return [HarnessEvent("result", text=self.last_text, session_id=self.session_id)]
