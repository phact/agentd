"""A harness's long-lived agent process, one per conversation, in the sandbox.

Every harness that keeps a session (Claude Code's ``claude -p --input-format
stream-json``, Codex's ``codex app-server``) works the same way:

  * a turn is a message to the process; its events follow, ending with a ``result``;
  * a message sent while a turn runs is folded into it: when the agent takes it
    up, the earlier turn ends (a non-error ``result`` with ``data={"continued_by":
    <the new message's uuid>}``) and the rest of the turn answers the new message;
  * ``interrupt`` stops the running turn; the process (and its background work)
    goes on and takes the next message;
  * a turn the agent starts on its own (a background task finished) is an
    **unprompted** turn, handed to ``on_unprompted``;
  * a turn whose reader went away runs to its end;
  * a turn that failed because the model's context is full (its ``result`` has
    ``data={"context_full": True}``) is asked again after the session compacted
    (:meth:`LiveSession.compact`), where the harness doesn't do that by itself (with
    :data:`AGAIN` before it, if the turn had already used a tool);
  * what the agent runs in the background is a **job** (:meth:`LiveSession.jobs`): its
    record goes to ``on_background`` when it starts and when it ends;
  * a process idle for ``idle`` seconds, with nothing running, is closed; the
    next turn starts a new one that resumes the session.

:class:`LiveSession` holds what they share (the process's I/O, turns, folding,
idle close) and each protocol subclasses it (:class:`agentd.harness.claude_live.
ClaudeProcess`, :class:`agentd.harness.codex_live.CodexAppServer`).
:class:`LiveHarness` is the harness side: one live session per native session
id, unprompted turns handed to the caller's loop, ``interrupt``.

The process's I/O and bookkeeping run on the executor's loop (which outlives
any one caller's: a sync client runs each call on a loop of its own); the
public methods and :meth:`LiveTurn.events` work from any loop. The ``on_*``
callbacks are called on the executor's loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid as _uuid
from typing import Any, AsyncIterator, Callable

from agentd.harness.events import HarnessEvent

logger = logging.getLogger(__name__)

READ_SIZE = 64 * 1024
# Said with a message asked again after a compaction, when its turn had got somewhere.
AGAIN = ("(Your context filled up partway through answering this, so the conversation so far was summarised. "
         "Here is my message again: carry on from where you were, and don't repeat anything you already did "
         "for it.)\n\n")


async def _direct(coro):
    return await coro


class LiveTurn:
    """One turn's events, ending with a ``result``."""

    def __init__(self, uuid: str | None = None, *, prompted: bool = True, run: Callable = _direct):
        self.uuid = uuid
        self._run = run  # runs a coroutine on the loop that owns this turn
        self.prompted = prompted
        self.session_id: str | None = None
        self.started = False
        self._done = asyncio.Event()
        self._queue: asyncio.Queue[HarnessEvent] = asyncio.Queue()

    def put(self, event: HarnessEvent) -> None:
        if self._done.is_set():
            return
        self._queue.put_nowait(event)
        if event.kind == "result":
            self._done.set()

    @property
    def finished(self) -> bool:
        return self._done.is_set()

    async def wait(self) -> None:
        """Until the turn's result is in (from any loop)."""
        await self._run(self._done.wait())

    async def events(self) -> AsyncIterator[HarnessEvent]:
        """The turn's events, up to and including its result (from any loop)."""
        while True:
            event = await self._run(self._queue.get())
            yield event
            if event.kind == "result":
                return


