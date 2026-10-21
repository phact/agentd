"""
Several independent setups in one process, each with its own home: executors,
Egress, Approvals, Connectors and tool sets that don't see each other's grants,
logins, audit logs or tools. Real libkrun sandboxes (natively and in Colima),
two at once.
"""
import asyncio
import json
import logging
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from agentd.sandbox.base import DEFAULT_HOME, protected_host_paths, use_home
from test.test_sandbox import AGENTS_ROOTFS, _colima_ready, _krun_rootfs, _start_echo, workdir


@contextmanager
def homes(n=2):
    """Short homes under ~/.agentd/tmp (socket paths stay short; Colima shares ~)."""
    (DEFAULT_HOME / "tmp").mkdir(parents=True, exist_ok=True)
    made = [Path(tempfile.mkdtemp(dir=DEFAULT_HOME / "tmp", prefix="h-")) for _ in range(n)]
    try:
        yield made
    finally:
        for h in made:
            shutil.rmtree(h, ignore_errors=True)


@pytest.fixture(params=["krun", "krun-colima"])
def krun(request):
    """KrunExecutor arguments per libkrun backend (egress needs libkrun)."""
    if request.param == "krun":
        if not _krun_rootfs(AGENTS_ROOTFS):
            pytest.skip("libkrun launcher or agents rootfs not set up")
        return {"rootfs": AGENTS_ROOTFS}
    if not _colima_ready():
        pytest.skip("Colima profile not set up (agentd-sandbox colima setup)")
    return {"colima": True}


def test_every_home_in_use_is_protected(tmp_path):
    from agentd.sandbox.executor import KrunExecutor

    home = use_home(tmp_path / "other")
    protected = protected_host_paths()
    for name in ("run", "egress", "connectors", "browser"):
        assert (home / name).resolve() in protected and (DEFAULT_HOME / name).resolve() in protected
    for bad in (home, home / "egress", home / "connectors" / "x"):
        bad.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ValueError, match="would expose"):
            KrunExecutor(writable_mounts=[bad])
        with pytest.raises(ValueError, match="would expose"):
            KrunExecutor(mounts=[bad])
    (home / "transcripts").mkdir()
    KrunExecutor(mounts=[home / "transcripts"]).close()  # the rest of a home is fine


