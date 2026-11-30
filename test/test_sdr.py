"""
SDR tools (agentd.devices.sdr) against a fake ssh: a shell that answers as the machine
would and logs what it was sent. With AGENTD_LIVE_SDR=<ssh destination> of a machine with
an RTL-SDR plugged in, a short run on the real one (it only receives).
"""
import asyncio
import hashlib
import os

import pytest

from agentd.devices import sdr as sd
from agentd.egress.approvals import Approvals
from test.test_flipper import decide_soon

# $1 is the host, $2 what's run there; SDR_FAKE answers it.
FAKE_SSH = ("sh", "-c", 'printf "%s\\n" "$2" >> "$SDR_LOG"; eval "$SDR_FAKE"', "ssh")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    log = tmp_path / "sent"
    monkeypatch.setenv("SDR_LOG", str(log))

    def answer(shell):
        monkeypatch.setenv("SDR_FAKE", shell)

    def sent():
        return log.read_text() if log.exists() else ""

    answer('echo "Found 1 device(s)"')
    return answer, sent


def sdr(tmp_path, **kw):
    return sd.Sdr(host="tato@vega.lan", name="vega", workspace=tmp_path / "ws", ssh=FAKE_SSH, **kw)


def test_paths():
    assert sd.file_path("fm.wav") == sd.file_path("/sdr/fm.wav") == "fm.wav"
    assert sd.file_path("scans/fm (1).csv") == "scans/fm (1).csv"
    for bad in ("", "../x", "a/../b", ".hidden", "/etc/passwd", "a//b", "x;rm", "$(id)", "~/x"):
        with pytest.raises(ValueError):
            sd.file_path(bad)


def test_a_lease_is_all_of_it(fake, tmp_path):
    answer, sent = fake
    approvals = Approvals(allow_file=tmp_path / "allow.toml", hold=5)
    s = sdr(tmp_path, approvals=approvals)

    async def go():
        with pytest.raises(sd.SdrAccessError, match="request_sdr"):
            s.run("rtl_test -t")
        assert sent() == ""
        seen = []
        decide_soon(approvals, "once", seen)
        got = await s.request(10, "to see what the weather station sends")
        assert got["status"] == "once" and seen[0].kind == "sdr"
        assert seen[0].details == {"device": "RTL-SDR on vega", "minutes": 10}

        assert await asyncio.to_thread(s.run, "rtl_433 -F json | tee heard.json", 7) == {"said": "Found 1 device(s)\n"}
        script = sent()
        assert "--network none" in script and '--device "$d"' in script and "-v ~/rosey-sdr/files:/sdr" in script
        assert "timeout -s INT -k 5 7 bash -c '\"'\"'rtl_433 -F json | tee heard.json'\"'\"'" in script
        approvals.revoke(seen[0].id)   # the lease ends when it's taken back
        with pytest.raises(sd.SdrAccessError):
            s.run("rtl_test -t")

    asyncio.run(go())


def test_what_a_run_says(fake, tmp_path):
    answer, sent = fake
    s = sdr(tmp_path, allowed=True)
    answer('echo "Signal caught, exiting!"; exit 124')
    assert s.run("rtl_fm -f 89.7M -", 3) == {"said": "Signal caught, exiting!\n", "stopped": "still going after 3 s"}
    answer('echo "usage: rtl_power"; exit 1')
    assert s.run("rtl_power", 3) == {"said": "usage: rtl_power\n", "exit": 1}
    answer("head -c 30000 /dev/zero | tr '\\0' x")
    said = s.run("rtl_sdr -", 3)
    assert len(said["said"]) == sd.MAX_SAID and said["cut"].startswith("10000 more characters")
    answer('echo "no RTL-SDR is plugged into vega"; exit 90')
    with pytest.raises(RuntimeError, match="no RTL-SDR is plugged into vega"):
        s.run("rtl_test", 3)
    answer('echo "docker: Error response from daemon: Conflict. The container name \\"/rosey-sdr\\" is already in use"; exit 125')
    with pytest.raises(RuntimeError, match="busy"):
        s.run("rtl_test", 3)
    answer("exit 255")
    with pytest.raises(RuntimeError, match="couldn't reach vega"):
        s.run("rtl_test", 3)
    before = sent()
    for bad in ("", "  ", "x\0y", "x" * 2001):
        with pytest.raises(ValueError):
            s.run(bad)
    assert sent() == before


