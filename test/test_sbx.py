"""The Docker Sandboxes (sbx) backend, against a fake ``sbx`` on PATH that
records its arguments and runs ``exec`` on this machine; plus a live boot
when sbx and agentd's template are set up (AGENTD_LIVE=1)."""
import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from agentd.sandbox import sbx
from agentd.sandbox.sbx import SbxSandbox
from test.live import live, live_tmp

FAKE = r'''#!{python}
import json, os, sys
log = os.environ["FAKE_SBX_LOG"]
args = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
if args[0] == "create":
    sys.exit(int(os.environ.get("FAKE_SBX_CREATE_EXIT", "0")))
if args[0] == "exec":
    rest = args[1:]
    while rest and rest[0].startswith("-"):
        rest = rest[1:] if rest[0] == "-i" else rest[2:]
    os.execvp(rest[1], rest[1:])
if args[:2] == ["ls", "--json"]:
    print(os.environ.get("FAKE_SBX_LS", "[]"))
if args[:3] == ["policy", "profile", "ls"]:
    print(json.dumps({{"profiles": [{{"name": "internal-only"}}]}}))
if args[:3] == ["policy", "approval", "respond"]:
    sys.exit(int(os.environ.get("FAKE_SBX_RESPOND_EXIT", "0")))
if args[:2] == ["template", "ls"]:
    print(json.dumps([{{"repository": "docker.io/library/agentd-agents", "tag": "1"}}]))
'''