def test_two_homes_in_one_process(krun, caplog):
    """Two executors at once, each with its own home, sandbox, egress session, grants,
    connector login and tools; stopping one leaves the other running."""
    from agentd.connectors import Connector, Connectors, Native, P2clawConnect, enable_connector_skills
    from agentd.egress import Egress
    from agentd.egress.approvals import Approvals, ServePending
    from agentd.ptc import setup_skills_directory
    from agentd.sandbox.executor import KrunExecutor
    from agentd.tool_decorator import GLOBAL_TOOLS, ToolSet
    from test.test_connectors import SCOPES, FakeConnect, _connect

    def calendar(connect):
        return Connector(name="calendar", transport=Native("agentd.connectors.google_calendar"),
                         auth=P2clawConnect("google", client=connect), scopes=SCOPES)

    def only_global(x: int) -> int:
        """A tool in the global set only."""
        return x

    async def go(ha, hb, wa, wb):
        approvals = {h: Approvals(home=h, hold=0.3) for h in (ha, hb)}
        connectors = {h: Connectors([calendar(FakeConnect())], approvals=approvals[h], home=h) for h in (ha, hb)}
        tools = {h: ToolSet() for h in (ha, hb)}
        for h in (ha, hb):
            enable_connector_skills(connectors[h], tools=tools[h])
        GLOBAL_TOOLS.add(only_global)
        bridges = []
        ex_a = KrunExecutor(**krun, home=ha, egress=Egress(fnox=False, home=ha), approvals=approvals[ha],
                            tools=tools[ha], mem_mib=1024)
        ex_b = KrunExecutor(**krun, home=hb, egress=Egress(fnox=False, home=hb), approvals=approvals[hb],
                            tools=tools[hb], mem_mib=1024)
        try:
            # Logged in to the calendar in A only.
            assert (await _connect(connectors[ha], approvals[ha], connectors[ha].connectors["calendar"].auth.client)
                    )["status"] == "connected"
            assert (ha / "connectors" / "grants.json").is_file() and not (hb / "connectors").exists()
            assert tools[ha].functions["connectors_status"]()[0]["connected"] is True
            assert tools[hb].functions["connectors_status"]()[0]["connected"] is False, "B's connectors"

            # Each executor's skills hold its own tools, and its bridge serves only those.
            for ex, ws in ((ex_a, wa), (ex_b, wb)):
                cache = {}
                await setup_skills_directory(ws / "skills", None, {}, bridge_socket_path=ex.bridge_socket_path,
                                             bridge_cache=cache, executor=ex)
                bridges.append(cache["bridge"])
                generated = (ws / "skills" / "lib" / "tools.py").read_text()
                assert "def calendar_events_list" in generated and "only_global" not in generated
                assert ex.skills_dir == (ws / "skills").resolve()
            code = ("from lib.tools import _call, connectors_status; "
                    "import json; print(json.dumps([connectors_status()[0]['connected'], _call('only_global', x=1)]))")
            outs = {}
            for ex, ws in ((ex_a, wa), (ex_b, wb)):
                out, rc = await ex.execute_bash_async(f"echo {json.dumps(code)} | skills exec", ws)
                assert rc == 0, out
                outs[ex] = json.loads(out.splitlines()[-1])
            assert outs[ex_a][0] is True and outs[ex_b][0] is False, "each sandbox reaches its own connectors"
            assert "not found" in outs[ex_a][1]["error"], "a tool outside the set is refused on the host"

            # Separate sandboxes, egress sessions and state under each home.
            sa, sb = ex_a.session, ex_b.session
            assert sa.sandbox.id != sb.sandbox.id and sa._egress is not sb._egress
            assert sa.sandbox.session_dir.is_relative_to(ha) and sb.sandbox.session_dir.is_relative_to(hb)
            assert ex_a.bridge_socket_path.is_relative_to(ha) and sa._egress.socket_path.is_relative_to(ha)
            assert (ha / "transcripts" / "claude-code").is_dir(), "transcripts under the home"

            # Audit lines go to each home's own log.
            for ex, ws, host in ((ex_a, wa, "blocked-a.example"), (ex_b, wb, "blocked-b.example")):
                out, _ = await ex.execute_bash_async(f"curl -sS -m 10 https://{host}/", ws)
                assert "isn't allowed" in out, out
            audit = {h: (h / "egress" / "audit.jsonl").read_text() for h in (ha, hb)}
            assert "blocked-a.example" in audit[ha] and "blocked-b.example" not in audit[ha]
            assert "blocked-b.example" in audit[hb] and "blocked-a.example" not in audit[hb]

            # A serve grant saved in A doesn't exist in B.
            approvals[ha].save_serve("web", 9000)
            assert (ha / "egress" / "allow.toml").is_file() and approvals[hb].saved_serves() == []
            server = await ex_a.run(_start_echo(sa.sandbox, 9000))
            port = await ex_a.serve("web", 9000)
            with pytest.raises(ServePending):
                await ex_b.serve("web", 9000, timeout=0.3)

            async def echo(data):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(data)
                got = await asyncio.wait_for(reader.read(100), 10)
                writer.close()
                return got
            assert await echo(b"a") == b"echo:a"

            if krun.get("colima"):
                # Two sandboxes in the VM now: one that would fit alone gets a warning.
                from agentd.sandbox import colima

                vm_mib = max(colima._READY.values())
                big = int(vm_mib - colima.VM_OVERHEAD_MIB - 1024)
                with caplog.at_level(logging.WARNING, logger="agentd.sandbox.colima"):
                    await asyncio.to_thread(colima.ensure_ready, colima.PROFILE, cpus=1, mem_mib=big)
                assert "2 running sandbox(es)" in caplog.text

            # Stopping B leaves A running: same sandbox, still serving.
            await asyncio.to_thread(ex_b.close)
            assert await ex_a.execute_bash_async("echo still", wa) == ("still", 0)
            assert ex_a.session.sandbox.id == sa.sandbox.id and await echo(b"b") == b"echo:b"
            if krun.get("colima"):
                caplog.clear()
                with caplog.at_level(logging.WARNING, logger="agentd.sandbox.colima"):
                    await asyncio.to_thread(colima.ensure_ready, colima.PROFILE, cpus=1, mem_mib=big)
                assert "running sandbox" not in caplog.text, "B no longer counts"
        finally:
            GLOBAL_TOOLS.remove("only_global")
            for bridge in bridges:
                bridge.stop_thread()
            for ex in (ex_a, ex_b):
                await asyncio.to_thread(ex.close)

    with homes() as (ha, hb), workdir() as wa, workdir() as wb:
        asyncio.run(go(ha, hb, Path(wa).resolve(), Path(wb).resolve()))