def test_a_file_comes_over(fake, tmp_path):
    answer, sent = fake
    s = sdr(tmp_path, allowed=True)
    wav = os.urandom(5000)
    (tmp_path / "fm.wav").write_bytes(wav)
    answer(f'case "$2" in stat*) echo 5000;; cat*) cat "{tmp_path}/fm.wav";; esac')
    got = s.pull("/sdr/fm.wav")
    assert got == {"saved": "sdr/fm.wav", "bytes": 5000, "sha256": hashlib.sha256(wav).hexdigest()}
    assert (tmp_path / "ws/sdr/fm.wav").read_bytes() == wav
    assert "stat -c %s -- ~/rosey-sdr/files/fm.wav" in sent()
    answer(f'case "$2" in stat*) echo 6000;; cat*) cat "{tmp_path}/fm.wav";; esac')   # cut short
    with pytest.raises(RuntimeError, match="didn't arrive whole"):
        s.pull("fm.wav", to="again.wav")
    assert not (tmp_path / "ws/again.wav").exists() and not (tmp_path / "ws/again.wav.part").exists()
    answer(f"echo {sd.MAX_FILE + 1}")
    with pytest.raises(ValueError, match="200 MB"):
        s.pull("iq.bin")
    answer("echo \"stat: cannot statx: No such file or directory\"; exit 1")
    with pytest.raises(RuntimeError, match="isn't there"):
        s.pull("nope.wav")
    with pytest.raises(ValueError):
        s.pull("fm.wav", to="../out.wav")


def test_a_scoped_session(fake, tmp_path):
    from agentd.devices.sdr_scope import Scope
    from agentd.tool_decorator import ToolSet

    answer, sent = fake
    for bad in ({"minutes": 0}, {"minutes": True}, {"listen": [433.92]}):
        with pytest.raises(ValueError):
            Scope.from_dict(bad)
    scope = Scope.from_dict({"minutes": 3})
    assert Scope.from_dict(scope.to_dict()) == scope and scope.describe()[-1] == "At most 3 min a run"
    session = sdr(tmp_path, approvals=Approvals(allow_file=tmp_path / "a.toml")).scoped(scope, workspace=tmp_path / "f")
    tools = ToolSet()
    sd.enable_sdr_skills(session, tools=tools)
    assert set(tools.functions) == {"sdr_run"}
    assert asyncio.run(tools.functions["sdr_run"]("rtl_test -t", 5)) == {"said": "Found 1 device(s)\n"}  # nobody is asked
    with pytest.raises(sd.SdrAccessError):
        session.pull("fm.wav")
    session._scope_until = 1   # its minutes are up
    with pytest.raises(sd.SdrAccessError, match="3 minutes are up"):
        session.run("rtl_test -t")
    session.close()
    assert session.scope_report() == {"actions": 1, "did": [{"what": "run", "on": "rtl_test -t", "times": 1}],
                                      "blocked": [], "ended": "this session's 3 minutes are up"}


def test_skills_registration(tmp_path):
    from agentd.tool_decorator import ToolSet

    tools = ToolSet()
    sd.enable_sdr_skills(sdr(tmp_path, approvals=Approvals(allow_file=tmp_path / "a.toml", expire=900)), tools=tools)
    assert set(tools.functions) == {"request_sdr", "sdr_run", "sdr_pull"}
    assert set(tools.schemas["sdr_run"]["function"]["parameters"]["properties"]) == {"command", "seconds"}


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE_SDR"), reason="set AGENTD_LIVE_SDR=<ssh destination of its machine>")
def test_live_receive_only(tmp_path):
    s = sd.Sdr(host=os.environ["AGENTD_LIVE_SDR"], workspace=tmp_path, allowed=True)
    assert "Found 1 device(s)" in s.run("rtl_test -t", 10)["said"]
    s.run("rtl_power -f 88M:108M:1M -i 2 -1 live-test.csv", 30)
    got = s.pull("live-test.csv")
    assert got["bytes"] > 0 and (tmp_path / "sdr/live-test.csv").read_text().count(",") > 6
    s.run("rm -f live-test.csv", 10)
