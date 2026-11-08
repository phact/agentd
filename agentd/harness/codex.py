"""OpenAI Codex CLI as a harness, running entirely inside the sandbox session.

By default a conversation keeps one ``codex app-server`` (:mod:`agentd.harness.
codex_live`, on :mod:`agentd.harness.live`, like Claude Code's): a turn is a
message to it, a new question while a turn runs is folded into it, ``interrupt``
stops the turn and keeps the session, and a session idle for ``idle_minutes`` is
closed (the next turn resumes the thread). With ``persistent=False`` each turn is
one ``codex exec --json`` run (``codex exec resume <id>`` to continue a thread),
ended when the turn is. Either way Codex and every command it runs live in the
microVM. Codex's own sandboxing is turned
off (``--dangerously-bypass-approvals-and-sandbox``): the VM is the boundary.

Credentials never enter the sandbox. Codex's model calls go to the
sandbox-side ``openai`` endpoint (``openai_base_url``), tunneled to a host
proxy that adds the real credential:

  * ChatGPT login (host ``~/.codex/auth.json``): the sandbox gets a
    placeholder ChatGPT ``auth.json`` — dummy tokens with a far-future expiry
    so Codex never tries to refresh, carrying only the non-secret plan type
    and account id Codex uses to pick models — and the proxy swaps in the
    real ``Authorization`` / ``ChatGPT-Account-ID``.
  * ``OPENAI_API_KEY`` on the host: the sandbox gets a placeholder API key.
  * ``upstream=ModelUpstream(...)``: any OpenAI-compatible server (e.g. a
    LAN box), proxied from the host as its own sandbox-side endpoint; for a
    chat-completions-only server the proxy translates the Responses API,
    which is all Codex speaks.

``model`` is the default model (a call's ``model=`` wins), and ``config``
holds Codex config overrides passed as ``-c key=value`` on every turn, e.g.
``{"web_search": "disabled", "features": {"multi_agent": False}}``.
"""
from __future__ import annotations

import asyncio
import base64
import json
from contextlib import aclosing
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable

from agentd.harness.codex_live import CodexAppServer
from agentd.harness.events import HarnessEvent
from agentd.harness.live import LiveHarness, LiveTurn
from agentd.sandbox.executor import SandboxExecutor
from agentd.sandbox.session import OPENAI_ENDPOINT, SandboxSession
from agentd.model_proxy import CodexChatGPTCredentials, ModelUpstream

PLACEHOLDER = "agentd-sandbox-placeholder"


def _fake_jwt(claims: dict) -> str:
    """An unsigned JWT-shaped string; the proxy replaces it before anything leaves the host."""
    def b64(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}.{PLACEHOLDER}"


