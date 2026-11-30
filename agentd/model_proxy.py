"""Credential-injecting model API proxy.

Sandboxes never hold model credentials. A harness inside the sandbox points
its base URL (e.g. ``ANTHROPIC_BASE_URL``) at a sandbox-side endpoint, the
sandbox connector tunnels that to this proxy on the host, and the proxy
strips whatever auth the sandbox sent, adds the real credential, and streams
the upstream response back untouched.

The proxy listens on a host Unix socket, so it is not reachable over the
network; sandboxes reach it only through their host-dialed connection.

Credential sources:
  * ``ApiKeyCredentials``          -> ``x-api-key`` (Anthropic API key)
  * ``ClaudeKeychainCredentials``  -> the Claude Code subscription OAuth token
    from the macOS Keychain, sent as ``Authorization: Bearer``.
  * ``BearerCredentials``          -> ``Authorization: Bearer`` (OpenAI API key)
  * ``CodexChatGPTCredentials``    -> the Codex CLI's ChatGPT login from
    ``~/.codex/auth.json``: ``Authorization`` plus ``ChatGPT-Account-ID``.

Subscription tokens are re-read from the host's store when they change or
near expiry; the proxy never refreshes them itself, because refresh tokens
rotate and doing so would log out the host's own CLI. Near expiry, the Claude
login is renewed by running a tiny ``claude -p`` on the host: Claude Code
refreshes its own login and saves it, and agentd reads it again. The Codex
login likewise, with ``codex exec``.

For an OpenAI-compatible server other than OpenAI's (a :class:`ModelUpstream`),
the proxy lists Codex's ``namespace`` tools as plain function tools, which such
servers require, and puts the namespace back on the calls in the reply.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

logger = logging.getLogger(__name__)

ANTHROPIC_API = "https://api.anthropic.com"
OPENAI_API = "https://api.openai.com"
CHATGPT_BACKEND = "https://chatgpt.com"
OAUTH_BETA = "oauth-2025-04-20"

# Hop-by-hop headers plus any auth the sandbox might try to supply.
_STRIP_REQUEST = {
    "host", "connection", "keep-alive", "proxy-authorization", "proxy-connection",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length",
    "authorization", "x-api-key", "chatgpt-account-id",
}
_STRIP_RESPONSE = {
    "connection", "keep-alive", "transfer-encoding", "content-length", "trailer", "upgrade",
}


class Credentials(Protocol):
    async def apply(self, headers: dict[str, str]) -> None: ...


class ApiKeyCredentials:
    def __init__(self, api_key: str):
        self._key = api_key

    async def apply(self, headers: dict[str, str]) -> None:
        headers["x-api-key"] = self._key


class ClaudeKeychainCredentials:
    """Claude Code subscription OAuth token, read from the host's store.

    When the token is within ``REFRESH_MARGIN_S`` of expiring, agentd runs
    ``RENEW_ARGV`` (a one-word ``claude -p`` on the host, at most once every
    ``RENEW_EVERY_S``) so Claude Code renews its login, then reads it again. A
    token that still works is used meanwhile; an expired one waits for it.
    """

    SERVICE = "Claude Code-credentials"
    REFRESH_MARGIN_S = 300
    RENEW_EVERY_S = 60
    RENEW_TIMEOUT_S = 120
    RENEW_ARGV = ("-p", "Reply with just: ok", "--model", "haiku", "--max-turns", "1", "--tools", "",
                  "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "")
    # So the CLI uses its login, not a key or another endpoint.
    RENEW_UNSET = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")

    def __init__(self) -> None:
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self._renewing: asyncio.Task | None = None
        self._renewed_at = 0.0
        self.renewals = 0  # times the host CLI was run

    async def apply(self, headers: dict[str, str]) -> None:
        token = await self._current_token()
        headers["authorization"] = f"Bearer {token}"
        betas = [b.strip() for b in headers.get("anthropic-beta", "").split(",") if b.strip()]
        if OAUTH_BETA not in betas:
            betas.append(OAUTH_BETA)
        headers["anthropic-beta"] = ",".join(betas)

    def _expiring(self) -> bool:
        return self._token is None or time.time() > self._expires_at - self.REFRESH_MARGIN_S

    async def _current_token(self) -> str:
        async with self._lock:
            if self._expiring():
                self._token, self._expires_at = await asyncio.to_thread(self._read)
            if self._expiring() and self._renewing is None and time.time() - self._renewed_at >= self.RENEW_EVERY_S:
                self._renewed_at = time.time()
                self._renewing = asyncio.ensure_future(self._renew())
            renewing = self._renewing
        if renewing is not None and time.time() >= self._expires_at:
            await asyncio.shield(renewing)
        if time.time() >= self._expires_at:
            raise CredentialError(
                "Claude Code OAuth token has expired; run `claude` on the host to refresh it"
            )
        return self._token

    async def _renew(self) -> None:
        """Run the host's ``claude`` so it renews its login, then read it again."""
        try:
            claude = host_claude()
            if claude is None:
                logger.warning("Claude login expires soon and there is no `claude` on the host to renew it")
                return
            env = {k: v for k, v in os.environ.items() if k not in self.RENEW_UNSET}
            logger.info("Claude login expires soon; running %s to renew it", claude)
            self.renewals += 1
            proc = await asyncio.create_subprocess_exec(
                claude, *self.RENEW_ARGV, cwd=tempfile.gettempdir(), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                _, err = await asyncio.wait_for(proc.communicate(), self.RENEW_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                logger.warning("claude didn't renew the login within %ss", self.RENEW_TIMEOUT_S)
            else:
                if proc.returncode:
                    logger.warning("claude exited %s renewing the login: %s", proc.returncode,
                                   err.decode(errors="replace").strip()[-500:])
            token, expires_at = await asyncio.to_thread(self._read)
            async with self._lock:
                self._token, self._expires_at = token, expires_at
        except Exception:  # noqa: BLE001
            logger.exception("renewing the Claude login failed")
        finally:
            self._renewing = None

    @staticmethod
    def credentials_file() -> Path:
        """Where Claude Code keeps its login on Linux (and on macOS without Keychain)."""
        return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / ".credentials.json"

    @classmethod
    def _read(cls) -> tuple[str, float]:
        raw = None
        keychain_error = ""
        if sys.platform == "darwin":
            r = subprocess.run(
                ["security", "find-generic-password", "-s", cls.SERVICE, "-w"],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode == 0:
                raw = r.stdout
            else:
                keychain_error = f"not in Keychain ({r.stderr.strip()}); "
        if raw is None:
            path = cls.credentials_file()
            try:
                raw = path.read_text()
            except OSError as e:
                raise CredentialError(f"Claude Code credentials {keychain_error}not found at {path}: {e}") from e
        oauth = json.loads(raw).get("claudeAiOauth") or {}
        if "accessToken" not in oauth:
            raise CredentialError("Claude Code credentials have no OAuth access token")
        return oauth["accessToken"], oauth.get("expiresAt", 0) / 1000


# The name predates Linux support: it reads the Keychain on macOS, else the file.
ClaudeCodeCredentials = ClaudeKeychainCredentials


def host_claude() -> str | None:
    """The host's ``claude`` CLI (on PATH, or where its installer puts it)."""
    found = shutil.which("claude")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / "claude"
    return str(default) if os.access(default, os.X_OK) else None


class BearerCredentials:
    def __init__(self, token: str):
        self._token = token

    async def apply(self, headers: dict[str, str]) -> None:
        headers["authorization"] = f"Bearer {self._token}"


class NoCredentials:
    """For upstreams that need no key: whatever auth the sandbox sent is still dropped."""

    async def apply(self, headers: dict[str, str]) -> None:
        pass


@dataclass(frozen=True)
class ModelUpstream:
    """An OpenAI-compatible server for a harness's model calls (e.g. a LAN box).

    The sandbox never reaches it directly: agentd proxies it from the host
    and adds the key there. ``api`` is what the server speaks: ``"responses"``
    (``/v1/responses``, passed through) or ``"chat"`` (chat completions only;
    agentd translates the Responses API that Codex uses).
    """

    base_url: str                   # e.g. "http://10.0.2.58:8080/v1"
    api: Literal["responses", "chat"] = "responses"
    api_key: str | None = None      # or api_key_env; read on the host only
    api_key_env: str | None = None
    name: str = "upstream"          # shown by Codex

    def __post_init__(self) -> None:
        if self.api not in ("responses", "chat"):
            raise ValueError(f"api must be 'responses' or 'chat', not {self.api!r}")
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"base_url must be an http(s) URL, not {self.base_url!r}")

    @property
    def origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def path(self) -> str:
        """The base path, e.g. "/v1" (no trailing slash)."""
        return urlsplit(self.base_url).path.rstrip("/")

    def credentials(self) -> Credentials:
        key = self.api_key or (os.environ.get(self.api_key_env) if self.api_key_env else None)
        if self.api_key_env and not key:
            raise CredentialError(f"{self.api_key_env} is not set on the host")
        return BearerCredentials(key) if key else NoCredentials()


def host_codex() -> str | None:
    """The host's ``codex`` CLI (on PATH, or where its installer puts it)."""
    found = shutil.which("codex")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / "codex"
    return str(default) if os.access(default, os.X_OK) else None


class CodexChatGPTCredentials:
    """The Codex CLI's ChatGPT login, read from the host's ``auth.json``.

    Renewed like the Claude login: near expiry agentd runs a tiny ``codex exec``
    on the host, which refreshes the login (one last refreshed over 8 days ago,
    or one the backend refuses) and saves it; the next request reads it again."""

    REFRESH_MARGIN_S = 86400  # the access token lives about 10 days
    RENEW_EVERY_S = 600
    RENEW_TIMEOUT_S = 120
    RENEW_ARGV = ("exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "Reply with just: ok")
    # So the CLI uses its login, not a key or another endpoint.
    RENEW_UNSET = ("OPENAI_API_KEY", "OPENAI_BASE_URL")
    # One renewal at a time for each auth.json, however many proxies read it.
    _renewing: dict[Path, asyncio.Future] = {}
    _renewed_at: dict[Path, float] = {}

    def __init__(self, codex_home: Path | None = None):
        self.path = Path(codex_home or os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
        self._mtime = None
        self._tokens: dict | None = None
        self.renewals = 0  # times this one ran the host CLI

    def claims(self) -> dict:
        """Non-secret account claims (plan, account id) for the sandbox's placeholder login."""
        tokens = self._load()
        auth = _jwt_claims(tokens.get("id_token", "")).get("https://api.openai.com/auth", {})
        return {
            "chatgpt_plan_type": auth.get("chatgpt_plan_type"),
            "chatgpt_account_id": tokens.get("account_id") or auth.get("chatgpt_account_id"),
        }

    async def apply(self, headers: dict[str, str]) -> None:
        tokens = self._load()
        exp = _jwt_claims(tokens["access_token"]).get("exp", 0)
        if exp and time.time() >= exp - self.REFRESH_MARGIN_S:
            renewing = self._renewal()
            if renewing is not None and time.time() >= exp:
                await asyncio.shield(renewing)
                tokens = self._load()
                exp = _jwt_claims(tokens["access_token"]).get("exp", 0)
        if exp and time.time() >= exp:
            self._mtime = None  # maybe the host CLI refreshed since; re-read next time
            raise CredentialError("Codex ChatGPT login has expired; run `codex` on the host to refresh it")
        headers["authorization"] = f"Bearer {tokens['access_token']}"
        if tokens.get("account_id"):
            headers["chatgpt-account-id"] = tokens["account_id"]

    def _renewal(self) -> asyncio.Future | None:
        """The renewal running for this login, started if it's due."""
        renewing = self._renewing.get(self.path)
        if renewing is None and time.time() - self._renewed_at.get(self.path, 0) >= self.RENEW_EVERY_S:
            self._renewed_at[self.path] = time.time()
            renewing = self._renewing[self.path] = asyncio.ensure_future(self._renew())
        return renewing

    async def _renew(self) -> None:
        """Run the host's ``codex`` so it renews its login."""
        try:
            codex = host_codex()
            if codex is None:
                logger.warning("Codex login expires soon and there is no `codex` on the host to renew it")
                return
            env = {k: v for k, v in os.environ.items() if k not in self.RENEW_UNSET}
            env["CODEX_HOME"] = str(self.path.parent)
            logger.info("Codex login expires soon; running %s to renew it", codex)
            self.renewals += 1
            proc = await asyncio.create_subprocess_exec(
                codex, *self.RENEW_ARGV, cwd=tempfile.gettempdir(), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                _, err = await asyncio.wait_for(proc.communicate(), self.RENEW_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                logger.warning("codex didn't renew the login within %ss", self.RENEW_TIMEOUT_S)
            else:
                if proc.returncode:
                    logger.warning("codex exited %s renewing the login: %s", proc.returncode,
                                   err.decode(errors="replace").strip()[-500:])
        except Exception:  # noqa: BLE001
            logger.exception("renewing the Codex login failed")
        finally:
            self._renewing.pop(self.path, None)

    def _load(self) -> dict:
        try:
            mtime = self.path.stat().st_mtime
        except OSError as e:
            raise CredentialError(f"Codex is not logged in ({self.path}): {e}") from e
        if self._tokens is None or mtime != self._mtime:
            data = json.loads(self.path.read_text())
            if data.get("auth_mode") not in (None, "chatgpt") or not data.get("tokens"):
                raise CredentialError(f"{self.path} is not a ChatGPT login")
            self._tokens, self._mtime = data["tokens"], mtime
        return self._tokens


def _jwt_claims(jwt: str) -> dict:
    import base64

    try:
        payload = jwt.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


class CredentialError(RuntimeError):
    pass


def default_anthropic_credentials() -> Credentials:
    """API key if one is configured, else the host's Claude Code login."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    return ApiKeyCredentials(key) if key else ClaudeKeychainCredentials()


def default_openai_upstream() -> tuple[str, Credentials, tuple[str, ...]]:
    """(upstream, credentials, allowed path prefixes) for Codex's model calls:
    an OpenAI API key if configured, else the host's Codex ChatGPT login."""
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return OPENAI_API, BearerCredentials(key), ("/v1/",)
    # Model calls, plus the account check Codex does to route a ChatGPT workspace.
    return CHATGPT_BACKEND, CodexChatGPTCredentials(), ("/backend-api/codex/", "/backend-api/wham/accounts/check")


def _flatten_namespaces(body: dict) -> dict[str, tuple[str, str]]:
    """List a Responses request's ``namespace`` tools (Codex groups MCP tools, and some
    of its own, that way) as plain function tools named ``<namespace>__<name>``, and
    rename earlier calls in ``input`` to match, in place. A request with no tools (Codex's
    compaction) loses its ``tool_choice``, which some servers refuse then. Returns flat
    name -> (namespace, name), for :class:`_RestoreNamespaces`."""
    names: dict[str, tuple[str, str]] = {}
    if isinstance(body.get("tools"), list):
        tools = []
        for tool in body["tools"]:
            if not (isinstance(tool, dict) and tool.get("type") == "namespace"):
                tools.append(tool)
                continue
            for sub in tool.get("tools") or []:
                flat = f"{tool['name']}__{sub['name']}"
                names[flat] = (tool["name"], sub["name"])
                tools.append(dict(sub, name=flat, description=sub.get("description") or tool.get("description", "")))
        body["tools"] = tools
    if not body.get("tools"):
        body.pop("tool_choice", None)
    if isinstance(body.get("input"), list):
        for item in body["input"]:
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("namespace"):
                ns, name = item.pop("namespace"), item["name"]
                item["name"] = flat = f"{ns}__{name}"
                names[flat] = (ns, name)
    return names


# How a model server says a prompt doesn't fit its context (OpenAI's code, vLLM, llama.cpp,
# "prompt length N out of range").
_CONTEXT_FULL = re.compile(r"context_length_exceeded|context (length|window|size)|prompt length \d+ out of range"
                           r"|prompt is too long", re.I)


def _failure(code: Any, message: Any) -> dict:
    """A Responses ``error`` for an upstream's refusal: ``context_length_exceeded``, the code
    Codex takes as a full context (it can compact then), when that's what ``message`` says."""
    message = str(message or "")[:2000]
    return {"code": "context_length_exceeded" if _CONTEXT_FULL.search(message) else code or "upstream_error",
            "message": message}


def _restore_call(item: Any, names: dict[str, tuple[str, str]]) -> Any:
    if isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") in names:
        ns, name = names[item["name"]]
        return dict(item, namespace=ns, name=name)
    return item


class _RestoreNamespaces:
    """Puts the namespace back on function calls in a Responses reply, whether
    streamed (server-sent events, fed as they arrive) or one JSON body. A streamed
    ``error`` event becomes ``response.failed``, the one failure Codex reads (an ``error``
    event it takes for a dropped stream, and asks again)."""

    def __init__(self, names: dict[str, tuple[str, str]]):
        self.names = names
        self._buf = b""

    def fix(self, data: dict) -> dict:
        if "item" in data:
            data["item"] = _restore_call(data["item"], self.names)
        response = data["response"] if isinstance(data.get("response"), dict) else data
        if isinstance(response.get("output"), list):
            response["output"] = [_restore_call(i, self.names) for i in response["output"]]
        return data

    def body(self, raw: bytes) -> bytes:
        try:
            data = json.loads(raw)
        except ValueError:
            return raw
        return json.dumps(self.fix(data)).encode() if isinstance(data, dict) else raw

    def feed(self, chunk: bytes) -> bytes:
        self._buf += chunk
        out = []
        while (end := re.search(rb"\r?\n\r?\n", self._buf)) is not None:
            out.append(self._event(self._buf[:end.start()]) + b"\n\n")
            self._buf = self._buf[end.end():]
        return b"".join(out)

    def flush(self) -> bytes:
        rest, self._buf = self._buf, b""
        return self._event(rest) if rest.strip() else rest

    def _event(self, block: bytes) -> bytes:
        lines = block.split(b"\n")
        for i, line in enumerate(lines):
            if line.startswith(b"data:"):
                try:
                    data = json.loads(line[5:])
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("type") == "error":
                    failed = {"type": "response.failed", "response": {
                        "id": f"resp_agentd_{os.urandom(8).hex()}", "object": "response", "status": "failed",
                        "error": _failure(data.get("code"), data.get("message"))}}
                    return b"event: response.failed\ndata: " + json.dumps(failed).encode()
                if isinstance(data, dict):
                    lines[i] = b"data: " + json.dumps(self.fix(data)).encode()
        return b"\n".join(lines)


class ModelProxy:
    """Reverse proxy that adds credentials and forwards to one upstream API."""

    def __init__(
        self,
        socket_path: str | Path,
        credentials: Credentials,
        upstream: str = ANTHROPIC_API,
        allowed_prefixes: tuple[str, ...] = ("/v1/messages", "/v1/models", "/api/hello"),
        blocked_prefixes: tuple[str, ...] = ("/v1/messages/batches",),
        ssl_context=None,
        responses_via_chat: str | None = None,
        flatten_namespaces: bool = False,
    ):
        """``ssl_context``: terminate TLS on the socket (for sandbox clients that
        must see the real ``https://`` hostname; see agentd.sandbox.tls).

        ``responses_via_chat``: the upstream base URL (e.g. ``http://host/v1``)
        of a server that only speaks chat completions; ``POST .../responses``
        is then answered by translating to it (see :meth:`_responses_via_chat`).

        ``flatten_namespaces``: the upstream takes only function tools (any server
        but OpenAI's); Codex's ``namespace`` tools are sent as function tools and
        the calls in the reply get their namespace back."""
        self.responses_via_chat = responses_via_chat
        self.flatten_namespaces = flatten_namespaces
        self.socket_path = Path(socket_path)
        self.credentials = credentials
        self.upstream = upstream.rstrip("/")
        self.allowed_prefixes = allowed_prefixes
        self.blocked_prefixes = blocked_prefixes
        self.ssl_context = ssl_context
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None

    async def start(self) -> Path:
        # auto_decompress=False: pass compressed bodies through byte for byte.
        self._session = aiohttp.ClientSession(
            auto_decompress=False, timeout=aiohttp.ClientTimeout(total=None, sock_read=600)
        )
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{path:.*}", self._handle)
        # Requests too: Codex zstd-compresses its ChatGPT requests, sent on as they came.
        self._runner = web.AppRunner(app, auto_decompress=False)
        await self._runner.setup()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)
        await web.UnixSite(self._runner, str(self.socket_path), ssl_context=self.ssl_context).start()
        os.chmod(self.socket_path, 0o600)
        return self.socket_path

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        if self._session is not None:
            await self._session.close()
        self.socket_path.unlink(missing_ok=True)

    async def __aenter__(self) -> "ModelProxy":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    async def _responses_via_chat(self, request: web.Request) -> web.StreamResponse:
        """Answer a Responses API request from a chat-completions-only server.

        litellm translates the request (instructions, input items, function
        tools and their outputs) to chat completions and the reply back to
        Responses output items. The upstream call isn't streamed: a streaming
        client gets ``response.created`` at once, keep-alives while the model
        runs, then each output item and ``response.completed`` -- the events
        Codex acts on (it reports only completed items anyway)."""
        import litellm

        body = await request.json()
        names = _flatten_namespaces(body)
        headers: dict[str, str] = {}
        try:
            await self.credentials.apply(headers)
        except CredentialError as e:
            return web.json_response({"error": {"type": "authentication_error", "message": str(e)}}, status=401)
        api_key = headers.get("authorization", "").removeprefix("Bearer ").strip() or "none"
        model = body.pop("model", None) or "default"
        streaming = bool(body.pop("stream", False))
        logger.info("model proxy: responses -> chat completions (%s)", model)
        call = asyncio.ensure_future(litellm.aresponses(
            model=f"hosted_vllm/{model}", api_base=self.responses_via_chat, api_key=api_key,
            stream=False, drop_params=True, **body,
        ))

        def output(result) -> dict:
            data = result.model_dump(exclude_none=True)
            items = []
            for item in data.get("output", []):
                if item.get("type") == "message":
                    parts = [dict(part, text=part.get("text", "")) for part in item.get("content", [])
                             if part.get("type") != "output_text" or part.get("text")]
                    if not parts:
                        continue  # litellm adds an empty message next to tool calls
                    item = dict(item, content=parts)
                items.append(_restore_call(item, names))
            data["output"] = items
            return data

        def error(e: BaseException) -> tuple[int, dict]:
            status = getattr(e, "status_code", None) or 502
            return status, _failure("upstream_error", f"{type(e).__name__}: {e}")

        if not streaming:
            try:
                return web.json_response(output(await call))
            except Exception as e:
                status, err = error(e)
                return web.json_response({"error": err}, status=status)

        response = web.StreamResponse(headers={"content-type": "text/event-stream", "cache-control": "no-cache"})
        await response.prepare(request)
        seq = 0

        async def send(event: dict) -> None:
            nonlocal seq
            event["sequence_number"] = seq
            seq += 1
            await response.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

        try:
            pending = {"id": f"resp_agentd_{os.urandom(8).hex()}", "object": "response", "status": "in_progress",
                       "model": model, "output": []}
            await send({"type": "response.created", "response": pending})
            while True:
                done, _ = await asyncio.wait({call}, timeout=15)
                if done:
                    break
                await response.write(b": keep-alive\n\n")
            try:
                data = output(call.result())
            except Exception as e:
                _, err = error(e)
                await send({"type": "response.failed",
                            "response": dict(pending, status="failed", error=err)})
            else:
                for i, item in enumerate(data["output"]):
                    await send({"type": "response.output_item.added", "output_index": i, "item": item})
                    await send({"type": "response.output_item.done", "output_index": i, "item": item})
                await send({"type": "response.completed", "response": dict(data, status="completed")})
            await response.write_eof()
        except (ConnectionResetError, aiohttp.ClientConnectionResetError):
            logger.debug("model proxy: client went away during a translated response")
        finally:
            call.cancel()  # the client went away (or we're done): stop waiting on the model
        return response

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        path = request.rel_url.path
        if request.headers.get("upgrade", "").lower() == "websocket":
            # Not proxied (yet); clients such as Codex fall back to HTTP streaming.
            return web.json_response({"error": "websocket transport not supported by agentd proxy"}, status=426)
        if not path.startswith(self.allowed_prefixes) or path.startswith(self.blocked_prefixes):
            logger.warning("model proxy: blocked %s %s", request.method, path)
            return web.json_response({"error": f"path {path} not allowed"}, status=403)
        if self.responses_via_chat and request.method == "POST" and path.rstrip("/").endswith("/responses"):
            return await self._responses_via_chat(request)
        headers = {k.lower(): v for k, v in request.headers.items() if k.lower() not in _STRIP_REQUEST}
        try:
            await self.credentials.apply(headers)
        except CredentialError as e:
            return web.json_response(
                {"type": "error", "error": {"type": "authentication_error", "message": str(e)}},
                status=401,
            )
        body = await request.read()
        restore = None
        if (self.flatten_namespaces and request.method == "POST" and path.rstrip("/").endswith("/responses")
                and "content-encoding" not in headers):
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                restore = _RestoreNamespaces(_flatten_namespaces(parsed))
                body = json.dumps(parsed).encode()
                headers.pop("accept-encoding", None)  # the reply is rewritten, so it must come plain
        url = self.upstream + str(request.rel_url)
        logger.info("model proxy: %s %s", request.method, path)
        # aiohttp would add its own Accept-Encoding; with auto_decompress off that
        # hands clients compressed bodies they never asked for (Codex can't read them).
        async with self._session.request(
            request.method, url, headers=headers, data=body, skip_auto_headers=("Accept-Encoding",)
        ) as upstream:
            response = web.StreamResponse(status=upstream.status, reason=upstream.reason)
            for k, v in upstream.headers.items():
                if k.lower() not in _STRIP_RESPONSE:
                    response.headers.add(k, v)
            await response.prepare(request)
            try:
                if restore is None:
                    async for chunk in upstream.content.iter_any():
                        await response.write(chunk)
                elif "text/event-stream" in upstream.headers.get("content-type", ""):
                    async for chunk in upstream.content.iter_any():
                        await response.write(restore.feed(chunk))
                    await response.write(restore.flush())
                else:
                    await response.write(restore.body(await upstream.read()))
                await response.write_eof()
            except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                logger.debug("model proxy: client went away during %s %s", request.method, path)
            return response
