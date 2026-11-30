"""Codex's live session: one ``codex app-server`` per conversation, in the sandbox.

``codex app-server`` speaks JSON-RPC over stdin/stdout (newline-delimited JSON,
no ``"jsonrpc"`` field; checked with codex-cli 0.159.2). The session is one
thread (its id is the native session id, as ``codex exec`` reports it):

    initialize / initialized                  the handshake
    thread/start | thread/resume {threadId}   the conversation (cwd, instructions, sandbox off)
    turn/start {threadId, input, clientUserMessageId}
                                              a message; sent while a turn runs it steers that
                                              turn instead (the same turn id comes back)
    turn/interrupt {threadId, turnId}         stop the running turn (it ends "interrupted")
    thread/compact/start {threadId}           summarise the thread so far (a turn of its own, with a
                                              ``contextCompaction`` item); when it doesn't fit the
                                              model either, Codex leaves out the oldest of it

What follows are notifications: ``item/started`` and ``item/completed`` for each
item (a ``userMessage`` item carrying our ``clientUserMessageId`` is where that
message's turn starts: a steered one is taken up after the running tool, before
the next model call), ``turn/started``, ``turn/completed`` {turn: {status}}, and
``error`` (a retry, or the turn's failure: ``codexErrorInfo`` "contextWindowExceeded" when the model's
context is full, which the turn's result carries as ``data={"context_full": True}``). Requests the server makes of us
(approvals, questions for the user) are refused: the VM is the boundary, and
nobody is there to answer.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from agentd.harness.events import HarnessEvent
from agentd.harness.live import LiveSession, LiveTurn

logger = logging.getLogger(__name__)

RPC_TIMEOUT = 60.0  # seconds to wait for a response (thread/resume reads the whole rollout)
COMPACT_TIMEOUT = 300.0  # seconds a compaction may take (model calls, more of them when it has to leave out the oldest)


def _input(prompt: str | list) -> list[dict]:
    """A message as Codex user input."""
    if isinstance(prompt, str):
        return [{"type": "text", "text": prompt, "text_elements": []}]
    parts = []
    for block in prompt:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append({"type": "text", "text": block.get("text", ""), "text_elements": []})
        elif isinstance(block, str):
            parts.append({"type": "text", "text": block, "text_elements": []})
    return parts


def item_events(item: dict[str, Any]) -> list[HarnessEvent]:
    """Neutral events for one completed app-server item (a tool's use and result share its id)."""
    kind, iid = item.get("type"), item.get("id", "")
    if kind == "agentMessage":
        return [HarnessEvent("text", text=item.get("text") or "")]
    if kind == "commandExecution":
        return [
            HarnessEvent("tool_use", name="shell", data={"command": item.get("command")}, id=iid),
            HarnessEvent("tool_result", name="shell", data=item.get("aggregatedOutput") or "", id=iid,
                         is_error=item.get("exitCode") not in (0, None) or item.get("status") == "failed"),
        ]
    if kind == "mcpToolCall":
        name = f"{item.get('server')}.{item.get('tool')}"
        return [
            HarnessEvent("tool_use", name=name, data=item.get("arguments"), id=iid),
            HarnessEvent("tool_result", name=name, data=item.get("result") or item.get("error"), id=iid,
                         is_error=item.get("error") is not None),
        ]
    if kind == "dynamicToolCall":
        name = ".".join(x for x in (item.get("namespace"), item.get("tool")) if x)
        return [
            HarnessEvent("tool_use", name=name, data=item.get("arguments"), id=iid),
            HarnessEvent("tool_result", name=name, data=item.get("contentItems") or "", id=iid,
                         is_error=item.get("success") is False),
        ]
    if kind == "webSearch":
        return [
            HarnessEvent("tool_use", name="web_search", data={"query": item.get("query")}, id=iid),
            HarnessEvent("tool_result", name="web_search", data=item.get("results") or "", id=iid),
        ]
    if kind == "fileChange":
        changes = item.get("changes") or []
        summary = "\n".join(f"{(c.get('kind') or {}).get('type', '')} {c.get('path')}" for c in changes)
        return [
            HarnessEvent("tool_use", name="apply_patch", data=changes, id=iid),
            HarnessEvent("tool_result", name="apply_patch", data=summary, id=iid,
                         is_error=item.get("status") == "failed"),
        ]
    return []


class CodexAppServer(LiveSession):
    """``codex app-server`` in the sandbox, holding one thread."""

    name = "codex"

    def __init__(self, *args, thread: dict[str, Any] | None = None, **kw):
        super().__init__(*args, **kw)
        self.thread = thread or {}           # thread/start (or thread/resume) settings
        self.turn_id: str | None = None      # the turn Codex is running
        self._rpc_id = 0
        self._calls: dict[int, asyncio.Future] = {}
        self._said = ""                      # the running turn's last message, for its result
        self._compacting: asyncio.Future | None = None   # a compaction's turn is running

    async def _opened(self) -> None:
        await self._call("initialize", {"clientInfo": {"name": "agentd", "version": "1"},
                                        "capabilities": {"experimentalApi": True}})
        await self._write({"method": "initialized", "params": {}})
        params = {"approvalPolicy": "never", "sandbox": "danger-full-access", **self.thread}
        if self.model:
            params["model"] = self.model
        if self.session_id:
            result = await self._call("thread/resume", {"threadId": self.session_id, "excludeTurns": True, **params})
        else:
            result = await self._call("thread/start", params)
        self._session((result.get("thread") or {}).get("id"))

    async def _call(self, method: str, params: dict) -> dict:
        """A request; its result (raises RuntimeError with the server's error)."""
        self._rpc_id += 1
        rid = self._rpc_id
        fut = asyncio.get_running_loop().create_future()
        self._calls[rid] = fut
        try:
            await self._write({"method": method, "id": rid, "params": params})
            reply = await asyncio.wait_for(fut, RPC_TIMEOUT)
        finally:
            self._calls.pop(rid, None)
        if reply is None:
            raise RuntimeError(f"codex app-server ended before answering {method}: " + "\n".join(self._tail))
        if "error" in reply:
            raise RuntimeError(f"codex {method}: {(reply['error'] or {}).get('message', reply['error'])}")
        return reply.get("result") or {}

    async def _send(self, prompt: str | list) -> LiveTurn:
        if self._compacting is not None:  # a message waits for a compaction
            await asyncio.wait([self._compacting], timeout=COMPACT_TIMEOUT)
        turn = self._new_turn()
        params = {"threadId": self.session_id, "input": _input(prompt), "clientUserMessageId": turn.uuid}
        if self.model:
            params["model"] = self.model
        try:
            # While a turn runs this steers it (Codex answers with that turn's id).
            result = await self._call("turn/start", params)
        except Exception as e:  # noqa: BLE001
            self._drop(turn, str(e))
            return turn
        self.turn_id = (result.get("turn") or {}).get("id") or self.turn_id
        return turn

    async def _interrupt(self) -> bool:
        if not self.turn_id:
            return False
        try:
            await self._call("turn/interrupt", {"threadId": self.session_id, "turnId": self.turn_id})
            return True
        except (RuntimeError, asyncio.TimeoutError) as e:
            logger.warning("codex: interrupt failed: %s", e)
            return False

    async def _compact(self) -> bool:
        self._compacting = asyncio.get_running_loop().create_future()
        try:
            await self._call("thread/compact/start", {"threadId": self.session_id})
            return await asyncio.wait_for(self._compacting, COMPACT_TIMEOUT)
        except (RuntimeError, asyncio.TimeoutError) as e:
            logger.warning("codex: compaction failed: %s", e)
            return False
        finally:
            self._compacting = None

    async def _set_model(self, model: str) -> bool:
        self.model = model  # each turn/start names it
        return True

    def _closed(self) -> None:
        for fut in (*self._calls.values(), *([self._compacting] if self._compacting else [])):
            if not fut.done():
                fut.set_result(None)

    def _on_line(self, obj: dict, line: bytes) -> None:
        method, params = obj.get("method"), obj.get("params") or {}
        if method is None:  # a response to one of our requests
            fut = self._calls.get(obj.get("id"))
            if fut is not None and not fut.done():
                fut.set_result(obj)
            return
        if "id" in obj:  # a request from the server: nobody is here to approve or answer it
            asyncio.ensure_future(self._write({"id": obj["id"], "error": {
                "code": -32601, "message": f"agentd doesn't answer {method}: carry on without it"}}))
            logger.info("codex: refused the server's %s", method)
            return
        if params.get("threadId") not in (None, self.session_id):
            return  # another thread's (a sub-agent's)
        if self._compacting is not None and self._current is None:  # the compaction's own turn
            if method == "turn/completed" and not self._compacting.done():
                self._compacting.set_result((params.get("turn") or {}).get("status") == "completed")
            return
        if method == "turn/started":
            self.turn_id = (params.get("turn") or {}).get("id") or self.turn_id
            self._said = ""
        elif method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item.get("type") == "userMessage":
                turn = self._turns.get(item.get("clientId") or "")
                if turn is not None and not turn.started:
                    self._begin(turn)  # its message was taken up: the rest of the turn answers it
                    self._said = ""
                return
            if method == "item/completed":
                self._current_turn()
                for event in item_events(item):
                    if event.kind == "text":
                        self._said = event.text
                    self._current.put(event)
        elif method == "error":
            err = params.get("error") or {}
            if params.get("willRetry"):
                if self._current is not None:
                    self._current.put(HarnessEvent("tool_result", name="codex.error", data=err.get("message"),
                                                   is_error=True))
        elif method == "turn/completed":
            t = params.get("turn") or {}
            self._current_turn()
            status, err = t.get("status"), t.get("error") or {}
            if status == "completed":
                event = HarnessEvent("result", text=self._said, session_id=self.session_id)
            elif status == "interrupted":
                event = HarnessEvent("result", text=self._said or "interrupted", session_id=self.session_id,
                                     is_error=True, data={"interrupted": True})
            else:
                event = HarnessEvent("result", text=err.get("message") or f"codex turn {status}",
                                     session_id=self.session_id, is_error=True,
                                     data={"context_full": True} if err.get("codexErrorInfo") == "contextWindowExceeded"
                                     else None)
            self._finish(event)
            if self.turn_id == t.get("id"):
                self.turn_id = None

    def _current_turn(self) -> None:
        """Events with no message's turn running: one waiting (a server without the
        userMessage item), else a turn Codex started on its own."""
        if self._current is None:
            waiting = [t for t in self._turns.values() if not t.started]
            if waiting:
                self._begin(waiting[0])
            else:
                self._unprompted()
