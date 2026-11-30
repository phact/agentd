"""sbx's network approvals as agentd approvals (``/v1/approvals``, the webhook).

With sbx sandboxes the network is sbx's: a connection its policy doesn't
allow is refused there, and sbx keeps a pending approval for it (``sbx policy
approval ls``). sbx's daemon announces those as they come and go, on the
stream its own TUI reads (``GET /user-prompts`` on the daemon's socket, one
JSON object per line: ``requested`` / ``resolved``, with ``synced`` after the
ones already pending). This follows that stream; nothing is polled. For the
approvals of this server's sandboxes:

  * a requested one becomes an agentd approval of kind ``sbx_network``
    (details: ``host``, ``sandbox``, ``workspace``, ``sbx_approval``, sbx's
    own ``detail``), announced to the webhook like any other;
  * when that is decided, sbx is answered at once (``sbx policy approval
    respond``): ``session`` picks sbx's ``allow`` option, ``deny`` its
    ``dismiss``. sbx offers nothing else, so ``once`` and ``always`` are
    refused, and a grant can't be revoked from here (remove the rule with
    ``sbx policy rm network``);
  * one resolved in sbx itself (its TUI, the CLI) or gone with its sandbox is
    closed here as ``expired``.

sbx doesn't hold the refused request: the agent got a 403 and retries after
the approval. What ``allow`` permits, and for how long, is sbx's to say; a
governance policy may not offer it at all. The stream is not a documented sbx
interface (the CLI has no way to wait for approvals); if a later sbx drops
it, this logs that and keeps trying, and approvals are answered in sbx.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable

from agentd.sandbox.sbx import NAME_PREFIX, sbx_run

logger = logging.getLogger(__name__)

KIND = "sbx_network"
DECISIONS = {"session": "allow", "deny": "dismiss"}  # agentd decision -> sbx option id
STREAM = "/user-prompts"


def daemon_socket(sbx: str = "sbx") -> Path:
    """The sbx daemon's API socket (``sbx daemon status``)."""
    r = sbx_run(sbx, "daemon", "status", "--json", timeout=30)
    try:
        return Path(json.loads(r.stdout)["socket"])
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"sbx daemon status gave no socket: {(r.stderr or r.stdout).strip()[:300]}") from None


def respond(approval_id: str, option: str, sbx: str = "sbx") -> None:
    r = sbx_run(sbx, "policy", "approval", "respond", approval_id, "--option", option, timeout=30)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:500] or f"sbx exited {r.returncode}")


class SbxApprovalBridge:
    def __init__(self, approvals, sandboxes: Callable[[], dict[str, tuple[str, str]]], *, sbx: str = "sbx",
                 socket: Path | str | None = None, retry: float = 5.0):
        """``sandboxes``: the sbx sandboxes that are this server's now, as
        {sandbox name: (agentd session tag, workspace)}; approvals for any
        other are left alone. ``socket``: the daemon's (default: asked of sbx)."""
        self.approvals = approvals
        self.sandboxes = sandboxes
        self.sbx = sbx
        self.socket = Path(socket) if socket else None
        self.retry = retry
        self.synced = asyncio.Event()                    # caught up with what was already pending
        self._tracked: dict[tuple[str, str], str] = {}   # (sbx approval id, created_at) -> agentd approval id
        self._tasks: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        approvals.on_decided.append(self._decided)

    # sbx -> agentd ---------------------------------------------------- #

    def handle(self, event: dict[str, Any], seen: set | None = None) -> None:
        """One line of the stream. ``seen``: the approvals pending when the stream opened, until ``synced``."""
        action, item = event.get("action"), event.get("prompt") or {}
        key = (str(item.get("id")), str(item.get("created_at") or ""))
        if action == "synced":
            for k in [k for k in self._tracked if seen is not None and k not in seen]:
                self._close(k)  # resolved while we weren't listening
            self.synced.set()
        elif action == "resolved":
            self._close(key)
        elif action == "requested" and item.get("id"):
            if seen is not None:
                seen.add(key)
            name = str(item.get("sandbox_name") or "")
            watched = self.sandboxes()
            if key in self._tracked or name not in watched or not name.startswith(NAME_PREFIX):
                return
            options = [o.get("id") for o in item.get("options") or [] if isinstance(o, dict)]
            decisions = [d for d, option in DECISIONS.items() if option in options]
            if not decisions:
                return  # nothing we could answer with
            session, workspace = watched[name]
            approval = self.approvals.request(KIND, session, {
                "host": item.get("title"), "sandbox": name, "workspace": workspace,
                "sbx_approval": key[0], "detail": item.get("detail"), "decisions": decisions,
            }, reason="sbx's network policy refused this connection")
            self._tracked[key] = approval.id

    def _close(self, key: tuple[str, str]) -> None:
        approval = self.approvals.items.get(self._tracked.pop(key, ""))
        if approval is not None and approval.status == "pending":
            approval.status, approval.note = "expired", "no longer pending in sbx"

    # agentd -> sbx ---------------------------------------------------- #

    def _decided(self, approval) -> None:
        key = next((k for k, v in self._tracked.items() if v == approval.id), None)
        option = DECISIONS.get(approval.status)
        if key is None or option is None:
            return

        async def answer() -> None:
            try:
                await asyncio.to_thread(respond, key[0], option, self.sbx)
            except Exception as e:  # noqa: BLE001
                logger.warning("answering sbx approval %s failed: %s", key[0], e)
                approval.note = f"sbx did not accept the answer: {e}"

        task = asyncio.get_running_loop().create_task(answer())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def settle(self) -> None:
        """Wait for the answers being sent to sbx."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # The stream ------------------------------------------------------- #

    async def follow(self) -> None:
        """Read the daemon's stream until it ends."""
        import aiohttp

        if self.socket is None:
            self.socket = await asyncio.to_thread(daemon_socket, self.sbx)
        seen: set | None = set()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.socket)),
                                         timeout=timeout) as http:
            async with http.get(f"http://sbx{STREAM}") as r:
                if r.status != 200:
                    raise RuntimeError(f"sbx's daemon answered {r.status} for {STREAM} "
                                       "(this sbx version may not have the approvals stream)")
                async for line in r.content:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    self.handle(event, seen)
                    if event.get("action") == "synced":
                        seen = None

    def start(self) -> None:
        async def loop():
            failing = False
            while True:
                try:
                    await self.follow()
                    failing = False
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    if not failing:  # once, not every retry
                        logger.error("agentd serve: sbx's approvals stream is unavailable (%s); sbx's network "
                                     "approvals won't show up here until it is back", e)
                    failing = True
                self.synced.clear()
                await asyncio.sleep(self.retry)
        self._task = asyncio.ensure_future(loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._decided in self.approvals.on_decided:
            self.approvals.on_decided.remove(self._decided)
