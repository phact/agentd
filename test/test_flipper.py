"""
Flipper tools (agentd.devices.flipper) against a fake Flipper on a pty: a command line
that answers like the real one and logs what it was asked. With AGENTD_LIVE=1 and a
Flipper plugged in, a read of the real one (what it is; nothing is sent, nothing written).
"""
import asyncio
import hashlib
import os
import pty
import re
import threading

import pytest

from agentd.devices import flipper as fl
from agentd.devices.flipper_scope import Scope
from agentd.egress.approvals import Approvals

KEY = (b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
       b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\n"
       b"Key: 00 00 00 00 00 95 D5 D4\nTE: 400\n")
RAW = (b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 315000000\n"
       b"Preset: FuriHalSubGhzPresetOok270Async\nProtocol: RAW\nRAW_Data: 300 -900 300 -900\nRAW_Data: 310 -880\n")
HEARD = ("Princeton 24bit\r\nKey:0x0095D5D4\r\nYek:0x2BAB A900\r\nSw:0x0095D5 Btn:4\r\nTe:400us\r\n"
         "...Princeton 24bit\r\nKey:0x0095D5D4\r\nYek:0x2BAB A900\r\nSw:0x0095D5 Btn:4\r\nTe:400us\r\n"
         ".GateTX 24bit\r\nKey:0x00A1B2C3\r\n")


class FakeFlipper:
    """The other end of a pty, answering as the Flipper's command line does."""

    def __init__(self):
        self.master, slave = pty.openpty()
        self.port = os.ttyname(slave)
        self._slave = slave  # held open: the port stays there between the driver's connections
        self.files = {"/ext/subghz/Sauna_button.sub": KEY, "/ext/subghz/remotes/Gate (old).sub": RAW,
                      "/ext/subghz/notes.txt": b"x"}
        self.asked: list[str] = []   # every command it got
        self.sent: list[str] = []    # what it transmitted
        self.heard = 0               # what its last listen decoded
        self.card = True
        self._taking: list | None = None   # [path, bytes still to come] of a write_chunk
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        self._stop = True
        os.close(self._slave)
        os.close(self.master)

    def _say(self, text):
        os.write(self.master, text if isinstance(text, bytes) else text.encode())

    def _serve(self):
        line, listening = b"", False
        while not self._stop:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                return
            for byte in data:
                ch = bytes([byte])
                if self._taking:   # a file's bytes, whatever they are
                    self.files[self._taking[0]] = self.files.get(self._taking[0], b"") + ch
                    self._taking[1] -= 1
                    if not self._taking[1]:
                        self._taking = None
                        self._say("\r\n>: ")
                elif ch == b"\x03":
                    if listening:
                        listening = False
                        self._say(f"\r\nPackets received {self.heard}\r\n")
                    self._say("\r\n>: ")
                elif ch == b"\r":
                    command, line = line.decode(), b""
                    self._say("\r\n")
                    if command:
                        self.asked.append(command)
                    listening = self._answer(command)
                    if not listening and not self._taking:
                        self._say("\r\n>: ")
                else:
                    line += ch
                    self._say(ch)  # it echoes

    def _answer(self, command):
        storage = re.fullmatch(r'storage (\w+) "(.+?)"(?: (\d+))?', command)
        if command == "device_info":
            self._say("hardware_name                 : Othali\r\nfirmware_version              : 1.5.1\r\n")
        elif command.startswith("subghz ") and not self.card:   # the command is a plugin on the card
            self._say("`subghz` command not found, use `help` or `?` to list all available commands\r\n")
        elif storage and not self.card:
            self._say("Storage error: internal error\r\n")
        elif storage and storage.group(1) == "list":
            folder, seen = storage.group(2) + "/", set()
            for path, data in self.files.items():
                if path.startswith(folder):
                    name, _, deeper = path[len(folder):].partition("/")
                    if name not in seen:
                        seen.add(name)
                        self._say(f"\t[D] {name}\r\n" if deeper else f"\t[F] {name} {len(data)}b\r\n")
        elif storage and storage.group(1) == "write_chunk":
            self._say("Ready\r\n")
            self._taking = [storage.group(2), int(storage.group(3))]
        elif storage and storage.group(2) not in self.files:
            self._say("Storage error: file/dir not exist\r\n")
        elif storage and storage.group(1) == "read":
            data = self.files[storage.group(2)]
            self._say(b"Size: %d\r\n%s\r\n" % (len(data), data))
        elif storage and storage.group(1) == "md5":
            self._say(hashlib.md5(self.files[storage.group(2)]).hexdigest() + "\r\n")
        elif storage and storage.group(1) == "remove":
            del self.files[storage.group(2)]
        elif (m := re.fullmatch(r"subghz rx (\d+) 0", command)):
            self._say(f"Listening at frequency: {m.group(1)} device: 0. Press CTRL+C to stop\r\n")
            self.heard = {"433920000": 3, "390000000": 1}.get(m.group(1), 0)
            if m.group(1) == "433920000":
                self._say(HEARD)
            elif m.group(1) == "390000000":
                self._say("Security+ 2.0 62b\r\nPk1:0x1A2B3C4D5E\r\nSn:0x00ABCDEF  Btn:0x1\r\n")
            return True
        elif (m := re.fullmatch(r'subghz tx_from_file "(.+)" (\d+) 0', command)):
            data = self.files.get(m.group(1))
            if data is None:
                self._say(f"subghz tx_from_file: \x1b[0;31mError open file\x1b[0m {m.group(1)}\r\n")
            else:
                self.sent.append(f"{m.group(1)} x{m.group(2)}")
                self._say(f"Listening at \x1b[0;33m{m.group(1)}\x1b[0m. Frequency=433920000, Protocol=Princeton\r\n\r\n"
                          "Press CTRL+C to stop\r\n\r\n...")
        else:
            self._say(f"`{command.split()[0] if command else ''}` command not found\r\n")
        return False


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(fl, "GREETING_S", 0.05)
    f = FakeFlipper()
    yield f
    f.close()