def _toml_value(value: Any) -> str:
    """A TOML value for ``codex -c key=value``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a JSON string is a valid TOML basic string
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))} = {_toml_value(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"can't express {value!r} as a Codex config value")


def config_args(config: dict[str, Any], prefix: str = "") -> list[str]:
    """``-c`` flags for Codex config overrides; nested dicts become dotted keys."""
    args: list[str] = []
    for key, value in config.items():
        dotted = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            args += config_args(value, dotted + ".")
        else:
            args += ["-c", f"{dotted}={_toml_value(value)}"]
    return args


UPSTREAM_PROVIDER = "agentd_upstream"


@dataclass
class CodexHarness(LiveHarness):
    executor: SandboxExecutor
    extra_args: list[str] = field(default_factory=list)  # extra `codex exec` flags (one-shot mode)
    upstream: ModelUpstream | None = None  # an OpenAI-compatible server instead of OpenAI
    model: str | None = None  # default model (a call's model= wins)
    config: dict[str, Any] = field(default_factory=dict)  # Codex config overrides
    persistent: bool = True  # one app-server per conversation (False: a `codex exec` per turn)
    idle_minutes: float = 10.0
    # Unprompted turns (Codex starting one on its own), as for ClaudeCodeHarness.
    on_unprompted: Callable[[LiveTurn], Any] | None = None
    name = "codex"
    _live: dict[str, CodexAppServer] = field(default_factory=dict, init=False, repr=False)
    _unprompted: asyncio.Queue | None = field(default=None, init=False, repr=False)
    _caller_loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)

    async def provider_args(self, session: SandboxSession) -> list[str]:
        if self.upstream is None:
            return []
        # Sandbox work runs on the executor's loop, like everything else here.
        base_url = await self.executor.run(session.model_upstream(self.upstream))
        return config_args({
            "model_provider": UPSTREAM_PROVIDER,
            "model_providers": {UPSTREAM_PROVIDER: {
                "name": self.upstream.name, "base_url": base_url, "wire_api": "responses",
                # A LAN model can be slow to start answering; the proxy sends keep-alives.
                "stream_idle_timeout_ms": 900_000,
            }},
        })

    def codex_home_files(self, session: SandboxSession) -> dict[str, str]:
        """``~/.codex`` contents for the sandbox user (no real credentials)."""
        base = f"http://{OPENAI_ENDPOINT[1]}:{OPENAI_ENDPOINT[2]}"
        creds = session.openai_credentials
        if isinstance(creds, CodexChatGPTCredentials):
            claims = creds.claims()
            far = int(time.time()) + 365 * 86400
            auth = {
                "auth_mode": "chatgpt",
                "OPENAI_API_KEY": None,
                "tokens": {
                    "id_token": _fake_jwt({"https://api.openai.com/auth": claims, "exp": far}),
                    "access_token": _fake_jwt({"exp": far}),
                    "refresh_token": PLACEHOLDER,
                    "account_id": claims.get("chatgpt_account_id"),
                },
                "last_refresh": datetime.now(timezone.utc).isoformat(),
            }
            # No URL overrides: ChatGPT mode requires https origins, so the
            # sandbox serves chatgpt.com itself (agentd.sandbox.tls) and Codex
            # talks to its usual https://chatgpt.com/backend-api/codex.
            base_url = None
        else:
            auth = {"auth_mode": "apikey", "OPENAI_API_KEY": PLACEHOLDER}
            base_url = f"{base}/v1"
        config = f"openai_base_url = {json.dumps(base_url)}\n" if base_url else ""
        config += f"\n[projects.{json.dumps(str(session.workspace))}]\ntrust_level = \"trusted\"\n"
        # Codex's usage metrics go straight to ab.chatgpt.com, not through the
        # model proxy: each run would ask the person to let the sandbox reach it.
        config += "\n[analytics]\nenabled = false\n"
        return {"config.toml": config, "auth.json": json.dumps(auth)}

    async def prepare(self, cwd) -> SandboxSession:
        session = await self.executor.ensure_session(cwd)
        if not getattr(session, "_codex_ready", False):
            for name, content in self.codex_home_files(session).items():
                out, code = await self.executor.run(session.sandbox.exec(
                    ["/bin/sh", "-c", f"mkdir -p ~/.codex && umask 077 && cat > ~/.codex/{name}"],
                    stdin=content.encode(),
                ))
                if code != 0:
                    raise RuntimeError(f"writing ~/.codex/{name} failed: {out.decode(errors='replace')}")
            session._codex_ready = True
        return session

    async def run(
        self,
        prompt: str,
        *,
        cwd,
        model: str | None = None,
        resume: str | None = None,
        append_system_prompt: str | None = None,
    ) -> AsyncIterator[HarnessEvent]:
        session = await self.prepare(cwd)
        if self.persistent:
            async for event in self._run_live(session, prompt, model=model or self.model, resume=resume,
                                              append_system_prompt=append_system_prompt):
                yield event
            return
        args = ["exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                "-C", str(session.workspace), *await self.provider_args(session),
                *config_args(self.config), *self.extra_args]
        model = model or self.model
        if model:
            args += ["-m", model]
        if append_system_prompt:
            args += ["-c", f"developer_instructions={json.dumps(append_system_prompt)}"]
        if resume:
            args += ["resume", resume]
        args.append("-")  # prompt on stdin

        thread_id, last_message, done, tail = resume, "", False, []
        lines = self.executor.stream_exec(["codex", *args], cwd=str(session.workspace), stdin=prompt.encode())
        async with aclosing(lines):  # closing it kills Codex in the sandbox
            async for kind, value in lines:
                if kind == "exit":
                    if not done:
                        yield HarnessEvent("result", text=f"codex exited {value.get('exit')}: " + "\n".join(tail),
                                           session_id=thread_id, is_error=True)
                    break
                try:
                    event = json.loads(value)
                except ValueError:
                    if value.strip():  # stderr is merged into the stream
                        tail = (tail + [value.decode(errors="replace")])[-20:]
                    continue
                etype = event.get("type")
                if etype == "thread.started":
                    thread_id = event.get("thread_id") or thread_id
                elif etype == "item.completed":
                    item = event.get("item") or {}
                    for ev in _item_events(item):
                        if ev.kind == "text":
                            last_message = ev.text
                        yield ev
                elif etype == "turn.completed":
                    done = True
                    yield HarnessEvent("result", text=last_message, session_id=thread_id, data=event.get("usage"))
                elif etype == "error":
                    # Non-fatal (e.g. "Reconnecting... 2/5"); turn.failed ends the turn.
                    yield HarnessEvent("tool_result", name="codex.error", data=event.get("message"), is_error=True)
                elif etype == "turn.failed":
                    err = event.get("error") or event
                    done = True
                    yield HarnessEvent("result", text=err.get("message", json.dumps(err)), session_id=thread_id,
                                       is_error=True)


    async def _process(self, session, *, model, resume, append_system_prompt) -> CodexAppServer:
        """The conversation's app-server (``resume``'s thread), else a new one. (Its argv needs
        the upstream's sandbox endpoint, so it's built here rather than in _new_session.)"""
        proc = self._live.get(resume) if resume else None
        if proc is not None and proc.alive:
            if model:
                await proc.set_model(model)  # each turn names its model
            return proc
        argv = ["codex", "app-server", *await self.provider_args(session), *config_args(self.config)]
        thread = {"cwd": str(session.workspace)}
        if append_system_prompt:
            thread["developerInstructions"] = append_system_prompt
        proc = CodexAppServer(self.executor, argv, cwd=str(session.workspace), env={}, model=model,
                              thread=thread, **self._callbacks())
        if resume:
            proc.session_id = resume
            self._live[resume] = proc
        await proc.start()
        return proc


def _item_events(item: dict[str, Any]) -> list[HarnessEvent]:
    """Neutral events for one completed Codex item (a tool's use and result share its id)."""
    kind, iid = item.get("type"), item.get("id", "")
    if kind == "agent_message":
        return [HarnessEvent("text", text=item.get("text", ""))]
    if kind == "command_execution":
        return [
            HarnessEvent("tool_use", name="shell", data={"command": item.get("command")}, id=iid),
            HarnessEvent("tool_result", name="shell", data=item.get("aggregated_output", ""), id=iid,
                         is_error=item.get("exit_code") not in (0, None)),
        ]
    if kind == "mcp_tool_call":
        name = f"{item.get('server')}.{item.get('tool')}"
        return [
            HarnessEvent("tool_use", name=name, data=item.get("arguments"), id=iid),
            HarnessEvent("tool_result", name=name, data=item.get("result") or item.get("error"), id=iid,
                         is_error=item.get("error") is not None),
        ]
    if kind == "web_search":
        return [
            HarnessEvent("tool_use", name="web_search", data={"query": item.get("query")}, id=iid),
            HarnessEvent("tool_result", name="web_search", data=item.get("results") or "", id=iid),
        ]
    if kind == "file_change":
        changes = item.get("changes") or []
        summary = "\n".join(f"{c.get('kind')} {c.get('path')}" for c in changes)
        return [
            HarnessEvent("tool_use", name="apply_patch", data=changes, id=iid),
            HarnessEvent("tool_result", name="apply_patch", data=summary, id=iid,
                         is_error=item.get("status") == "failed"),
        ]
    return []
