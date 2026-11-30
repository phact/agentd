"""One long-lived ``claude`` process per conversation, in the sandbox.

``claude -p --input-format stream-json`` keeps reading user messages from
stdin, so a conversation can stay in one process: its background tasks
(``Bash`` with ``run_in_background``, background agents) outlive the turn
that started them, and when one finishes the CLI starts a turn on its own.

    {"type": "user", "uuid": ..., "message": {"role": "user", "content": ...}}   # a turn, on stdin
    {"type": "control_request", "request_id": ..., "request": {"subtype": "interrupt"}}

Each message carries a uuid; the CLI reports ``command_lifecycle`` events for
it (queued, started, completed), which is how output is attributed:

  * events between a message's ``started`` and the next ``result`` answer it.
    A message written while a turn is running is folded into that turn (at
    its next tool result): it takes over the rest of the turn, and the
    earlier turn's stream ends. A message written during an unprompted turn
    waits for it.
  * events that start while no turn is running are an **unprompted** turn
    (after a background task's ``task_notification``); they go to
    ``on_unprompted`` as a stream of their own.
  * a turn whose reader went away runs to its end.
  * ``interrupt`` stops the running turn (its foreground tool is killed and
    its ``result`` has ``subtype: error_during_execution``). The process and
    its background tasks keep running (checked with CLI 2.1.287 and 2.1.296).

``background_tasks_changed`` events say which background tasks are running
(:meth:`ClaudeProcess.jobs` keeps each one's record, with how it ended, and
``get_task_output`` reads the end of a command's output); the process is closed (stdin closed, so it exits) once it has been idle for
``idle`` seconds with none, and the next turn starts a new one with
``--resume``.

The process's I/O and bookkeeping run on the executor's loop (which outlives
any one caller's: a sync client runs each call on a loop of its own); the
public methods and :meth:`LiveTurn.events` work from any loop. The
``on_*`` callbacks are called on the executor's loop.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

from agentd.harness.claude_cli import parse_line
from agentd.harness.events import HarnessEvent
from agentd.harness.live import LiveSession, LiveTurn

__all__ = ["ClaudeProcess", "LiveTurn"]

logger = logging.getLogger(__name__)

CONTROL_TIMEOUT = 15.0   # seconds to wait for a control_response
JOBS_KEPT = 20           # ended jobs a session remembers
_JOB_TYPES = {"local_bash": "shell", "local_agent": "agent"}
_JOB_ENDS = {"completed": "completed", "failed": "failed", "stopped": "stopped", "killed": "stopped"}


class ClaudeProcess(LiveSession):
    """A ``claude`` process in the sandbox that takes one message per turn on stdin."""

    name = "claude"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.background: list[dict] = []     # running background tasks (background_tasks_changed)
        self._jobs: dict[str, dict] = {}         # their records and the last ended ones', by task id
        self._notes: list[dict] = []             # task notifications since the last turn
        self._lifecycle_seen = False
        self._controls: dict[str, asyncio.Future] = {}

    @property
    def busy(self) -> bool:
        """A turn is running or waiting, or a background task is."""
        return super().busy or bool(self.background)

    async def _send(self, prompt: str | list) -> LiveTurn:
        turn = self._new_turn()
        await self._write({"type": "user", "uuid": turn.uuid, "session_id": self.session_id or "",
                           "parent_tool_use_id": None, "message": {"role": "user", "content": prompt}})
        return turn

    async def _interrupt(self) -> bool:
        response = await self._control({"subtype": "interrupt"})
        return response is not None and response.get("subtype") == "success"

    async def _to_background(self) -> bool:
        # Ctrl+B in the terminal: each blocking tool call returns "running in the background".
        response = await self._control({"subtype": "background_tasks"})
        return response is not None and response.get("subtype") == "success"

    async def _set_model(self, model: str) -> bool:
        response = await self._control({"subtype": "set_model", "model": model})
        if response is not None and response.get("subtype") == "success":
            self.model = model
            return True
        logger.warning("claude: set_model %s failed: %s", model, response)
        return False

    async def _control(self, request: dict) -> dict | None:
        """Send a control request; its response (None on timeout or if the process ended)."""
        if not self.alive:
            return None
        request_id = f"req_{os.urandom(6).hex()}"
        fut = asyncio.get_running_loop().create_future()
        self._controls[request_id] = fut
        try:
            await self._write({"type": "control_request", "request_id": request_id, "request": request})
            return await asyncio.wait_for(fut, CONTROL_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            return None
        finally:
            self._controls.pop(request_id, None)

    def _closed(self) -> None:
        for fut in self._controls.values():
            if not fut.done():
                fut.set_result(None)
        running = [j for j in self._jobs.values() if j["status"] == "running"]
        for job in running:  # they ran in this process
            job.update(status="stopped", ended=time.time(), summary="its session ended")
        if running:
            self._jobs_changed()

    def jobs(self) -> list[dict]:
        return [dict(j) for j in self._jobs.values()]

    async def job_output(self, job_id: str) -> dict | None:
        job = self._jobs.get(job_id)
        if job is None or job["type"] != "shell" or not self.alive:
            return None
        response = await self.executor.run(self._control({"subtype": "get_task_output", "task_id": job_id}))
        if response is None or response.get("subtype") != "success":
            return None
        return response.get("response") or None

    def _background(self, tasks: list[dict]) -> None:
        """The CLI's full list of live background tasks: new ones are jobs, missing ones ended."""
        self.background = tasks
        now = time.time()
        live = {t["task_id"]: t for t in tasks if t.get("task_id") and not t.get("ambient")}
        changed = False
        for task_id, task in live.items():
            job = self._jobs.get(task_id)
            if job is None or job["status"] != "running":  # new, or resumed
                self._jobs.pop(task_id, None)
                kind = task.get("task_type") or ""
                self._jobs[task_id] = {
                    "id": task_id, "type": _JOB_TYPES.get(kind, kind.removeprefix("local_") or "task"),
                    "description": task.get("description") or "", "status": "running", "started": now,
                    "ended": None, "summary": ""}
                changed = True
            elif task.get("description") and task["description"] != job["description"]:
                job["description"] = task["description"]
                changed = True
        for task_id, job in self._jobs.items():
            if job["status"] == "running" and task_id not in live:
                job.update(status="ended", ended=now)  # how: task_updated, task_notification
                changed = True
        if changed:
            self._trim_jobs()
            self._jobs_changed()

    def _job_ended(self, task_id: str | None, status: str | None, summary: str | None = None) -> None:
        job = self._jobs.get(task_id or "")
        status = _JOB_ENDS.get(status or "")
        if job is None or status is None:
            return
        before = dict(job)
        job.update(status=status, ended=job["ended"] or time.time(), summary=summary or job["summary"])
        if job != before:
            self._jobs_changed()

    def _trim_jobs(self) -> None:
        ended = [task_id for task_id, j in self._jobs.items() if j["status"] != "running"]
        for task_id in ended[:max(0, len(ended) - JOBS_KEPT)]:
            del self._jobs[task_id]

    def _on_line(self, obj: dict, line: bytes) -> None:
        kind, sub = obj.get("type"), obj.get("subtype")
        self._session(obj.get("session_id"))
        if kind == "control_response":
            response = obj.get("response") or {}
            fut = self._controls.get(response.get("request_id"))
            if fut is not None and not fut.done():
                fut.set_result(response)
        elif kind == "command_lifecycle":
            self._lifecycle_seen = True
            self._lifecycle(obj.get("command_uuid"), obj.get("state"))
        elif kind == "system":
            if sub == "background_tasks_changed":
                self._background(list(obj.get("tasks") or []))
            elif sub == "task_updated":
                self._job_ended(obj.get("task_id"), (obj.get("patch") or {}).get("status"))
            elif sub == "task_notification":
                self._job_ended(obj.get("task_id"), obj.get("status"), obj.get("summary"))
                if self._current is None:
                    self._notes.append(obj)
        elif kind == "user" and obj.get("isReplay"):
            pass
        elif kind in ("assistant", "user", "result"):
            if self._current is None:
                waiting = [t for t in self._turns.values() if not t.started]
                if waiting and not self._lifecycle_seen:  # a CLI without command_lifecycle: oldest first
                    self._begin(waiting[0])
                else:
                    notes, self._notes = self._notes, []
                    self._unprompted([HarnessEvent("task", text=n.get("summary") or "", data=n,
                                                   session_id=self.session_id) for n in notes])
            events = parse_line(line)
            if kind == "result":
                *events, result = events or [HarnessEvent("result", session_id=obj.get("session_id"))]
            for event in events:
                self._current.put(event)
            if kind == "result":
                self._finish(result)

    def _lifecycle(self, command: str | None, state: str | None) -> None:
        turn = self._turns.get(command or "")
        if turn is None:
            return
        if state == "started":
            self._begin(turn)  # folded into the running turn: the rest of it answers this message
        elif state != "queued":
            self._turns.pop(turn.uuid, None)
            if turn is not self._current:
                self._drop(turn, f"the message was {state} before it ran")