def decide_soon(approvals, decision, seen=None):
    """Answer the next pending approval, as the human would, while a tool waits for it."""
    async def answer():
        while True:
            for a in list(approvals.items.values()):
                if a.status == "pending":
                    if seen is not None:
                        seen.append(a)
                    approvals.decide(a.id, decision)
                    return
            await asyncio.sleep(0.02)
    return asyncio.ensure_future(answer())


def test_paths():
    assert fl.capture_path("Garage.sub") == "/ext/subghz/Garage.sub"
    assert fl.capture_path("/ext/subghz/remotes/Gate (old).sub") == "/ext/subghz/remotes/Gate (old).sub"
    for bad in ("/ext/nfc/card.nfc", "/ext/subghz/../nfc/x.sub", "/int/x.sub", "/ext/subghz/x.txt", "/ext/subghz/.sub",
                '/ext/subghz/a.sub" 5 0', "/ext/subghz/a\r\npower off\r.sub", "/ext/subghz/a;b.sub", "/ext/subghz"):
        with pytest.raises(ValueError):
            fl.capture_path(bad)
    assert fl.file_path("/ext/nfc/Card 1.nfc") == "/ext/nfc/Card 1.nfc"
    for bad in ("notes.txt", "/ext", "/any/x.txt", "/ext/../x", '/ext/a" 5', "/ext/a\rb"):
        with pytest.raises(ValueError):
            fl.file_path(bad)
    assert fl.frequency_hz(433.92) == 433920000
    for bad in (100, 500.0, True, "433"):
        with pytest.raises(ValueError):
            fl.frequency_hz(bad)


def test_a_lease_is_the_whole_command_line(fake, tmp_path):
    approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=5)
    flipper = fl.Flipper(port=fake.port, approvals=approvals)
    path = "/ext/subghz/Sauna_button.sub"

    async def go():
        with pytest.raises(fl.FlipperAccessError, match="request_flipper"):
            flipper.run("device_info")
        assert fake.asked == []
        seen = []
        decide_soon(approvals, "once", seen)
        got = await flipper.request(10, "to see what the remote sends")
        assert got["status"] == "once" and seen[0].kind == "flipper"
        assert seen[0].details == {"device": flipper.name(), "minutes": 10}

        run = lambda *a: asyncio.to_thread(flipper.run, *a)  # noqa: E731
        assert await run("device_info") == {"said": "hardware_name                 : Othali\n"
                                                    "firmware_version              : 1.5.1"}
        assert (await run(f'storage list "{fl.CAPTURES}"'))["said"] == f"[F] Sauna_button.sub {len(KEY)}b\n\t[D] remotes\n\t[F] notes.txt 1b"
        heard = await run("subghz rx 433920000 0", 1)   # a listen goes on until it's stopped
        assert heard["said"].startswith("Listening at frequency: 433920000") and "GateTX 24bit" in heard["said"]
        assert heard["said"].endswith("Packets received 3") and heard["stopped"] == "still going after 1 s"
        odd = await run("subghz rx 390000000 0", 1)   # whatever it prints comes back as it printed it
        assert "Security+ 2.0 62b\nPk1:0x1A2B3C4D5E\nSn:0x00ABCDEF  Btn:0x1" in odd["said"]
        sent = await run(f'subghz tx_from_file "{path}" 2 0')   # nobody is asked about a send
        assert fake.sent == [f"{path} x2"] and "Protocol=Princeton" in sent["said"] and "\x1b" not in sent["said"]
        assert (await run("nfc emulate"))["said"] == "`nfc` command not found"   # its answer, not ours
        assert fake.asked[-1] == "nfc emulate" and len(approvals.items) == 1

        asked = len(fake.asked)
        for bad in ("", "power off\rpower reboot", "storage write /ext/x\x03", "x" * 501):
            with pytest.raises(ValueError):
                flipper.run(bad)
        assert len(fake.asked) == asked
        approvals.revoke(seen[0].id)   # the lease ends when it's taken back
        with pytest.raises(fl.FlipperAccessError):
            flipper.run("device_info")

    asyncio.run(go())