class LiveSession:
    """An agent process in the sandbox that takes one message per turn on stdin.

    Subclasses speak its protocol: :meth:`_send` writes a message, :meth:`_interrupt`
    and :meth:`_set_model` control it, :meth:`_on_line` reads what it says (calling
    :meth:`_begin` when a message's turn starts and :meth:`_finish` when it ends), and
    :meth:`_opened` runs once the process is up (a handshake)."""

    name = "agent"

    def __init__(self, executor, argv: list[str], *, cwd: str, env: dict[str, str], model: str | None = None,
                 idle: float = 600.0, on_unprompted: Callable[[LiveTurn], Any] | None = None,
                 on_session: Callable[["LiveSession"], Any] | None = None,
                 on_exit: Callable[["LiveSession"], Any] | None = None,
                 on_background: Callable[["LiveSession"], Any] | None = None):
        self.executor = executor
        self.argv, self.cwd, self.env = argv, cwd, env
        self.model = model
        self.idle = idle
        self.on_unprompted, self.on_session, self.on_exit = on_unprompted, on_session, on_exit
        self.on_background = on_background
        self.session_id: str | None = None
        self.alive = False
        self._stream = None
        self._turns: dict[str, LiveTurn] = {}    # written messages not finished yet, by uuid
        self._current: LiveTurn | None = None    # the turn the agent is running
        self._tail: list[str] = []               # the process's last non-protocol lines
        self._last = time.monotonic()
        self._tasks: list[asyncio.Task] = []
        self._write_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        await self.executor.run(self._start())

    async def _start(self) -> None:
        session = self.executor.session
        self._stream = await session.sandbox.open_exec(
            self.argv, cwd=self.cwd, env={**session.base_env(), **self.executor.extra_env, **self.env})
        self.alive = True
        self._tasks = [asyncio.ensure_future(self._read()), asyncio.ensure_future(self._idle_watch())]
        try:
            await self._opened()
        except BaseException:
            await self._close(5.0)
            raise

    async def _opened(self) -> None:
        """Once the process is up (a protocol's handshake)."""

    @property
    def busy(self) -> bool:
        """A turn is running or waiting."""
        return self._current is not None or bool(self._turns)

    def jobs(self) -> list[dict]:
        """What the agent runs in the background, oldest first: the running jobs and the
        last that ended. Each: ``id``, ``type`` ("shell", "agent", ...), ``description``,
        ``status`` ("running", "completed", "failed", "stopped", or "ended" when the agent
        didn't say how), ``started`` and ``ended`` (epoch seconds), ``summary``."""
        return []

    async def job_output(self, job_id: str) -> dict | None:
        """The end of a job's output (``output``, ``total_bytes``, ``truncated``), or None
        if it has none to read (not a command, unknown, the process is gone)."""
        return None

    def _jobs_changed(self) -> None:
        if self.on_background is not None:
            try:
                self.on_background(self)
            except Exception:  # noqa: BLE001
                logger.exception("on_background failed")

    async def send(self, prompt: str | list) -> LiveTurn:
        """Send a user message; its turn's events follow (folded into the running turn, if any)."""
        return await self.executor.run(self._send(prompt))

    async def _send(self, prompt: str | list) -> LiveTurn:
        raise NotImplementedError

    async def interrupt(self) -> bool:
        """Stop the running turn; the process (and its background work) keeps running."""
        if not self.alive:
            return False
        return await self.executor.run(self._interrupt())

    async def _interrupt(self) -> bool:
        return False

    async def to_background(self) -> bool:
        """Move what the running turn waits on (a command, a subagent) to the background:
        the turn goes on without it, and it's a job (:meth:`jobs`) that says when it ends.
        False where the harness can't."""
        if not self.alive:
            return False
        return await self.executor.run(self._to_background())

    async def _to_background(self) -> bool:
        return False

    async def compact(self) -> bool:
        """Have the agent summarise the conversation so far, to make room in the model's
        context. False where the harness can't (or does it by itself), or it failed."""
        if not self.alive:
            return False
        return await self.executor.run(self._compact())

    async def _compact(self) -> bool:
        return False

    async def set_model(self, model: str) -> bool:
        """Answer the next turns with ``model``; False if the process can't switch."""
        return await self.executor.run(self._set_model(model))

    async def _set_model(self, model: str) -> bool:
        return False

    async def close(self, timeout: float = 10.0) -> None:
        """Close stdin (the agent exits); kill it if it doesn't within ``timeout``."""
        if self._stream is not None:
            await self.executor.run(self._close(timeout))

    async def _close(self, timeout: float) -> None:
        stream, alive = self._stream, self.alive
        if alive:
            try:
                await stream.write_eof()
            except Exception:  # noqa: BLE001
                pass
            reader = self._tasks[0] if self._tasks else None
            if reader is not None and reader is not asyncio.current_task():
                try:
                    await asyncio.wait_for(asyncio.shield(reader), timeout)
                except asyncio.TimeoutError:
                    pass
        if self.alive:
            try:
                await stream.close({"signal": "cancel"})
            except Exception:  # noqa: BLE001
                pass
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()

    # ------------------------------------------------------------------ #

    def _new_turn(self) -> LiveTurn:
        turn = LiveTurn(str(_uuid.uuid4()), run=self.executor.run)
        self._turns[turn.uuid] = turn
        return turn

    def _begin(self, turn: LiveTurn) -> None:
        """``turn``'s message was taken up: the rest of the running turn, if any, answers it."""
        current = self._current
        if current is not None and current is not turn and not current.finished:
            current.put(HarnessEvent("result", session_id=self.session_id, data={"continued_by": turn.uuid}))
            self._turns.pop(current.uuid or "", None)
        turn.started = True
        self._current = turn

    def _finish(self, event: HarnessEvent) -> None:
        """The running turn ended with ``event`` (a ``result``)."""
        turn = self._current
        if turn is None:
            return
        turn.session_id = event.session_id or self.session_id
        turn.put(event)
        self._turns.pop(turn.uuid or "", None)
        self._current = None

    def _drop(self, turn: LiveTurn, why: str) -> None:
        """A message that never ran (the agent refused or dropped it)."""
        self._turns.pop(turn.uuid or "", None)
        if turn is not self._current and not turn.finished:
            turn.put(HarnessEvent("result", text=why, session_id=self.session_id, is_error=True))

    def _unprompted(self, notes: list[HarnessEvent] = ()) -> LiveTurn:
        """A turn the agent started on its own: it becomes the running one."""
        turn = LiveTurn(prompted=False, run=self.executor.run)
        turn.session_id = self.session_id
        turn.started = True
        for note in notes:
            turn.put(note)
        self._current = turn
        if self.on_unprompted is not None:
            try:
                self.on_unprompted(turn)
            except Exception:  # noqa: BLE001
                logger.exception("on_unprompted failed")
        return turn

    def _session(self, session_id: str | None) -> None:
        """The process said which native session it is (a new one, or the one resumed)."""
        if session_id and session_id != self.session_id:
            self.session_id = session_id
            if self.on_session is not None:
                self.on_session(self)

    async def _write(self, obj: dict) -> None:
        async with self._write_lock:
            await self._stream.write((json.dumps(obj) + "\n").encode())
        self._last = time.monotonic()

    async def _read(self) -> None:
        buf = b""
        meta: dict = {}
        try:
            while chunk := await self._stream.read(READ_SIZE):
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    self._line(line)
            if buf:
                self._line(buf)
            meta = await self._stream.wait_closed() or {}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            meta = {"error": str(e)}
        finally:
            self._ended(meta)

    def _line(self, line: bytes) -> None:
        self._last = time.monotonic()
        try:
            obj = json.loads(line)
        except ValueError:
            if line.strip():
                self._tail = (self._tail + [line.decode(errors="replace")])[-20:]
            return
        if isinstance(obj, dict):
            try:
                self._on_line(obj, line)
            except Exception:  # noqa: BLE001
                logger.exception("%s: couldn't handle %s", self.name, line[:300])

    def _on_line(self, obj: dict, line: bytes) -> None:
        raise NotImplementedError

    def _ended(self, meta: dict) -> None:
        if not self.alive:
            return
        self.alive = False
        why = f"{self.name} exited {meta.get('exit', meta.get('error', ''))}: " + "\n".join(self._tail)
        for turn in [*self._turns.values(), *([self._current] if self._current else [])]:
            turn.put(HarnessEvent("result", text=why, session_id=self.session_id, is_error=True))
        self._turns.clear()
        self._current = None
        self._closed()
        if self.on_exit is not None:
            self.on_exit(self)

    def _closed(self) -> None:
        """The process is gone (fail what waits on it)."""

    async def _idle_watch(self) -> None:
        """Close the process once it's been idle ``idle`` seconds with nothing running."""
        while self.alive:
            await asyncio.sleep(min(15.0, max(self.idle / 4, 0.05)))
            if self.alive and not self.busy and time.monotonic() - self._last >= self.idle:
                logger.info("%s: closing idle session %s", self.name, self.session_id)
                await self._close(10.0)
                return


