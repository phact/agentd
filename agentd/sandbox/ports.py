"""Sandbox ports served on the host: ``executor.serve(name, port)``.

A server the agent starts in the sandbox (a dev server, a notebook) has no
way out; the host reaches it through a listener on its own loopback. Each
connection to that listener is dialed into the sandbox
(:meth:`~agentd.sandbox.base.Sandbox.dial`) over agentd's link, the same for
libkrun and Docker, into whichever sandbox is running then, so a listener
outlives sandbox restarts.

Only the host can do this, and only with a grant: a ``serve`` approval
(``{"name", "port", "host_port"}``) decided like a ``connect`` one, through
the same webhook, or a saved "always". Every connection dialed in is
reported (``grant.used``). When the grant is revoked or expires, the listener
closes and open connections drop.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from agentd.egress.policy import Grant
from agentd.sandbox.base import Sandbox
from agentd.sandbox.mux import MuxClosed, splice

logger = logging.getLogger(__name__)

POLL = 0.5  # seconds between checks that a grant still holds


@dataclass
class Served:
    name: str
    port: int                  # in the sandbox
    host_port: int
    grant: Grant
    server: asyncio.base_events.Server
    conns: set[asyncio.Task] = field(default_factory=set)
    watch: asyncio.Task | None = None


class Ports:
    """One executor's served ports. Runs on the executor's loop."""

    def __init__(self, sandbox: Callable[[], Sandbox | None], approvals: Any, session: Callable[[], str]):
        self._sandbox = sandbox      # the sandbox running now, if any
        self._approvals = approvals
        self._session = session
        self.served: dict[str, Served] = {}

    async def serve(self, name: str, port: int, *, host_port: int | None = None, reason: str = "",
                    timeout: float | None = None) -> int:
        """Listen on 127.0.0.1:``host_port`` (any free port if None) and dial each
        connection into the sandbox's ``port``; returns the host port. Asks for a
        grant first (``Approvals.ask_serve``: raises ServeDenied or ServePending)."""
        port = int(port)
        current = self.served.get(name)
        if current is not None:
            if current.port == port and host_port in (None, current.host_port):
                return current.host_port
            raise ValueError(f"{name!r} already serves sandbox port {current.port} on {current.host_port}")
        if self._approvals is None:
            raise PermissionError("serving a sandbox port needs approvals (Approvals) to grant it")
        grant = await self._approvals.ask_serve(name, port, host_port=host_port, session=self._session(),
                                                reason=reason, timeout=timeout)
        if name in self.served:  # served meanwhile
            return await self.serve(name, port, host_port=host_port)
        served: Served | None = None

        async def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if served is not None:
                await self._connection(served, reader, writer)
            else:
                writer.close()
        server = await asyncio.start_server(on_connection, "127.0.0.1", host_port or 0)
        served = Served(name, port, server.sockets[0].getsockname()[1], grant, server)
        served.watch = asyncio.ensure_future(self._watch(served))
        self.served[name] = served
        logger.info("serving sandbox port %s (%s) on 127.0.0.1:%s", port, name, served.host_port)
        return served.host_port

    async def unserve(self, name: str) -> None:
        """Close ``name``'s listener and drop its connections."""
        served = self.served.pop(name, None)
        if served is None:
            return
        served.server.close()
        if served.watch is not None and served.watch is not asyncio.current_task():
            served.watch.cancel()
        for task in list(served.conns):
            task.cancel()
        await asyncio.gather(*served.conns, return_exceptions=True)
        logger.info("stopped serving %s", name)

    async def close(self) -> None:
        for name in list(self.served):
            await self.unserve(name)

    async def _connection(self, served: Served, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        served.conns.add(task)
        try:
            sandbox = self._sandbox()
            if sandbox is None or not self._approvals.live(served.grant):
                writer.close()
                return
            try:
                stream = await sandbox.dial(served.port)
            except (ConnectionRefusedError, MuxClosed) as e:
                logger.info("serve %s: %s", served.name, e)
                writer.close()
                return
            peer = writer.get_extra_info("peername")
            self._report(served, f"{peer[0]}:{peer[1]}" if peer else "")
            await splice(stream, reader, writer)
        finally:
            served.conns.discard(task)

    def _report(self, served: Served, peer: str) -> None:
        g = served.grant
        self._approvals.grant_used({
            "session": self._session(), "ts": time.time(), "kind": "serve",
            "grant": {"approval": g.approval, "decision": g.decision,
                      "rule": {"name": served.name, "port": served.port}},
            "name": served.name, "port": served.port, "host_port": served.host_port, "peer": peer,
        })

    async def _watch(self, served: Served) -> None:
        """Close the listener once its grant is revoked or expires."""
        while self._approvals.live(served.grant):
            await asyncio.sleep(POLL)
        logger.info("serve %s: grant %s ended", served.name, served.grant.approval or "(saved)")
        if self.served.get(served.name) is served:
            await self.unserve(served.name)