def test_long_output_is_cut(fake):
    flipper = fl.Flipper(port=fake.port, allowed=True)
    fake.files["/ext/long.txt"] = b"0123456789" * 2500
    got = flipper.run('storage read "/ext/long.txt"')
    assert len(got["said"]) == fl.MAX_SAID and got["cut"].startswith("5012 more characters")


def test_files_go_both_ways(fake, tmp_path):
    flipper = fl.Flipper(port=fake.port, allowed=True, workspace=tmp_path)
    got = flipper.pull("/ext/subghz/remotes/Gate (old).sub")
    assert got == {"saved": "flipper/Gate (old).sub", "bytes": len(RAW), "sha256": hashlib.sha256(RAW).hexdigest()}
    assert (tmp_path / "flipper/Gate (old).sub").read_bytes() == RAW
    assert flipper.pull("/ext/subghz/Sauna_button.sub", "remotes/sauna.sub")["saved"] == "remotes/sauna.sub"
    with pytest.raises(ValueError):
        flipper.pull("/ext/subghz/Sauna_button.sub", "../out.sub")
    with pytest.raises(RuntimeError, match="not exist"):
        flipper.pull("/ext/subghz/nope.sub")

    made = bytes(range(256)) * 5 + b"\r\n>: "   # any bytes at all: a Ctrl+C in a file isn't one
    (tmp_path / "made.sub").write_bytes(made)
    got = flipper.push("made.sub", "/ext/subghz/Made.sub")
    assert got == {"saved": "/ext/subghz/Made.sub", "bytes": len(made), "sha256": hashlib.sha256(made).hexdigest()}
    assert fake.files["/ext/subghz/Made.sub"] == made
    (tmp_path / "made.sub").write_bytes(KEY)   # in place of what's there
    flipper.push("made.sub", "/ext/subghz/Made.sub")
    assert fake.files["/ext/subghz/Made.sub"] == KEY
    with pytest.raises(ValueError):
        flipper.push("../made.sub", "/ext/subghz/Made.sub")
    with pytest.raises(ValueError):
        flipper.push("made.sub", "/ext/subghz/Ma\rde.sub")
    with pytest.raises(FileNotFoundError):
        flipper.push("nope.sub", "/ext/subghz/Made.sub")
    fake.card = False
    with pytest.raises(RuntimeError, match="wouldn't take .*internal error"):
        flipper.push("made.sub", "/ext/subghz/Made.sub")
    assert flipper.run("device_info")["said"]   # and the command line is where it was

    with pytest.raises(fl.FlipperAccessError):   # both under the lease
        fl.Flipper(port=fake.port, approvals=Approvals(allow_file=tmp_path / "a.toml"), workspace=tmp_path) \
            .pull("/ext/subghz/Sauna_button.sub")


def test_a_flipper_scope():
    sha = "ab" * 32
    scope = Scope.from_dict({"send": [{"file": "Sauna_button.sub", "sha256": sha.upper()}], "listen": [433.92],
                             "sends": 3, "minutes": 2})
    assert scope.send == (("/ext/subghz/Sauna_button.sub", sha),) and Scope.from_dict(scope.to_dict()) == scope
    assert scope.describe() == ["Send the Flipper's saved capture /ext/subghz/Sauna_button.sub (as it is now: abababababab)",
                                "At most 3 sends a run", "Listen with the Flipper at 433.92 MHz", "At most 2 min a run"]
    for bad in ({}, {"send": ["x.sub"]}, {"send": [{"file": "x.sub", "sha256": "12"}]}, {"listen": [50]},
                {"listen": [433.92], "sends": 0}, {"listen": [433.92], "minutes": -1}, {"listen": [433.92], "apps": []},
                {"send": [{"file": "/ext/nfc/x.nfc", "sha256": sha}]}):
        with pytest.raises(ValueError):
            Scope.from_dict(bad)