class LiveHarness:
    """A harness that keeps a :class:`LiveSession` per conversation. Its dataclass
    declares ``executor``, ``idle_minutes``, ``on_unprompted``, optionally ``on_background``
    (called with a session's id and its :meth:`LiveSession.jobs` when they change) and the private
    ``_live`` (native session id -> session), ``_unprompted``, ``_caller_loop``;
    it implements :meth:`_new_session`."""

    @property
    def unprompted(self) -> asyncio.Queue:
        """Unprompted turns, when there's no ``on_unprompted`` (on the latest caller's loop)."""
        if self._unprompted is None:
            self._unprompted = asyncio.Queue()
        return self._unprompted

    async def _run_live(self, session, prompt, *, model, resume, append_system_prompt) -> AsyncIterator[HarnessEvent]:
        self._caller_loop = asyncio.get_running_loop()
        proc = await self._process(session, model=model, resume=resume, append_system_prompt=append_system_prompt)
        acted = False
        for first in (True, False):
            turn = await proc.send(prompt)
            async for event in turn.events():
                if first and event.kind == "result" and (event.data or {}).get("context_full") and await proc.compact():
                    logger.info("%s: the context was full; compacted session %s", proc.name, proc.session_id)
                    if acted:
                        prompt = AGAIN + prompt if isinstance(prompt, str) else [{"type": "text", "text": AGAIN}, *prompt]
                    break  # there's room now: the message goes again
                acted = acted or event.kind == "tool_use"
                yield event
            else:
                return

    async def _process(self, session, *, model, resume, append_system_prompt) -> LiveSession:
        """The conversation's live session (``resume``'s), else a new one."""
        proc = self._live.get(resume) if resume else None
        if proc is not None and proc.alive:
            if model and model != proc.model and not await proc.set_model(model):
                await proc.close()
            else:
                return proc
        proc = self._new_session(session, model=model, resume=resume, append_system_prompt=append_system_prompt)
        if resume:
            proc.session_id = resume
            self._live[resume] = proc
        await proc.start()
        return proc

    def _new_session(self, session, *, model, resume, append_system_prompt) -> LiveSession:
        raise NotImplementedError

    def _callbacks(self) -> dict[str, Any]:
        return {"idle": self.idle_minutes * 60, "on_unprompted": self._deliver, "on_session": self._register,
                "on_exit": self._forget, "on_background": self._background_changed}

    def _register(self, proc: LiveSession) -> None:
        self._live[proc.session_id] = proc

    def _forget(self, proc: LiveSession) -> None:
        for sid in [sid for sid, p in self._live.items() if p is proc]:
            del self._live[sid]

    def _deliver(self, turn: LiveTurn) -> None:
        """(On the executor's loop.) Hand an unprompted turn to the caller's loop."""
        def deliver():
            if self.on_unprompted is not None:
                result = self.on_unprompted(turn)
                if asyncio.iscoroutine(result):
                    asyncio.ensure_future(result)
            else:
                self.unprompted.put_nowait(turn)

        loop = self._caller_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(deliver)
        else:
            deliver()
        asyncio.ensure_future(self._sync_after(turn))

    def _background_changed(self, proc: LiveSession) -> None:
        """(On the executor's loop.) Hand a session's jobs to ``on_background`` on the caller's loop."""
        callback = getattr(self, "on_background", None)
        if callback is None:
            return
        session_id, jobs = proc.session_id, proc.jobs()

        def deliver():
            result = callback(session_id, jobs)
            if asyncio.iscoroutine(result):
                asyncio.ensure_future(result)

        loop = self._caller_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(deliver)
        else:
            deliver()

    def background(self, session_id: str | None = None) -> list[dict]:
        """The jobs (:meth:`LiveSession.jobs`, each with its ``session_id``) of ``session_id``'s
        live session (default: every one of this harness's)."""
        procs = [self._live[session_id]] if session_id in self._live else [] if session_id else \
            list(dict.fromkeys(self._live.values()))
        return [{**job, "session_id": p.session_id} for p in procs for job in p.jobs()]

    async def background_output(self, job_id: str, session_id: str | None = None) -> dict | None:
        """The end of job ``job_id``'s output (:meth:`LiveSession.job_output`), or None."""
        for proc in dict.fromkeys(self._live.values()):
            if session_id in (None, proc.session_id) and any(j["id"] == job_id for j in proc.jobs()):
                return await proc.job_output(job_id)
        return None

    async def _sync_after(self, turn: LiveTurn) -> None:
        """Keep the host's transcript copy current after an unprompted turn."""
        await turn._done.wait()
        session = self.executor.session
        if session is not None:
            await asyncio.to_thread(session.sync_transcripts_out, self.name)

    async def interrupt(self, session_id: str | None = None) -> bool:
        """Stop the running turn of ``session_id``'s live session (default: every one of this
        harness's); the sessions go on. True if one was stopped."""
        procs = [self._live[session_id]] if session_id in self._live else [] if session_id else \
            list(set(self._live.values()))
        stopped = await asyncio.gather(*(p.interrupt() for p in procs if p.alive and p.busy),
                                       return_exceptions=True)
        return any(s is True for s in stopped)

    async def to_background(self, session_id: str | None = None) -> bool:
        """Move what the running turn of ``session_id``'s live session (default: every one
        of this harness's) waits on to the background (:meth:`LiveSession.to_background`).
        True if one took it."""
        procs = [self._live[session_id]] if session_id in self._live else [] if session_id else \
            list(set(self._live.values()))
        moved = await asyncio.gather(*(p.to_background() for p in procs if p.alive and p.busy),
                                     return_exceptions=True)
        return any(m is True for m in moved)

    async def close(self) -> None:
        """End every live session (their background work too)."""
        await asyncio.gather(*(p.close() for p in set(self._live.values())), return_exceptions=True)