# sandboxd keeps shell scripts in /run/agentd (root's): run it here with that moved.
PYTHON3 = r'''#!{python}
import os, sys
if sys.argv[1:2] == ["-P"] and sys.argv[2].endswith("sandboxd.py"):
    path = sys.argv[2]
    sys.argv = [path, *sys.argv[3:]]
    source = open(path).read().replace('"/run/agentd/shell"', repr(os.environ["FAKE_SBX_SHELL_DIR"]))
    exec(compile(source, path, "exec"), {{"__name__": "__main__", "__file__": path}})
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "python3"
    shim.write_text(PYTHON3.format(python=sys.executable))
    shim.chmod(0o755)
    monkeypatch.setenv("FAKE_SBX_SHELL_DIR", str(tmp_path / "shell"))
    exe = bin_dir / "sbx"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "sbx.log"
    monkeypatch.setenv("FAKE_SBX_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def calls(verb=None):
        lines = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [c for c in lines if verb is None or c[0] == verb]
    return calls


def _sandbox(tmp_path, **kw):
    for name in ("ws", "data", "notes"):
        (tmp_path / name).mkdir(exist_ok=True)
    return SbxSandbox(workspace=tmp_path / "ws", read_only_mounts={"/opt/data": tmp_path / "data"},
                      mounts={str(tmp_path / "notes"): tmp_path / "notes"}, home=tmp_path / "home",
                      cpus=3, mem_mib=1536, **kw)


def test_create_exec_and_remove_commands(fake, tmp_path):
    async def scenario():
        sb = _sandbox(tmp_path, profile="internal-only", template="docker.io/library/agentd-agents:1",
                      no_proxy=("chatgpt.com",))
        async with sb:
            out, code = await sb.exec(["/bin/sh", "-c", "echo $NO_PROXY; echo over the channel"])
            assert code == 0 and out.decode().splitlines() == [
                "localhost,127.0.0.1,127.0.0.2,::1,chatgpt.com", "over the channel"]
            record = json.loads((sb.session_dir / "sbx.json").read_text())
            assert record == {"name": sb.sandbox_name, "pid": os.getpid()}
        return sb

    sb = asyncio.run(scenario())
    code_dir = sb.session_dir / "agentd"
    ws = str((tmp_path / "ws").resolve())
    assert fake("create") == [[
        "create", "--no-progress", "--name", sb.sandbox_name, "--cpus", "3", "--memory", "1536m",
        "--profile", "internal-only", "--template", "docker.io/library/agentd-agents:1", "--pull", "never",
        "shell", ws,                                         # the workspace first: sbx's writable primary folder
        f"{(tmp_path / 'data').resolve()}:/opt/data:ro",     # a chosen sandbox path, read-only
        str((tmp_path / "notes").resolve()),                 # same path inside
        f"{code_dir}:ro",                                    # sandboxd and its mux
    ]]
    (ex,) = fake("exec")
    assert ex[:5] == ["exec", "-i", "-u", "root", sb.sandbox_name] and ex[5:7] == ["/bin/sh", "-c"]
    assert f"python3 -P {code_dir}/sandboxd.py --stdio" in ex[7]
    assert fake("rm") == [["rm", "-f", sb.sandbox_name]]
    assert not sb.session_dir.exists()


def test_no_profile_no_template_and_no_workspace(fake, tmp_path):
    sb = SbxSandbox(home=tmp_path / "home")
    argv = sb.create_argv(sb.session_dir / "agentd")
    assert "--profile" not in argv and "--template" not in argv and "--pull" not in argv
    # Without a workspace, an empty folder of the session's is the writable primary one.
    assert argv[argv.index("shell") + 1:] == [str(sb.session_dir / "work"), f"{sb.session_dir / 'agentd'}:ro"]


def test_failed_create_reports_and_removes(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SBX_CREATE_EXIT", "1")
    sb = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match="sbx create failed"):
        asyncio.run(sb.start())
    assert fake("rm") == [["rm", "-f", sb.sandbox_name]] and not fake("exec")


def test_orphans_of_a_dead_agentd_are_pruned(fake, tmp_path):
    sessions = tmp_path / "home" / "sessions"
    for sid, pid in (("dead", 2 ** 22 + 12345), ("alive", os.getpid())):
        (sessions / sid).mkdir(parents=True)
        (sessions / sid / "sbx.json").write_text(json.dumps({"name": f"agentd-{sid}", "pid": pid}))
    (sessions / "other").mkdir()
    (sessions / "other" / "sbx.json").write_text(json.dumps({"name": "someone-elses", "pid": 2 ** 22 + 12345}))
    assert sbx.prune_orphans(tmp_path / "home") == ["agentd-dead"]
    assert fake("rm") == [["rm", "-f", "agentd-dead"]]
    assert not (sessions / "dead").exists() and (sessions / "alive").exists() and (sessions / "other").exists()


def test_template_names_and_records(tmp_path, monkeypatch):
    assert sbx.full_template_name("agentd-agents:1") == "docker.io/library/agentd-agents:1"
    assert sbx.full_template_name("agentd-agents") == "docker.io/library/agentd-agents:latest"
    assert sbx.full_template_name("me/img:2") == "docker.io/me/img:2"
    assert sbx.full_template_name("ghcr.io/me/img:2") == "ghcr.io/me/img:2"
    assert sbx.default_template(tmp_path) is None
    assert set(sbx.pinned_versions()) >= {"CODEX_VERSION", "CLAUDE_CODE_VERSION"}

    # agentd.available reads the harness CLIs from the record, without booting a sandbox.
    from agentd import availability as av

    name = "docker.io/library/agentd-agents:1"
    monkeypatch.setattr(sbx, "DEFAULT_HOME", tmp_path)
    sbx.templates_file().parent.mkdir(parents=True)
    sbx.templates_file().write_text(json.dumps(
        {"default": name, "templates": {name: {"harnesses": {"claude": "2", "codex": "0.1"}}}}))
    assert av._clis_in_image("sbx", name, None, True) == {"claude", "codex"}
    assert "not built by" in av._clis_in_image("sbx", "docker.io/library/other:1", None, True)
    assert "agentd-sandbox sbx setup" in av._clis_in_image("sbx", "", None, True)


def test_executor_and_availability(fake, tmp_path, monkeypatch):
    from agentd.egress import Egress
    from agentd.sandbox.executor import SbxExecutor, default_executor, sbx_available

    assert sbx_available() and sbx_available("internal-only", "agentd-agents:1")
    assert not sbx_available("developer") and not sbx_available(template="agentd-agents:2")
    with pytest.raises(ValueError, match="libkrun-only"):
        SbxExecutor(egress=Egress(fnox=False))
    with SbxExecutor(profile="internal-only", template="agentd-agents:1", home=tmp_path / "h") as ex:
        assert (ex.backend, ex.sbx_profile, ex.sbx_template) == (
            "sbx", "internal-only", "docker.io/library/agentd-agents:1")
    monkeypatch.setenv("AGENTD_SANDBOX", "sbx")
    monkeypatch.setenv("AGENTD_SBX_PROFILE", "internal-only")
    with default_executor() as ex:
        assert ex.backend == "sbx" and ex.sbx_profile == "internal-only"


def test_serve_settings(tmp_path):
    from agentd.serve.config import ServeConfig

    def cfg(**kw):
        return ServeConfig(dir=tmp_path / "s", workspace_roots=[tmp_path / "ws"], **kw)

    c = cfg(sandbox={"backend": "sbx", "profile": "internal-only", "template": "agentd-agents:1", "cpus": 4},
            egress={"approvals": {"webhook": "https://approver.example/hook"}})
    ex = c.make_executor(tmp_path / "ws" / "a", egress=c.make_egress(approvals := c.make_approvals()))
    try:
        assert (ex.backend, ex.sbx_profile, ex.sbx_template, ex.cpus) == (
            "sbx", "internal-only", "docker.io/library/agentd-agents:1", 4)
        assert ex.egress is None and ex.approvals is approvals, "served ports can still be granted"
    finally:
        ex.close()
    assert c.sandbox_target().sbx_template == "docker.io/library/agentd-agents:1"
    with pytest.raises(ValueError, match="don't apply to sbx"):
        cfg(sandbox={"backend": "sbx"}, egress={"allow": ["pypi.org"]})
    with pytest.raises(ValueError, match="max_lifetime"):
        cfg(max_lifetime=0)
    assert cfg().max_lifetime is None and cfg(max_lifetime=172800, idle_timeout=3600).max_lifetime == 172800


def test_egress_is_refused_on_sbx(tmp_path):
    from agentd.sandbox.session import SandboxSession

    session = SandboxSession(tmp_path / "ws", backend="sbx", egress=object(), home=tmp_path / "h", models=False)
    with pytest.raises(ValueError, match="sbx policy profile"):
        asyncio.run(session.start())


def test_sbx_network_approvals_become_agentd_approvals(fake, tmp_path, monkeypatch):
    from aiohttp import web

    from agentd.egress.approvals import Approvals
    from agentd.serve.sbx_approvals import SbxApprovalBridge

    def prompt(host, sandbox="agentd-mine", created="t1"):
        return {"id": f"network:{host}", "created_at": created, "sandbox_name": sandbox, "title": f"{host}:443",
                "detail": "no matching allow rule (default deny)",
                "options": [{"id": "allow", "label": "Allow"}, {"id": "dismiss", "label": "Dismiss"}]}

    def responses():
        return [c[3:] for c in fake("policy") if c[1:3] == ["approval", "respond"]]

    async def scenario():
        # sbx's daemon: the stream of approvals on its socket.
        pending_at_connect, events, connections = [], asyncio.Queue(), []

        async def stream(request):
            connections.append(request)
            r = web.StreamResponse(headers={"content-type": "application/x-ndjson"})
            await r.prepare(request)
            for p in pending_at_connect:
                await r.write(json.dumps({"action": "requested", "prompt": p}).encode() + b"\n")
            await r.write(b'{"action":"synced"}\n')
            while (event := await events.get()) is not None:
                await r.write(json.dumps(event).encode() + b"\n")
            return r

        app = web.Application()
        app.router.add_get("/user-prompts", stream)
        runner = web.AppRunner(app)
        await runner.setup()
        sock = tmp_path / "d.sock"
        await web.UnixSite(runner, str(sock)).start()

        approvals = Approvals(home=tmp_path / "h")
        bridge = SbxApprovalBridge(approvals, lambda: {"agentd-mine": ("tag1", "/ws/a")}, socket=sock, retry=0.05)
        bridge.start()

        async def until(condition):
            for _ in range(400):
                if condition():
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("timed out")

        def pending():
            return {a.details["host"]: a for a in approvals.list(pending_only=True)}

        try:
            await bridge.synced.wait()
            for p in (prompt("pypi.org"), prompt("example.com"), prompt("evil.test", "agentd-someone-elses"),
                      prompt("corp.test", "my-own-sandbox")):
                await events.put({"action": "requested", "prompt": p})
            await events.put({"action": "requested", "prompt": prompt("pypi.org")})  # not announced twice
            await until(lambda: len(pending()) == 2)
            mine = pending()
            assert set(mine) == {"pypi.org:443", "example.com:443"}, "only this server's sandboxes"
            a = mine["pypi.org:443"]
            assert (a.kind, a.session, a.details["sandbox"], a.details["workspace"], a.details["decisions"]) == (
                "sbx_network", "tag1", "agentd-mine", "/ws/a", ["session", "deny"])

            for decision in ("once", "always"):
                with pytest.raises(ValueError, match="session .* or deny"):
                    approvals.decide(a.id, decision)
            approvals.decide(a.id, "session", by="peer1")           # answered at once, no polling
            approvals.decide(mine["example.com:443"].id, "deny")
            await bridge.settle()
            assert sorted(responses()) == [["network:example.com", "--option", "dismiss"],
                                           ["network:pypi.org", "--option", "allow"]]
            with pytest.raises(ValueError, match="sbx policy rm network"):
                approvals.revoke(a.id)
            for host in ("pypi.org", "example.com"):
                await events.put({"action": "resolved", "prompt": prompt(host)})

            # Refused again later (a new sbx approval with the same id): asked about again.
            await events.put({"action": "requested", "prompt": prompt("example.com", created="t2")})
            await events.put({"action": "requested", "prompt": prompt("gone.test", created="t2")})
            await until(lambda: len(pending()) == 2)
            again = pending()
            # Resolved in sbx itself: closed here.
            await events.put({"action": "resolved", "prompt": prompt("gone.test", created="t2")})
            await until(lambda: again["gone.test:443"].status == "expired")
            assert again["example.com:443"].status == "pending" and len(responses()) == 2

            # The stream drops; what was resolved meanwhile is closed on reconnect, what is new shows up.
            pending_at_connect.append(prompt("new.test", created="t3"))
            await events.put(None)
            await until(lambda: len(connections) == 2 and "new.test:443" in pending())
            await until(lambda: again["example.com:443"].status == "expired")

            # sbx refuses the answer: the approval says so.
            monkeypatch.setenv("FAKE_SBX_RESPOND_EXIT", "1")
            new = pending()["new.test:443"]
            approvals.decide(new.id, "session")
            await bridge.settle()
            assert "sbx did not accept" in new.note
        finally:
            bridge.stop()
            await events.put(None)
            await runner.cleanup()

    asyncio.run(scenario())


@live
def test_live_sbx_sandbox():
    from agentd.sandbox.executor import SbxExecutor, sbx_available

    if sbx.default_template() is None or not sbx_available():
        pytest.skip("sbx is not set up (agentd-sandbox sbx setup)")
    with live_tmp() as tmp:
        ws = Path(tmp, "ws")
        ws.mkdir()
        (ws / "data").mkdir()
        (ws / "data" / "f").write_text("shared\n")
        with SbxExecutor(mounts={str(ws / "data"): "/opt/data"}) as ex:
            out, code = ex.execute_bash("id -un; cat /opt/data/f; touch /opt/data/x 2>&1 | grep -c Read-only; "
                                        "echo made > here.txt; claude --version; codex --version; "
                                        "echo $NO_PROXY", ws)
            lines = out.splitlines()
            assert code == 0 and lines[:3] == ["agent", "shared", "1"], out
            assert "Claude Code" in lines[3] and "codex" in lines[4] and "127.0.0.2" in lines[5] and "chatgpt.com" in lines[5]
            assert (ws / "here.txt").read_text() == "made\n" and (ws / "here.txt").stat().st_uid == os.getuid()
            name = ex.session.sandbox.sandbox_name
            assert name in sbx.list_sandboxes()
        assert name not in sbx.list_sandboxes()