def test_scoped_session_has_only_its_scope(fake, tmp_path):
    from agentd.tool_decorator import ToolSet

    path, sha = "/ext/subghz/Sauna_button.sub", hashlib.sha256(KEY).hexdigest()
    main = fl.Flipper(port=fake.port, approvals=Approvals(allow_file=tmp_path / "a.toml"))
    session = main.scoped(Scope.from_dict({"send": [{"file": path, "sha256": sha}], "listen": [433.92], "sends": 2}))
    tools = ToolSet()
    fl.enable_flipper_skills(session, tools=tools)
    assert set(tools.functions) == {"flipper_cli"}
    cli = tools.functions["flipper_cli"]

    async def go():
        assert "Princeton" in (await cli(f"subghz tx_from_file {path}"))["said"]   # nobody is asked
        assert "GateTX" in (await cli("subghz rx 433920000 0", 1))["said"]
        for other in ("subghz rx 315000000 0", 'subghz tx_from_file "/ext/subghz/remotes/Gate (old).sub" 1 0',
                      f'subghz tx_from_file "{path}" 50 0', f'storage remove "{path}"', "device_info",
                      f'subghz tx_from_file "{path}" 1 0 extra'):
            with pytest.raises(fl.FlipperAccessError):
                await cli(other)
        with pytest.raises(fl.FlipperAccessError):
            session.pull(path)
        await cli(f'subghz tx_from_file "{path}" 3 0')
        with pytest.raises(fl.FlipperAccessError, match="2 sends"):
            await cli(f'subghz tx_from_file "{path}" 1 0')
        fake.files[path] = KEY + b"#\n"
        other = main.scoped(session.scope)
        with pytest.raises(fl.FlipperAccessError, match="changed"):
            other.run(f'subghz tx_from_file "{path}"')
        assert other.scope_report()["blocked"] == [{"what": "send", "on": path, "times": 1}]

    asyncio.run(go())
    session.close()
    assert fake.sent == [f"{path} x1", f"{path} x3"]
    report = session.scope_report()
    assert report["actions"] == 2 and {"what": "send", "on": path, "times": 2} in report["did"]
    assert {"what": "run", "on": "device_info", "times": 1} in report["blocked"] and "2 sends" in report["ended"]
    with pytest.raises(fl.FlipperAccessError, match="2 sends"):   # and with them, the session
        session.run("subghz rx 433920000 0")


def test_a_cli_scope_is_the_command_line_and_the_skills_files(fake, tmp_path):
    from agentd.tool_decorator import ToolSet

    scope = Scope.from_dict({"cli": True, "minutes": 2})
    assert Scope.from_dict(scope.to_dict()) == scope and scope.describe()[0].startswith("Use the Flipper's whole")
    with pytest.raises(ValueError):
        Scope.from_dict({"cli": "yes"})
    (tmp_path / "skill").mkdir()
    (tmp_path / "skill" / "config.txt").write_bytes(b"freq=433293000\n")
    session = fl.Flipper(port=fake.port, approvals=Approvals(allow_file=tmp_path / "a.toml")).scoped(scope, workspace=tmp_path)
    tools = ToolSet()
    fl.enable_flipper_skills(session, tools=tools)
    assert set(tools.functions) == {"flipper_cli", "flipper_push"}

    async def go():
        assert (await tools.functions["flipper_cli"]("device_info"))["said"]   # nobody is asked
        await tools.functions["flipper_push"]("skill/config.txt", "/ext/apps_data/kin_send/config.txt")
        with pytest.raises(ValueError):
            await tools.functions["flipper_push"]("../a.toml", "/ext/x.txt")
    asyncio.run(go())
    assert fake.files["/ext/apps_data/kin_send/config.txt"] == b"freq=433293000\n"
    with pytest.raises(fl.FlipperAccessError):
        session.pull("/ext/apps_data/kin_send/config.txt")
    session.close()
    assert {"what": "run", "on": "device_info", "times": 1} in session.scope_report()["did"]
    assert {"what": "push", "on": "/ext/apps_data/kin_send/config.txt", "times": 1} in session.scope_report()["did"]
    with pytest.raises(fl.FlipperAccessError, match="ended"):
        session.run("device_info")


def test_skills_registration(fake, tmp_path):
    from agentd.tool_decorator import ToolSet

    tools = ToolSet()
    fl.enable_flipper_skills(fl.Flipper(port=fake.port, approvals=Approvals(allow_file=tmp_path / "a.toml", expire=900)),
                             tools=tools)
    assert set(tools.functions) == {"request_flipper", "flipper_cli", "flipper_pull", "flipper_push"}
    assert "expires" in tools.schemas["request_flipper"]["function"]["description"]
    assert set(tools.schemas["flipper_cli"]["function"]["parameters"]["properties"]) == {"command", "seconds"}


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or fl.find_flipper() is None,
                    reason="set AGENTD_LIVE=1, needs a Flipper plugged in")
def test_live_read_only():
    assert "firmware" in fl.Flipper(allowed=True).run("info device")["said"]