def test_request_access_goes_to_the_calling_sandbox(krun):
    """Two sandboxes at once with one Approvals: each request_access is filed and
    granted for the sandbox that called it (its bridge says which), not the one
    started last."""
    from agentd.egress import Egress
    from agentd.egress.approvals import Approvals, enable_access_skill
    from agentd.ptc import setup_skills_directory
    from agentd.sandbox.executor import KrunExecutor
    from agentd.tool_decorator import ToolSet

    async def go(home, wa, wb):
        approvals = Approvals(home=home, hold=0.3)
        tools = ToolSet()
        enable_access_skill(approvals, tools=tools)
        bridges = []
        ex_a = KrunExecutor(**krun, home=home, egress=Egress(fnox=False, home=home, approvals=approvals),
                            tools=tools, mem_mib=1024)
        ex_b = KrunExecutor(**krun, home=home, egress=Egress(fnox=False, home=home, approvals=approvals),
                            tools=tools, mem_mib=1024)
        try:
            ids = {}
            for ex, ws in ((ex_a, wa), (ex_b, wb)):
                await ex.execute_bash_async("true", ws)  # both running before either asks
            for ex, ws, host in ((ex_a, wa, "a.example"), (ex_b, wb, "b.example")):
                cache = {}
                await setup_skills_directory(ws / "skills", None, {}, bridge_socket_path=ex.bridge_socket_path,
                                             bridge_cache=cache, executor=ex)
                bridges.append(cache["bridge"])
            for ex, ws, host in ((ex_a, wa, "a.example"), (ex_b, wb, "b.example")):
                code = (f"from lib.tools import request_access; import json; "
                        f"print(json.dumps(request_access(host={host!r}, reason='x')))")
                out, rc = await ex.execute_bash_async(f"echo {json.dumps(code)} | skills exec", ws)
                assert rc == 0, out
                ids[ex] = json.loads(out.splitlines()[-1])["id"]
            sa, sb = ex_a.session._egress.session, ex_b.session._egress.session
            assert approvals.items[ids[ex_a]].session == sa and approvals.items[ids[ex_b]].session == sb
            for ex in (ex_a, ex_b):
                approvals.decide(ids[ex], "session")
            allowed = {s: {a.host for a in approvals._sessions[s][1].allows} for s in (sa, sb)}
            assert "a.example" in allowed[sa] and "a.example" not in allowed[sb]
            assert "b.example" in allowed[sb] and "b.example" not in allowed[sa]

            # Not through a sandbox's bridge, with two sessions: refused rather than guessed.
            with pytest.raises(RuntimeError, match="several sandboxes"):
                await tools.functions["request_access"](host="c.example", reason="x")
        finally:
            for bridge in bridges:
                bridge.stop_thread()
            for ex in (ex_a, ex_b):
                await asyncio.to_thread(ex.close)

    with homes(1) as (home,), workdir() as wa, workdir() as wb:
        asyncio.run(go(home, Path(wa).resolve(), Path(wb).resolve()))
