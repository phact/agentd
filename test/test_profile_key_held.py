"""
A held browser-profile key (BaseProfile(hold_key=True)): read once, through an unlock if fnox
has it locked (Browser.unlock_profile, e.g. at startup), then kept, so a fnox clear (the vault
changed) or its daemon's idle exit doesn't lock the profile again.
"""
import asyncio

from agentd import fnox
from agentd.devices import browser as br
from agentd.devices.browser_profile import BaseProfile
from agentd.egress.approvals import Approvals


def test_unlocked_once_then_held(tmp_path, monkeypatch):
    daemon = {}  # what fnox's daemon has unlocked

    def get(name, cwd, **kw):
        if name not in daemon:
            raise fnox.SecretMissing([name])
        return daemon[name]

    def fill(names, pw, cwd, **kw):
        daemon.update({n: "the key" for n in names})
        return {}

    monkeypatch.setattr(fnox, "get", get)
    monkeypatch.setattr(fnox, "uncached", lambda names, cwd, **kw: [n for n in names if n not in daemon])
    monkeypatch.setattr(fnox, "fill", fill)
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    profile = BaseProfile(root=tmp_path / "browser", key="K", fnox_cwd=tmp_path, hold_key=True)
    b = br.Browser(workspace=tmp_path, approvals=approvals, profile=profile)

    async def main():
        unlocking = asyncio.create_task(b.unlock_profile())
        while not approvals.list(pending_only=True):
            await asyncio.sleep(0.01)
        (a,) = approvals.list(pending_only=True)
        assert a.kind == "unlock" and a.details["unlock"] == ["K"]
        approvals.decide(a.id, "once", password="master")
        await asyncio.wait_for(unlocking, 5)
    asyncio.run(main())
    assert profile.key_held and profile._password() == "the key"
    daemon.clear()  # Enpass changed, or fnox's daemon idled out
    assert profile._password() == "the key"
    assert b._base_unlock() is None, "nothing to unlock: no fingerprint to open the browser"
    asyncio.run(b.unlock_profile())
    assert not approvals.list(pending_only=True)


def test_not_held_unless_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(fnox, "get", lambda name, cwd, **kw: "the key")
    profile = BaseProfile(root=tmp_path / "browser", key="K", fnox_cwd=tmp_path)
    assert profile._password() == "the key" and not profile.key_held
