"""omp's live session: one ``omp --mode rpc`` per conversation, in the sandbox.

``omp --mode rpc`` reads JSON commands on stdin and writes responses and the
session's events on stdout (checked with omp 18.4.10, protocol 1):

    {"type": "ready", ...}                     once it's up
    {"id", "type": "prompt", "message", "streamingBehavior": "steer"}
                                               a message; while a run is going it steers it
                                               (taken up after the running tool, before the
                                               next model call: it shows as that user message)
    {"id", "type": "abort"}                    stop the run; background jobs go on
    set_interrupt_mode "wait"                  steered messages wait for the running tools
    {"id", "type": "get_state"}                its sessionId (the native session id), ...

then ``response`` {id, success}, the session's events (``agent_start``,
``message_end``, ``tool_execution_start`` / ``_end``, ``agent_end``), one
``prompt_result`` {id, status: completed | aborted | error} per prompt, and
``session_settled`` once nothing (a background job) can wake it. A background
job that finishes wakes the session on its own: an unprompted turn. Its
questions for a person (``extension_ui_request`` select / confirm / input /
editor / ask) are cancelled: nobody is there to answer.
"""
from __future__ import annotations

import asyncio
import logging

from agentd.harness.events import HarnessEvent
from agentd.harness.live import LiveSession, LiveTurn
from agentd.harness.omp import OmpEvents

logger = logging.getLogger(__name__)

READY_TIMEOUT = 60.0
ASKS = {"select", "confirm", "input", "editor", "ask"}  # extension_ui_requests that wait for an answer


class OmpRpcSession(LiveSession):
    """``omp --mode rpc`` in the sandbox, holding one session."""

    name = "omp"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.settled = True                   # nothing running, no background job that can wake it
        self._ready = asyncio.Event()
        self._calls: dict[str, asyncio.Future] = {}
        self._said: dict[str, str] = {}       # a waiting turn's message, to know when it's taken up
        self._events = OmpEvents()

    @property
    def busy(self) -> bool:
        return super().busy or not self.settled

    async def _opened(self) -> None:
        await asyncio.wait_for(self._ready.wait(), READY_TIMEOUT)
        # A steered message waits for the running tools (as in Claude Code and Codex: omp's
        # default cuts them short), and every one waiting goes in together.
        await self._command({"type": "set_interrupt_mode", "mode": "wait"})
        await self._command({"type": "set_steering_mode", "mode": "all"})
        state = await self._command({"type": "get_state"})
        self._session((state.get("data") or {}).get("sessionId"))

    async def _command(self, obj: dict, rid: str | None = None) -> dict:
        rid = rid or f"c{id(obj)}"
        fut = asyncio.get_running_loop().create_future()
        self._calls[rid] = fut
        try:
            await self._write({"id": rid, **obj})
            reply = await asyncio.wait_for(fut, READY_TIMEOUT)
        finally:
            self._calls.pop(rid, None)
        if reply is None:
            raise RuntimeError(f"omp ended before answering {obj.get('type')}: " + "\n".join(self._tail))
        return reply

    async def _send(self, prompt: str | list) -> LiveTurn:
        turn = self._new_turn()
        text = prompt if isinstance(prompt, str) else "\n".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in prompt)
        self._said[turn.uuid] = text.strip()
        try:
            reply = await self._command({"type": "prompt", "message": text, "streamingBehavior": "steer"}, turn.uuid)
            if not reply.get("success", True):
                self._drop(turn, reply.get("error") or "omp refused the message")
        except Exception as e:  # noqa: BLE001
            self._drop(turn, str(e))
        return turn

    async def _interrupt(self) -> bool:
        try:
            return bool((await self._command({"type": "abort"})).get("success"))
        except (RuntimeError, asyncio.TimeoutError) as e:
            logger.warning("omp: abort failed: %s", e)
            return False

    def _closed(self) -> None:
        for fut in self._calls.values():
            if not fut.done():
                fut.set_result(None)

    def _on_line(self, obj: dict, line: bytes) -> None:
        t = obj.get("type")
        if t == "ready":
            self._ready.set()
        elif t == "response":
            fut = self._calls.get(obj.get("id"))
            if fut is not None and not fut.done():
                fut.set_result(obj)
        elif t == "extension_ui_request":
            if obj.get("method") in ASKS:
                asyncio.ensure_future(self._write({"type": "extension_ui_response", "id": obj.get("id"),
                                                   "cancelled": True}))
                logger.info("omp: cancelled its %s for a person", obj.get("method"))
        elif t == "agent_start":
            self.settled = False
        elif t == "session_settled":
            self.settled = True
        elif t == "message_end" and (obj.get("message") or {}).get("role") == "user":
            text = "".join(c.get("text", "") for c in (obj["message"].get("content") or [])
                           if isinstance(c, dict) and c.get("type") == "text").strip()
            uuid = next((u for u, said in self._said.items() if said == text), None)
            if uuid is not None and uuid in self._turns:
                del self._said[uuid]
                self._begin(self._turns[uuid])  # taken up: the rest of the run answers it
                self._events = OmpEvents(self.session_id)
            # else: a background job's output, injected into the run
        elif t == "prompt_result":
            current = self._current
            if current is not None and current.uuid == obj.get("id"):
                status = obj.get("status")
                if status == "completed" and not self._events.error:
                    event = HarnessEvent("result", text=self._events.last_text, session_id=self.session_id)
                elif status == "aborted":
                    event = HarnessEvent("result", text=self._events.last_text or "interrupted",
                                         session_id=self.session_id, is_error=True, data={"interrupted": True})
                else:
                    event = HarnessEvent("result", text=self._events.error or f"omp prompt {status}",
                                         session_id=self.session_id, is_error=True)
                self._finish(event)
            else:
                self._said.pop(obj.get("id") or "", None)  # folded into an earlier run, already answered
        elif t == "agent_end":
            current = self._current
            if current is not None and not current.prompted:  # a run omp started on its own
                self._finish(HarnessEvent("result", text=self._events.last_text, session_id=self.session_id))
        elif t in ("tool_execution_start", "tool_execution_end", "message_end"):
            if self._current is None:
                self._unprompted()
                self._events = OmpEvents(self.session_id)
            for event in self._events.feed(line):
                self._current.put(event)
